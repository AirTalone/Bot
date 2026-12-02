"""
Панель сотрудников в рабочей группе Telegram (STAFF_CHAT_ID).

- Каждая заявка — одна карточка в группе. При изменении заявки карточка
  редактируется на месте.
- Когда заявка требует действия (новая, пришёл чек, нужна выплата, спор),
  старая карточка удаляется и присылается заново внизу — чтобы сотрудники
  получили уведомление (правка сообщения уведомлений не даёт).
- Кнопка «Взять» закрепляет заявку за сотрудником; остальные не могут по ней
  действовать (админ — может всегда).
- Ввод текста (реквизиты, причины, TxID) идёт в личке сотрудника с ботом,
  чтобы не засорять группу.

Режим тем (группа — форум, в настройках группы включены «Темы»):
STAFF_TOPIC_MODE=client (по умолчанию) — тема на клиента, см. client_topics.py:
  все заявки клиента и переписка с ним в одной теме, значок — статус текущей заявки.
STAFF_TOPIC_MODE=order — тема на заявку:
- Каждая заявка — своя тема «🆕 EX-XXXXXX · 25 000 ₽». Значок в названии
  меняется по статусу; закрытые заявки — тема закрывается.
- В теме: карточка с кнопками (закреплена, правится на месте), PDF-чек
  (переименован в EX-XXXXXX_25000.pdf) и видео перевода — сразу, как пришли,
  и история: смена статуса, кто взял / отпустил заявку.
- Новые сообщения в теме дают уведомление, поэтому карточку не «всплываем».
Режим включается сам, если группа — форум (проверяется при первом обращении).
"""

from __future__ import annotations

import asyncio
import logging
from collections import defaultdict
from datetime import datetime
from html import escape

from aiogram import Bot
from aiogram.exceptions import TelegramBadRequest, TelegramForbiddenError
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State
from aiogram.fsm.storage.base import StorageKey
from aiogram.types import BufferedInputFile, CallbackQuery, User

from exchange.client_card import MOSCOW_TZ, fmt_rub, fmt_rub_plain
from exchange.client_topics import NO_ORDER_ICON, ClientTopics
from exchange.config import Settings
from exchange.db import Database
from exchange.keyboards import staff_card_kb
from exchange.models import Order, utcnow
from exchange.staff_card import _check_problems, staff_card
from exchange.tron import txid_link
from exchange.statuses import OrderStatus

logger = logging.getLogger(__name__)

# ----- Режим тем -----

# Значок в названии темы по статусу заявки
TOPIC_ICONS: dict[OrderStatus, str] = {
    OrderStatus.AWAITING_REQUISITES: "🆕",
    OrderStatus.AWAITING_PAYMENT: "💳",
    OrderStatus.CHECKING_RECEIPT: "🔎",
    OrderStatus.RECEIPT_REJECTED: "⚠️",
    OrderStatus.AWAITING_SUPPORT_REVIEW: "🔔",
    OrderStatus.AWAITING_PAYOUT: "💸",
    OrderStatus.COMPLETED: "✅",
    OrderStatus.CANCELLED: "❌",
    OrderStatus.EXPIRED: "⌛",
    OrderStatus.PAYMENT_TIMEOUT: "⌛",
    OrderStatus.DISPUTED: "⚖️",
}

# Запись в истории темы при смене статуса
STATUS_EVENTS: dict[OrderStatus, str] = {
    OrderStatus.AWAITING_REQUISITES: "🆕 Нужны реквизиты",
    OrderStatus.AWAITING_PAYMENT: "💳 Реквизиты выданы клиенту — ждём оплату",
    OrderStatus.CHECKING_RECEIPT: "🔎 Клиент прислал чек — идёт автопроверка",
    OrderStatus.RECEIPT_REJECTED: "⚠️ Чек не прошёл автопроверку — проверьте вручную",
    OrderStatus.AWAITING_SUPPORT_REVIEW: "🔔 <b>Проверьте оплату</b>",
    OrderStatus.AWAITING_PAYOUT: "💸 <b>Оплата подтверждена — нужна выплата USDT</b>",
    OrderStatus.COMPLETED: "✅ USDT выплачены — заявка закрыта",
    OrderStatus.CANCELLED: "❌ Заявка отменена",
    OrderStatus.EXPIRED: "⌛ Время оплаты истекло",
    OrderStatus.PAYMENT_TIMEOUT: "⌛ <b>Время оплаты вышло</b> — продлите или отмените (кнопки в карточке)",
    OrderStatus.DISPUTED: "⚖️ <b>Заявка в споре</b>",
}

