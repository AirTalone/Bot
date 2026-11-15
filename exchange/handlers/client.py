from __future__ import annotations

import logging

from aiogram import Bot, F, Router
from aiogram.exceptions import TelegramBadRequest
from aiogram.filters import Command, StateFilter
from aiogram.fsm.context import FSMContext
from aiogram.types import CallbackQuery, InlineKeyboardMarkup, Message

from exchange.client_card import (
    CLOSED_STATUSES,
    client_card,
    client_orders_list,
    fmt_rub,
    fmt_usdt,
)
from exchange.config import Settings
from exchange.staff_card import staff_card
from exchange.db import Database
from exchange.handlers.common import welcome_text
from exchange.keyboards import (
    no_video_kb,
    support_contact_kb,
    client_back_kb,
    client_cancel_confirm_kb,
    client_main_kb,
    client_order_kb,
    client_orders_list_kb,
    client_skip_address_kb,
    upload_back_kb,
)
from exchange.rates import RateService
from exchange.services import OrderError, OrderService
from exchange.staff_panel import StaffPanel
from exchange.states import ClientCreateOrder, ClientUploadReceipt
from exchange.statuses import OrderStatus

logger = logging.getLogger(__name__)
router = Router(name="client")


def _parse_amount(text: str) -> float | None:
    cleaned = text.strip().replace(" ", "").replace("\u00a0", "").replace(",", ".")
    cleaned = cleaned.replace("₽", "").replace("rub", "").replace("RUB", "")
    try:
        value = float(cleaned)
    except ValueError:
        return None
    if value <= 0:
        return None
    return value


@router.message(Command("exchange"))
@router.message(F.text == "Обменять RUB → USDT")
async def start_exchange(
    message: Message, state: FSMContext, settings: Settings, rates: RateService
) -> None:
    await state.set_state(ClientCreateOrder.amount)
    await message.answer(
        _amount_prompt(settings, rates),
        parse_mode="HTML",
        reply_markup=client_back_kb(),
    )


# Стоит выше обработчиков ввода (сумма, адрес): иначе нажатие «Мои заявки»
# посреди создания заявки принималось бы за сумму / адрес кошелька.
@router.message(Command("orders"))
@router.message(F.text == "Мои заявки")
async def my_orders(message: Message, state: FSMContext, db: Database) -> None:
    if message.from_user is None:
        return
    await state.clear()  # бросаем незаконченный ввод
    text, markup = await _orders_page(db, message.from_user.id, 0)
    await message.answer(text, parse_mode="HTML", reply_markup=markup)


def _amount_prompt(settings: Settings, rates: RateService, error: str = "") -> str:
    """
    Экран «Сколько рублей хотите обменять?» (с ошибкой сверху, если ввели не то).
    Сверху отдельной строкой — текущий курс (главное), под ним во врезке
    курс для крупных сумм и лимиты, внизу — вопрос.
    """
    rate = rates.client_rate()
    head = f"💱 Курс сейчас: <b>{rate:.2f} ₽</b> за 1 USDT"

    tiers = [
        (settings.amount_tier_30k, settings.amount_discount_30k),
        (settings.amount_tier_40k, settings.amount_discount_40k),
    ]
    details = []
    tier_lines = [
        f"• свыше {fmt_rub(tier)} ₽ — <b>{rate - discount:.2f} ₽</b>"
        for tier, discount in tiers
        if discount > 0
    ]
    if tier_lines:
        details.append("Выгоднее на крупную сумму:\n" + "\n".join(tier_lines))
    details.append(
        f"Сумма обмена: от {fmt_rub(settings.min_amount_rub)} "
        f"до {fmt_rub(settings.max_amount_rub)} ₽"
    )
    text = (
        head + "\n"
        "<blockquote>" + "\n\n".join(details) + "</blockquote>\n\n"
        "💰 <b>Сколько рублей хотите обменять?</b>\n"
        "Напишите сумму числом, например: 15000"
    )
    if error:
        text = f"⚠️ {error}\n\n" + text
    return text


