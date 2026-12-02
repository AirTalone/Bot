"""Сведение курсов Rapira + CryptoCards и котировка под сумму заявки."""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Awaitable, Callable
from zoneinfo import ZoneInfo

from exchange.config import Settings
from exchange.rates.cryptocards import CcRateTracker, CcStore
from exchange.rates.pricing import (
    RateQuote,
    combine_rates_legacy,
    compute_client_quote,
    compute_market_quote,
    effective_cc_cost,
    margin_percent,
    round_usdt_amount,
)
from exchange.rates.sources import fetch_rapira_usdt_rub

logger = logging.getLogger(__name__)

MOSCOW_TZ = ZoneInfo("Europe/Moscow")


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


@dataclass
class RateSnapshot:
    rapira: float | None
    cryptocards: float | None  # курс CC, который используется (None — нет или устарел)
    base: float
    client: float
    formula: str
    mode: str
    updated_at: datetime
    cc_updated_at: datetime | None = None  # когда получен используемый курс CC
    cc_last_rate: float | None = None  # последний хороший курс CC (даже устаревший)
    cc_last_at: datetime | None = None
    effective_cost: float | None = None
    expected_margin_percent: float | None = None
    errors: tuple[str, ...] = ()
    # Формула market: авто-курс на паузе (CC слишком высоко к рынку) — курс ставит оператор
    paused: bool = False
    pause_reason: str | None = None

    def client_summary_html(
        self,
        *,
        min_amount_rub: float,
        max_amount_rub: float,
        discount_30k: float = 0.2,
        discount_40k: float = 0.3,
        tier_30k: float = 30_000.0,
        tier_40k: float = 40_000.0,
        network_fee_usdt: float = 0.0,
    ) -> str:
        """
        Курс для клиента: курс крупно, ниже — готовый курс для крупных сумм
        (уже со скидкой, считать в уме не нужно), лимиты и время обновления.
        """
        updated_at = self.updated_at
        if updated_at.tzinfo is None:
            updated_at = updated_at.replace(tzinfo=timezone.utc)
        updated = updated_at.astimezone(MOSCOW_TZ).strftime("%H:%M")

        def rub(value: float) -> str:
            return f"{value:,.0f}".replace(",", " ")

        # Диапазоны сумм и курс в каждом. Скидка — на сумму СВЫШЕ порога
        # (pricing.amount_discount_rub), поэтому следующий диапазон с порог+1 ₽.
        steps = [(t, d) for t, d in ((tier_30k, discount_30k), (tier_40k, discount_40k))
                 if d > 0 and min_amount_rub < t < max_amount_rub]
        bounds = [min_amount_rub] + [t + 1 for t, _ in steps]
        tops = [t for t, _ in steps] + [max_amount_rub]
        rates = [self.client] + [self.client - d for _, d in steps]
        icons = ["💵", "💰", "💎"]

        blocks = []
        for i, (low, high, rate) in enumerate(zip(bounds, tops, rates)):
            blocks.append(
                f"{icons[min(i, len(icons) - 1)]} {rub(low)} – {rub(high)} ₽\n"
                f"<b>{rate:.2f} ₽</b> за 1 USDT"
            )

        title = f"💱 <b>Курс USDT — {self.client:.2f} ₽</b>\n<i>Обновлено в {updated} МСК</i>"
        fee = (
            f"\n\nℹ️ При выводе удерживается комиссия сети TRC-20 — {network_fee_usdt:g} USDT."
            if network_fee_usdt > 0 else ""
        )
        if len(blocks) == 1:
            return f"{title}\n\n<blockquote>{blocks[0]}</blockquote>{fee}"
        return (
            f"{title}\n\n"
            "🎁 <b>Чем больше сумма, тем выгоднее курс:</b>\n"
            "<blockquote>" + "\n\n".join(blocks) + "</blockquote>" + fee
        )

    def summary_html(self) -> str:
        """Подробности для саппорта/админа."""
        rapira = f"{self.rapira:.2f}" if self.rapira is not None else "—"
        cc = f"{self.cryptocards:.2f}" if self.cryptocards is not None else "—"
        lines = [
            f"Режим: <b>{self.mode}</b> ({self.formula})",
            f"Rapira: <b>{rapira}</b> ₽ за 1 USDT",
            f"CryptoCards (закуп): <b>{cc}</b> ₽ за 1 USDT",
        ]
        if self.effective_cost is not None:
            lines.append(
                f"Себестоимость (курс, при котором ваш доход 0%): "
                f"<b>{self.effective_cost:.2f}</b>"
            )
        lines.append(f"Курс клиенту (база): <b>{self.client:.2f}</b>")
        if self.expected_margin_percent is not None:
            lines.append(
                f"Маржа к закупу: <b>{self.expected_margin_percent:.2f}%</b>"
            )
        lines.append(f"Обновлено: {self.updated_at.strftime('%H:%M:%S UTC')}")
        if self.errors:
            lines.append("Ошибки: " + "; ".join(self.errors))
        return "\n".join(lines)


