"""Конфигурация из переменных окружения."""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path


def _parse_id_set(raw: str) -> frozenset[int]:
    ids: set[int] = set()
    for part in raw.replace(";", ",").split(","):
        part = part.strip()
        if not part:
            continue
        ids.add(int(part))
    return frozenset(ids)


def _parse_optional_int(raw: str) -> int | None:
    raw = (raw or "").strip()
    return int(raw) if raw else None


@dataclass(frozen=True)
class Settings:
    bot_token: str
    database_path: Path
    # Главный админ: всё, что админ, + управление командой (/team)
    owner_ids: frozenset[int]
    admin_ids: frozenset[int]
    support_ids: frozenset[int]
    # Канал / чат главного админа: изменения в команде + копии алертов. None — в личку
    owner_chat_id: int | None
    # Рабочая группа сотрудников: туда приходят карточки заявок. None — по-старому, в личку.
    staff_chat_id: int | None
    # Темы в рабочей группе-форуме: client — тема на клиента (переписка + заявки),
    # order — тема на заявку
    staff_topic_mode: str
    # Чат инфы: туда алерты «курс CC не обновляется». None — в личку админам.
    info_chat_id: int | None
    # Юзернейм оператора поддержки для клиентов (без @)
    support_contact: str
    usdt_rate_rub: float
    spread_percent: float
    min_amount_rub: float
    max_amount_rub: float
    payment_ttl_minutes: int
    # Продление срока оплаты саппортом (клиент говорит с банком)
    payment_ttl_extended_minutes: int
    # Заявка живёт N часов от создания: не оплаченная — отмена, остальные — алерт. 0 — выкл.
    order_max_age_hours: float
    # Напоминание клиенту об оплате каждые N минут после реквизитов. 0 — выкл.
    payment_reminder_minutes: int
    # Комиссия сети TRC-20 при выводе USDT — платит клиент (получает на столько меньше)
    network_fee_usdt: float
    # Доля тимлида — % от дохода площадки (CC_EDGE_PERCENT, 2% сверху от CryptoCards)
    teamlead_percent: float
    # Google Таблица бухгалтерии: ID таблицы и файл ключа сервисного аккаунта. Пусто — выкл.
    gsheet_id: str
    gsheet_credentials: str
    # Формула RATE_FORMULA=market: CC + наценка, не дешевле/не дороже рынка, ≥ N% чистыми
    cc_markup_rub: float
    market_min_over_rub: float
    market_max_over_rub: float
    min_net_profit_percent: float
    # Тихий режим: считать и писать в лог вторую формулу рядом с рабочей
    rate_shadow: bool
    # Аккаунты CC, из которых читать историю заявок (фактический доход); пусто — все.
    # Аккаунт только для курса сюда не пишут. Курс — с первого живого аккаунта (1, 2, …)
    cc_history_accounts: tuple[str, ...]
    receipt_provider: str  # mock | http
    receipt_api_url: str
    receipt_api_key: str
    receipt_api_timeout_sec: float
    # Если true — при провале HTTP-провайдера заявка всё равно уходит саппорту
    # со статусом «чек отклонён», а не зависает.
    receipt_fail_open_to_support: bool
    # Курсы
    rate_mode: str  # static | auto
    rate_formula: str  # cc (от курса CC) | spread (Rapira+1) | max | min | avg
    # Формула cc: ваш доход с заявки, % (из максимальных CC_EDGE_PERCENT = 2%)
    target_income_percent: float
    rate_refresh_sec: int
    rate_timeout_sec: float
    # Кабинет CryptoCards: GET /api/account с заголовками x-token / x-ukey.
    # Токен из .env — запасной: присланный через /cctoken важнее.
    cryptocards_api_url: str
    cryptocards_token: str  # Local Storage "token" → заголовок x-token
    cryptocards_ukey: str  # Local Storage "ukey" → заголовок x-ukey
    cryptocards_cookie: str
    cryptocards_rate_field: str  # поле с курсом: rate или путь data.rate
    cc_max_age_minutes: int  # последний курс CC старше — не используется
    cc_max_jump_percent: float  # скачок больше — нужен второй замер
    # Формула spread: клиенту Rapira+markup, CC = закуп (макс. чистый доход = edge)
    cc_edge_percent: float  # макс. чистый доход с CryptoCards, %
    markup_rub_default: float  # черновик курса: Rapira + N ₽
    amount_tier_30k: float
    amount_tier_40k: float
    amount_discount_30k: float  # −N ₽ к курсу при сумме > 30к
    amount_discount_40k: float  # −N ₽ к курсу при сумме > 40к
    min_margin_percent: float  # мин. маржа при сумме ≤ 40к
    min_margin_percent_40k: float  # мин. маржа при сумме > 40к

    def is_owner(self, tg_id: int) -> bool:
        return tg_id in self.owner_ids

    def is_admin(self, tg_id: int) -> bool:
        from exchange.team import ADMIN, TEAM

        return tg_id in self.admin_ids or self.is_owner(tg_id) or tg_id in TEAM.ids(ADMIN)

    def is_support(self, tg_id: int) -> bool:
        from exchange.team import SUPPORT, TEAM

        return (
            tg_id in self.support_ids or tg_id in TEAM.ids(SUPPORT) or self.is_admin(tg_id)
        )

    def all_admin_ids(self) -> frozenset[int]:
        """Главные админы + админы из .env и из бота."""
        from exchange.team import ADMIN, TEAM

        return self.owner_ids | self.admin_ids | TEAM.ids(ADMIN)

    def all_staff_ids(self) -> frozenset[int]:
        """Все сотрудники: админы и саппорты."""
        from exchange.team import SUPPORT, TEAM

        return self.all_admin_ids() | self.support_ids | TEAM.ids(SUPPORT)

    def effective_rate(self) -> float:
        """Статический курс USDT с учётом спреда (fallback)."""
        if self.usdt_rate_rub <= 0:
            raise ValueError("USDT_RATE_RUB must be > 0")
        return self.usdt_rate_rub * (1.0 + self.spread_percent / 100.0)

    def rub_to_usdt(self, amount_rub: float) -> float:
        return round(amount_rub / self.effective_rate(), 6)


