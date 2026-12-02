"""
Управление командой — только главный админ (OWNER_IDS), в личке с ботом.

/team — состав команды; кнопки «➕ Админ», «➕ Саппорт», «✖️ Убрать …».
  Добавить: прислать ID сотрудника или переслать его сообщение. Бот сохраняет роль
  (таблица team_members, работает сразу), пишет сотруднику и даёт одноразовую
  ссылку в рабочую группу. Убрать: роль снимается, бот удаляет человека из рабочей
  группы и чата инфы — доступа к данным клиентов не остаётся.
  Сотрудники из .env (ADMIN_IDS / SUPPORT_IDS) меняются только на сервере.
/myid — любой пользователь узнаёт свой Telegram ID (передать главному админу).
Все изменения — в канал главного админа (OWNER_CHAT_ID).
"""

from __future__ import annotations

import logging
from datetime import timedelta
from html import escape

from aiogram import Bot, F, Router
from aiogram.filters import Command
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message

from exchange.config import Settings
from exchange.db import Database
from exchange.models import utcnow
from exchange.notify import Notifier
from exchange.team import ADMIN, ROLE_TITLES, SUPPORT, TEAM, Member

logger = logging.getLogger(__name__)
router = Router(name="team")
router.message.filter(F.chat.type == "private")


class TeamAdd(StatesGroup):
    waiting_id = State()


def _btn(text: str, data: str) -> InlineKeyboardButton:
    return InlineKeyboardButton(text=text, callback_data=data)