TOPIC_CLOSED_STATUSES = frozenset(
    {OrderStatus.COMPLETED, OrderStatus.CANCELLED, OrderStatus.EXPIRED}
)


def topic_title(order: Order) -> str:
    """«🆕 EX-UXFB39 · 25 000 ₽» (Telegram: до 128 символов)."""
    icon = TOPIC_ICONS.get(order.status, "•")
    return f"{icon} {order.public_id} · {fmt_rub(order.amount_rub)} ₽"[:128]


def rate_pause_alert(order: Order) -> str:
    """Заявка пришла, пока авто-курс на паузе: что происходит и какой курс ставить."""
    extra = order.extra or {}

    def num(key):
        try:
            return float(extra[key])
        except (KeyError, TypeError, ValueError):
            return None

    cc, rp = num("cryptocards"), num("rapira")
    ceiling, floor = num("rate_ceiling"), num("rate_floor")
    lines = [
        f"⏸ <b>{order.public_id}: курс нужно поставить вручную</b>",
        "Авто-курс на паузе: CC слишком высоко относительно рынка.",
    ]
    if cc is not None and rp is not None:
        lines.append(f"CC {cc:.2f} · Rapira {rp:.2f} · сумма {fmt_rub(order.amount_rub)} ₽")
    hints = []
    if ceiling is not None:
        hints.append(f"не дороже рынка — до <b>{ceiling:.2f}</b>")
    if floor is not None:
        hints.append(f"для минимальной прибыли — от <b>{floor:.2f}</b>")
    if hints:
        lines.append("Ориентиры: " + " · ".join(hints))
    lines.append("Поставьте курс кнопкой «📈 Поставить курс» в карточке ниже — клиент его увидит.")
    return "\n".join(lines)


def receipt_filename(order: Order) -> str:
    """Имя PDF в теме: EX-UXFB39_25000.pdf — сразу видно заявку и сумму."""
    return f"{order.public_id}_{fmt_rub_plain(order.amount_rub)}.pdf"


def status_event_text(order: Order, now: datetime | None = None) -> str:
    when = (now or utcnow()).astimezone(MOSCOW_TZ).strftime("%H:%M")
    text = f"<i>{when}</i> · " + STATUS_EVENTS.get(order.status, order.status_label)
    details = ""
    if order.status == OrderStatus.CANCELLED and order.cancel_reason:
        details = f"Причина: {escape(order.cancel_reason)}"
    elif order.status == OrderStatus.DISPUTED and order.support_note:
        details = f"Причина: {escape(order.support_note)}"
    elif order.status == OrderStatus.RECEIPT_REJECTED and order.receipt_check_message:
        details = escape(" · ".join(_check_problems(order.receipt_check_message)))
    elif order.status == OrderStatus.COMPLETED and order.payout_txid:
        details = f"🔗 Перевод: {txid_link(order.payout_txid)}"
    return f"{text}\n{details}" if details else text


class _TopicUnavailable(Exception):
    """Тему создать не получилось — карточка пойдёт в общий чат по-старому."""

# На этих статусах карточка «всплывает» вниз с уведомлением
ATTENTION_STATUSES = frozenset(
    {
        OrderStatus.AWAITING_REQUISITES,
        OrderStatus.PAYMENT_TIMEOUT,
        OrderStatus.AWAITING_SUPPORT_REVIEW,
        OrderStatus.RECEIPT_REJECTED,
        OrderStatus.AWAITING_PAYOUT,
        OrderStatus.DISPUTED,
    }
)

def display_name(user: User) -> str:
    if user.username:
        return f"@{user.username}"
    return user.full_name or str(user.id)


