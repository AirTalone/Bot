"""
Напоминания клиенту об оплате (PAYMENT_REMINDER_MINUTES, по умолчанию 10).

Пока заявка «ожидает оплату» (реквизиты выданы, чек не прислан):
каждые N минут после выдачи реквизитов — новое сообщение (с уведомлением)
«⏰ Осталось 20 мин на оплату …» с кнопкой «Открыть заявку».
Прошлое напоминание удаляется, чтобы не засорять чат.

Прекращается само: пришёл чек, заявку отменили или срок оплаты истёк.
Когда отправлено последнее напоминание, хранится в заявке (extra) —
после перезапуска бот не шлёт его повторно.
"""

from __future__ import annotations

import logging
from datetime import datetime, timedelta

from aiogram import Bot
from aiogram.exceptions import TelegramForbiddenError
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

from exchange.client_card import fmt_rub
from exchange.config import Settings
from exchange.db import Database
from exchange.models import Order, iso, parse_dt, utcnow
from exchange.statuses import OrderStatus

logger = logging.getLogger(__name__)

# Меньше стольких минут до конца срока — уже не напоминаем (скоро истечёт)
MIN_LEFT_TO_REMIND = timedelta(minutes=2)


def reminder_text(order: Order, minutes_left: int) -> str:
    return (
        f"⏰ <b>Осталось {minutes_left} мин на оплату</b>\n"
        f"Заявка <b>{order.public_id}</b> · {fmt_rub(order.amount_rub)} ₽\n\n"
        "Переведите точную сумму одним платежом по реквизитам из заявки.\n"
        "Уже оплатили? Откройте заявку и нажмите «Я оплатил»."
    )


def reminder_kb(order: Order) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="📋 Открыть заявку", callback_data=f"client:open:{order.id}:0")]
        ]
    )


def reminder_due(order: Order, now: datetime, every: timedelta) -> int | None:
    """
    Пора ли напомнить. Возвращает минуты до конца срока оплаты или None.
    Отсчёт — от последнего напоминания, а если его не было — от выдачи реквизитов.
    """
    if order.status != OrderStatus.AWAITING_PAYMENT:
        return None
    deadline = order.payment_deadline_at
    start = order.requisites_at
    if deadline is None or start is None:
        return None
    left = deadline - now
    if left < MIN_LEFT_TO_REMIND:
        return None
    last = parse_dt((order.extra or {}).get("reminder_at"))
    since = max(start, last) if last is not None else start
    if now - since < every:
        return None
    return max(1, int(left.total_seconds() // 60))


async def send_payment_reminders(
    bot: Bot, db: Database, settings: Settings, now: datetime | None = None
) -> list[Order]:
    """Разослать напоминания, которым пора. Возвращает заявки, по которым напомнили."""
    minutes = settings.payment_reminder_minutes
    if minutes <= 0:
        return []
    every = timedelta(minutes=minutes)
    now = now or utcnow()
    reminded: list[Order] = []
    for order in await db.list_by_statuses([OrderStatus.AWAITING_PAYMENT], limit=500):
        minutes_left = reminder_due(order, now, every)
        if minutes_left is None:
            continue
        extra = dict(order.extra or {})
        # Сначала отмечаем время — даже если отправка не удалась, не долбим каждую минуту
        extra["reminder_at"] = iso(now)
        previous = extra.pop("reminder_msg_id", None)
        try:
            msg = await bot.send_message(
                order.client_tg_id,
                reminder_text(order, minutes_left),
                parse_mode="HTML",
                reply_markup=reminder_kb(order),
            )
            extra["reminder_msg_id"] = msg.message_id
            reminded.append(order)
        except TelegramForbiddenError:
            logger.info("Клиент %s заблокировал бота — напоминание не ушло", order.client_tg_id)
        except Exception:
            logger.exception("payment reminder failed for %s", order.public_id)
        await db.update_fields(order.id, extra=extra)
        if previous:
            try:
                await bot.delete_message(order.client_tg_id, int(previous))
            except Exception:
                pass  # клиент уже удалил / открыл заявку в этом сообщении
    return reminded