def team_kb() -> InlineKeyboardMarkup:
    rows = [[_btn("➕ Админ", f"team:add:{ADMIN}"), _btn("➕ Саппорт", f"team:add:{SUPPORT}")]]
    for m in TEAM.members():
        rows.append([_btn(f"✖️ Убрать {ROLE_TITLES[m.role]} {m.name or m.tg_id}", f"team:rm:{m.tg_id}")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def _who(member: Member | None, tg_id: int) -> str:
    name = escape(member.name) if member and member.name else ""
    return f"{name} · <code>{tg_id}</code>" if name else f"<code>{tg_id}</code>"


def team_text(settings: Settings) -> str:
    lines = ["👥 <b>Команда</b>", "", "👑 <b>Главный админ</b>"]
    lines += [f"• <code>{i}</code>" for i in sorted(settings.owner_ids)] or ["• не задан"]
    for role, env_ids, title in (
        (ADMIN, settings.admin_ids - settings.owner_ids, "🛡 <b>Админы</b> — выплаты USDT, статистика"),
        (SUPPORT, settings.support_ids, "🎧 <b>Саппорты</b> — реквизиты, чеки, переписка"),
    ):
        lines += ["", title]
        items = [f"• {_who(m, m.tg_id)}" for m in TEAM.members() if m.role == role]
        items += [f"• <code>{i}</code> · <i>из настроек сервера</i>" for i in sorted(env_ids)]
        lines += items or ["• пока никого"]
    lines += [
        "",
        "Добавить — кнопками ниже. Убрать можно тех, кого добавили здесь; "
        "«из настроек сервера» — только в .env на сервере.",
    ]
    return "\n".join(lines)


def _name(user) -> str:
    if user is None:
        return ""
    if getattr(user, "username", None):
        return f"@{user.username}"
    return (getattr(user, "full_name", "") or "").strip()


async def _require_owner(event, settings: Settings) -> bool:
    user = event.from_user
    if user is not None and settings.is_owner(user.id):
        return True
    if isinstance(event, CallbackQuery):
        await event.answer("Только главный админ", show_alert=True)
    return False


@router.message(Command("myid"))
async def cmd_myid(message: Message) -> None:
    if message.from_user is None:
        return
    await message.answer(
        f"Ваш Telegram ID: <code>{message.from_user.id}</code>\n"
        "Передайте его главному админу — он добавит вас в команду.",
        parse_mode="HTML",
    )


@router.message(Command("team"))
async def cmd_team(message: Message, state: FSMContext, settings: Settings) -> None:
    if not await _require_owner(message, settings):
        return
    await state.clear()
    await message.answer(team_text(settings), parse_mode="HTML", reply_markup=team_kb())


@router.callback_query(F.data.startswith("team:add:"))
async def team_add_start(callback: CallbackQuery, state: FSMContext, settings: Settings) -> None:
    if not await _require_owner(callback, settings):
        return
    role = callback.data.split(":")[-1]  # type: ignore[union-attr]
    if role not in ROLE_TITLES:
        await callback.answer()
        return
    await state.set_state(TeamAdd.waiting_id)
    await state.update_data(team_role=role)
    await callback.message.answer(  # type: ignore[union-attr]
        f"➕ <b>Новый {ROLE_TITLES[role]}</b>\n"
        "Пришлите его Telegram ID (число) или перешлите сюда любое его сообщение.\n"
        "Свой ID человек узнает, написав боту /myid.",
        parse_mode="HTML",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[[_btn("✖️ Отмена", "team:cancel")]]),
    )
    await callback.answer()


@router.callback_query(F.data == "team:cancel")
async def team_cancel(callback: CallbackQuery, state: FSMContext, settings: Settings) -> None:
    if not await _require_owner(callback, settings):
        return
    await state.clear()
    await callback.message.edit_text(  # type: ignore[union-attr]
        team_text(settings), parse_mode="HTML", reply_markup=team_kb()
    )
    await callback.answer("Отменено")


def _target_from(message: Message) -> tuple[int | None, str]:
    """ID и имя: из пересланного сообщения или из числа в тексте."""
    origin = message.forward_origin
    if origin is not None:
        user = getattr(origin, "sender_user", None)
        if user is not None:
            return user.id, _name(user)
        return None, ""  # у человека скрыта пересылка — нужен ID числом
    text = (message.text or "").strip()
    return (int(text), "") if text.isdigit() else (None, "")


async def _invite_link(bot: Bot, settings: Settings, member: Member) -> str | None:
    """Одноразовая ссылка в рабочую группу (сутки, на одного человека)."""
    if settings.staff_chat_id is None:
        return None
    try:
        link = await bot.create_chat_invite_link(
            settings.staff_chat_id,
            name=f"{ROLE_TITLES[member.role]} {member.tg_id}"[:32],
            expire_date=utcnow() + timedelta(days=1),
            member_limit=1,
        )
        return link.invite_link
    except Exception:
        logger.warning("Ссылка в рабочую группу не создалась (бот не админ группы?)", exc_info=True)
        return None


@router.message(TeamAdd.waiting_id, Command("cancel"))
async def team_add_cancel(message: Message, state: FSMContext) -> None:
    await state.clear()
    await message.answer("Добавление отменено.")


@router.message(TeamAdd.waiting_id)
async def team_add_finish(
    message: Message,
    state: FSMContext,
    settings: Settings,
    db: Database,
    bot: Bot,
    notify: Notifier | None = None,
) -> None:
    if not await _require_owner(message, settings):
        await state.clear()
        return
    role = (await state.get_data()).get("team_role", SUPPORT)
    tg_id, name = _target_from(message)
    if tg_id is None:
        await message.answer(
            "Не получилось определить ID. Пришлите число (человек узнает его командой /myid) "
            "— пересланное сообщение не подходит, если у человека скрыта пересылка."
        )
        return
    if settings.is_owner(tg_id):
        await message.answer("Это главный админ — у него и так все права.")
        return
    if tg_id in settings.admin_ids or tg_id in settings.support_ids:
        await message.answer("Этот сотрудник задан в настройках сервера (.env) — менять его роль можно только там.")
        return
    if not name:
        try:
            name = _name(await bot.get_chat(tg_id))
        except Exception:
            name = ""  # ещё не писал боту — покажем ID
    member = Member(tg_id, role, name)
    await db.set_team_member(tg_id, role=role, name=name, added_by=message.from_user.id)
    TEAM.set(member)
    await state.clear()

    link = await _invite_link(bot, settings, member)
    title = ROLE_TITLES[role]
    try:
        await bot.send_message(
            tg_id,
            f"👋 Вас добавили в команду обменника: <b>{title}</b>.\n"
            + (f"Вступите в рабочую группу: {link}\n" if link else "")
            + "Напишите /start, чтобы открыть меню.",
            parse_mode="HTML",
        )
        reached = True
    except Exception:
        reached = False

    reply = f"✅ {_who(member, tg_id)} — теперь <b>{title}</b>."
    if link:
        reply += f"\nСсылка в рабочую группу (одноразовая, сутки): {link}"
    if not reached:
        reply += (
            "\n⚠️ Написать сотруднику не получилось — он ещё не запускал бота. "
            "Перешлите ему ссылку сами."
        )
    await message.answer(reply, parse_mode="HTML", disable_web_page_preview=True)
    await message.answer(team_text(settings), parse_mode="HTML", reply_markup=team_kb())
    if notify is not None:
        await notify.owner(
            f"👥 {escape(_name(message.from_user))} добавил в команду: {_who(member, tg_id)} — {title}"
        )


@router.callback_query(F.data.startswith("team:rm:"))
async def team_remove_ask(callback: CallbackQuery, settings: Settings) -> None:
    if not await _require_owner(callback, settings):
        return
    tg_id = int(callback.data.split(":")[-1])  # type: ignore[union-attr]
    member = TEAM.get(tg_id)
    if member is None:
        await callback.answer("Уже не в команде", show_alert=True)
        return
    await callback.message.edit_text(  # type: ignore[union-attr]
        f"Убрать из команды {_who(member, tg_id)} ({ROLE_TITLES[member.role]})?\n"
        "Роль снимется сразу, бот удалит его из рабочей группы и чата инфы.",
        parse_mode="HTML",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[[
            _btn("✅ Да, убрать", f"team:rmok:{tg_id}"), _btn("❌ Нет", "team:cancel"),
        ]]),
    )
    await callback.answer()