def load_settings() -> Settings:
    db = os.getenv("DATABASE_PATH", "data/exchange.db").strip()
    token = os.getenv("CRYPTOCARDS_TOKEN", "").strip().strip('"').strip("'")
    ukey = os.getenv("CRYPTOCARDS_UKEY", "").strip().strip('"').strip("'")
    # Старое имя: CRYPTOCARDS_AUTHORIZATION=Bearer … — тот же токен
    auth = os.getenv("CRYPTOCARDS_AUTHORIZATION", "").strip().strip('"').strip("'")
    if auth.lower().startswith("authorization:"):
        auth = auth.split(":", 1)[1].strip()
    if not token and auth:
        token = auth[7:].strip() if auth.lower().startswith("bearer ") else auth

    return Settings(
        bot_token=os.getenv("BOT_TOKEN", "").strip(),
        database_path=Path(db),
        owner_ids=_parse_id_set(os.getenv("OWNER_IDS", "")),
        admin_ids=_parse_id_set(os.getenv("ADMIN_IDS", "")),
        support_ids=_parse_id_set(os.getenv("SUPPORT_IDS", "")),
        owner_chat_id=_parse_optional_int(os.getenv("OWNER_CHAT_ID", "")),
        staff_chat_id=_parse_optional_int(os.getenv("STAFF_CHAT_ID", "")),
        staff_topic_mode=(
            "order"
            if os.getenv("STAFF_TOPIC_MODE", "client").strip().lower() == "order"
            else "client"
        ),
        info_chat_id=_parse_optional_int(os.getenv("INFO_CHAT_ID", "")),
        support_contact=os.getenv("SUPPORT_CONTACT", "Georgina771").strip().lstrip("@"),
        usdt_rate_rub=float(os.getenv("USDT_RATE_RUB", "90")),
        spread_percent=float(os.getenv("SPREAD_PERCENT", "2")),
        min_amount_rub=float(os.getenv("MIN_AMOUNT_RUB", "3000")),
        max_amount_rub=float(os.getenv("MAX_AMOUNT_RUB", "150000")),
        payment_ttl_minutes=int(os.getenv("PAYMENT_TTL_MINUTES", "30")),
        payment_ttl_extended_minutes=int(os.getenv("PAYMENT_TTL_EXTENDED_MINUTES", "60")),
        order_max_age_hours=float(os.getenv("ORDER_MAX_AGE_HOURS", "8")),
        payment_reminder_minutes=int(os.getenv("PAYMENT_REMINDER_MINUTES", "10")),
        network_fee_usdt=float(os.getenv("NETWORK_FEE_USDT", "1")),
        teamlead_percent=float(os.getenv("TEAMLEAD_PERCENT", "10")),
        gsheet_id=os.getenv("GSHEET_ID", "").strip(),
        gsheet_credentials=os.getenv("GSHEET_CREDENTIALS", "data/google-sa.json").strip(),
        cc_markup_rub=float(os.getenv("CC_MARKUP_RUB", "0.63")),
        market_min_over_rub=float(os.getenv("MARKET_MIN_OVER_RUB", "0.6")),
        market_max_over_rub=float(os.getenv("MARKET_MAX_OVER_RUB", "1.2")),
        min_net_profit_percent=float(os.getenv("MIN_NET_PROFIT_PERCENT", "1")),
        rate_shadow=os.getenv("RATE_SHADOW", "0").strip().lower() in {"1", "true", "yes", "on"},
        cc_history_accounts=tuple(
            a.strip() for a in os.getenv("CC_HISTORY_ACCOUNTS", "").split(",") if a.strip()
        ),
        receipt_provider=os.getenv("RECEIPT_PROVIDER", "mock").strip().lower(),
        receipt_api_url=os.getenv("RECEIPT_API_URL", "").strip(),
        receipt_api_key=os.getenv("RECEIPT_API_KEY", "").strip(),
        receipt_api_timeout_sec=float(os.getenv("RECEIPT_API_TIMEOUT_SEC", "30")),
        receipt_fail_open_to_support=os.getenv(
            "RECEIPT_FAIL_OPEN_TO_SUPPORT", "true"
        )
        .strip()
        .lower()
        in {"1", "true", "yes", "on"},
        rate_mode=os.getenv("RATE_MODE", "auto").strip().lower(),
        rate_formula=os.getenv("RATE_FORMULA", "cc").strip().lower(),
        target_income_percent=float(os.getenv("TARGET_INCOME_PERCENT", "1.25")),
        rate_refresh_sec=int(os.getenv("RATE_REFRESH_SEC", "15")),
        rate_timeout_sec=float(os.getenv("RATE_TIMEOUT_SEC", "15")),
        cryptocards_api_url=os.getenv(
            "CRYPTOCARDS_API_URL", "https://cryptocards.ws/api/account"
        ).strip(),
        cryptocards_token=token,
        cryptocards_ukey=ukey,
        cryptocards_cookie=os.getenv("CRYPTOCARDS_COOKIE", "").strip(),
        cryptocards_rate_field=os.getenv("CRYPTOCARDS_RATE_FIELD", "rate").strip()
        or "rate",
        cc_max_age_minutes=int(os.getenv("CC_MAX_AGE_MINUTES", "30")),
        cc_max_jump_percent=float(os.getenv("CC_MAX_JUMP_PERCENT", "5")),
        cc_edge_percent=float(os.getenv("CC_EDGE_PERCENT", "2")),
        markup_rub_default=float(os.getenv("MARKUP_RUB_DEFAULT", "1")),
        amount_tier_30k=float(os.getenv("AMOUNT_TIER_30K", "30000")),
        amount_tier_40k=float(os.getenv("AMOUNT_TIER_40K", "40000")),
        amount_discount_30k=float(os.getenv("AMOUNT_DISCOUNT_30K", "0.2")),
        amount_discount_40k=float(os.getenv("AMOUNT_DISCOUNT_40K", "0.3")),
        min_margin_percent=float(os.getenv("MIN_MARGIN_PERCENT", "1")),
        min_margin_percent_40k=float(os.getenv("MIN_MARGIN_PERCENT_40K", "0.5")),
    )