def staff_card_text(order: Order, owner: tuple[int, str] | None) -> str:
    return staff_card(order, owner=owner, show_owner=True)


class StaffPanel:
    def __init__(self, bot: Bot, settings: Settings, db: Database) -> None:
        self.bot = bot
        self.settings = settings
        self.db = db
        self._forum: bool | None = None
        # Одна синхронизация заявки за раз — иначе чек/видео выложатся дважды
        self._locks: defaultdict[int, asyncio.Lock] = defaultdict(asyncio.Lock)
        # Режим «тема на клиента»: переписка + все заявки клиента в одной теме
        self.clients = ClientTopics(bot, settings, db, is_forum=self.topics_enabled)

    @property
    def enabled(self) -> bool:
        return self.settings.staff_chat_id is not None

    @property
    def chat_id(self) -> int:
        return int(self.settings.staff_chat_id)  # type: ignore[arg-type]

    async def topics_enabled(self) -> bool:
        """Группа — форум (включены «Темы»)? Ответ запоминаем."""
        if not self.enabled:
            return False
        if self._forum is None:
            try:
                chat = await self.bot.get_chat(self.chat_id)
            except Exception:
                logger.warning("Не удалось узнать, включены ли темы в группе", exc_info=True)
                return False  # не запоминаем — спросим в следующий раз
            self._forum = bool(getattr(chat, "is_forum", False))
        return self._forum

    async def sync(self, order: Order, *, bump: bool = False) -> None:
        """
        Создать / обновить карточку (или тему) заявки в группе.
        bump=True — в теме клиента перенести карточку с кнопками вниз (после ввода в теме).
        """
        if not self.enabled:
            return
        async with self._locks[order.id]:
            if await self.topics_enabled():
                try:
                    if self.settings.staff_topic_mode == "client":
                        await self._sync_client_topic(order, force_bump=bump)
                    else:
                        await self._sync_topic(order)
                    return
                except _TopicUnavailable:
                    logger.exception(
                        "Тема для %s не создалась — карточка в общий чат. "
                        "Дайте боту право «Управление темами».",
                        order.public_id,
                    )
            await self._sync_card(order)

    # ----- Режим «тема на клиента» -----

    async def _sync_client_topic(self, order: Order, *, force_bump: bool = False) -> None:
        """
        Заявка в теме клиента: закреплённая карточка с кнопками (правится на месте),
        история статусов, кто взял, чек и видео. Значок в названии темы — статус.
        """
        chat_id = self.chat_id
        topic = await self.clients.ensure(order.client_tg_id, username=order.client_username)
        if topic is None:
            raise _TopicUnavailable
        thread = int(topic["thread_id"])
        tag = f"<b>{order.public_id}</b>"

        owner = await self.db.get_owner(order.id)
        text = staff_card_text(order, owner)
        kb = staff_card_kb(order, owner_id=owner[0] if owner else None)
        card = await self.db.get_staff_card(order.id)
        post = await self.db.get_client_order_post(order.id)

        first_time_here = (
            post is None or post["chat_id"] != chat_id or post["thread_id"] != thread
        )
        if first_time_here:
            # Заявка впервые в этой теме: старую тему заявки закрываем,
            # старую карточку в общем чате убираем
            await self._retire_order_topic(order, card)
            card = None
            post = await self.db.save_client_order_post(
                order.id, chat_id=chat_id, thread_id=thread
            )
            await self.clients.log_event(
                order.client_tg_id,
                f"{order.public_id}: заявка на {fmt_rub(order.amount_rub)} ₽ — "
                f"{order.status_label}",
            )
            if (order.extra or {}).get("rate_pending"):
                alert = rate_pause_alert(order)
                await self._post(chat_id, thread, alert)
                await self.clients.log_event(order.client_tg_id, alert)

        # 1. Карточка. Нужно действие сотрудника (чек пришёл, выплата…) — карточку
        # с кнопками переносим вниз, под событие и чек (шаг 4); иначе правим на месте
        status_changed = card is not None and card[2] != order.status.value
        bump = card is not None and (
            force_bump or (status_changed and order.status in ATTENTION_STATUSES)
        )
        if not bump:
            await self._topic_card(order, chat_id, thread, text, kb, card)

        # 2. История
        if status_changed:
            event = status_event_text(order).replace(" · ", f" · {tag} · ", 1)
            await self._post(chat_id, thread, event)
            await self.clients.log_event(order.client_tg_id, event)
        owner_id = owner[0] if owner else None
        if post["owner_id"] != owner_id:
            if owner is not None:
                line = f"🙋 {tag}: заявку взял {escape(owner[1])}"
            else:
                line = f"↩️ {tag}: заявку отпустили — она свободна"
            await self._post(chat_id, thread, line)
            await self.clients.log_event(order.client_tg_id, line)
            await self.db.update_client_order_post(order.id, owner_id=owner_id)

        # 3. Чек и видео
        receipt_key = order.receipt_file_unique_id or order.receipt_file_id
        if order.receipt_file_id and post["receipt_posted"] != receipt_key:
            await self._post_receipt(order, chat_id, thread)
            await self.db.update_client_order_post(order.id, receipt_posted=receipt_key)
        video_id = (order.extra or {}).get("payment_video_file_id")
        if video_id and post["video_posted"] != video_id:
            await self._post_video(order, chat_id, thread, video_id)
            await self.db.update_client_order_post(order.id, video_posted=video_id)

        # 4. Карточка вниз: старую удаляем (закреп снимается сам), новую — последней
        if bump:
            if card is not None and card[0] == chat_id:
                await self._delete(card[0], card[1])
            await self._topic_card(order, chat_id, thread, text, kb, None)

        # 5. Значок статуса в названии темы; закрытая заявка — карточку открепить
        # Значок темы: статус активной заявки клиента; нет активной — итог последней
        # (❌ отменена, ✅ завершена, ⌛ истекла), чтобы в списке тем было видно, чем кончилось
        closed = order.status in TOPIC_CLOSED_STATUSES
        if closed:
            active = await self.db.active_client_order(order.client_tg_id)
            shown = active if active is not None and active.id != order.id else order
        else:
            shown = order
        icon = TOPIC_ICONS.get(shown.status, NO_ORDER_ICON)
        await self.clients.set_icon(order.client_tg_id, icon)
        if closed and status_changed:
            saved = await self.db.get_staff_card(order.id)
            if saved is not None:
                await self._safe(
                    self.bot.unpin_chat_message(chat_id, message_id=saved[1]),
                    "unpin card",
                )

    async def _retire_order_topic(self, order: Order, card) -> None:
        """Переход на темы клиентов: старая тема заявки закрывается с пометкой."""
        old = await self.db.get_staff_topic(order.id)
        if old is not None:
            if not old["closed"] and old["chat_id"] == self.chat_id:
                thread = int(old["thread_id"])
                await self._post(
                    self.chat_id, thread,
                    "➡️ Заявка перенесена в тему клиента — дальше работа там.",
                )
                await self._safe(
                    self.bot.close_forum_topic(self.chat_id, thread), "close old topic"
                )
                await self.db.update_staff_topic(order.id, closed=1)
        elif card is not None:
            # Карточка из режима без тем — в общем чате
            await self._delete(card[0], card[1])

    # ----- Режим «тема на заявку» -----

    async def _sync_topic(self, order: Order) -> None:
        chat_id = self.chat_id
        owner = await self.db.get_owner(order.id)
        text = staff_card_text(order, owner)
        kb = staff_card_kb(order, owner_id=owner[0] if owner else None)
        card = await self.db.get_staff_card(order.id)
        topic = await self.db.get_staff_topic(order.id)
        if topic is not None and topic["chat_id"] != chat_id:
            topic = None  # группу сменили — заводим тему заново

        if topic is None:
            title = topic_title(order)
            try:
                created = await self.bot.create_forum_topic(chat_id, name=title)
            except Exception as exc:
                raise _TopicUnavailable from exc
            topic = await self.db.create_staff_topic(
                order.id, chat_id=chat_id,
                thread_id=created.message_thread_id, title=title,
            )
            if card is not None:
                # Старая карточка в общем чате (до включения тем) больше не нужна
                await self._delete(card[0], card[1])
                card = None
        thread = int(topic["thread_id"])

        closed = order.status in TOPIC_CLOSED_STATUSES
        if topic["closed"] and not closed:
            await self._safe(self.bot.reopen_forum_topic(chat_id, thread), "reopen topic")
            await self.db.update_staff_topic(order.id, closed=0)

        # 1. Карточка: закреплена в теме, правится на месте
        status_changed = card is not None and card[2] != order.status.value
        await self._topic_card(order, chat_id, thread, text, kb, card)

        # 2. История: смена статуса и того, кто ведёт заявку
        if status_changed:
            await self._post(chat_id, thread, status_event_text(order))
        owner_id = owner[0] if owner else None
        if topic["owner_id"] != owner_id:
            if owner is not None:
                await self._post(chat_id, thread, f"🙋 Заявку взял {escape(owner[1])}")
            else:
                await self._post(chat_id, thread, "↩️ Заявку отпустили — она свободна")
            await self.db.update_staff_topic(order.id, owner_id=owner_id)

        # 3. Чек и видео — сразу, как только клиент их прислал
        receipt_key = order.receipt_file_unique_id or order.receipt_file_id
        if order.receipt_file_id and topic["receipt_posted"] != receipt_key:
            await self._post_receipt(order, chat_id, thread)
            await self.db.update_staff_topic(order.id, receipt_posted=receipt_key)
        video_id = (order.extra or {}).get("payment_video_file_id")
        if video_id and topic["video_posted"] != video_id:
            await self._post_video(order, chat_id, thread, video_id)
            await self.db.update_staff_topic(order.id, video_posted=video_id)

        # 4. Название темы со значком статуса; закрытая заявка — тема закрыта
        title = topic_title(order)
        if title != topic["title"]:
            ok = await self._safe(
                self.bot.edit_forum_topic(chat_id, thread, name=title), "rename topic"
            )
            if ok:
                await self.db.update_staff_topic(order.id, title=title)
        if closed and not topic["closed"]:
            await self._safe(self.bot.close_forum_topic(chat_id, thread), "close topic")
            await self.db.update_staff_topic(order.id, closed=1)

    async def _topic_card(self, order, chat_id, thread, text, kb, card) -> None:
        if card is not None and card[0] == chat_id:
            try:
                await self.bot.edit_message_text(
                    text, chat_id=chat_id, message_id=card[1],
                    parse_mode="HTML", reply_markup=kb,
                )
                if card[2] != order.status.value:
                    await self.db.set_staff_card(
                        order.id, chat_id=chat_id, message_id=card[1],
                        status=order.status.value,
                    )
                return
            except TelegramBadRequest as exc:
                if "message is not modified" in str(exc):
                    return
                logger.warning("topic card edit failed for %s: %s", order.public_id, exc)
        try:
            msg = await self.bot.send_message(
                chat_id, text, parse_mode="HTML", reply_markup=kb,
                message_thread_id=thread,
            )
        except Exception:
            logger.exception("topic card send failed for %s", order.public_id)
            return
        await self.db.set_staff_card(
            order.id, chat_id=chat_id, message_id=msg.message_id,
            status=order.status.value,
        )
        await self._safe(
            self.bot.pin_chat_message(
                chat_id, msg.message_id, disable_notification=True
            ),
            "pin card",
        )

    async def _post_receipt(
        self, order: Order, chat_id: int, thread: int,
        *, file_id: str | None = None, caption: str | None = None,
    ) -> None:
        """PDF-чек в тему, переименованный в EX-XXXXXX_25000.pdf."""
        caption = caption or f"📄 Чек {order.public_id} · {fmt_rub(order.amount_rub)} ₽"
        file_id = file_id or order.receipt_file_id
        try:
            buffer = await self.bot.download(file_id)
            data = buffer.getvalue() if buffer is not None else b""
            if data.startswith(b"%PDF"):
                await self.bot.send_document(
                    chat_id,
                    BufferedInputFile(data, filename=receipt_filename(order)),
                    caption=caption,
                    message_thread_id=thread,
                )
                return
        except Exception:
            logger.warning("receipt re-upload failed for %s", order.public_id, exc_info=True)
        # Не PDF (старое фото) или скачать не вышло — шлём как есть
        try:
            await self.bot.send_document(
                chat_id, file_id, caption=caption, message_thread_id=thread
            )
        except TelegramBadRequest:
            await self._safe(
                self.bot.send_photo(
                    chat_id, file_id, caption=caption, message_thread_id=thread
                ),
                "send receipt photo",
            )

    async def _post_video(
        self, order: Order, chat_id: int, thread: int, file_id: str
    ) -> None:
        kind = (order.extra or {}).get("payment_video_kind") or "video"
        caption = f"🎥 Видео перевода {order.public_id}"
        if kind == "video_note":
            call = self.bot.send_video_note(chat_id, file_id, message_thread_id=thread)
        elif kind == "document":
            call = self.bot.send_document(
                chat_id, file_id, caption=caption, message_thread_id=thread
            )
        else:
            call = self.bot.send_video(
                chat_id, file_id, caption=caption, message_thread_id=thread
            )
        await self._safe(call, "send video")

    async def no_video_notice(self, order: Order) -> None:
        """
        Клиент нажал «🚫 Нет видео»: в теме клиента — строка-событие и сам PDF-чек
        (ещё не проверенный), карточка с кнопками «Принять без видео (разово)» /
        «Сделать доверенным» переезжает вниз. Без тем — просто обновляем карточку.
        """
        if not self.enabled:
            return
        line = (
            f"🚫 <b>{order.public_id}</b>: клиент нажал «Нет видео» — PDF-чек сохранён, "
            "ждёт решения.\nВ карточке ниже: «✅ Принять без видео (разово)» "
            "или «⭐ Сделать доверенным»."
        )
        if self.settings.staff_topic_mode != "client" or not await self.topics_enabled():
            await self.sync(order)
            return
        await self.clients.log_event(order.client_tg_id, line)
        topic = await self.clients.ensure(order.client_tg_id, username=order.client_username)
        if topic is None:
            await self.sync(order)
            return
        thread = int(topic["thread_id"])
        await self._post(self.chat_id, thread, line)
        pdf = (order.extra or {}).get("pending_pdf") or {}
        post = await self.db.get_client_order_post(order.id)
        key = pdf.get("pdf_file_unique_id") or pdf.get("pdf_file_id")
        if pdf.get("pdf_file_id") and post is not None and post["receipt_posted"] != key:
            await self._post_receipt(
                order, self.chat_id, thread, file_id=pdf["pdf_file_id"],
                caption=(
                    f"📄 Чек {order.public_id} · {fmt_rub(order.amount_rub)} ₽ "
                    "· ещё не проверен (ждём решения по видео)"
                ),
            )
            # Тот же файл после проверки повторно не выкладываем
            await self.db.update_client_order_post(order.id, receipt_posted=key)
        await self.sync(order, bump=True)

    async def order_event(self, order: Order, html_text: str) -> None:
        """Строка-событие по заявке в тему клиента + в журнал (режим «тема на клиента»)."""
        if not self.enabled or self.settings.staff_topic_mode != "client":
            return
        await self.clients.log_event(order.client_tg_id, html_text)
        if not await self.topics_enabled():
            return
        try:
            await self.clients.send(
                order.client_tg_id,
                lambda thread: self.bot.send_message(
                    self.chat_id, html_text, parse_mode="HTML", message_thread_id=thread
                ),
                username=order.client_username,
            )
        except Exception:
            logger.exception("order event to topic failed for %s", order.public_id)

    async def _post(self, chat_id: int, thread: int, text: str) -> None:
        await self._safe(
            self.bot.send_message(
                chat_id, text, parse_mode="HTML", message_thread_id=thread
            ),
            "post to topic",
        )

    async def _delete(self, chat_id: int, message_id: int) -> None:
        try:
            await self.bot.delete_message(chat_id=chat_id, message_id=message_id)
        except Exception:
            pass  # старше 48 ч или уже удалено

    @staticmethod
    async def _safe(call, what: str) -> bool:
        """Выполнить вызов Telegram; ошибку — в лог, работу не прерываем."""
        try:
            await call
            return True
        except Exception:
            logger.warning("staff topic: %s failed", what, exc_info=True)
            return False

    # ----- Без тем: одна карточка на заявку в общем чате -----

    async def _sync_card(self, order: Order) -> None:
        chat_id = self.chat_id
        owner = await self.db.get_owner(order.id)
        text = staff_card_text(order, owner)
        kb = staff_card_kb(order, owner_id=owner[0] if owner else None)
        card = await self.db.get_staff_card(order.id)

        status_changed = card is None or card[2] != order.status.value
        bump = card is None or (status_changed and order.status in ATTENTION_STATUSES)

        if card is not None and card[0] == chat_id and not bump:
            try:
                await self.bot.edit_message_text(
                    text,
                    chat_id=chat_id,
                    message_id=card[1],
                    parse_mode="HTML",
                    reply_markup=kb,
                )
                if status_changed:
                    await self.db.set_staff_card(
                        order.id, chat_id=chat_id, message_id=card[1],
                        status=order.status.value,
                    )
                return
            except TelegramBadRequest as exc:
                if "message is not modified" in str(exc):
                    return
                # Сообщение удалено / недоступно — пришлём новое
                logger.warning("staff card edit failed for %s: %s", order.public_id, exc)

        if card is not None:
            try:
                await self.bot.delete_message(chat_id=card[0], message_id=card[1])
            except Exception:
                pass  # старше 48 ч или уже удалено — просто оставляем

        try:
            msg = await self.bot.send_message(
                chat_id, text, parse_mode="HTML", reply_markup=kb
            )
        except Exception:
            logger.exception("staff card send failed for %s", order.public_id)
            return
        await self.db.set_staff_card(
            order.id, chat_id=chat_id, message_id=msg.message_id,
            status=order.status.value,
        )

    async def ensure_owner(self, order: Order, user: User) -> str | None:
        """
        Проверить, может ли сотрудник действовать по заявке.
        Свободную заявку автоматически закрепляет за ним.
        Возвращает текст ошибки или None, если можно.
        """
        owner = await self.db.get_owner(order.id)
        if owner is None:
            owner = await self.db.take_order(
                order.id, tg_id=user.id, name=display_name(user)
            )
            await self.sync(order)
        if owner[0] == user.id or self.settings.is_admin(user.id):
            return None
        return f"Заявку ведёт {owner[1]}"


