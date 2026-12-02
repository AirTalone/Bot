"""
Служебные оповещения.

  info(text)  — алерты (курс CC, FraudEx, заявки по таймеру) → чат инфы (INFO_CHAT_ID)
                + копия в канал главного админа (OWNER_CHAT_ID, если это другой чат).
                Чат инфы не задан / не получилось — админам в личку.
  owner(text) — изменения в команде → канал главного админа; не задан — ему в личку.
"""

from __future__ import annotations

import logging

from aiogram import Bot

from exchange.config import Settings

logger = logging.getLogger(__name__)


class Notifier:
    def __init__(self, bot: Bot, settings: Settings) -> None:
        self.bot = bot
        self.settings = settings

    async def _send(self, chat_id: int, text: str) -> bool:
        try:
            await self.bot.send_message(chat_id, text, parse_mode="HTML")
            return True
        except Exception:
            logger.exception("Служебное сообщение в %s не ушло", chat_id)
            return False

    async def info(self, text: str) -> None:
        s = self.settings
        delivered = s.info_chat_id is not None and await self._send(s.info_chat_id, text)
        if s.owner_chat_id is not None and s.owner_chat_id != s.info_chat_id:
            await self._send(s.owner_chat_id, text)
            delivered = True
        if not delivered:
            for admin_id in s.all_admin_ids():
                await self._send(admin_id, text)

    async def owner(self, text: str) -> None:
        s = self.settings
        if s.owner_chat_id is not None and await self._send(s.owner_chat_id, text):
            return
        for owner_id in s.owner_ids:
            await self._send(owner_id, text)