# Обратная совместимость для тестов/импортов
def combine_rates(
    *,
    rapira: float | None,
    cryptocards: float | None,
    formula: str,
    fallback: float,
) -> tuple[float, str]:
    return combine_rates_legacy(
        rapira=rapira, cryptocards=cryptocards, formula=formula, fallback=fallback
    )


class RateService:
    def __init__(self, settings: Settings, cc_store: CcStore | None = None) -> None:
        self.settings = settings
        self.cc = CcRateTracker(
            api_url=settings.cryptocards_api_url,
            env_token=settings.cryptocards_token,
            env_ukey=settings.cryptocards_ukey,
            cookie=settings.cryptocards_cookie,
            rate_field=settings.cryptocards_rate_field,
            # Одна проверка = один запрос; ответ ждём не дольше 10 с
            timeout_sec=min(settings.rate_timeout_sec, 10.0),
            attempts=1,
            max_age=timedelta(minutes=max(1, settings.cc_max_age_minutes)),
            max_jump_percent=settings.cc_max_jump_percent,
            fallback_hint=f"запасной курс Rapira + {settings.markup_rub_default:g} ₽",
            store=cc_store,
        )
        # Оповещение админов (ставит bot.py): курс CC сломался / починился
        self.on_alert: Callable[[str], Awaitable[None]] | None = None
        # Средний фактический доход CC, % (по истории заявок; None — CC_EDGE_PERCENT)
        stored_edge = (self.cc.store.data or {}).get("avg_edge_percent")
        self.edge_percent: float | None = float(stored_edge) if stored_edge else None
        self._shadow_logged_at = None
        self._lock = asyncio.Lock()
        base = settings.usdt_rate_rub
        client = settings.effective_rate()
        self._snapshot = RateSnapshot(
            rapira=None,
            cryptocards=None,
            base=base,
            client=client,
            formula="static",
            mode="static",
            updated_at=utcnow(),
        )

    def client_rate(self) -> float:
        """Базовый курс без скидки по сумме (для /rate и старых вызовов)."""
        return self._snapshot.client

    def rub_to_usdt(self, amount_rub: float) -> float:
        quote = self.quote_for_amount(amount_rub)
        return round_usdt_amount(amount_rub / quote.suggested_rate)

    def snapshot(self) -> RateSnapshot:
        return self._snapshot

    def quote_for_amount(self, amount_rub: float) -> RateQuote:
        snap = self._snapshot
        settings = self.settings
        if settings.rate_mode != "auto" or snap.mode == "static":
            # Статический режим: USDT_RATE_RUB (+ spread) с теми же скидками по сумме.
            base = settings.effective_rate()
            return compute_client_quote(
                amount_rub=amount_rub,
                rapira=base,
                cryptocards=None,
                fallback_rate=base,
                markup_rub=0.0,
                cc_edge_percent=settings.cc_edge_percent,
                tier_30k=settings.amount_tier_30k,
                tier_40k=settings.amount_tier_40k,
                discount_30k=settings.amount_discount_30k,
                discount_40k=settings.amount_discount_40k,
                min_margin_percent=settings.min_margin_percent,
                min_margin_percent_40k=settings.min_margin_percent_40k,
            )
        if self._quote_formula() == "market":
            return self._market_quote(amount_rub, snap.rapira, snap.cryptocards)
        return compute_client_quote(
            amount_rub=amount_rub,
            rapira=snap.rapira,
            cryptocards=snap.cryptocards,
            fallback_rate=settings.usdt_rate_rub,
            markup_rub=settings.markup_rub_default,
            cc_edge_percent=settings.cc_edge_percent,
            tier_30k=settings.amount_tier_30k,
            tier_40k=settings.amount_tier_40k,
            discount_30k=settings.amount_discount_30k,
            discount_40k=settings.amount_discount_40k,
            min_margin_percent=settings.min_margin_percent,
            min_margin_percent_40k=settings.min_margin_percent_40k,
            formula=self._quote_formula(),
            income_percent=settings.target_income_percent,
        )

    def _quote_formula(self) -> str:
        """market — CC + наценка с ограничителями; cc — от CC с доходом N%; иначе Rapira+markup."""
        name = (self.settings.rate_formula or "").lower()
        return name if name in {"cc", "market"} else "spread"

    @property
    def cc_edge_used(self) -> float:
        """Доход CC для расчёта: средний фактический, иначе CC_EDGE_PERCENT."""
        return self.edge_percent if self.edge_percent else self.settings.cc_edge_percent

    def set_edge_percent(self, value: float) -> None:
        """Средний фактический доход CC (из истории заявок) — сохраняем между перезапусками."""
        self.edge_percent = round(float(value), 3)
        self.cc.store.data["avg_edge_percent"] = self.edge_percent
        self.cc.store._save()

    def _market_quote(self, amount_rub: float, rapira, cryptocards):
        s = self.settings
        return compute_market_quote(
            amount_rub=amount_rub, rapira=rapira, cryptocards=cryptocards,
            fallback_rate=s.usdt_rate_rub, cc_markup_rub=s.cc_markup_rub,
            market_min_over_rub=s.market_min_over_rub, market_max_over_rub=s.market_max_over_rub,
            min_net_percent=s.min_net_profit_percent, edge_percent=self.cc_edge_used,
            teamlead_percent=s.teamlead_percent, fallback_markup_rub=s.markup_rub_default,
            tier_30k=s.amount_tier_30k, tier_40k=s.amount_tier_40k,
            discount_30k=s.amount_discount_30k, discount_40k=s.amount_discount_40k,
        )

    async def refresh(self) -> RateSnapshot:
        settings = self.settings
        if settings.rate_mode != "auto":
            snap = RateSnapshot(
                rapira=None,
                cryptocards=None,
                base=settings.usdt_rate_rub,
                client=settings.effective_rate(),
                formula="static",
                mode="static",
                updated_at=utcnow(),
            )
            async with self._lock:
                self._snapshot = snap
            return snap

        prev = self._snapshot
        rapira: float | None = None
        errors: list[str] = []

        # Rapira и CC — параллельно. Rapira ограничена по времени, чтобы её повторы
        # не сдвигали проверку CC (раз в RATE_REFRESH_SEC).
        rapira_budget = max(5.0, min(settings.rate_timeout_sec, settings.rate_refresh_sec - 2))
        rapira_task = asyncio.create_task(
            asyncio.wait_for(
                fetch_rapira_usdt_rub(timeout_sec=min(settings.rate_timeout_sec, 10.0)),
                timeout=rapira_budget,
            )
        )
        # Трекер сам держит последний хороший курс CC (не старше CC_MAX_AGE_MINUTES)
        cc_status = await self.cc.update()

        try:
            rapira = await rapira_task
        except Exception as exc:
            if isinstance(exc, asyncio.TimeoutError):
                exc = RuntimeError(f"нет ответа за {rapira_budget:g} с")
            logger.warning("Rapira rate failed: %s", exc)
            errors.append(f"Rapira: {exc}")
            # Не откатываемся на USDT_RATE_RUB=90 — держим последний удачный курс.
            if prev.mode == "auto" and prev.rapira is not None:
                rapira = prev.rapira
                errors.append("Rapira: использован предыдущий курс")

        cc_avg = cc_status.rate
        if cc_status.error:
            if cc_status.rate is not None:
                errors.append(f"CryptoCards: {cc_status.error} — взят курс от "
                              f"{cc_status.rate_at.astimezone(MOSCOW_TZ):%H:%M} МСК")
            else:
                errors.append(f"CryptoCards: {cc_status.error}")

        formula_name = (settings.rate_formula or "cc").lower()
        paused, pause_reason = False, None
        if formula_name == "market":
            quote = self._market_quote(0.0, rapira, cc_avg)
            base = quote.cryptocards if quote.cryptocards is not None else (quote.rapira or quote.suggested_rate)
            client = quote.suggested_rate
            used_formula = quote.formula
            effective_cost = quote.effective_cost
            expected_margin = quote.margin_percent
            paused, pause_reason = quote.paused, quote.pause_reason
        elif formula_name in {"cc", "spread", "profit", "margin"}:
            # Если свежих котировок нет, но в снимке уже был рабочий client — не прыгаем на 90.
            fallback = (
                prev.client
                if prev.mode == "auto" and prev.client > 0
                else settings.usdt_rate_rub
            )
            quote = compute_client_quote(
                amount_rub=0.0,
                rapira=rapira,
                cryptocards=cc_avg,
                fallback_rate=fallback,
                markup_rub=settings.markup_rub_default,
                cc_edge_percent=settings.cc_edge_percent,
                tier_30k=settings.amount_tier_30k,
                tier_40k=settings.amount_tier_40k,
                discount_30k=settings.amount_discount_30k,
                discount_40k=settings.amount_discount_40k,
                min_margin_percent=settings.min_margin_percent,
                min_margin_percent_40k=settings.min_margin_percent_40k,
                formula=self._quote_formula(),
                income_percent=settings.target_income_percent,
            )
            if quote.formula.startswith("cc") and quote.cryptocards is not None:
                base = quote.cryptocards
            else:
                base = quote.rapira if quote.rapira is not None else quote.suggested_rate
            client = quote.suggested_rate
            used_formula = quote.formula
            effective_cost = quote.effective_cost
            expected_margin = quote.margin_percent
        else:
            base, used_formula = combine_rates(
                rapira=rapira,
                cryptocards=cc_avg,
                formula=formula_name,
                fallback=settings.usdt_rate_rub,
            )
            client = base * (1.0 + settings.spread_percent / 100.0)
            effective_cost = None
            expected_margin = None
            if cc_avg is not None and cc_avg > 0:
                effective_cost = effective_cc_cost(cc_avg, settings.cc_edge_percent)
                expected_margin = margin_percent(client, effective_cost)

        snap = RateSnapshot(
            rapira=rapira,
            cryptocards=cc_avg,
            base=base,
            client=client,
            formula=used_formula,
            mode="auto",
            updated_at=utcnow(),
            cc_updated_at=cc_status.rate_at,
            cc_last_rate=cc_status.last_rate,
            cc_last_at=cc_status.last_rate_at,
            effective_cost=effective_cost,
            expected_margin_percent=expected_margin,
            errors=tuple(errors),
            paused=paused,
            pause_reason=pause_reason,
        )
        async with self._lock:
            was_paused = self._snapshot.paused
            self._snapshot = snap
        await self._send_cc_alert()
        await self._pause_alert(was_paused, snap)
        self._log_shadow(snap)
        logger.info(
            "Rates refreshed: rapira=%s cc=%s base=%.4f client=%.4f "
            "margin=%s formula=%s",
            rapira,
            cc_avg,
            base,
            client,
            f"{expected_margin:.2f}%" if expected_margin is not None else "—",
            used_formula,
        )
        return snap

    async def _send_cc_alert(self) -> None:
        alert = self.cc.take_alert()
        if alert is None or self.on_alert is None:
            return
        try:
            await self.on_alert(alert)
        except Exception:
            logger.exception("Не удалось отправить оповещение о курсе CC")

    async def _pause_alert(self, was_paused: bool, snap: "RateSnapshot") -> None:
        """Авто-курс встал на паузу / снова считается — сообщить в чат инфы."""
        if was_paused == snap.paused or self.on_alert is None:
            return
        if snap.paused:
            text = (
                "⏸ <b>Авто-курс на паузе</b>\n"
                f"{snap.pause_reason}\n"
                "Новые заявки создаются, курс по каждой ставит оператор («📈 Поставить курс»)."
            )
        else:
            text = (
                "▶️ <b>Авто-курс снова считается</b>\n"
                f"CC {snap.cryptocards or 0:.2f} · Rapira {snap.rapira or 0:.2f} → курс {snap.client:.2f}"
            )
        try:
            await self.on_alert(text)
        except Exception:
            logger.exception("pause alert failed")

    def _log_shadow(self, snap: "RateSnapshot") -> None:
        """Тихий режим: раз в 10 минут писать в лог курс по второй формуле."""
        if not self.settings.rate_shadow or snap.mode != "auto":
            return
        now = utcnow()
        if self._shadow_logged_at and now - self._shadow_logged_at < timedelta(minutes=10):
            return
        self._shadow_logged_at = now
        current = self._quote_formula()
        lines = []
        for amount in (20_000, 35_000, 50_000):
            if current == "market":
                other = compute_client_quote(
                    amount_rub=amount, rapira=snap.rapira, cryptocards=snap.cryptocards,
                    fallback_rate=self.settings.usdt_rate_rub,
                    markup_rub=self.settings.markup_rub_default,
                    cc_edge_percent=self.settings.cc_edge_percent,
                    tier_30k=self.settings.amount_tier_30k, tier_40k=self.settings.amount_tier_40k,
                    discount_30k=self.settings.amount_discount_30k,
                    discount_40k=self.settings.amount_discount_40k,
                    formula="cc", income_percent=self.settings.target_income_percent,
                )
            else:
                other = self._market_quote(amount, snap.rapira, snap.cryptocards)
            mine = self.quote_for_amount(amount)
            lines.append(
                f"{amount}: сейчас {mine.suggested_rate:.2f}, вторая {other.suggested_rate:.2f}"
                + (" (ПАУЗА)" if other.paused else "")
            )
        logger.info(
            "SHADOW CC=%s Rapira=%s edge=%.2f%%: %s", snap.cryptocards, snap.rapira,
            self.cc_edge_used, " | ".join(lines),
        )

    async def set_cc_credentials(
        self, token: str, ukey: str | None, *, by: int | None, account: str = "1"
    ) -> tuple[bool, str]:
        """Новый токен CryptoCards из /cctoken: проверить, сохранить, пересчитать курс."""
        saved, text = await self.cc.set_credentials(token, ukey, by=by, account=account)
        if saved:
            await self.refresh()
        return saved, text
