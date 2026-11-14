"""Указание / смена USDT-адреса на любом этапе до выплаты."""

from __future__ import annotations

import logging
from html import escape

from aiogram import Bot, F, Router
from aiogram.filters import Command, StateFilter
from aiogram.fsm.context import FSMContext
from aiogram.types import (
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Message,
)

from exchange.client_card import client_card
from exchange.config import Settings
from exchange.staff_card import staff_card
from exchange.db import Database
from exchange.keyboards import admin_order_kb, client_order_kb, support_order_kb
from exchange.services import OrderError, OrderService
from exchange.handlers.client import _back_page
from exchange.staff_panel import start_staff_input
from exchange.states import SetUsdtAddress
from exchange.statuses import OrderStatus

logger = logging.getLogger(__name__)
router = Router(name="wallet")


def _back_kb(order_id: int) -> InlineKeyboardMarkup:
    """Кнопка «Назад» под вопросом об адресе — отменить ввод."""
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="« Назад", callback_data=f"wallet:back:{order_id}")]
        ]
    )


def _card_for(order, actor_id: int, settings: Settings, back_page: int | None):
    """Карточка заявки и кнопки — клиенту свои, сотруднику свои."""
    if actor_id == order.client_tg_id:
        return client_card(order), client_order_kb(order, back_page=back_page)
    kb = admin_order_kb(order) if settings.is_admin(actor_id) else support_order_kb(order)
    return staff_card(order), kb


def _can_edit_wallet(
    *, settings: Settings, actor_id: int, client_tg_id: int
) -> bool:
    return (
        actor_id == client_tg_id
        or settings.is_support(actor_id)
        or settings.is_admin(actor_id)
    )


@router.callback_query(F.data.startswith("wallet:set:"))
async def wallet_set_start(
    callback: CallbackQuery,
    state: FSMContext,
    settings: Settings,
    db: Database,
    bot: Bot,
) -> None:
    order_id = int(callback.data.split(":")[-1])  # type: ignore[union-attr]
    order = await db.get_order_by_id(order_id)
    if order is None:
        await callback.answer("Заявка не найдена", show_alert=True)
        return
    if not _can_edit_wallet(
        settings=settings,
        actor_id=callback.from_user.id,
        client_tg_id=order.client_tg_id,
    ):
        await callback.answer("Нет доступа", show_alert=True)
        return
    if order.status in {OrderStatus.COMPLETED, OrderStatus.CANCELLED}:
        await callback.answer("Заявка уже закрыта", show_alert=True)
        return

    # Ввод — в личке (если кнопку нажали в рабочей группе, вопрос придёт в личку)
    await start_staff_input(
        callback,
        state,
        bot,
        new_state=SetUsdtAddress.waiting,
        # back_page — карточку открыли из «Мои заявки»: вернём кнопку «К списку»
        data={"wallet_order_id": order.id, "back_page": _back_page(callback)},
        text=_address_prompt(order),
        reply_markup=_back_kb(order.id),
    )


def _address_prompt(order) -> str:
    """Экран «Укажите кошелёк USDT»."""
    current = (
        f"Сейчас: <code>{escape(order.usdt_address)}</code>\n"
        if order.has_usdt_address
        else ""
    )
    return (
        "👛 <b>Укажите кошелёк USDT</b>\n"
        f"Заявка <b>{escape(order.public_id)}</b>\n"
        f"{current}\n"
        "<blockquote>Сеть: TRC-20 (Tron)\n"
        "Адрес начинается с T</blockquote>\n\n"
        "Скопируйте адрес в приложении кошелька и пришлите сюда.\n"
        "⚠️ Проверьте сеть: USDT в другой сети потеряется."
    )


@router.callback_query(F.data.startswith("wallet:back:"))
async def wallet_back(
    callback: CallbackQuery, state: FSMContext, settings: Settings, db: Database
) -> None:
    """«Назад» — бросаем ввод адреса и показываем карточку заявки."""
    data = await state.get_data()
    await state.clear()
    order = await db.get_order_by_id(int(callback.data.split(":")[-1]))  # type: ignore[union-attr]
    if order is None or not _can_edit_wallet(
        settings=settings,
        actor_id=callback.from_user.id,
        client_tg_id=order.client_tg_id,
    ):
        await callback.answer("Заявка не найдена", show_alert=True)
        return
    text, kb = _card_for(order, callback.from_user.id, settings, data.get("back_page"))
    try:
        await callback.message.edit_text(  # type: ignore[union-attr]
            text, parse_mode="HTML", reply_markup=kb
        )
    except Exception:
        await callback.message.answer(  # type: ignore[union-attr]
            text, parse_mode="HTML", reply_markup=kb
        )
    await callback.answer()


@router.message(Command("cancel"), StateFilter(SetUsdtAddress))
async def wallet_cancel(message: Message, state: FSMContext) -> None:
    await state.clear()
    await message.answer("Ввод адреса отменён.")


@router.message(SetUsdtAddress.waiting)
async def wallet_set_finish(
    message: Message,
    state: FSMContext,
    settings: Settings,
    orders: OrderService,
    db: Database,
    bot: Bot,
) -> None:
    if message.from_user is None:
        await state.clear()
        return
    data = await state.get_data()
    order = await db.get_order_by_id(int(data["wallet_order_id"]))
    if order is None:
        await state.clear()
        await message.answer("Заявка не найдена.")
        return
    if not _can_edit_wallet(
        settings=settings,
        actor_id=message.from_user.id,
        client_tg_id=order.client_tg_id,
    ):
        await state.clear()
        await message.answer("Нет доступа.")
        return

    try:
        order = await orders.set_usdt_address(
            order, usdt_address=message.text or ""
        )
    except OrderError as exc:
        await message.answer(
            f"⚠️ {exc}\n\nПришлите адрес USDT ещё раз.",
            reply_markup=_back_kb(order.id),
        )
        return

    await state.clear()

    is_client = message.from_user.id == order.client_tg_id
    text, kb = _card_for(order, message.from_user.id, settings, data.get("back_page"))
    if is_client:
        text = "👛 <b>Кошелёк сохранён</b>\n\n" + text
    else:
        text = "Адрес USDT сохранён.\n\n" + text

    await message.answer(text, parse_mode="HTML", reply_markup=kb)

    # Если адрес внёс не клиент — уведомим клиента.
    if message.from_user.id != order.client_tg_id:
        try:
            await bot.send_message(
                order.client_tg_id,
                "👛 <b>Кошелёк для заявки указан</b>\n\n" + client_card(order),
                parse_mode="HTML",
                reply_markup=client_order_kb(order),
            )
        except Exception:
            logger.exception("wallet notify client failed")