def dm_state(state: FSMContext, bot: Bot, user_id: int) -> FSMContext:
    """Состояние диалога в личке сотрудника (даже если кнопку нажали в группе)."""
    key = StorageKey(bot_id=bot.id, chat_id=user_id, user_id=user_id)
    return FSMContext(storage=state.storage, key=key)


async def start_staff_input(
    callback: CallbackQuery,
    state: FSMContext,
    bot: Bot,
    *,
    new_state: State,
    data: dict,
    text: str,
    reply_markup=None,
) -> bool:
    """
    Начать ввод текста сотрудником.
    - Кнопку нажали в теме группы-форума → вопрос в эту же тему, ответы — там же
      (состояние ввода своё для каждой темы; пока сотрудник вводит, его сообщения
      в теме клиенту не уходят).
    - В личке или в группе без тем → вопрос в личку с ботом.
    """
    user_id = callback.from_user.id
    thread = topic_thread(callback)
    if thread is not None:
        return await _start_topic_input(
            callback, state, bot, thread=thread, new_state=new_state,
            data=data, text=text, reply_markup=reply_markup,
        )
    ctx = dm_state(state, bot, user_id)
    await ctx.set_state(new_state)
    await ctx.set_data(data)
    try:
        await bot.send_message(user_id, text, parse_mode="HTML", reply_markup=reply_markup)
    except (TelegramForbiddenError, TelegramBadRequest):
        await ctx.clear()
        await callback.answer(
            "Откройте личный чат с ботом, нажмите /start и повторите.",
            show_alert=True,
        )
        return False
    if is_group_callback(callback):
        await open_bot_chat(callback, bot)
    else:
        await callback.answer()
    return True


