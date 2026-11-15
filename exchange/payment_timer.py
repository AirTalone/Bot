"""
Живой таймер на карточке оплаты клиента.

Сообщение в Telegram само не тикает, поэтому бот сам перерисовывает его:
- Любое отправленное/изменённое сообщение с кнопкой «Я оплатил»
  (callback client:upload:<id>) — это карточка оплаты; запоминаем её.
- Раз в TICK_SEC секунд для каждой запомненной карточки пересчитываем текст
  (client_card → «⏳ Осталось N мин») и правим сообщение, если текст изменился.
- Заявка ушла со статуса «ожидает оплату» или сообщение удалено — забываем.

Кнопки под сообщением не трогаем (оставляем те, что были, вместе с «К списку»).
Учёт в памяти: после перезапуска бота старые карточки не обновляются,
но таймер пересчитается, когда клиент откроет заявку снова.
"""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass

from aiogram import Bot
from aiogram.client.session.middlewares.base import (
    BaseRequestMiddleware,
    NextRequestMiddlewareType,
)
from aiogram.exceptions import TelegramBadRequest
from aiogram.methods import EditMessageText, SendMessage
from aiogram.methods.base import TelegramMethod, TelegramType
from aiogram.types import InlineKeyboardMarkup, Message

from exchange.client_card import client_card
from exchange.db import Database
from exchange.statuses import OrderStatus

logger = logging.getLogger(__name__)

TICK_SEC = 30
PAY_BUTTON_PREFIX = "client:upload:"


@dataclass
class _Card:
    order_id: int
    markup: InlineKeyboardMarkup
    text: str


def _payment_order_id(markup: object) -> int | None:
    """ID заявки, если в кнопках есть «Я оплатил»."""
    if not isinstance(markup, InlineKeyboardMarkup):
        return None
    for row in markup.inline_keyboard:
        for button in row:
            data = button.callback_data or ""
            if data.startswith(PAY_BUTTON_PREFIX):
                try:
                    return int(data[len(PAY_BUTTON_PREFIX):])
                except ValueError:
                    return None
    return None


class PaymentTimer:
    def __init__(self, bot: Bot, db: Database) -> None:
        self.bot = bot
        self.db = db
        # (chat_id, message_id) → карточка
        self._cards: dict[tuple[int, int], _Card] = {}

    def track(self, chat_id: int, message_id: int, order_id: int,
              markup: InlineKeyboardMarkup, text: str) -> None:
        self._cards[(chat_id, message_id)] = _Card(order_id, markup, text)

    def forget(self, chat_id: int, message_id: int) -> None:
        self._cards.pop((chat_id, message_id), None)

    async def tick(self) -> None:
        for (chat_id, message_id), card in list(self._cards.items()):
            try:
                order = await self.db.get_order_by_id(card.order_id)
                if order is None or order.status != OrderStatus.AWAITING_PAYMENT:
                    self.forget(chat_id, message_id)
                    continue
                text = client_card(order)
                if text == card.text:
                    continue
                await self.bot.edit_message_text(
                    text,
                    chat_id=chat_id,
                    message_id=message_id,
                    parse_mode="HTML",
                    reply_markup=card.markup,
                )
                card.text = text
            except TelegramBadRequest as exc:
                if "not modified" in str(exc).lower():
                    continue
                # Сообщение удалено (новый экран) или слишком старое
                self.forget(chat_id, message_id)
            except Exception:
                logger.exception("payment timer update failed")

    async def loop(self) -> None:
        while True:
            await asyncio.sleep(TICK_SEC)
            try:
                await self.tick()
            except Exception:
                logger.exception("payment timer loop error")


class PaymentTimerMiddleware(BaseRequestMiddleware):
    """Запоминает каждую отправленную карточку оплаты."""

    def __init__(self, timer: PaymentTimer) -> None:
        self.timer = timer

    async def __call__(
        self,
        make_request: NextRequestMiddlewareType[TelegramType],
        bot: Bot,
        method: TelegramMethod[TelegramType],
    ):
        result = await make_request(bot, method)
        if isinstance(method, (SendMessage, EditMessageText)) and isinstance(result, Message):
            order_id = _payment_order_id(method.reply_markup)
            if order_id is not None:
                self.timer.track(
                    result.chat.id, result.message_id, order_id,
                    method.reply_markup, method.text,
                )
            else:
                # Сообщение переделали во что-то другое — больше не тикаем
                self.timer.forget(result.chat.id, result.message_id)
        return result


def setup_payment_timer(bot: Bot, db: Database) -> PaymentTimer:
    timer = PaymentTimer(bot, db)
    bot.session.middleware(PaymentTimerMiddleware(timer))
    return timer
