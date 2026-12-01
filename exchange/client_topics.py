"""
Тема на клиента в рабочей группе-форуме (STAFF_TOPIC_MODE=client).

У каждого клиента одна тема: «💳 Иван @ivan». Значок — статус текущей заявки
(💬 — активной заявки нет), поэтому по списку тем видно, где ждут действия.

В теме:
- карточки заявок с кнопками, чеки, видео, смена статусов (это делает StaffPanel);
- переписка: всё, что клиент пишет боту вне сценария, копируется в тему,
  а сообщение сотрудника в теме бот отправляет клиенту от своего имени;
  сообщение, начатое с «!», — заметка для своих, клиенту не уходит.

Всё пишется ещё и в базу (chat_log): если тему удалят, история не потеряется,
а /history в теме выгружает её файлом. Удалённая тема создаётся заново сама.

Позже можно перейти на «тема на заявку» (STAFF_TOPIC_MODE=order) — как было.
"""

from __future__ import annotations

import asyncio
import logging
import re
from collections import defaultdict
from datetime import datetime, timedelta
from html import escape, unescape
from typing import Any, Awaitable, Callable

from aiogram import Bot
from aiogram.exceptions import (
    TelegramBadRequest,
    TelegramForbiddenError,
    TelegramRetryAfter,
)
from aiogram.types import BufferedInputFile, Message, ReactionTypeEmoji

from exchange.client_card import MOSCOW_TZ
from exchange.config import Settings
from exchange.db import Database
from exchange.models import parse_dt, utcnow

logger = logging.getLogger(__name__)

NO_ORDER_ICON = "💬"
NOTE_PREFIX = "!"
# Подтверждение клиенту «передали оператору» — не чаще, чем раз в N
ACK_EVERY = timedelta(minutes=10)
ACK_TEXT = "✉️ Сообщение передано оператору — ответ придёт в этот чат."

# Типы сообщений, у которых может быть подпись
_CAPTION_KINDS = frozenset({"photo", "video", "document", "audio", "voice", "animation"})
# Ошибки Telegram, означающие «темы больше нет»
_THREAD_GONE = ("thread not found", "topic_deleted", "topic_id_invalid", "message thread")

KIND_LABELS = {
    "text": "",
    "photo": "[фото]",
    "video": "[видео]",
    "video_note": "[кружок]",
    "document": "[файл]",
    "audio": "[аудио]",
    "voice": "[голосовое]",
    "sticker": "[стикер]",
    "animation": "[GIF]",
    "contact": "[контакт]",
    "location": "[геолокация]",
    "other": "[сообщение]",
}


def describe(message: Message) -> tuple[str, str | None, str | None]:
    """(вид, текст/подпись, file_id) — для журнала."""
    text = message.text or message.caption
    if message.text:
        return "text", text, None
    if message.photo:
        return "photo", text, message.photo[-1].file_id
    if message.video:
        return "video", text, message.video.file_id
    if message.video_note:
        return "video_note", None, message.video_note.file_id
    if message.document:
        name = message.document.file_name or ""
        return "document", text or name or None, message.document.file_id
    if message.voice:
        return "voice", text, message.voice.file_id
    if message.audio:
        return "audio", text, message.audio.file_id
    if message.sticker:
        return "sticker", message.sticker.emoji, message.sticker.file_id
    if message.animation:
        return "animation", text, message.animation.file_id
    if message.contact:
        c = message.contact
        return "contact", f"{c.first_name or ''} {c.phone_number or ''}".strip(), None
    if message.location:
        loc = message.location
        return "location", f"{loc.latitude}, {loc.longitude}", None
    return "other", text, None


def has_content(message: Message) -> bool:
    """Обычное сообщение (а не служебное «тема создана», «закреплено» и т.п.)."""
    return describe(message)[0] != "other" or bool(message.text or message.caption)


