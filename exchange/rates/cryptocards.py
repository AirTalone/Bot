"""
Курс CryptoCards из личного кабинета (cryptocards.ws).

Бот делает тот же запрос, что и страница кабинета:
  GET https://cryptocards.ws/api/account
  x-token = localStorage.token
  x-ukey  = localStorage.ukey
и берёт из ответа поле с курсом (по умолчанию `rate`).

Что здесь есть:
- `fetch_cryptocards_rate` — один запрос с повторами при сетевых сбоях;
  ошибки разложены по видам (`CcFetchError.kind`), чтобы понимать, что чинить;
- `CcStore` — файл рядом с базой: токен, присланный через /cctoken,
  и последний хороший курс (переживает перезапуск бота);
- `CcRateTracker` — решает, каким курсом CC пользоваться прямо сейчас:
  свежим, последним хорошим (не старше CC_MAX_AGE_MINUTES) или никаким;
  отсекает мусор и резкие скачки; готовит оповещения админам.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Awaitable, Callable
from zoneinfo import ZoneInfo

import aiohttp

logger = logging.getLogger(__name__)

MOSCOW_TZ = ZoneInfo("Europe/Moscow")

# Виды ошибок
AUTH = "auth"  # токен не принят — нужен новый /cctoken
NETWORK = "network"  # сайт недоступен / таймаут / 5xx
FORMAT = "format"  # ответ без курса или не JSON
CONFIG = "config"  # токен не задан
SANITY = "sanity"  # курс пришёл, но выглядит неправдоподобно

# Курс USDT/RUB вне этих границ — точно ошибка, а не рынок
MIN_SANE_RATE = 30.0
MAX_SANE_RATE = 300.0

# Скачок подтверждён, если второй замер отличается от первого не больше чем на 1%
JUMP_CONFIRM_PERCENT = 1.0
# После скольких неудачных проверок подряд слать алерт (любая причина)
ALERT_AFTER_FAILURES = 3
# Повтор оповещения, пока курс не починится
ALERT_REPEAT = timedelta(minutes=60)

_AUTH_MARKERS = (
    "unauthorized",
    "unauthenticated",
    "not authorized",
    "forbidden",
    "invalid token",
    "token expired",
    "token is invalid",
    "wrong token",
    "access denied",
    "login",
    "авториз",
    "токен",
    "войдите",
)

BROWSER_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
)


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


class CcFetchError(RuntimeError):
    def __init__(self, kind: str, message: str) -> None:
        super().__init__(message)
        self.kind = kind


# ---------------------------------------------------------------- секреты


def normalize_secret(raw: str, *, prefix: str = "") -> str:
    """
    Чистит то, что скопировали из Local Storage: кавычки, пробелы,
    «token: …», «Bearer …», JSON целиком ({"token": "…"}).
    """
    value = (raw or "").strip().strip('"').strip("'").strip()
    if value.startswith("{") and value.endswith("}"):
        try:
            obj = json.loads(value)
        except ValueError:
            obj = None
        if isinstance(obj, dict):
            for key in ("token", "ukey", "access_token", "accessToken", "jwt", "value"):
                if obj.get(key):
                    value = str(obj[key]).strip()
                    break
    if prefix and value.lower().startswith(prefix.lower() + ":"):
        value = value.split(":", 1)[1].strip()
    if value.lower().startswith("bearer "):
        value = value[7:].strip()
    return value.strip().strip('"').strip("'")


def mask_secret(value: str) -> str:
    value = value or ""
    if not value:
        return "—"
    if len(value) <= 8:
        return "•" * len(value)
    return f"{value[:4]}…{value[-4:]} ({len(value)} симв.)"


# ---------------------------------------------------------------- разбор ответа


def _to_float(value: Any) -> float | None:
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, (int, float)):
        return float(value)
    if isinstance(value, str):
        cleaned = value.strip().replace(" ", "").replace(" ", "").replace(",", ".")
        try:
            return float(cleaned)
        except ValueError:
            return None
    return None


def parse_rate(payload: Any, field: str = "rate") -> float | None:
    """
    Достаёт курс из ответа.
    field — имя поля (`rate`) или путь через точку (`data.rate`, `rates.0.value`).
    Имя без точки ищется на любой глубине (сначала верхний уровень).
    """
    field = (field or "rate").strip()
    if "." in field:
        node: Any = payload
        for part in field.split("."):
            if isinstance(node, dict):
                node = node.get(part)
            elif isinstance(node, list) and part.isdigit() and int(part) < len(node):
                node = node[int(part)]
            else:
                return None
        value = _to_float(node)
        return value if value is not None and value > 0 else None

    # Поиск в ширину: поле верхнего уровня важнее вложенного
    queue: list[Any] = [payload]
    seen = 0
    while queue and seen < 2000:
        node = queue.pop(0)
        seen += 1
        if isinstance(node, dict):
            if field in node:
                value = _to_float(node[field])
                if value is not None and value > 0:
                    return value
            queue.extend(v for v in node.values() if isinstance(v, (dict, list)))
        elif isinstance(node, list):
            queue.extend(v for v in node if isinstance(v, (dict, list)))
    return None


def _error_message(payload: Any) -> str:
    if isinstance(payload, dict):
        for key in ("message", "error", "msg", "detail", "description"):
            value = payload.get(key)
            if isinstance(value, str) and value.strip():
                return value.strip()[:150]
            if isinstance(value, dict):
                inner = _error_message(value)
                if inner:
                    return inner
    return ""


def _looks_like_auth_problem(text: str) -> bool:
    low = (text or "")[:3000].lower()
    return any(marker in low for marker in _AUTH_MARKERS)


def interpret_response(status: int, text: str, rate_field: str = "rate") -> float:
    """
    Превращает ответ кабинета в курс или в CcFetchError нужного вида.
    Чистая функция — без сети, удобно тестировать.
    """
    if status in (401, 403):
        raise CcFetchError(AUTH, f"кабинет ответил HTTP {status} — токен не принят")
    if status == 429 or status >= 500:
        raise CcFetchError(NETWORK, f"кабинет временно недоступен (HTTP {status})")
    if status >= 400:
        if _looks_like_auth_problem(text):
            raise CcFetchError(AUTH, f"HTTP {status}, похоже, токен не принят")
        raise CcFetchError(FORMAT, f"HTTP {status} от кабинета")

    stripped = (text or "").lstrip()
    if stripped.startswith("<"):
        # Вместо JSON пришла HTML-страница — обычно это страница входа
        if _looks_like_auth_problem(stripped):
            raise CcFetchError(AUTH, "вместо данных пришла страница входа — токен не принят")
        raise CcFetchError(FORMAT, "вместо JSON пришла HTML-страница")
    try:
        payload = json.loads(stripped)
    except ValueError:
        raise CcFetchError(FORMAT, "ответ кабинета не JSON") from None

    rate = parse_rate(payload, rate_field)
    if rate is None:
        message = _error_message(payload)
        failed = isinstance(payload, dict) and (
            payload.get("success") is False
            or payload.get("ok") is False
            or str(payload.get("status", "")).lower() in {"error", "fail", "unauthorized"}
        )
        if _looks_like_auth_problem(message) or (failed and not message):
            raise CcFetchError(
                AUTH, "кабинет не отдал данные" + (f": {message}" if message else "")
            )
        if message:
            raise CcFetchError(FORMAT, f"нет курса в ответе: {message}")
        keys = ", ".join(list(payload.keys())[:12]) if isinstance(payload, dict) else "—"
        raise CcFetchError(
            FORMAT,
            f"в ответе нет поля «{rate_field}» (поля: {keys}). "
            "Если курс лежит глубже, задайте CRYPTOCARDS_RATE_FIELD, например data.rate",
        )
    if not MIN_SANE_RATE <= rate <= MAX_SANE_RATE:
        raise CcFetchError(SANITY, f"неправдоподобный курс {rate:g}")
    return rate


async def fetch_cryptocards_rate(
    *,
    api_url: str,
    token: str,
    ukey: str = "",
    cookie: str = "",
    rate_field: str = "rate",
    timeout_sec: float = 15.0,
    attempts: int = 3,
) -> float:
    """Курс из кабинета CryptoCards. Сетевые сбои повторяет, остальное — сразу ошибка."""
    if not api_url:
        raise CcFetchError(CONFIG, "не задан CRYPTOCARDS_API_URL")
    token = normalize_secret(token, prefix="token")
    ukey = normalize_secret(ukey, prefix="ukey")
    if not token:
        raise CcFetchError(CONFIG, "токен не задан — пришлите /cctoken")

    headers = {
        "Accept": "application/json, text/plain, */*",
        "Origin": "https://cryptocards.ws",
        "Referer": "https://cryptocards.ws/",
        "User-Agent": BROWSER_UA,
        "x-token": token,
    }
    if ukey:
        headers["x-ukey"] = ukey
    if cookie:
        headers["Cookie"] = cookie.strip()

    timeout = aiohttp.ClientTimeout(total=timeout_sec)
    last: CcFetchError | None = None
    for attempt in range(max(1, attempts)):
        try:
            async with aiohttp.ClientSession(timeout=timeout) as session:
                async with session.get(api_url, headers=headers, allow_redirects=True) as resp:
                    text = await resp.text(errors="replace")
                    status = resp.status
            return interpret_response(status, text, rate_field)
        except CcFetchError as exc:
            if exc.kind != NETWORK:
                raise
            last = exc
        except (aiohttp.ClientError, asyncio.TimeoutError, OSError) as exc:
            detail = f"{type(exc).__name__}: {exc}" if str(exc) else type(exc).__name__
            if isinstance(exc, asyncio.TimeoutError):
                detail = f"таймаут {timeout_sec:g} с"
            last = CcFetchError(NETWORK, f"нет связи с кабинетом ({detail})"[:200])
        if attempt + 1 < attempts:
            await asyncio.sleep(1.5 * (attempt + 1))
    assert last is not None
    raise last


# ---------------------------------------------------------------- хранилище


class CcStore:
    """
    JSON-файл рядом с базой (data/cryptocards.json, права 600):
    токен из /cctoken и последний хороший курс.
    """

    def __init__(self, path: Path | None) -> None:
        self.path = path
        self.data: dict[str, Any] = {}
        self.load()

    def load(self) -> None:
        if self.path is None or not self.path.exists():
            self.data = {}
            return
        try:
            loaded = json.loads(self.path.read_text(encoding="utf-8"))
            self.data = loaded if isinstance(loaded, dict) else {}
        except Exception:
            logger.exception("Не удалось прочитать %s — начинаю с пустого", self.path)
            self.data = {}

    def _save(self) -> None:
        if self.path is None:
            return
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(self.path.suffix + ".tmp")
        tmp.write_text(json.dumps(self.data, ensure_ascii=False, indent=2), encoding="utf-8")
        try:
            os.chmod(tmp, 0o600)
        except OSError:
            pass
        os.replace(tmp, self.path)

    # Несколько аккаунтов CC: data["accounts"] = {"1": {token, ukey, updated_at, by}, "2": …}.
    # Старый формат (token/ukey в корне) — это аккаунт «1».

    def accounts(self) -> dict[str, dict[str, Any]]:
        accounts = self.data.get("accounts")
        result = {str(k): v for k, v in accounts.items() if isinstance(v, dict)} if isinstance(accounts, dict) else {}
        if "1" not in result and self.data.get("token"):
            result["1"] = {
                "token": self.data.get("token"),
                "ukey": self.data.get("ukey"),
                "updated_at": self.data.get("credentials_updated_at"),
            }
        return dict(sorted(result.items(), key=lambda kv: (len(kv[0]), kv[0])))

    def account(self, name: str = "1") -> dict[str, Any]:
        return self.accounts().get(str(name), {})

    @property
    def token(self) -> str:
        return str(self.account("1").get("token") or "")

    @property
    def ukey(self) -> str:
        return str(self.account("1").get("ukey") or "")

    @property
    def credentials_updated_at(self) -> datetime | None:
        return _parse_dt(self.account("1").get("updated_at"))

    @property
    def last_rate(self) -> float | None:
        return _to_float(self.data.get("last_rate"))

    @property
    def last_rate_at(self) -> datetime | None:
        return _parse_dt(self.data.get("last_rate_at"))

    def save_credentials(
        self, token: str, ukey: str, *, by: int | None, at: datetime, account: str = "1"
    ) -> None:
        accounts = self.accounts()
        accounts[str(account)] = {"token": token, "ukey": ukey, "updated_at": at.isoformat(), "by": by}
        self.data["accounts"] = accounts
        for legacy in ("token", "ukey", "credentials_updated_at", "credentials_updated_by"):
            self.data.pop(legacy, None)
        self._save()

    def remove_account(self, account: str) -> bool:
        accounts = self.accounts()
        if accounts.pop(str(account), None) is None:
            return False
        self.data["accounts"] = accounts
        for legacy in ("token", "ukey", "credentials_updated_at", "credentials_updated_by"):
            self.data.pop(legacy, None)
        self._save()
        return True

    def save_rate(self, rate: float, at: datetime) -> None:
        self.data["last_rate"] = rate
        self.data["last_rate_at"] = at.isoformat()
        self._save()


def _parse_dt(raw: Any) -> datetime | None:
    if not raw:
        return None
    try:
        value = datetime.fromisoformat(str(raw))
    except ValueError:
        return None
    return value if value.tzinfo else value.replace(tzinfo=timezone.utc)


def default_cc_store_path(database_path: Path) -> Path:
    return Path(database_path).parent / "cryptocards.json"


# ---------------------------------------------------------------- трекер


@dataclass(frozen=True)
class CcStatus:
    rate: float | None  # курс CC, которым можно пользоваться сейчас
    rate_at: datetime | None  # когда этот курс получен
    last_rate: float | None  # последний хороший курс (даже если устарел)
    last_rate_at: datetime | None
    stale: bool  # был курс, но он старше допустимого — не используется
    error: str | None  # последняя ошибка (None — последний запрос удачный)
    error_kind: str | None
    failures: int  # ошибок подряд
    credentials_source: str  # bot | env | none


Fetcher = Callable[..., Awaitable[float]]


def _fmt_msk(at: datetime | None) -> str:
    if at is None:
        return "—"
    return at.astimezone(MOSCOW_TZ).strftime("%H:%M")


class CcRateTracker:
    def __init__(
        self,
        *,
        api_url: str,
        env_token: str = "",
        env_ukey: str = "",
        cookie: str = "",
        rate_field: str = "rate",
        timeout_sec: float = 10.0,
        attempts: int = 1,
        max_age: timedelta = timedelta(minutes=30),
        max_jump_percent: float = 5.0,
        fallback_hint: str = "запасной курс Rapira",
        store: CcStore | None = None,
        fetcher: Fetcher | None = None,
        clock: Callable[[], datetime] = utcnow,
    ) -> None:
        self.api_url = api_url
        self.env_token = normalize_secret(env_token, prefix="token")
        self.env_ukey = normalize_secret(env_ukey, prefix="ukey")
        self.cookie = cookie
        self.rate_field = rate_field
        self.timeout_sec = timeout_sec
        # Попыток внутри одной проверки. 1 — одна проверка = один запрос,
        # следующая будет через RATE_REFRESH_SEC.
        self.attempts = max(1, attempts)
        self.max_age = max_age
        self.max_jump_percent = max_jump_percent
        self.fallback_hint = fallback_hint
        self.store = store or CcStore(None)
        self.fetcher: Fetcher = fetcher or fetch_cryptocards_rate
        self.clock = clock

        self.last_rate = self.store.last_rate
        self.last_rate_at = self.store.last_rate_at
        self.pending_jump: float | None = None
        self.failures = 0
        self.error: str | None = None
        self.error_kind: str | None = None
        self._last_alert_at: datetime | None = None
        self._alert: str | None = None
        # Аккаунты CC: с какого взят курс и последняя ошибка каждого
        self.used_account: str | None = None
        self.account_errors: dict[str, str | None] = {}

    # -- токен

    def account_credentials(self) -> list[tuple[str, str, str, str]]:
        """
        [(аккаунт, token, ukey, источник)] по порядку: 1, 2, … Токены из /cctoken
        важнее .env; токен из .env — это аккаунт «1», если через бота его не задали.
        """
        result = [
            (name, str(acc.get("token") or ""), str(acc.get("ukey") or ""), "bot")
            for name, acc in self.store.accounts().items()
            if acc.get("token")
        ]
        if self.env_token and not any(name == "1" for name, *_ in result):
            result.insert(0, ("1", self.env_token, self.env_ukey, "env"))
        return result

    def credentials(self) -> tuple[str, str, str]:
        """(token, ukey, источник) первого аккаунта — для совместимости."""
        accounts = self.account_credentials()
        if not accounts:
            return "", "", "none"
        _name, token, ukey, source = accounts[0]
        return token, ukey, source

    async def _fetch(self, token: str, ukey: str) -> float:
        return await self.fetcher(
            api_url=self.api_url,
            token=token,
            ukey=ukey,
            cookie=self.cookie,
            rate_field=self.rate_field,
            timeout_sec=self.timeout_sec,
            attempts=self.attempts,
        )

    async def set_credentials(
        self, token: str, ukey: str | None, *, by: int | None, account: str = "1"
    ) -> tuple[bool, str]:
        """
        Проверяет новый токен запросом в кабинет и сохраняет, только если он работает.
        ukey=None — оставить прежний ukey.
        Returns: (сохранён ли, текст для админа).
        """
        token = normalize_secret(token, prefix="token")
        if ukey is None:
            ukey = str(self.store.account(account).get("ukey") or "")
        ukey = normalize_secret(ukey, prefix="ukey")
        if not token:
            return False, "Пустой токен."
        try:
            rate = await self._fetch(token, ukey)
        except CcFetchError as exc:
            if exc.kind == NETWORK:
                # Кабинет недоступен — проверить нельзя, но токен сохраним
                self.store.save_credentials(token, ukey, by=by, at=self.clock(), account=account)
                return True, (
                    "⚠️ Токен сохранён, но проверить не удалось: "
                    f"{exc}. Бот попробует снова при следующем обновлении курса."
                )
            return False, f"❌ Токен не сохранён: {exc}"
        now = self.clock()
        self.store.save_credentials(token, ukey, by=by, at=now, account=account)
        self.account_errors[account] = None
        self._accept(rate, now)
        return True, (
            f"✅ Токен аккаунта CC <b>{account}</b> работает и сохранён. "
            f"Курс CC: <b>{rate:.2f}</b>"
        )

    # -- обновление курса

    def _accept(self, rate: float, now: datetime) -> None:
        recovered = self._last_alert_at is not None
        self.last_rate = rate
        self.last_rate_at = now
        self.pending_jump = None
        self.failures = 0
        self.error = None
        self.error_kind = None
        try:
            self.store.save_rate(rate, now)
        except Exception:
            logger.exception("Не удалось сохранить курс CC на диск")
        if recovered:
            self._last_alert_at = None
            self._alert = f"🟢 <b>Курс CryptoCards снова обновляется:</b> {rate:.2f}"

    def _fresh_last(self, now: datetime) -> bool:
        return (
            self.last_rate is not None
            and self.last_rate_at is not None
            and now - self.last_rate_at <= self.max_age
        )

    def _check_jump(self, rate: float, now: datetime) -> None:
        """Резкий скачок принимаем, только если следующий замер его подтвердит."""
        if not self._fresh_last(now) or not self.last_rate:
            return
        jump = abs(rate - self.last_rate) / self.last_rate * 100.0
        if jump <= self.max_jump_percent:
            self.pending_jump = None
            return
        if self.pending_jump is not None:
            confirm = abs(rate - self.pending_jump) / self.pending_jump * 100.0
            if confirm <= JUMP_CONFIRM_PERCENT:
                logger.warning(
                    "Курс CC: скачок %.2f → %.2f подтверждён вторым замером",
                    self.last_rate,
                    rate,
                )
                return
        self.pending_jump = rate
        raise CcFetchError(
            SANITY,
            f"скачок {self.last_rate:.2f} → {rate:.2f} ({jump:.1f}%), жду подтверждения",
        )

    async def update(self) -> CcStatus:
        now = self.clock()
        try:
            rate = await self._fetch_any(now)
            self._check_jump(rate, now)
        except CcFetchError as exc:
            self._fail(exc.kind, str(exc), now)
        except Exception as exc:  # на всякий случай: трекер не должен ронять курс
            logger.exception("Курс CC: непредвиденная ошибка")
            self._fail(FORMAT, f"{type(exc).__name__}: {exc}", now)
        else:
            self._accept(rate, now)
        return self.status()

    async def _fetch_any(self, now: datetime) -> float:
        """Курс с первого аккаунта, который ответил; ошибка — только если не ответил ни один."""
        accounts = self.account_credentials()
        if not accounts:
            raise CcFetchError(CONFIG, "токен не задан — пришлите /cctoken")
        errors: list[CcFetchError] = []
        for name, token, ukey, _source in accounts:
            try:
                rate = await self._fetch(token, ukey)
            except CcFetchError as exc:
                self.account_errors[name] = str(exc)
                errors.append(exc)
                continue
            self.account_errors[name] = None
            self.used_account = name
            return rate
        if len(errors) == 1:
            raise errors[0]
        detail = "; ".join(f"аккаунт {n}: {e}" for (n, *_), e in zip(accounts, errors))
        raise CcFetchError(errors[-1].kind, detail[:300])

    def _fail(self, kind: str, message: str, now: datetime) -> None:
        self.failures += 1
        self.error = message
        self.error_kind = kind
        logger.warning("Курс CC не получен (%s, %s подряд): %s", kind, self.failures, message)
        if self.failures < ALERT_AFTER_FAILURES:
            return
        if self._last_alert_at is not None and now - self._last_alert_at < ALERT_REPEAT:
            return
        self._last_alert_at = now
        self._alert = self._failure_alert(now)

    def _failure_alert(self, now: datetime) -> str:
        if self._fresh_last(now):
            current = (
                f"Пока берётся последний курс CC <b>{self.last_rate:.2f}</b> "
                f"(получен в {_fmt_msk(self.last_rate_at)} МСК). Через "
                f"{int(self.max_age.total_seconds() // 60)} мин после этого — "
                f"{self.fallback_hint}."
            )
        else:
            current = f"Сейчас клиентам считается {self.fallback_hint}."
        if self.error_kind in (AUTH, CONFIG):
            return (
                "🔴 <b>Курс CryptoCards не обновляется — нужен новый токен</b>\n"
                f"{self.failures} неудачных проверок подряд. "
                f"Причина: {_escape(self.error or '')}\n\n"
                f"{current}\n\n"
                "Как починить:\n"
                "1. Откройте кабинет cryptocards.ws в Dolphin и войдите\n"
                "2. F12 → Application → Local Storage → https://cryptocards.ws\n"
                "3. Скопируйте значения <b>token</b> и <b>ukey</b>\n"
                "4. Админ присылает боту в личку:\n"
                "<code>/cctoken ТОКЕН UKEY</code>"
            )
        return (
            "🟠 <b>Курс CryptoCards не обновляется</b>\n"
            f"{self.failures} неудачных проверок подряд. "
            f"Причина: {_escape(self.error or '')}\n\n"
            f"{current}\n\n"
            "Подробности — в личке с ботом: /cc"
        )

    def take_alert(self) -> str | None:
        """Оповещение для админов после update(), если оно нужно (иначе None)."""
        alert, self._alert = self._alert, None
        return alert

    def status(self) -> CcStatus:
        now = self.clock()
        fresh = self._fresh_last(now)
        return CcStatus(
            rate=self.last_rate if fresh else None,
            rate_at=self.last_rate_at if fresh else None,
            last_rate=self.last_rate,
            last_rate_at=self.last_rate_at,
            stale=self.last_rate is not None and not fresh,
            error=self.error,
            error_kind=self.error_kind,
            failures=self.failures,
            credentials_source=self.credentials()[2],
        )

    def status_text(self) -> str:
        """Экран /cc для админа."""
        st = self.status()
        now = self.clock()
        token, ukey, source = self.credentials()
        source_label = {
            "bot": "присланный через /cctoken",
            "env": "из .env (CRYPTOCARDS_TOKEN)",
            "none": "не задан",
        }[source]
        lines = ["🏷 <b>Курс CryptoCards</b>"]
        if st.rate is not None and st.rate_at is not None:
            age = int((now - st.rate_at).total_seconds() // 60)
            lines.append(
                f"Курс: <b>{st.rate:.2f}</b> · получен в {_fmt_msk(st.rate_at)} МСК "
                f"({age} мин назад)"
            )
        elif st.last_rate is not None:
            lines.append(
                f"Курс: ⚠️ устарел — последний {st.last_rate:.2f} "
                f"в {_fmt_msk(st.last_rate_at)} МСК, сейчас {self.fallback_hint}"
            )
        else:
            lines.append(f"Курс: ⚠️ ещё ни разу не получен, сейчас {self.fallback_hint}")
        if st.error:
            lines.append(f"Последняя ошибка ({st.failures} подряд): {_escape(st.error)}")
        else:
            lines.append("Последний запрос: ✅ без ошибок")
        accounts = self.account_credentials()
        lines.append("")
        if not accounts:
            lines.append(f"Токен: {source_label}")
        for name, acc_token, acc_ukey, acc_source in accounts:
            err = self.account_errors.get(name)
            mark = "⚠️ " + _escape(err) if err else ("✅ курс отсюда" if self.used_account == name else "✅")
            origin = "из .env" if acc_source == "env" else "через /cctoken"
            lines.append(f"<b>Аккаунт {name}</b> ({origin}): {mark}")
            lines.append(
                f"token <code>{_escape(mask_secret(acc_token))}</code> · "
                f"ukey <code>{_escape(mask_secret(acc_ukey))}</code>"
            )
            updated = _parse_dt(self.store.account(name).get("updated_at"))
            if acc_source == "bot" and updated:
                lines.append("обновлён " + updated.astimezone(MOSCOW_TZ).strftime("%d.%m %H:%M МСК"))
        lines.append("")
        lines.append(f"Курс старше {int(self.max_age.total_seconds() // 60)} мин не используется")
        lines.append("Курс берётся с первого аккаунта, который отвечает.")
        lines.append("")
        lines.append(
            "Новый токен: <code>/cctoken ТОКЕН UKEY</code> (аккаунт 1)\n"
            "Второй аккаунт: <code>/cctoken 2 ТОКЕН UKEY</code>"
        )
        return "\n".join(lines)


def _escape(text: str) -> str:
    from html import escape

    return escape(text, quote=False)