@router.callback_query(F.data == "client:new")
async def new_order_button(
    callback: CallbackQuery, state: FSMContext, settings: Settings, rates: RateService
) -> None:
    """Кнопка «🔁 Создать новую заявку» под закрытой заявкой."""
    await state.set_state(ClientCreateOrder.amount)
    await callback.message.answer(  # type: ignore[union-attr]
        _amount_prompt(settings, rates),
        parse_mode="HTML",
        reply_markup=client_back_kb(),
    )
    await callback.answer()


@router.callback_query(F.data == "client:back")
async def back_to_menu(
    callback: CallbackQuery, state: FSMContext, settings: Settings, rates: RateService
) -> None:
    # 1. Бот перестаёт ждать от клиента сумму
    await state.clear()
    # 2. Убираем кнопку из старого сообщения, чтобы её не нажали второй раз
    try:
        await callback.message.edit_reply_markup(reply_markup=None)  # type: ignore[union-attr]
    except Exception:
        pass
    # 3. Показываем главное меню (то же, что по /start)
    await callback.message.answer(  # type: ignore[union-attr]
        welcome_text(settings, callback.from_user.id, rates),
        reply_markup=client_main_kb(),
        parse_mode="HTML",
    )
    # 4. Сообщаем Telegram, что нажатие обработано (иначе на кнопке крутятся «часики»)
    await callback.answer()


@router.message(Command("cancel"), StateFilter(ClientUploadReceipt))
async def cancel_upload(message: Message, state: FSMContext, db: Database) -> None:
    """Отмена загрузки чека/видео → сразу «Мои заявки»."""
    await state.clear()
    if message.from_user is None:
        return
    text, markup = await _orders_page(db, message.from_user.id, 0)
    await message.answer(text, parse_mode="HTML", reply_markup=markup)


@router.message(Command("cancel"), StateFilter(ClientCreateOrder))
async def cancel_create(
    message: Message, state: FSMContext, settings: Settings, rates: RateService
) -> None:
    """Отмена создания заявки → главное меню (как кнопка «Назад»)."""
    await state.clear()
    await message.answer(
        welcome_text(settings, message.from_user.id if message.from_user else None, rates),
        reply_markup=client_main_kb(),
        parse_mode="HTML",
    )


@router.message(ClientCreateOrder.amount)
async def process_amount(
    message: Message, state: FSMContext, settings: Settings, rates: RateService
) -> None:
    amount = _parse_amount(message.text or "")
    error = ""
    if amount is None:
        error = "Не получилось распознать сумму. Напишите только число."
    elif amount < settings.min_amount_rub:
        error = f"Минимальная сумма — {fmt_rub(settings.min_amount_rub)} ₽."
    elif amount > settings.max_amount_rub:
        error = f"Максимальная сумма — {fmt_rub(settings.max_amount_rub)} ₽."
    if error:
        await message.answer(
            _amount_prompt(settings, rates, error),
            parse_mode="HTML",
            reply_markup=client_back_kb(),
        )
        return
    quote = rates.quote_for_amount(amount)
    usdt = amount / quote.suggested_rate
    await state.update_data(amount_rub=amount)
    await state.set_state(ClientCreateOrder.address)
    discount_note = ""
    if quote.amount_discount_rub > 0:
        discount_note = (
            f"\n🎁 Выгода от суммы: курс лучше на {quote.amount_discount_rub:g} ₽"
        )
    await message.answer(
        "🔄 <b>Ваш обмен</b>\n\n"
        f"📤 Отдаёте: <b>{fmt_rub(amount)} ₽</b>\n"
        f"📥 Получаете: <b>≈ {fmt_usdt(usdt)} USDT</b>\n"
        f"💱 Курс: <b>{quote.suggested_rate:.2f} ₽</b> за 1 USDT"
        f"{discount_note}\n\n"
        "Куда отправить USDT? Пришлите адрес кошелька (TRC-20)\n"
        "или нажмите «Указать позже».",
        parse_mode="HTML",
        reply_markup=client_skip_address_kb(),
    )