def make_title(icon: str, *, name: str, username: str | None, client_id: int) -> str:
    parts = [icon]
    if name:
        parts.append(name)
    if username:
        parts.append(f"@{username}")
    if not name and not username:
        parts.append(f"id{client_id}")
    return " ".join(parts)[:128]


def strip_html(text: str) -> str:
    return unescape(re.sub(r"<[^>]+>", "", text or ""))


def _thread_gone(exc: Exception) -> bool:
    low = str(exc).lower()
    return any(marker in low for marker in _THREAD_GONE)


async def tg_call(factory: Callable[[], Awaitable[Any]], *, tries: int = 3) -> Any:
    """Вызов Telegram с ожиданием при «Too Many Requests» (лимит ~20 сообщений/мин в группу)."""
    for attempt in range(tries):
        try:
            return await factory()
        except TelegramRetryAfter as exc:
            if attempt + 1 >= tries:
                raise
            logger.warning("Telegram просит подождать %s с", exc.retry_after)
            await asyncio.sleep(exc.retry_after + 0.5)
    return None


class ClientTopics:
    def __init__(
        self,
        bot: Bot,
        settings: Settings,
        db: Database,
        *,
        is_forum: Callable[[], Awaitable[bool]],
    ) -> None:
        self.bot = bot
        self.settings = settings
        self.db = db
        self._is_forum = is_forum
        self._locks: defaultdict[int, asyncio.Lock] = defaultdict(asyncio.Lock)
        self._last_ack: dict[int, datetime] = {}

    # ----- включено ли

    @property
    def configured(self) -> bool:
        return (
            self.settings.staff_chat_id is not None
            and self.settings.staff_topic_mode == "client"
        )

    async def active(self) -> bool:
        return self.configured and await self._is_forum()

    @property
    def chat_id(self) -> int:
        return int(self.settings.staff_chat_id)  # type: ignore[arg-type]

    # ----- тема

    async def ensure(
        self,
        client_id: int,
        *,
        name: str | None = None,
        username: str | None = None,
    ) -> dict | None:
        """Тема клиента (создаёт, если нет). None — создать не вышло."""
        async with self._locks[client_id]:
            topic = await self.db.get_client_topic(client_id)
            if topic is not None and topic["chat_id"] == self.chat_id:
                await self._refresh_identity(topic, name=name, username=username)
                return await self.db.get_client_topic(client_id)
            return await self._create(
                client_id,
                name=name if name is not None else (topic or {}).get("name") or "",
                username=username if username is not None else (topic or {}).get("username"),
            )

    async def _create(self, client_id: int, *, name: str, username: str | None) -> dict | None:
        title = make_title(NO_ORDER_ICON, name=name, username=username, client_id=client_id)
        try:
            created = await tg_call(lambda: self.bot.create_forum_topic(self.chat_id, name=title))
        except Exception:
            logger.exception(
                "Тема клиента %s не создалась — дайте боту право «Управление темами»", client_id
            )
            return None
        topic = await self.db.save_client_topic(
            client_id,
            chat_id=self.chat_id,
            thread_id=created.message_thread_id,
            name=name,
            username=username,
            title=title,
        )
        try:
            header = await self._header(client_id, name=name, username=username)
            await tg_call(lambda: self.bot.send_message(
                self.chat_id, header, parse_mode="HTML",
                message_thread_id=topic["thread_id"],
            ))
        except Exception:
            logger.warning("Шапка темы клиента %s не отправилась", client_id, exc_info=True)
        return topic

    async def _header(self, client_id: int, *, name: str, username: str | None) -> str:
        orders = await self.db.count_client_orders(client_id)
        trusted = await self.db.is_trusted(client_id)
        who = escape(name) if name else "Клиент"
        if username:
            who += f" @{escape(username)}"
        return (
            f"👤 <b>{who}</b>\n"
            f"ID: <code>{client_id}</code> · "
            f"<a href=\"tg://user?id={client_id}\">профиль</a>\n"
            f"Заявок: {orders}" + (" · ⭐ доверенный" if trusted else "") + "\n\n"
            "✍️ Пишите в этой теме — бот отправит сообщение клиенту.\n"
            f"<code>{NOTE_PREFIX}</code> в начале — заметка для своих, клиенту не уходит.\n"
            "/history — вся переписка файлом"
        )

    async def _refresh_identity(
        self, topic: dict, *, name: str | None, username: str | None
    ) -> None:
        changes: dict[str, Any] = {}
        if name and name != topic["name"]:
            changes["name"] = name
        if username and username != topic["username"]:
            changes["username"] = username
        if not changes:
            return
        await self.db.update_client_topic(topic["client_tg_id"], **changes)
        icon = (topic["title"] or NO_ORDER_ICON).split(" ", 1)[0]
        await self._rename(
            topic["client_tg_id"],
            icon,
            name=changes.get("name", topic["name"]),
            username=changes.get("username", topic["username"]),
            topic=topic,
        )

    async def set_icon(self, client_id: int, icon: str) -> None:
        """Значок статуса в названии темы."""
        topic = await self.db.get_client_topic(client_id)
        if topic is None:
            return
        await self._rename(
            client_id, icon, name=topic["name"], username=topic["username"], topic=topic
        )

    async def _rename(
        self, client_id: int, icon: str, *, name: str, username: str | None, topic: dict
    ) -> None:
        title = make_title(icon, name=name, username=username, client_id=client_id)
        if title == topic["title"]:
            return
        try:
            await tg_call(lambda: self.bot.edit_forum_topic(
                topic["chat_id"], topic["thread_id"], name=title
            ))
        except Exception:
            logger.warning("Не удалось переименовать тему клиента %s", client_id, exc_info=True)
            return
        await self.db.update_client_topic(client_id, title=title)

    async def send(
        self, client_id: int, factory: Callable[[int], Awaitable[Any]], **identity
    ) -> Any:
        """
        Отправить что-то в тему клиента: factory(thread_id) → вызов Telegram.
        Если тему удалили — создаёт новую и пробует ещё раз.
        """
        topic = await self.ensure(client_id, **identity)
        if topic is None:
            return None
        try:
            return await tg_call(lambda: factory(int(topic["thread_id"])))
        except TelegramBadRequest as exc:
            if not _thread_gone(exc):
                raise
            logger.warning("Тема клиента %s пропала — создаю заново", client_id)
            await self.db.delete_client_topic(client_id)
            topic = await self.ensure(client_id, **identity)
            if topic is None:
                return None
            return await tg_call(lambda: factory(int(topic["thread_id"])))

    # ----- переписка

    async def from_client(self, message: Message) -> bool:
        """Сообщение клиента → его тема. False — режим не работает / не вышло."""
        user = message.from_user
        if user is None or not await self.active():
            return False
        kind, text, file_id = describe(message)
        await self.db.add_chat_log(
            user.id, direction="in", kind=kind, text=text, file_id=file_id,
            author_id=user.id, author_name=user.full_name,
        )
        identity = {"name": user.full_name or "", "username": user.username}
        chat_id = self.chat_id

        def factory(thread: int):
            if kind == "text":
                return self.bot.send_message(
                    chat_id, f"👤 {escape(message.text or '')}",
                    parse_mode="HTML", message_thread_id=thread,
                )
            caption = None
            if kind in _CAPTION_KINDS:
                caption = "👤" + (f" {escape(message.caption)}" if message.caption else "")
            return self.bot.copy_message(
                chat_id, from_chat_id=message.chat.id, message_id=message.message_id,
                message_thread_id=thread, caption=caption,
                parse_mode="HTML" if caption is not None else None,
            )

        try:
            sent = await self.send(user.id, factory, **identity)
        except Exception:
            logger.exception("Сообщение клиента %s не скопировалось в тему", user.id)
            return False
        return sent is not None

    def need_ack(self, client_id: int) -> bool:
        """Сказать клиенту «передали оператору» — не чаще раза в 10 минут."""
        now = utcnow()
        last = self._last_ack.get(client_id)
        if last is not None and now - last < ACK_EVERY:
            return False
        self._last_ack[client_id] = now
        return True

    async def to_client(self, message: Message, client_id: int) -> tuple[bool, str]:
        """Сообщение сотрудника из темы → клиенту. (доставлено?, причина ошибки)."""
        kind, text, file_id = describe(message)
        staff = message.from_user
        try:
            if kind == "text":
                await tg_call(lambda: self.bot.send_message(
                    client_id,
                    "💬 <b>Поддержка</b>\n" + escape(message.text or ""),
                    parse_mode="HTML",
                ))
            else:
                caption = None
                if kind in _CAPTION_KINDS:
                    caption = "💬 <b>Поддержка</b>" + (
                        f"\n{escape(message.caption)}" if message.caption else ""
                    )
                await tg_call(lambda: self.bot.copy_message(
                    client_id, from_chat_id=message.chat.id, message_id=message.message_id,
                    caption=caption, parse_mode="HTML" if caption is not None else None,
                ))
        except TelegramForbiddenError:
            return False, "клиент заблокировал бота"
        except TelegramBadRequest as exc:
            if "chat not found" in str(exc).lower():
                return False, "клиент удалил чат с ботом"
            logger.warning("Ответ клиенту %s не ушёл: %s", client_id, exc)
            return False, str(exc)[:150]
        except Exception as exc:
            logger.exception("Ответ клиенту %s не ушёл", client_id)
            return False, type(exc).__name__
        await self.db.add_chat_log(
            client_id, direction="out", kind=kind, text=text, file_id=file_id,
            author_id=staff.id if staff else None,
            author_name=_staff_name(message),
        )
        return True, ""

    async def note(self, message: Message, client_id: int) -> None:
        kind, text, file_id = describe(message)
        staff = message.from_user
        await self.db.add_chat_log(
            client_id, direction="note", kind=kind, text=text, file_id=file_id,
            author_id=staff.id if staff else None, author_name=_staff_name(message),
        )

    async def log_event(self, client_id: int, html_text: str) -> None:
        await self.db.add_chat_log(
            client_id, direction="event", kind="text", text=strip_html(html_text)
        )

    async def react(self, message: Message, emoji: str) -> None:
        try:
            await self.bot.set_message_reaction(
                message.chat.id, message.message_id, reaction=[ReactionTypeEmoji(emoji=emoji)]
            )
        except Exception:
            logger.debug("reaction failed", exc_info=True)

    # ----- история

    async def history_file(self, client_id: int) -> BufferedInputFile:
        topic = await self.db.get_client_topic(client_id)
        rows = await self.db.list_chat_log(client_id)
        name = (topic or {}).get("name") or ""
        username = (topic or {}).get("username")
        head = f"Переписка с клиентом {name} @{username or '-'} (id {client_id})"
        lines = [head, "=" * len(head), ""]
        for row in rows:
            at = parse_dt(row["created_at"])
            when = at.astimezone(MOSCOW_TZ).strftime("%d.%m.%Y %H:%M") if at else "?"
            who = {
                "in": "👤 Клиент",
                "out": f"💬 Поддержка ({row['author_name'] or '?'})",
                "note": f"📝 Заметка ({row['author_name'] or '?'})",
                "event": "📋 Заявка",
            }.get(row["direction"], row["direction"])
            body = " ".join(
                x for x in (KIND_LABELS.get(row["kind"], ""), row["text"] or "") if x
            )
            lines.append(f"[{when} МСК] {who}: {body}")
        if not rows:
            lines.append("Сообщений пока нет.")
        data = "\n".join(lines).encode("utf-8")
        return BufferedInputFile(data, filename=f"chat_{client_id}.txt")


def _staff_name(message: Message) -> str:
    user = message.from_user
    if user is None:
        return "?"
    return f"@{user.username}" if user.username else (user.full_name or str(user.id))
