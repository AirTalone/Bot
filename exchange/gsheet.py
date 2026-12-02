"""
Выгрузка бухгалтерии в Google Таблицу (GSHEET_ID + ключ сервисного аккаунта).

Лист «Заявки» — строка на каждую завершённую заявку: суммы, курс CC, доход площадки,
наценка, доля тимлида, чистая прибыль, кто вёл и выплатил, ссылка на перевод.
Лист «Итоги по дням» — строка за каждые сутки (из ночной сводки).
Выгрузка идёт из expire_loop раз в минуту; что уже выгружено — таблица sheet_exports,
поэтому после сбоя / перезапуска строки дописываются, а не дублируются.
Не настроено (нет GSHEET_ID или файла ключа) — модуль просто молчит.
"""

from __future__ import annotations

import asyncio
import logging
from pathlib import Path

from exchange.accounting import MSK, Report, order_money
from exchange.tron import tx_url

logger = logging.getLogger(__name__)

ORDERS_SHEET = "Заявки"
DAILY_SHEET = "Итоги по дням"

ORDERS_HEADER = [
    "Дата выплаты (МСК)", "Заявка", "Клиент", "Сумма ₽", "Курс клиенту",
    "USDT по курсу", "Комиссия сети USDT", "Отправлено клиенту USDT", "Курс CC",
    "Начислено CC USDT", "Доход площадки USDT", "Наценка USDT", "Прибыль до тимлида USDT",
    "Тимлиду USDT", "Чистая прибыль USDT", "Чистая прибыль ₽ (≈)", "Вёл", "Выплатил",
    "Перевод", "Аккаунт CC", "Заявка CC", "Доход CC %", "Цифры",
]
DAILY_HEADER = [
    "Дата", "Завершено", "Отменено", "Оборот ₽", "Отправлено клиентам USDT",
    "Комиссия сети USDT", "Начислено CC USDT", "Доход площадки USDT", "Наценка USDT",
    "Прибыль до тимлида USDT", "Тимлиду USDT", "Чистая прибыль USDT", "Чистая прибыль ₽ (≈)",
    "Без курса CC",
]


def _r(value: float, digits: int = 2) -> float:
    return round(float(value), digits)


def order_row(order, teamlead_percent: float, owner: str = "", payer: str = "") -> list:
    money = order_money(order, teamlead_percent)
    extra = order.extra or {}
    paid = order.payout_at.astimezone(MSK).strftime("%d.%m.%Y %H:%M") if order.payout_at else ""
    client = f"@{order.client_username}" if order.client_username else str(order.client_tg_id)
    known = money.known
    return [
        paid, order.public_id, client, _r(order.amount_rub), _r(order.rate, 4),
        _r(order.amount_usdt, 4), _r(order.network_fee, 4), _r(order.payout_usdt, 4),
        _r(money.cc_rate, 4) if known else "",
        _r(money.usdt_from_cc, 4) if known else "",
        _r(money.platform_income, 4) if known else "",
        _r(money.markup, 4) if known else "",
        _r(money.profit_before_teamlead, 4) if known else "",
        _r(money.teamlead, 4) if known else "",
        _r(money.net_profit, 4) if known else "",
        _r(money.net_profit_rub) if known else "",
        owner, payer,
        tx_url(order.payout_txid) if order.payout_txid else "",
        str(extra.get("cc_account") or ""), extra.get("cc_order_id") or "",
        extra.get("cc_percent") if extra.get("cc_percent") is not None else "",
        "факт CC" if money.actual else ("оценка 2%" if known else "нет курса CC"),
    ]


def daily_row(day: str, rep: Report) -> list:
    return [
        day, rep.completed, rep.cancelled, _r(rep.turnover_rub), _r(rep.sent_usdt, 4),
        _r(rep.network_fees, 4), _r(rep.usdt_from_cc, 4), _r(rep.platform_income, 4),
        _r(rep.markup, 4), _r(rep.profit_before_teamlead, 4), _r(rep.teamlead, 4),
        _r(rep.net_profit, 4), _r(rep.net_profit_rub), rep.unknown,
    ]


class SheetExporter:
    def __init__(self, sheet_id: str, credentials_path: str) -> None:
        self.sheet_id = (sheet_id or "").strip()
        self.credentials_path = Path(credentials_path or "")
        self._book = None
        self._warned = False

    @property
    def enabled(self) -> bool:
        return bool(self.sheet_id) and self.credentials_path.is_file()

    # --- синхронная часть (gspread) — выполняется в потоке ---

    def _worksheet(self, title: str, header: list[str]):
        import gspread

        if self._book is None:
            client = gspread.service_account(filename=str(self.credentials_path))
            self._book = client.open_by_key(self.sheet_id)
        try:
            ws = self._book.worksheet(title)
        except gspread.WorksheetNotFound:
            ws = self._book.add_worksheet(title=title, rows=1000, cols=len(header))
            ws.append_row(header, value_input_option="RAW")
            ws.freeze(rows=1)
        return ws

    def _append(self, title: str, header: list[str], rows: list[list]) -> None:
        self._worksheet(title, header).append_rows(rows, value_input_option="USER_ENTERED")

    async def append(self, title: str, header: list[str], rows: list[list]) -> bool:
        if not rows or not self.enabled:
            return False
        try:
            await asyncio.to_thread(self._append, title, header, rows)
            return True
        except Exception:
            self._book = None  # переподключимся в следующий раз
            if not self._warned:
                logger.exception("Google Таблица: запись не удалась (доступ / GSHEET_ID?)")
                self._warned = True
            return False


async def sync_orders(exporter: SheetExporter, db, settings) -> int:
    """Дописать в «Заявки» завершённые заявки, которых там ещё нет. Возвращает число строк."""
    if not exporter.enabled:
        return 0
    from datetime import timedelta

    from exchange.models import utcnow

    # Ждём фактические цифры заявки CC (сверка раз в 5 мин), но не дольше 6 часов
    cutoff = utcnow() - timedelta(hours=6)
    orders = [
        o for o in await db.list_unexported_completed()
        if (o.extra or {}).get("cc_order_id") or (o.payout_at and o.payout_at < cutoff)
    ]
    if not orders:
        return 0
    owners = await db.owners_for(o.id for o in orders)
    from exchange.team import TEAM

    def name(tg_id):
        member = TEAM.get(tg_id) if tg_id else None
        return (member.name if member and member.name else str(tg_id)) if tg_id else ""

    rows = [
        order_row(
            o, settings.teamlead_percent,
            owner=owners[o.id][1] if o.id in owners else "",
            payer=name(o.payout_by),
        )
        for o in orders
    ]
    if await exporter.append(ORDERS_SHEET, ORDERS_HEADER, rows):
        await db.mark_exported(o.id for o in orders)
        return len(rows)
    return 0