def _is_skip_address(text: str) -> bool:
    normalized = text.strip().lower().replace("ё", "е")
    return normalized in {
        "-",
        "—",
        "пропустить",
        "пропуск",
        "указать позже",
        "позже",
        "нет",
        "skip",
        "later",
    }


async def _finish_create_order(
    *,
    state: FSMContext,
    orders: OrderService,
    settings: Settings,
    bot: Bot,
    user_id: int,
    username: str | None,
    amount_rub: float,
    usdt_address: str,
    answer,
) -> None:
    try:
        order = await orders.create_order(
            client_tg_id=user_id,
            client_username=username,
            amount_rub=amount_rub,
            usdt_address=usdt_address,
        )
    except OrderError as exc:
        await answer(str(exc))
        return

    await state.clear()
    await answer(
        client_card(order),
        parse_mode="HTML",
        reply_markup=client_order_kb(order),
    )
    await _notify_staff_new_order(bot, settings, order)


@router.callback_query(F.data == "client:skip_address", StateFilter(ClientCreateOrder.address))
async def skip_address_callback(
    callback: CallbackQuery,
    state: FSMContext,
    orders: OrderService,
    settings: Settings,
    bot: Bot,
) -> None:
    data = await state.get_data()
    if "amount_rub" not in data:
        await callback.answer("Сначала введите сумму", show_alert=True)
        return
    user = callback.from_user
    await callback.answer()
    await _finish_create_order(
        state=state,
        orders=orders,
        settings=settings,
        bot=bot,
        user_id=user.id,
        username=user.username,
        amount_rub=float(data["amount_rub"]),
        usdt_address="",
        answer=callback.message.answer,  # type: ignore[union-attr]
    )


@router.message(ClientCreateOrder.address)
async def process_address(
    message: Message,
    state: FSMContext,
    orders: OrderService,
    settings: Settings,
    bot: Bot,
) -> None:
    raw = (message.text or "").strip()
    address = "" if _is_skip_address(raw) else raw
    data = await state.get_data()
    amount = float(data["amount_rub"])
    user = message.from_user
    if user is None:
        await message.answer("Не удалось определить пользователя.")
        return
    await _finish_create_order(
        state=state,
        orders=orders,
        settings=settings,
        bot=bot,
        user_id=user.id,
        username=user.username,
        amount_rub=amount,
        usdt_address=address,
        answer=message.answer,
    )


async def _notify_staff_new_order(bot: Bot, settings: Settings, order) -> None:
    from exchange.keyboards import support_order_kb

    if settings.staff_chat_id is not None:
        return  # есть рабочая группа — карточка придёт туда
    targets = set(settings.support_ids) | set(settings.admin_ids)
    text = "🆕 Новая заявка — нужны реквизиты\n\n" + staff_card(order)
    for tg_id in targets:
        try:
            await bot.send_message(
                tg_id,
                text,
                parse_mode="HTML",
                reply_markup=support_order_kb(order),
            )
        except Exception:
            logger.exception("Failed to notify staff %s", tg_id)


# Сколько закрытых заявок на одной странице «Истории»
ORDERS_PAGE_SIZE = 6
ACTIVE_STATUSES = frozenset(OrderStatus) - CLOSED_STATUSES


