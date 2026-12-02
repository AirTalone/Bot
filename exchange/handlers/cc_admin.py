"""
Курс CryptoCards для админа:
  /cc                  — состояние курса и токена
  /cctoken TOKEN UKEY  — новый токен из Local Storage кабинета (проверяется и сохраняется)

Роутер подключён раньше остальных и без фильтра по состоянию: команда работает,
даже если админ сейчас посреди другого ввода (например, TxID).
"""

from __future__ import annotations

import logging

from aiogram import F, Router
from aiogram.filters import Command, CommandObject
from aiogram.types import Message

from exchange.config import Settings

logger = logging.getLogger(__name__)
router = Router(name="cc_admin")

CCTOKEN_HELP = (
    "🔑 <b>Новый токен CryptoCards</b>\n\n"
    "1. Откройте кабинет cryptocards.ws в Dolphin и войдите\n"
    "2. F12 → Application → Local Storage → https://cryptocards.ws\n"
    "3. Скопируйте значения <b>token</b> и <b>ukey</b>\n"
    "4. Пришлите сюда одним сообщением:\n"
    "<code>/cctoken ТОКЕН UKEY</code>\n\n"
    "Второй аккаунт CC: <code>/cctoken 2 ТОКЕН UKEY</code>\n"
    "Можно и в две строки (токен, потом ukey). Без ukey останется прежний.\n"
    "Сообщение с токеном бот сразу удалит."
)


async def _delete_quietly(message: Message) -> None:
    try:
        await message.delete()
    except Exception:
        logger.warning("Не удалось удалить сообщение с токеном CC (chat=%s)", message.chat.id)


@router.message(Command("cctoken"))
async def cmd_cctoken(
    message: Message, command: CommandObject, settings: Settings, rates
) -> None:
    user_id = message.from_user.id if message.from_user else None
    has_secret = bool((command.args or "").strip())
    if has_secret:
        # Токен — секрет: убираем из чата в любом случае
        await _delete_quietly(message)

    if user_id is None or not settings.is_admin(user_id):
        if message.chat.type == "private":
            await message.answer("Нет доступа: токен меняет только админ.")
        return
    if message.chat.type != "private":
        await message.answer(
            "Токен присылайте только в личку боту — сообщение удалено."
            if has_secret
            else "Команда /cctoken работает только в личке с ботом."
        )
        return
    if not has_secret:
        await message.answer(CCTOKEN_HELP, parse_mode="HTML")
        return

    parts = (command.args or "").split()
    # «/cctoken 2 ТОКЕН UKEY» — второй аккаунт CC; без номера — первый
    account = "1"
    if len(parts) > 1 and parts[0].isdigit() and len(parts[0]) <= 2:
        account = str(int(parts[0]))
        parts = parts[1:]
    token = parts[0]
    ukey = parts[1] if len(parts) > 1 else None
    wait = await message.answer("⏳ Проверяю токен в кабинете CryptoCards…")
    saved, text = await rates.set_cc_credentials(token, ukey, by=user_id, account=account)
    logger.info("CC token update by %s (account %s): saved=%s", user_id, account, saved)
    try:
        await wait.delete()
    except Exception:
        pass
    if saved:
        text += "\n\nСостояние: /cc"
    else:
        text += "\n\nСкопируйте token и ukey заново (кабинет должен быть открыт и вы — вошли)."
    await message.answer(text, parse_mode="HTML")


@router.message(Command("cc"), F.chat.type == "private")
async def cmd_cc(message: Message, settings: Settings, rates) -> None:
    user_id = message.from_user.id if message.from_user else None
    if user_id is None or not settings.is_admin(user_id):
        await message.answer("Нет доступа.")
        return
    history = ", ".join(settings.cc_history_accounts) or "все аккаунты"
    await message.answer(
        rates.cc.status_text()
        + f"\n\n📜 История заявок (фактический доход): {history}"
        + "\nКурс: аккаунт 1, если не отвечает — следующий.",
        parse_mode="HTML",
    )
