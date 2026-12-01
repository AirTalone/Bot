"""
Переписка с клиентом из его темы в рабочей группе (STAFF_TOPIC_MODE=client).

- Сотрудник пишет в теме клиента → бот отправляет это клиенту (👍 — доставлено).
- Сообщение, начатое с «!», — заметка для своих: остаётся в теме и журнале (👀).
- /history в теме — вся переписка и события заявок файлом.

Чтобы бот видел обычные сообщения в группе, он должен быть администратором
(у ботов-участников без админки Telegram присылает только команды).
"""

from __future__ import annotations

import logging

from aiogram import F, Router
from aiogram.filters import Command
from aiogram.types import Message

from exchange.client_topics import NOTE_PREFIX, has_content
from exchange.config import Settings
from exchange.db import Database
from exchange.staff_panel import StaffPanel

logger = logging.getLogger(__name__)
router = Router(name="client_chat")
router.message.filter(F.chat.type == "supergroup", F.message_thread_id)


async def _client_topic(
    message: Message, settings: Settings, db: Database, panel: StaffPanel
) -> dict | None:
    """Тема клиента, если сообщение в ней и пишет сотрудник."""
    if not panel.clients.configured or message.chat.id != settings.staff_chat_id:
        return None
    if message.from_user is None or not settings.is_support(message.from_user.id):
        return None
    return await db.find_client_by_thread(message.chat.id, message.message_thread_id)


@router.message(Command("history"))
async def cmd_history(
    message: Message, settings: Settings, db: Database, panel: StaffPanel
) -> None:
    topic = await _client_topic(message, settings, db, panel)
    if topic is None:
        return
    document = await panel.clients.history_file(int(topic["client_tg_id"]))
    await message.answer_document(document, caption="🗂 Вся переписка и события заявок")


@router.message()
async def staff_to_client(
    message: Message, settings: Settings, db: Database, panel: StaffPanel
) -> None:
    if (message.text or "").startswith("/") or not has_content(message):
        return  # команды и служебные сообщения клиенту не шлём
    topic = await _client_topic(message, settings, db, panel)
    if topic is None:
        return
    client_id = int(topic["client_tg_id"])
    clients = panel.clients

    if (message.text or message.caption or "").startswith(NOTE_PREFIX):
        await clients.note(message, client_id)
        await clients.react(message, "👀")
        return

    ok, error = await clients.to_client(message, client_id)
    if ok:
        await clients.react(message, "👍")
    else:
        await message.reply(f"⚠️ Клиенту не доставлено: {error}")
