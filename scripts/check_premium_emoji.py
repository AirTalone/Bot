"""
Проверка: даёт ли Telegram этому боту премиум-эмодзи.

Шлёт ОДНО сообщение с премиум-👋 от имени бота вам в личку. Рабочего бота
не останавливает и ничего на сервере не меняет (отправка сообщения не мешает
боту принимать обновления).

Запуск (токен спросит скрытым вводом, никуда не сохраняет):
    .venv\\Scripts\\python scripts\\check_premium_emoji.py
    .venv\\Scripts\\python scripts\\check_premium_emoji.py 6832807650   # кому слать

Перед проверкой нажмите /start у этого бота, иначе он не сможет вам написать.
"""

from __future__ import annotations

import asyncio
import getpass
import os
import sys

from aiogram import Bot
from aiogram.exceptions import TelegramBadRequest, TelegramForbiddenError, TelegramUnauthorizedError

EMOJI_ID = "5213124260414889588"  # 👋 из приветствия


def _admin_from_env() -> str | None:
    for name in (".env", ".env.test"):
        try:
            with open(name, encoding="utf-8-sig") as fh:
                for line in fh:
                    if line.startswith("ADMIN_IDS="):
                        value = line.split("=", 1)[1].strip().split(",")[0].strip()
                        if value.lstrip("-").isdigit():
                            return value
        except FileNotFoundError:
            continue
    return None


async def main() -> int:
    chat_id = sys.argv[1] if len(sys.argv) > 1 else _admin_from_env()
    if not chat_id:
        print("Укажите ваш Telegram ID: check_premium_emoji.py 123456789")
        return 2
    token = os.getenv("CHECK_BOT_TOKEN") or getpass.getpass(
        "Токен ОСНОВНОГО бота (ввод скрыт, Enter): "
    ).strip()
    if not token:
        print("Токен не введён.")
        return 2

    bot = Bot(token)
    try:
        me = await bot.get_me()
        print(f"Бот: @{me.username}. Шлю проверочное сообщение в {chat_id}…")
        await bot.send_message(
            int(chat_id),
            f'<tg-emoji emoji-id="{EMOJI_ID}">👋</tg-emoji> Проверка премиум-эмодзи '
            f"от @{me.username}.\nЕсли 👋 анимированный — премиум-эмодзи этому боту доступны.",
            parse_mode="HTML",
        )
        print("Отправлено. Посмотрите в Telegram: 👋 анимированный или обычный.")
        return 0
    except TelegramUnauthorizedError:
        print("Неверный токен.")
    except TelegramForbiddenError:
        print("Бот не может вам написать — нажмите /start у бота и повторите.")
    except TelegramBadRequest as exc:
        print(f"Telegram отказал: {exc}\n→ премиум-эмодзи этому боту, похоже, недоступны.")
    finally:
        await bot.session.close()
    return 1


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