async def send_receipt(callback: CallbackQuery, bot: Bot, order: Order, kb) -> None:
    """Прислать чек сотруднику в личку (файл или фото)."""
    user_id = callback.from_user.id
    caption = f"Чек {order.public_id}"
    try:
        try:
            await bot.send_document(
                user_id, document=order.receipt_file_id, caption=caption, reply_markup=kb
            )
        except TelegramBadRequest:
            # Клиент прислал фото — его нельзя отправить как документ
            await bot.send_photo(
                user_id, photo=order.receipt_file_id, caption=caption, reply_markup=kb
            )
    except (TelegramForbiddenError, TelegramBadRequest):
        await callback.answer(
            "Не получилось отправить чек в личку. Откройте чат с ботом, "
            "нажмите /start и повторите.",
            show_alert=True,
        )
        return
    if is_group_callback(callback):
        await open_bot_chat(callback, bot)
    else:
        await callback.answer()


# Параметр ссылки t.me/<бот>?start=… — по нему бот понимает, что это переход
# из рабочей группы, и не показывает меню поверх вопроса
STAFF_DEEPLINK = "staff"


async def open_bot_chat(callback: CallbackQuery, bot: Bot) -> None:
    """Ответить на нажатие в группе так, чтобы Telegram открыл личный чат с ботом."""
    try:
        me = await bot.me()
        await callback.answer(url=f"https://t.me/{me.username}?start={STAFF_DEEPLINK}")
    except Exception:
        logger.exception("open bot chat failed")
        await callback.answer("Продолжите в личке с ботом 👉", show_alert=True)


