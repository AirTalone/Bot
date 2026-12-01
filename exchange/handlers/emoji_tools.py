"""
/emoji (только админ, в личке): узнать ID премиум-эмодзи и стикеров и проверить,
может ли бот их отправлять.

Пришлите после команды сообщение с премиум-эмодзи или стикер — бот покажет
custom_emoji_id / file_id и попробует отправить их обратно.
Премиум-эмодзи в тексте боту доступны не всегда (по правилам Telegram — если
на бота куплено дополнительное имя на Fragment); тогда Telegram покажет обычный
эмодзи-заменитель или вернёт ошибку — бот скажет, что именно.
"""

from __future__ import annotations

import logging
from html import escape

from aiogram import Bot, F, Router
from aiogram.filters import Command
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import Message

from exchange.config import Settings

logger = logging.getLogger(__name__)
router = Router(name="emoji_tools")
router.message.filter(F.chat.type == "private")


class EmojiProbe(StatesGroup):
    waiting = State()


@router.message(Command("emoji"))
async def cmd_emoji(message: Message, state: FSMContext, settings: Settings) -> None:
    if message.from_user is None or not settings.is_admin(message.from_user.id):
        return
    await state.set_state(EmojiProbe.waiting)
    await message.answer(
        "🧪 <b>Проверка премиум-эмодзи и стикеров</b>\n"
        "Пришлите сообщение с премиум-эмодзи или стикер — покажу их ID "
        "и попробую отправить обратно.\n/cancel — выйти.",
        parse_mode="HTML",
    )


@router.message(EmojiProbe.waiting, Command("cancel"))
async def emoji_cancel(message: Message, state: FSMContext) -> None:
    await state.clear()
    await message.answer("Проверка эмодзи закрыта.")


@router.message(EmojiProbe.waiting)
async def emoji_probe(message: Message, state: FSMContext, bot: Bot) -> None:
    await state.clear()
    text = message.text or message.caption or ""
    entities = message.entities or message.caption_entities or []
    emojis = [
        (e.custom_emoji_id, e.extract_from(text))
        for e in entities
        if e.type == "custom_emoji" and e.custom_emoji_id
    ]
    sticker = message.sticker
    if not emojis and sticker is None:
        await message.answer(
            "Премиум-эмодзи и стикеров в сообщении нет. "
            "Обычные эмодзи боту доступны и так. Попробуйте ещё раз: /emoji"
        )
        return

    lines = ["🧪 <b>Что пришло</b>"]
    for emoji_id, char in emojis:
        lines.append(f"{escape(char)} премиум-эмодзи · ID <code>{emoji_id}</code>")
    if sticker is not None:
        kind = "анимированный" if sticker.is_animated else "видео" if sticker.is_video else "обычный"
        premium = " · премиум-анимация" if sticker.premium_animation else ""
        lines.append(
            f"Стикер ({kind}{premium}) из набора <code>{escape(sticker.set_name or '—')}</code>\n"
            f"file_id: <code>{escape(sticker.file_id)}</code>"
        )
        if sticker.custom_emoji_id:
            lines.append(f"custom_emoji_id: <code>{sticker.custom_emoji_id}</code>")
    await message.answer("\n".join(lines), parse_mode="HTML")

    # Пробуем отправить обратно
    if emojis:
        sample = " ".join(
            f'<tg-emoji emoji-id="{emoji_id}">{escape(char)}</tg-emoji>' for emoji_id, char in emojis
        )
        try:
            await message.answer(
                f"Отправка премиум-эмодзи ботом: {sample}\n"
                "Если вместо анимированного значка обычный эмодзи — Telegram "
                "не даёт этому боту премиум-эмодзи.",
                parse_mode="HTML",
            )
        except Exception as exc:
            logger.info("custom emoji send failed: %s", exc)
            await message.answer(
                f"❌ Telegram не дал отправить премиум-эмодзи: <code>{escape(str(exc)[:200])}</code>",
                parse_mode="HTML",
            )
    if sticker is not None:
        try:
            await bot.send_sticker(message.chat.id, sticker.file_id)
            await message.answer("✅ Стикер бот отправлять может (выше).")
        except Exception as exc:
            await message.answer(
                f"❌ Стикер отправить не удалось: <code>{escape(str(exc)[:200])}</code>",
                parse_mode="HTML",
            )
