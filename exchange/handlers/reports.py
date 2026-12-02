"""
/report — деньги за период (главный админ и админы, только в личке с ботом):
оборот, отправлено клиентам, доход площадки, наценка, доля тимлида, чистая прибыль.
Кнопки: сегодня / вчера / 7 дней / этот месяц / прошлый месяц.

Сводка за вчера приходит сама каждую ночь в канал главного админа
(exchange/accounting.py → daily_reports_tick, из expire_loop в bot.py).
"""

from __future__ import annotations

from aiogram import F, Router
from aiogram.filters import Command
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message

from exchange.accounting import period_report, period_title
from exchange.config import Settings
from exchange.db import Database
from exchange.models import utcnow

router = Router(name="reports")

PERIODS = (
    ("today", "Сегодня"),
    ("yesterday", "Вчера"),
    ("week", "7 дней"),
    ("month", "Этот месяц"),
    ("prev_month", "Прошлый месяц"),
)


def report_kb(current: str) -> InlineKeyboardMarkup:
    buttons = [
        InlineKeyboardButton(
            text=("• " + title if kind == current else title), callback_data=f"report:{kind}"
        )
        for kind, title in PERIODS
    ]
    return InlineKeyboardMarkup(inline_keyboard=[buttons[:3], buttons[3:]])


@router.message(Command("report"))
async def cmd_report(message: Message, settings: Settings, db: Database) -> None:
    if message.from_user is None or not settings.is_admin(message.from_user.id):
        return
    if message.chat.type != "private":
        await message.answer("Отчёты по деньгам — только в личке с ботом.")
        return
    title, start, end = period_title("today", utcnow())
    await message.answer(
        await period_report(db, settings, start, end, title),
        parse_mode="HTML",
        reply_markup=report_kb("today"),
    )


@router.callback_query(F.data.startswith("report:"))
async def report_period(callback: CallbackQuery, settings: Settings, db: Database) -> None:
    if not settings.is_admin(callback.from_user.id):
        await callback.answer("Нет доступа", show_alert=True)
        return
    kind = callback.data.split(":", 1)[1]  # type: ignore[union-attr]
    if kind not in dict(PERIODS):
        await callback.answer()
        return
    title, start, end = period_title(kind, utcnow())
    try:
        await callback.message.edit_text(  # type: ignore[union-attr]
            await period_report(db, settings, start, end, title),
            parse_mode="HTML",
            reply_markup=report_kb(kind),
        )
    except Exception:
        pass  # «message is not modified» — тот же период
    await callback.answer()