def is_group_callback(callback: CallbackQuery) -> bool:
    return callback.message is not None and callback.message.chat.type != "private"


# Кнопка «бросить ввод» в теме — чтобы сотрудник не застрял: пока ввод не закончен,
# его сообщения в этой теме считаются ответами боту, а не клиенту
STAFF_INPUT_CANCEL = "staffinput:cancel"


def topic_thread(callback: CallbackQuery) -> int | None:
    """Тема группы-форума, где нажали кнопку (None — личка, General или без тем)."""
    msg = callback.message
    if msg is None or not is_group_callback(callback):
        return None
    if not getattr(msg, "is_topic_message", False):
        return None
    return getattr(msg, "message_thread_id", None)


def topic_state(state: FSMContext, bot: Bot, *, chat_id: int, user_id: int, thread: int) -> FSMContext:
    """Состояние ввода сотрудника в конкретной теме (как FSMStrategy.USER_IN_TOPIC)."""
    key = StorageKey(bot_id=bot.id, chat_id=chat_id, user_id=user_id, thread_id=thread)
    return FSMContext(storage=state.storage, key=key)


def staff_input_cancel_kb():
    from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

    return InlineKeyboardMarkup(
        inline_keyboard=[[InlineKeyboardButton(text="✖️ Отменить ввод", callback_data=STAFF_INPUT_CANCEL)]]
    )


async def _start_topic_input(
    callback: CallbackQuery,
    state: FSMContext,
    bot: Bot,
    *,
    thread: int,
    new_state: State,
    data: dict,
    text: str,
    reply_markup,
) -> bool:
    chat_id = callback.message.chat.id  # type: ignore[union-attr]
    user = callback.from_user
    ctx = topic_state(state, bot, chat_id=chat_id, user_id=user.id, thread=thread)
    await ctx.set_state(new_state)
    await ctx.set_data(data)
    who = f"✍️ <b>{escape(display_name(user))}</b> — ответьте здесь, в теме\n"
    try:
        await bot.send_message(
            chat_id,
            who + text,
            parse_mode="HTML",
            message_thread_id=thread,
            reply_markup=reply_markup or staff_input_cancel_kb(),
        )
    except Exception:
        logger.exception("topic input prompt failed")
        await ctx.clear()
        await callback.answer("Не получилось задать вопрос в теме", show_alert=True)
        return False
    await callback.answer()
    return True
