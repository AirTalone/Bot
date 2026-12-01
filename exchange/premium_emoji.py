"""
Премиум-эмодзи в текстах бота.

Перед отправкой каждого сообщения с parse_mode=HTML обычные эмодзи из PREMIUM
заменяются на анимированные: ⏳ → <tg-emoji emoji-id="…">⏳</tg-emoji>.
Так новые тексты получают премиум-эмодзи сами — менять каждый текст не нужно.
Не трогаем: кнопки (там премиум-эмодзи Telegram не поддерживает), текст внутри
<code>/<pre> и уже размеченные <tg-emoji>.

Клиент без Telegram Premium видит обычный эмодзи. Если Telegram откажет боту
в премиум-эмодзи (TelegramBadRequest про emoji/entities), сообщение уходит
повторно с обычными, и дальше бот сразу шлёт обычные.

ID узнать: /emoji у бота (админ) → прислать нужный премиум-эмодзи.
"""

from __future__ import annotations

import logging
import re

from aiogram import Bot
from aiogram.client.session.middlewares.base import BaseRequestMiddleware
from aiogram.exceptions import TelegramBadRequest
from aiogram.methods import EditMessageText, SendMessage

logger = logging.getLogger(__name__)

# Обычный эмодзи → ID премиум-эмодзи (custom_emoji_id).
# Не анимируем (решили 01.12.2026): 📤 📥 💱 🎁 у суммы и курса, ✍️ в переписке, 👇.
# Прежние ID: 📤 5433614747381538714, 📥 5433811242135331842,
#             💱 5258296359907249075, ✍️ 5470060791883374114, 🎁 5274074880046802038,
#             👇 5470177992950946662
PREMIUM: dict[str, str] = {
    "👋": "5213124260414889588",
    "⏳": "5451732530048802485",
    "🔥": "5424972470023104089",
    "⛔": "5017122105011995219",
    "⏰": "5213349767672769194",
    "⚠️": "5474664468543717850",
    "🎉": "5436040291507247633",
    "🔗": "5271604874419647061",
    "❌": "5210952531676504517",
    "⚖️": "5400250414929041085",
    "🔄": "5264727218734524899",
    "⭐": "5438496463044752972",
    "💬": "5443038326535759644",
    "✉️": "5253742260054409879",
}

_TG_EMOJI = re.compile(r"<tg-emoji[^>]*>(.*?)</tg-emoji>", re.DOTALL)
# Куски, внутри которых ничего не меняем: готовые tg-emoji, code/pre, сами теги
_SKIP = re.compile(
    r"(<tg-emoji[^>]*>.*?</tg-emoji>|<code>.*?</code>|<pre>.*?</pre>|<[^>]+>)", re.DOTALL
)


def _build_pattern(mapping: dict[str, str]) -> re.Pattern[str]:
    # Вариационный селектор U+FE0F необязателен: «⚠» и «⚠️» — один эмодзи
    keys = sorted({k.replace("️", "") for k in mapping}, key=len, reverse=True)
    return re.compile("(" + "|".join(re.escape(k) for k in keys) + ")️?")


_IDS = {k.replace("️", ""): v for k, v in PREMIUM.items()}
_PATTERN = _build_pattern(PREMIUM)


def premiumize(html: str) -> str:
    """Обычные эмодзи из PREMIUM → <tg-emoji> (только в тексте, не в тегах/code)."""
    parts = _SKIP.split(html)
    for i in range(0, len(parts), 2):  # чётные — обычный текст, нечётные — пропускаем
        parts[i] = _PATTERN.sub(
            lambda m: f'<tg-emoji emoji-id="{_IDS[m.group(1)]}">{m.group(0)}</tg-emoji>',
            parts[i],
        )
    return "".join(parts)


def strip_premium_emoji(text: str) -> str:
    """<tg-emoji emoji-id="…">👋</tg-emoji> → 👋"""
    return _TG_EMOJI.sub(r"\1", text)


class PremiumEmoji(BaseRequestMiddleware):
    def __init__(self) -> None:
        self.disabled = False  # Telegram уже отказал — дальше сразу обычные эмодзи

    async def __call__(self, make_request, bot: Bot, method):
        if not isinstance(method, (SendMessage, EditMessageText)):
            return await make_request(bot, method)
        text = method.text
        if not isinstance(text, str) or str(method.parse_mode or "").upper() != "HTML":
            return await make_request(bot, method)
        if self.disabled:
            plain = strip_premium_emoji(text)
            return await make_request(bot, method.model_copy(update={"text": plain}))
        rich = premiumize(text)
        if rich == text and "<tg-emoji" not in text:
            return await make_request(bot, method)
        try:
            return await make_request(bot, method.model_copy(update={"text": rich}))
        except TelegramBadRequest as exc:
            # Чужие ошибки («message is not modified» и т.п.) не трогаем
            if "emoji" not in str(exc).lower() and "entit" not in str(exc).lower():
                raise
            logger.warning("Премиум-эмодзи недоступны этому боту (%s) — шлём обычные", exc)
            result = await make_request(
                bot, method.model_copy(update={"text": strip_premium_emoji(text)})
            )
            self.disabled = True
            return result


def setup_premium_emoji(bot: Bot) -> None:
    bot.session.middleware(PremiumEmoji())
