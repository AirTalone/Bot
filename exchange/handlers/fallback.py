"""
Сообщение вне сценария.

Режим «тема на клиента» (STAFF_TOPIC_MODE=client, группа-форум): сообщение клиента —
это вопрос в поддержку. Оно копируется в его тему, сотрудники отвечают оттуда.
Иначе (или пишет сотрудник) — показываем меню, как /start.
"""

from __future__ import annotations

import logging

from aiogram import F, Router
from aiogram.filters import StateFilter
from aiogram.fsm.state import default_state
from aiogram.types import Message

from exchange.client_topics import ACK_TEXT
from exchange.config import Settings
from exchange.handlers.common import _first_name, welcome_text
from exchange.keyboards import client_main_kb
from exchange.screen import detach_step
from exchange.staff_panel import StaffPanel

logger = logging.getLogger(__name__)
router = Router(name="fallback")


async def relay_to_support(message: Message, settings: Settings, panel: StaffPanel) -> bool:
    """Переслать вопрос клиента в его тему. True — переслано, меню не нужно."""
    user = message.from_user
    if user is None or settings.is_support(user.id):
        return False
    if (message.text or "").startswith("/"):
        return False  # неизвестная команда — просто меню
    if not panel.clients.configured or not await panel.clients.active():
        return False
    # Не «новый экран»: вопрос клиента и карточка его заявки остаются в чате
    detach_step()
    if not await panel.clients.from_client(message):
        return False
    if panel.clients.need_ack(user.id):
        try:
            await message.answer(ACK_TEXT, parse_mode="HTML")  # ✉️ — премиум-эмодзи
        except Exception:
            logger.exception("ack to client %s failed", user.id)
    return True


@router.message(StateFilter(default_state), F.text)
async def any_text_shows_menu(
    message: Message, settings: Settings, rates, panel: StaffPanel
) -> None:
    # Не перехватываем уже обработанные кнопки/команды — этот роутер подключается последним.
    if await relay_to_support(message, settings, panel):
        return
    user_id = message.from_user.id if message.from_user else None
    await message.answer(
        welcome_text(settings, user_id, rates, name=_first_name(message.from_user)),
        reply_markup=client_main_kb(),
        parse_mode="HTML",
    )


@router.message(StateFilter(default_state))
async def any_other_shows_menu(
    message: Message, settings: Settings, rates, panel: StaffPanel
) -> None:
    if await relay_to_support(message, settings, panel):
        return
    user_id = message.from_user.id if message.from_user else None
    await message.answer(
        "Выберите действие кнопками внизу 👇\n\n"
        + welcome_text(settings, user_id, rates, name=_first_name(message.from_user)),
        reply_markup=client_main_kb(),
        parse_mode="HTML",
    )
