"""
Фактические цифры заявок CryptoCards для бухгалтерии.

Кабинет: POST {api}/transfers/history, тело {"id": null|номер, "page": N},
заголовки x-token / x-ukey (как для курса). Ответ:
  {"history": [{id, amount, amount_in_cur, fee, paid_at, wallet: "*9991", …}], "hasNext": bool}
  amount — рубли, amount_in_cur — «сумма, $», fee — «доход, $» (2% или меньше), paid_at — UTC.

Наша заявка ↔ заявка CC: реквизиты, которые мы выдали клиенту, — это получатель
заявки CC. Поэтому ищем без участия саппорта: та же сумма + последние 4 цифры
реквизитов + оплачена в окне после выдачи реквизитов. Ровно одна подходящая —
связываем (extra: cc_order_id, cc_account, cc_usd, cc_income, cc_percent);
несколько — помечаем, саппорт увидит в карточке. Смотрим во всех аккаунтах CC.
Номер заявки CC уникален: связанные хранятся в таблице cc_links.
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any, Awaitable, Callable

import aiohttp

from exchange.models import iso, utcnow
from exchange.rates.cryptocards import (
    AUTH,
    BROWSER_UA,
    FORMAT,
    NETWORK,
    CcFetchError,
    _to_float,
    normalize_secret,
)

logger = logging.getLogger(__name__)

LINK_EVERY = timedelta(minutes=5)  # как часто сверять с кабинетом
EDGE_EVERY = timedelta(hours=1)  # как часто пересчитывать средний доход CC
EDGE_SAMPLE = 50  # по скольким последним заявкам
LOOK_BACK = timedelta(days=3)  # заявки старше — не ищем
MAX_PAGES = 10
# Окно оплаты заявки CC относительно выдачи реквизитов
PAID_FROM = timedelta(minutes=-15)
PAID_TO = timedelta(hours=12)


@dataclass
class CcTransfer:
    id: int
    amount: float
    usd: float
    income: float
    paid_at: datetime | None
    wallet: str
    account: str = "1"

    @property
    def percent(self) -> float:
        return self.income / self.usd * 100 if self.usd else 0.0


def history_url(api_url: str) -> str:
    """https://cryptocards.ws/api/account → https://cryptocards.ws/api/transfers/history"""
    base = api_url.split("/api/", 1)[0] if "/api/" in api_url else "https://cryptocards.ws"
    return base.rstrip("/") + "/api/transfers/history"


def _dt(raw: Any) -> datetime | None:
    if not raw:
        return None
    try:
        dt = datetime.fromisoformat(str(raw).replace("Z", "+00:00"))
    except ValueError:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def parse_history(payload: Any, account: str = "1") -> tuple[list[CcTransfer], bool]:
    """Ответ кабинета → заявки. Чужой формат — CcFetchError(FORMAT) с ключами, без значений."""
    if not isinstance(payload, dict) or not isinstance(payload.get("history"), list):
        keys = ", ".join(sorted(payload)) if isinstance(payload, dict) else type(payload).__name__
        raise CcFetchError(FORMAT, f"нет списка history в ответе (ключи: {keys})")
    result = []
    for item in payload["history"]:
        if not isinstance(item, dict):
            continue
        amount = _to_float(item.get("amount"))
        usd = _to_float(item.get("amount_in_cur"))
        income = _to_float(item.get("fee"))
        try:
            tid = int(item.get("id"))
        except (TypeError, ValueError):
            continue
        if amount is None or usd is None or income is None:
            continue
        result.append(CcTransfer(
            id=tid, amount=amount, usd=usd, income=income,
            paid_at=_dt(item.get("paid_at")), wallet=str(item.get("wallet") or ""),
            account=account,
        ))
    return result, bool(payload.get("hasNext"))


HistoryFetcher = Callable[..., Awaitable[tuple[list[CcTransfer], bool]]]


async def fetch_history_page(
    *, url: str, token: str, ukey: str, page: int, account: str = "1",
    transfer_id: int | None = None, timeout_sec: float = 15.0,
) -> tuple[list[CcTransfer], bool]:
    headers = {
        "Accept": "application/json, text/plain, */*",
        "Content-Type": "application/json",
        "Origin": "https://cryptocards.ws",
        "Referer": "https://cryptocards.ws/",
        "User-Agent": BROWSER_UA,
        "x-token": normalize_secret(token, prefix="token"),
    }
    if ukey:
        headers["x-ukey"] = normalize_secret(ukey, prefix="ukey")
    try:
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=timeout_sec)) as s:
            async with s.post(url, json={"id": transfer_id, "page": page}, headers=headers) as resp:
                status = resp.status
                try:
                    payload = await resp.json(content_type=None)
                except Exception:
                    payload = None
    except Exception as exc:
        raise CcFetchError(NETWORK, f"история CC: нет связи ({type(exc).__name__})") from exc
    if status in (401, 403):
        raise CcFetchError(AUTH, "история CC: токен не принят")
    if status >= 400:
        raise CcFetchError(NETWORK, f"история CC: HTTP {status}")
    return parse_history(payload, account)


def _digits(text: str | None) -> str:
    return re.sub(r"\D", "", text or "")