async def _kick(bot: Bot, chat_id: int | None, tg_id: int) -> bool:
    """Удалить из группы (бан + сразу разбан — сможет вернуться только по новой ссылке)."""
    if chat_id is None:
        return False
    try:
        await bot.ban_chat_member(chat_id, tg_id)
        await bot.unban_chat_member(chat_id, tg_id, only_if_banned=True)
        return True
    except Exception:
        logger.warning("Не удалось удалить %s из чата %s", tg_id, chat_id, exc_info=True)
        return False


@router.callback_query(F.data.startswith("team:rmok:"))
async def team_remove(
    callback: CallbackQuery,
    settings: Settings,
    db: Database,
    bot: Bot,
    notify: Notifier | None = None,
) -> None:
    if not await _require_owner(callback, settings):
        return
    tg_id = int(callback.data.split(":")[-1])  # type: ignore[union-attr]
    member = TEAM.remove(tg_id)
    if member is None:
        await callback.answer("Уже не в команде", show_alert=True)
        return
    await db.remove_team_member(tg_id)
    kicked = [
        name for chat_id, name in (
            (settings.staff_chat_id, "рабочей группы"),
            (settings.info_chat_id, "чата инфы"),
        ) if await _kick(bot, chat_id, tg_id)
    ]
    note = f" Удалён из {' и '.join(kicked)}." if kicked else ""
    await callback.message.edit_text(  # type: ignore[union-attr]
        f"✖️ {_who(member, tg_id)} больше не {ROLE_TITLES[member.role]}.{note}\n\n"
        + team_text(settings),
        parse_mode="HTML",
        reply_markup=team_kb(),
    )
    await callback.answer("Убран из команды")
    if notify is not None:
        await notify.owner(
            f"👥 {escape(_name(callback.from_user))} убрал из команды: "
            f"{_who(member, tg_id)} ({ROLE_TITLES[member.role]}).{note}"
        )