async def _orders_page(
    db: Database, client_tg_id: int, page: int
) -> tuple[str, InlineKeyboardMarkup | None]:
    """
    Текст и кнопки «Мои заявки»: заявки в работе — всегда сверху,
    история листается страницами (page с 0, выход за край прижимаем).
    """
    active = await db.list_client_orders(client_tg_id, statuses=ACTIVE_STATUSES)
    total = await db.count_client_orders(client_tg_id, statuses=CLOSED_STATUSES)
    if not active and total == 0:
        return "Заявок пока нет. Нажмите «Обменять RUB → USDT».", None
    pages = max(1, (total + ORDERS_PAGE_SIZE - 1) // ORDERS_PAGE_SIZE)
    page = max(0, min(page, pages - 1))
    history = await db.list_client_orders(
        client_tg_id,
        statuses=CLOSED_STATUSES,
        limit=ORDERS_PAGE_SIZE,
        offset=page * ORDERS_PAGE_SIZE,
    )
    return (
        client_orders_list(active, history),
        client_orders_list_kb(active, history, page=page, pages=pages),
    )


async def _show_in_place(
    callback: CallbackQuery, text: str, markup: InlineKeyboardMarkup | None
) -> None:
    """Показать экран в том же сообщении; если его нельзя изменить — прислать новое."""
    try:
        await callback.message.edit_text(  # type: ignore[union-attr]
            text, parse_mode="HTML", reply_markup=markup
        )
    except TelegramBadRequest as exc:
        if "message is not modified" in str(exc):
            return
        await callback.message.answer(  # type: ignore[union-attr]
            text, parse_mode="HTML", reply_markup=markup
        )


def _back_page(callback: CallbackQuery) -> int | None:
    """Если карточка открыта из списка — номер страницы для кнопки «К списку»."""
    markup = getattr(callback.message, "reply_markup", None)
    for row in getattr(markup, "inline_keyboard", None) or []:
        for button in row:
            data = button.callback_data or ""
            if data.startswith("client:orders:"):
                try:
                    return int(data.split(":")[-1])
                except ValueError:
                    return 0
    return None


@router.callback_query(F.data.startswith("client:orders:"))
async def my_orders_page(callback: CallbackQuery, state: FSMContext, db: Database) -> None:
    # «« К моим заявкам» с шага загрузки чека/видео — бросаем загрузку
    if await state.get_state() in {
        ClientUploadReceipt.waiting_file.state,
        ClientUploadReceipt.waiting_video.state,
    }:
        await state.clear()
    try:
        page = int(callback.data.split(":")[-1])  # type: ignore[union-attr]
    except ValueError:
        page = 0
    text, markup = await _orders_page(db, callback.from_user.id, page)
    await _show_in_place(callback, text, markup)
    await callback.answer()


@router.callback_query(F.data.startswith("client:open:"))
async def my_orders_open(callback: CallbackQuery, db: Database) -> None:
    _, _, order_id, page = callback.data.split(":")  # type: ignore[union-attr]
    order = await db.get_order_by_id(int(order_id))
    if order is None or callback.from_user.id != order.client_tg_id:
        await callback.answer("Заявка не найдена", show_alert=True)
        return
    await _show_in_place(
        callback,
        client_card(order),
        client_order_kb(order, back_page=int(page)),
    )
    await callback.answer()


@router.callback_query(F.data == "client:noop")
async def client_noop(callback: CallbackQuery) -> None:
    await callback.answer()


@router.callback_query(F.data.startswith("client:status:"))
async def client_status(callback: CallbackQuery, db: Database) -> None:
    order_id = int(callback.data.split(":")[-1])  # type: ignore[union-attr]
    order = await db.get_order_by_id(order_id)
    if order is None or callback.from_user.id != order.client_tg_id:
        await callback.answer("Заявка не найдена", show_alert=True)
        return
    # Обновляем это же сообщение, а не шлём новое
    try:
        await callback.message.edit_text(  # type: ignore[union-attr]
            client_card(order),
            parse_mode="HTML",
            reply_markup=client_order_kb(order, back_page=_back_page(callback)),
        )
    except TelegramBadRequest as exc:
        if "message is not modified" in str(exc):
            await callback.answer("Статус не изменился")
            return
        # Старое сообщение нельзя отредактировать — присылаем новое
        await callback.message.answer(  # type: ignore[union-attr]
            client_card(order),
            parse_mode="HTML",
            reply_markup=client_order_kb(order),
        )
    await callback.answer("Обновлено")


CANCEL_QUESTION = (
    "\n\n❓ <b>Точно отменить заявку?</b>\n"
    "Отменённую заявку вернуть нельзя — для обмена придётся создать новую."
)


async def _own_order(callback: CallbackQuery, db: Database, order_id: str):
    """Заявка этого клиента или None (тогда уже ответили «не найдена»)."""
    order = await db.get_order_by_id(int(order_id))
    if order is None or callback.from_user.id != order.client_tg_id:
        await callback.answer("Заявка не найдена", show_alert=True)
        return None
    return order


def _page_arg(value: str) -> int | None:
    return None if value == "-" else int(value)


@router.callback_query(F.data.startswith("client:cancel:"))
async def client_cancel(callback: CallbackQuery, db: Database) -> None:
    """Шаг 1: не отменяем сразу, а спрашиваем подтверждение в этом же сообщении."""
    order = await _own_order(callback, db, callback.data.split(":")[-1])  # type: ignore[union-attr]
    if order is None:
        return
    await _show_in_place(
        callback,
        client_card(order) + CANCEL_QUESTION,
        client_cancel_confirm_kb(order, back_page=_back_page(callback)),
    )
    await callback.answer()


@router.callback_query(F.data.startswith("client:cancelno:"))
async def client_cancel_no(callback: CallbackQuery, db: Database) -> None:
    """Передумал — возвращаем обычную карточку."""
    _, _, order_id, page = callback.data.split(":")  # type: ignore[union-attr]
    order = await _own_order(callback, db, order_id)
    if order is None:
        return
    await _show_in_place(
        callback,
        client_card(order),
        client_order_kb(order, back_page=_page_arg(page)),
    )
    await callback.answer("Заявка остаётся в работе")


@router.callback_query(F.data.startswith("client:cancelyes:"))
async def client_cancel_yes(
    callback: CallbackQuery, orders: OrderService, db: Database
) -> None:
    """Шаг 2: подтвердил — отменяем."""
    _, _, order_id, page = callback.data.split(":")  # type: ignore[union-attr]
    order = await _own_order(callback, db, order_id)
    if order is None:
        return
    try:
        order = await orders.cancel(
            order, reason="Отменена клиентом", by_tg_id=callback.from_user.id
        )
    except OrderError as exc:
        # Например, статус успел смениться — показываем актуальную карточку
        await _show_in_place(
            callback,
            client_card(order),
            client_order_kb(order, back_page=_page_arg(page)),
        )
        await callback.answer(str(exc), show_alert=True)
        return
    await callback.message.answer(  # type: ignore[union-attr]
        client_card(order),
        parse_mode="HTML",
        reply_markup=client_order_kb(order, back_page=_page_arg(page)),
    )
    await callback.answer("Отменено")


PDF_HINT = (
    "Скачать его можно в приложении банка: откройте перевод → "
    "«Поделиться» или «Скачать чек»."
)


def _video_required(order) -> bool:
    """Доверенным клиентам видео перевода не нужно (флаг в заявке)."""
    return (order.extra or {}).get("video_required", True) is not False


def _is_pdf(document) -> bool:
    mime = (document.mime_type or "").lower()
    name = (document.file_name or "").lower()
    return mime == "application/pdf" or name.endswith(".pdf")


def _video_from_message(message: Message) -> tuple[str, str] | None:
    """(file_id, вид) видео из сообщения или None."""
    if message.video:
        return message.video.file_id, "video"
    if message.video_note:
        return message.video_note.file_id, "video_note"
    doc = message.document
    if doc and (doc.mime_type or "").lower().startswith("video/"):
        return doc.file_id, "document"
    return None


@router.callback_query(F.data.startswith("client:upload:"))
async def client_upload_start(
    callback: CallbackQuery, state: FSMContext, db: Database
) -> None:
    order_id = int(callback.data.split(":")[-1])  # type: ignore[union-attr]
    order = await db.get_order_by_id(order_id)
    if order is None or callback.from_user.id != order.client_tg_id:
        await callback.answer("Заявка не найдена", show_alert=True)
        return
    if order.status not in {
        OrderStatus.AWAITING_PAYMENT,
        OrderStatus.RECEIPT_REJECTED,
    }:
        await callback.answer("Сейчас чек загрузить нельзя", show_alert=True)
        return
    await state.set_state(ClientUploadReceipt.waiting_file)
    await state.update_data(upload_order_id=order.id)
    text = (
        f"📄 <b>{order.public_id}</b> · {fmt_rub(order.amount_rub)} ₽\n"
        "Шаг 1 из 2 — пришлите <b>чек в формате PDF</b>.\n"
        + PDF_HINT
        + "\n\nПосле чека попросим видео перевода."
    )
    await callback.message.answer(  # type: ignore[union-attr]
        text, parse_mode="HTML", reply_markup=upload_back_kb()
    )
    await callback.answer()


@router.message(ClientUploadReceipt.waiting_file, F.document)
async def client_upload_file(
    message: Message,
    state: FSMContext,
    orders: OrderService,
    db: Database,
    bot: Bot,
    settings: Settings,
) -> None:
    data = await state.get_data()
    order = await db.get_order_by_id(int(data["upload_order_id"]))
    if order is None or message.from_user is None or message.from_user.id != order.client_tg_id:
        await state.clear()
        await message.answer("Заявка не найдена.")
        return
    doc = message.document
    if doc is None or not _is_pdf(doc):
        await client_upload_wrong(message)
        return

    pdf = {
        "pdf_file_id": doc.file_id,
        "pdf_file_unique_id": doc.file_unique_id,
        "pdf_filename": doc.file_name or "receipt.pdf",
        "pdf_mime": doc.mime_type or "application/pdf",
    }
    # Чек запомнили, теперь просим видео перевода (кнопка «Нет видео» — если его нет)
    await state.update_data(**pdf)
    await state.set_state(ClientUploadReceipt.waiting_video)
    await message.answer(
        "✅ Чек получен.\n\n"
        "🎥 Шаг 2 из 2 — <b>видео перевода</b>.\n"
        "Пришлите запись экрана, на которой видно весь перевод: вход "
        "в приложение банка, ввод реквизитов и экран успешной оплаты.\n\n"
        "Это помогает нам быстрее подтвердить оплату и защищает от ошибок "
        "и мошенничества.",
        parse_mode="HTML",
        reply_markup=no_video_kb(),
    )


@router.callback_query(ClientUploadReceipt.waiting_video, F.data == "client:novideo")
async def client_no_video(
    callback: CallbackQuery,
    state: FSMContext,
    orders: OrderService,
    db: Database,
    bot: Bot,
    settings: Settings,
    panel: StaffPanel,
) -> None:
    """
    Клиент не может прислать видео.
    Доверенный — заявка идёт дальше по одному PDF-чеку.
    Остальные — направляем в личку саппорта, заявка ждёт видео или решения оператора.
    """
    data = await state.get_data()
    order = await db.get_order_by_id(int(data["upload_order_id"]))
    if order is None or callback.from_user.id != order.client_tg_id:
        await state.clear()
        await callback.answer("Заявка не найдена", show_alert=True)
        return
    await callback.answer()
    if not _video_required(order):
        pdf = {k: data[k] for k in ("pdf_file_id", "pdf_file_unique_id", "pdf_filename", "pdf_mime")}
        await _submit_receipt(
            message=callback.message,  # type: ignore[arg-type]
            state=state, orders=orders, bot=bot, settings=settings,
            order=order, pdf=pdf, video=None,
        )
        return

    # Не доверенный: пометка для сотрудников + отправляем к оператору
    extra = dict(order.extra or {})
    extra["no_video"] = True
    order = await db.update_fields(order.id, extra=extra)
    await panel.sync(order)
    contact = settings.support_contact
    who = f"оператору @{contact}" if contact else "в поддержку"
    await callback.message.answer(  # type: ignore[union-attr]
        "Без видео перевода мы не можем подтвердить оплату автоматически.\n\n"
        f"Напишите, пожалуйста, {who} и укажите номер заявки "
        f"<b>{order.public_id}</b> — оператор поможет.\n\n"
        "Если видео всё-таки есть, просто пришлите его сюда.",
        parse_mode="HTML",
        reply_markup=support_contact_kb(contact),
    )


@router.message(ClientUploadReceipt.waiting_video)
async def client_upload_video(
    message: Message,
    state: FSMContext,
    orders: OrderService,
    db: Database,
    bot: Bot,
    settings: Settings,
) -> None:
    video = _video_from_message(message)
    if video is None:
        await message.answer(
            "Пришлите, пожалуйста, <b>видео перевода</b> — запись экрана "
            "из приложения банка.",
            parse_mode="HTML",
            reply_markup=no_video_kb(),
        )
        return
    data = await state.get_data()
    order = await db.get_order_by_id(int(data["upload_order_id"]))
    if order is None or message.from_user is None or message.from_user.id != order.client_tg_id:
        await state.clear()
        await message.answer("Заявка не найдена.")
        return
    pdf = {k: data[k] for k in ("pdf_file_id", "pdf_file_unique_id", "pdf_filename", "pdf_mime")}
    await _submit_receipt(
        message=message, state=state, orders=orders, bot=bot, settings=settings,
        order=order, pdf=pdf, video=video,
    )


async def _submit_receipt(
    *,
    message: Message,
    state: FSMContext,
    orders: OrderService,
    bot: Bot,
    settings: Settings,
    order,
    pdf: dict,
    video: tuple[str, str] | None,
) -> None:
    """Скачать PDF, отправить на автопроверку, показать клиенту результат."""
    from io import BytesIO

    buffer = await bot.download(pdf["pdf_file_id"])
    if buffer is None:
        await message.answer("Не удалось скачать файл из Telegram. Пришлите чек ещё раз.")
        return
    if isinstance(buffer, BytesIO):
        file_bytes = buffer.getvalue()
    else:
        file_bytes = buffer.read() if hasattr(buffer, "read") else bytes(buffer)

    wait_msg = await message.answer("Чек получен, запускаю автопроверку…")
    try:
        order, result = await orders.submit_receipt(
            order,
            file_id=pdf["pdf_file_id"],
            file_unique_id=pdf["pdf_file_unique_id"],
            file_bytes=file_bytes,
            filename=pdf["pdf_filename"],
            mime_type=pdf["pdf_mime"],
            video_file_id=video[0] if video else None,
            video_kind=video[1] if video else None,
        )
    except OrderError as exc:
        await message.answer(str(exc))
        return
    finally:
        # Промежуточное сообщение заменяется результатом
        try:
            await wait_msg.delete()
        except Exception:
            pass

    await state.clear()

    # Статус и причина (если чек не прошёл) уже есть в карточке
    await message.answer(
        client_card(order), parse_mode="HTML", reply_markup=client_order_kb(order)
    )
    await _notify_staff_receipt(bot, settings, order, result.ok, result.message)


async def _notify_staff_receipt(
    bot: Bot, settings: Settings, order, ok: bool, message: str
) -> None:
    if settings.staff_chat_id is not None:
        return  # есть рабочая группа — карточка там «всплывёт» с уведомлением
    mark = "✅" if ok else "⚠️"
    text = (
        f"{mark} Чек по {order.public_id}\n"
        f"Автопроверка: {'passed' if ok else 'failed'}\n"
        f"{message}\n\n"
        + staff_card(order)
    )
    for tg_id in set(settings.support_ids) | set(settings.admin_ids):
        try:
            await bot.send_message(tg_id, text, parse_mode="HTML")
        except Exception:
            logger.exception("notify receipt failed for %s", tg_id)


@router.message(ClientUploadReceipt.waiting_file)
async def client_upload_wrong(message: Message) -> None:
    await message.answer(
        "Принимаем только <b>чек в формате PDF</b>. " + PDF_HINT
        + " Пришлите его сюда файлом.",
        parse_mode="HTML",
        reply_markup=upload_back_kb(),
    )