def candidates(order, transfers: list[CcTransfer], taken: set[int]) -> list[CcTransfer]:
    """Заявки CC, подходящие к нашей: сумма, последние 4 цифры реквизитов, время оплаты."""
    tail = _digits(order.requisites_detail)[-4:]
    issued = order.requisites_at
    if len(tail) < 4 or issued is None:
        return []
    found = []
    for t in transfers:
        if t.id in taken or abs(t.amount - order.amount_rub) >= 1:
            continue
        if _digits(t.wallet)[-4:] != tail:
            continue
        if t.paid_at is not None and not (issued + PAID_FROM <= t.paid_at <= issued + PAID_TO):
            continue
        found.append(t)
    return found


class CcLinker:
    """Раз в LINK_EVERY: читает историю всех аккаунтов CC и связывает наши заявки."""

    def __init__(
        self, tracker, fetcher: HistoryFetcher | None = None, rates=None,
        accounts: tuple[str, ...] = (),
    ) -> None:
        self.tracker = tracker
        # Из каких аккаунтов CC читать историю (CC_HISTORY_ACCOUNTS); пусто — из всех.
        # Аккаунт «только для курса» сюда не входит.
        self.accounts = tuple(str(a) for a in accounts)
        self.fetcher = fetcher or fetch_history_page
        self.rates = rates  # RateService: сюда — средний доход CC для расчёта курса
        self._last_run: datetime | None = None
        self._edge_at: datetime | None = None

    def history_accounts(self) -> list[tuple[str, str, str, str]]:
        """Аккаунты для истории — в порядке CC_HISTORY_ACCOUNTS (первый — основной)."""
        creds = self.tracker.account_credentials()
        if not self.accounts:
            return creds
        by_name = {c[0]: c for c in creds}
        return [by_name[a] for a in self.accounts if a in by_name]

    async def refresh_edge(self, now: datetime | None = None, *, force: bool = False) -> float | None:
        """
        Раз в час: средний фактический доход CC (% к «сумме, $») по последним
        EDGE_SAMPLE заявкам всех аккаунтов, взвешенный по сумме. Идёт в расчёт курса.
        """
        now = now or utcnow()
        if self.rates is None or (not force and self._edge_at and now - self._edge_at < EDGE_EVERY):
            return None
        self._edge_at = now
        url = history_url(self.tracker.api_url)
        sample: list[CcTransfer] = []
        for name, token, ukey, _src in self.history_accounts():
            try:
                items, _ = await self.fetcher(url=url, token=token, ukey=ukey, page=1, account=name)
            except CcFetchError as exc:
                logger.warning("Доход CC, аккаунт %s: %s", name, exc)
                continue
            sample += items
        oldest = datetime.min.replace(tzinfo=timezone.utc)
        sample = sorted(
            (t for t in sample if t.usd > 0), key=lambda t: t.paid_at or oldest, reverse=True
        )[:EDGE_SAMPLE]
        if len(sample) < 5:
            return None
        edge = sum(t.income for t in sample) / sum(t.usd for t in sample) * 100
        self.rates.set_edge_percent(edge)
        logger.info("Средний доход CC по %s заявкам: %.2f%%", len(sample), edge)
        return edge

    async def _history(self, since: datetime) -> list[CcTransfer]:
        url = history_url(self.tracker.api_url)
        transfers: list[CcTransfer] = []
        for name, token, ukey, _src in self.history_accounts():
            for page in range(1, MAX_PAGES + 1):
                try:
                    items, has_next = await self.fetcher(
                        url=url, token=token, ukey=ukey, page=page, account=name
                    )
                except CcFetchError as exc:
                    logger.warning("История CC, аккаунт %s: %s", name, exc)
                    break
                transfers += items
                oldest = min((t.paid_at for t in items if t.paid_at), default=None)
                if not has_next or not items or (oldest is not None and oldest < since):
                    break
        return transfers

    async def run(self, db, now: datetime | None = None, *, force: bool = False) -> list[tuple]:
        """Связать, что получится. Возвращает [(заявка, заявка CC)]."""
        now = now or utcnow()
        try:
            await self.refresh_edge(now)
        except Exception:
            logger.exception("Средний доход CC не обновился")
        if not force and self._last_run and now - self._last_run < LINK_EVERY:
            return []
        self._last_run = now
        pending = [
            o for o in await db.list_orders_for_cc_link(now - LOOK_BACK)
            if not (o.extra or {}).get("cc_order_id") and o.requisites_at
        ]
        if not pending or not self.history_accounts():
            return []
        since = min(o.requisites_at for o in pending) + PAID_FROM
        transfers = await self._history(since)
        taken = await db.linked_cc_ids()
        linked = []
        for order in pending:
            found = candidates(order, transfers, taken)
            extra = dict(order.extra or {})
            if len(found) == 1:
                t = found[0]
                extra.update({
                    "cc_order_id": t.id, "cc_account": t.account, "cc_usd": t.usd,
                    "cc_income": t.income, "cc_percent": round(t.percent, 2),
                    "cc_paid_at": iso(t.paid_at) if t.paid_at else None,
                })
                extra.pop("cc_ambiguous", None)
                await db.update_fields(order.id, extra=extra)
                await db.link_cc(t.id, order.id, t.account)
                taken.add(t.id)
                linked.append((order, t))
            elif len(found) > 1 and extra.get("cc_ambiguous") != [t.id for t in found]:
                extra["cc_ambiguous"] = [t.id for t in found]
                await db.update_fields(order.id, extra=extra)
        return linked
