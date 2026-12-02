"""Бизнес-логика заявок и переходов статусов."""

from __future__ import annotations

import functools
import json
import logging
from dataclasses import dataclass
from datetime import timedelta
from typing import Awaitable, Callable

from exchange.config import Settings
from exchange.db import Database
from exchange.models import Order, Requisites, iso, utcnow
from exchange.rates import RateService
from exchange.rates.pricing import (
    amount_discount_rub,
    compute_client_quote,
    reevaluate_margin,
    round_usdt_amount,
)
from exchange.receipt.base import ReceiptCheckResult, ReceiptChecker
from exchange.client_card import fmt_rub
from exchange.tron import check_trc20_address, extract_txid
from exchange.statuses import (
    STALE_ALERT_ONLY,
    STALE_AUTO_CANCEL,
    OrderStatus,
    can_transition,
)

logger = logging.getLogger(__name__)


# Сумму не меняем после подтверждения оплаты (выплата / закрыта)
AMOUNT_LOCKED = frozenset({
    OrderStatus.AWAITING_PAYOUT, OrderStatus.COMPLETED,
    OrderStatus.CANCELLED, OrderStatus.EXPIRED,
})


class OrderError(Exception):
    """Ошибка доменной операции."""


OnChange = Callable[[Order], Awaitable[None]]


def _notifies(method):
    """
    После успешной операции сообщить подписчику (панель сотрудников) об изменении.
    Метод может вернуть Order, (Order, …) или список Order.
    """

    @functools.wraps(method)
    async def wrapper(self: "OrderService", *args, **kwargs):
        result = await method(self, *args, **kwargs)
        if isinstance(result, Order):
            changed = [result]
        elif isinstance(result, tuple) and result and isinstance(result[0], Order):
            changed = [result[0]]
        elif isinstance(result, list):
            changed = [o for o in result if isinstance(o, Order)]
        else:
            changed = []
        if self.on_change is not None:
            for order in changed:
                try:
                    await self.on_change(order)
                except Exception:
                    logger.exception("on_change failed for %s", order.public_id)
        return result

    return wrapper


@dataclass
class OrderService:
    db: Database
    settings: Settings
    receipt_checker: ReceiptChecker
    rates: RateService | None = None
    # Вызывается после каждого изменения заявки (обновить карточку в группе)
    on_change: OnChange | None = None

    def _quote_for_amount(self, amount_rub: float):
        if self.rates is not None:
            return self.rates.quote_for_amount(amount_rub)
        return compute_client_quote(
            amount_rub=amount_rub,
            rapira=self.settings.usdt_rate_rub,
            cryptocards=None,
            fallback_rate=self.settings.effective_rate(),
            markup_rub=self.settings.markup_rub_default,
            cc_edge_percent=self.settings.cc_edge_percent,
            tier_30k=self.settings.amount_tier_30k,
            tier_40k=self.settings.amount_tier_40k,
            discount_30k=self.settings.amount_discount_30k,
            discount_40k=self.settings.amount_discount_40k,
            min_margin_percent=self.settings.min_margin_percent,
            min_margin_percent_40k=self.settings.min_margin_percent_40k,
        )

    @_notifies
    async def create_order(
        self,
        *,
        client_tg_id: int,
        client_username: str | None,
        amount_rub: float,
        usdt_address: str,
    ) -> Order:
        if amount_rub < self.settings.min_amount_rub:
            raise OrderError(f"Минимальная сумма — {fmt_rub(self.settings.min_amount_rub)} ₽")
        if amount_rub > self.settings.max_amount_rub:
            raise OrderError(f"Максимальная сумма — {fmt_rub(self.settings.max_amount_rub)} ₽")
        # Адрес необязателен на старте: клиент/саппорт могут указать позже.
        address = ""
        if (usdt_address or "").strip():
            address, error = check_trc20_address(usdt_address)
            if error:
                raise OrderError(error)

        active = await self.db.active_client_order(client_tg_id)
        if active is not None:
            raise OrderError(
                f"У вас уже есть заявка {active.public_id} в работе "
                f"({active.status_label.lower()}). Чтобы создать новую, дождитесь "
                "её завершения или отмените её в «Мои заявки»."
            )

        quote = self._quote_for_amount(amount_rub)
        rate = quote.suggested_rate
        amount_usdt = round_usdt_amount(amount_rub / rate)
        return await self.db.create_order(
            client_tg_id=client_tg_id,
            client_username=client_username,
            amount_rub=amount_rub,
            amount_usdt=amount_usdt,
            rate=rate,
            usdt_address=address,
            extra=await self._video_extra(client_tg_id, quote.to_extra()),
        )

    async def _video_extra(self, client_tg_id: int, extra: dict) -> dict:
        # Комиссия сети при выводе — фиксируем в заявке (клиент получает на неё меньше)
        extra = {
            **extra,
            "network_fee_usdt": self.settings.network_fee_usdt,
            # на сколько продлевает «⏳ Продлить оплату» после «время вышло»
            "payment_ttl_minutes": self.settings.payment_ttl_minutes,
        }
        """
        Доверенным клиентам видео не нужно. Если клиенту уже разово прощали видео —
        помечаем заявку: клиент увидит предупреждение, что сейчас видео обязательно.
        """
        trusted = await self.db.is_trusted(client_tg_id)
        extra = {**extra, "video_required": not trusted}
        if not trusted:
            waived_id = await self.db.last_video_waiver(client_tg_id)
            waived = await self.db.get_order_by_id(waived_id) if waived_id else None
            if waived is not None:
                extra["video_warned_after"] = waived.public_id
        return extra

    @_notifies
    async def set_client_rate(
        self,
        order: Order,
        *,
        rate: float,
        support_tg_id: int,
    ) -> Order:
        """Саппорт ставит итоговый курс до выдачи реквизитов (или пока заявка жива)."""
        if order.status in {OrderStatus.COMPLETED, OrderStatus.CANCELLED}:
            raise OrderError("Нельзя менять курс у закрытой заявки")
        rate = round(rate, 2)
        if rate <= 0:
            raise OrderError("Курс должен быть > 0")

        amount_usdt = round_usdt_amount(order.amount_rub / rate)
        extra = dict(order.extra or {})
        cc = extra.get("cryptocards")
        try:
            cc_f = float(cc) if cc is not None else None
        except (TypeError, ValueError):
            cc_f = None
        cost, margin, min_m, margin_ok = reevaluate_margin(
            client_rate=rate,
            cryptocards=cc_f,
            amount_rub=order.amount_rub,
            cc_edge_percent=self.settings.cc_edge_percent,
            tier_40k=self.settings.amount_tier_40k,
            min_margin_percent=self.settings.min_margin_percent,
            min_margin_percent_40k=self.settings.min_margin_percent_40k,
        )
        edge_used = extra.get("cc_edge_used")
        if edge_used and cc_f:
            # Заявка по формуле market: прибыль — при фактическом среднем доходе CC,
            # минимум — курс для MIN_NET_PROFIT_PERCENT чистыми (rate_floor)
            cost = cc_f / (1 + float(edge_used) / 100)
            margin = (rate / cost - 1) * 100
            min_m = extra.get("min_margin_percent", min_m)
            floor = extra.get("rate_floor")
            margin_ok = rate >= float(floor) - 1e-9 if floor else margin_ok
        extra.update(
            {
                "effective_cost": round(cost, 4) if cost is not None else extra.get(
                    "effective_cost"
                ),
                "margin_percent": round(margin, 4) if margin is not None else None,
                "min_margin_percent": min_m,
                "margin_ok": margin_ok,
                "rate_set_by": support_tg_id,
                "final_rate": rate,
            }
        )
        # Курс поставил оператор — пауза по этой заявке снята, можно выдавать реквизиты
        extra.pop("rate_pending", None)
        return await self.db.update_fields(
            order.id,
            rate=rate,
            amount_usdt=amount_usdt,
            extra=extra,
        )

    @_notifies
    async def change_amount(
        self, order: Order, *, amount_rub: float, support_tg_id: int
    ) -> tuple[Order, dict]:
        """
        Саппорт меняет сумму заявки (клиент оплатил другую сумму, заявка CC на другую
        сумму и т.п.) — до выплаты. Пересчёт:
          курс — переход в другую ступень скидки (30 000 / 40 000) меняет курс на разницу
                 скидок; курс, поставленный вручную, не трогаем;
          USDT по курсу, к получению (минус комиссия сети), доход.
        Возвращает (заявка, что было — для записи в теме и уведомления).
        """
        if order.status in AMOUNT_LOCKED:
            raise OrderError("Сумму можно менять только до выплаты USDT")
        amount_rub = round(float(amount_rub), 2)
        if amount_rub < self.settings.min_amount_rub:
            raise OrderError(f"Минимальная сумма — {fmt_rub(self.settings.min_amount_rub)} ₽")
        if amount_rub > self.settings.max_amount_rub:
            raise OrderError(f"Максимальная сумма — {fmt_rub(self.settings.max_amount_rub)} ₽")
        if abs(amount_rub - order.amount_rub) < 0.005:
            raise OrderError("Сумма та же")
        extra = dict(order.extra or {})
        s = self.settings
        old_discount = float(extra.get("amount_discount_rub") or 0)
        new_discount = amount_discount_rub(
            amount_rub, tier_30k=s.amount_tier_30k, tier_40k=s.amount_tier_40k,
            discount_30k=s.amount_discount_30k, discount_40k=s.amount_discount_40k,
        )
        rate = order.rate
        if not extra.get("rate_set_by"):
            # Курс из системы: та же база, другая скидка за сумму
            rate = round(order.rate + old_discount - new_discount, 2)
        before = {
            "amount_rub": order.amount_rub, "rate": order.rate,
            "amount_usdt": order.amount_usdt, "payout_usdt": order.payout_usdt,
        }
        amount_usdt = round_usdt_amount(amount_rub / rate)
        cost = extra.get("effective_cost")
        try:
            cost_f = float(cost) if cost else None
        except (TypeError, ValueError):
            cost_f = None
        if cost_f:
            extra["margin_percent"] = round((rate / cost_f - 1) * 100, 4)
            floor = extra.get("rate_floor")
            if floor:
                extra["margin_ok"] = rate >= float(floor) - 1e-9
            elif extra.get("min_margin_percent") is not None:
                extra["margin_ok"] = extra["margin_percent"] >= float(extra["min_margin_percent"])
        extra["amount_discount_rub"] = new_discount
        history = list(extra.get("amount_changes") or [])
        history.append({"from": order.amount_rub, "to": amount_rub, "by": support_tg_id,
                        "at": iso(utcnow())})
        extra["amount_changes"] = history[-10:]
        order = await self.db.update_fields(
            order.id, amount_rub=amount_rub, rate=rate, amount_usdt=amount_usdt, extra=extra,
        )
        return order, before

    @_notifies
    async def set_usdt_address(self, order: Order, *, usdt_address: str) -> Order:
        if order.status in {OrderStatus.COMPLETED, OrderStatus.CANCELLED}:
            raise OrderError("Нельзя менять адрес у закрытой заявки")
        # Контрольная сумма Tron ловит опечатки и обрезанные адреса
        address, error = check_trc20_address(usdt_address)
        if error:
            raise OrderError(error)
        return await self.db.update_fields(order.id, usdt_address=address)

    async def _transition(self, order: Order, new_status: OrderStatus) -> None:
        if not can_transition(order.status, new_status):
            raise OrderError(
                f"Сейчас это действие недоступно: заявка {order.public_id} — "
                f"«{order.status_label}»"
            )

    @_notifies
    async def assign_requisites(
        self,
        order: Order,
        *,
        support_tg_id: int,
        requisites: Requisites,
    ) -> Order:
        await self._transition(order, OrderStatus.AWAITING_PAYMENT)
        if not requisites.detail.strip():
            raise OrderError("Нужно указать реквизиты (телефон / карта / счёт)")
        return await self.db.assign_requisites(
            order.id,
            support_tg_id=support_tg_id,
            requisites=requisites,
            ttl_minutes=self.settings.payment_ttl_minutes,
        )

    @_notifies
    async def cancel(
        self,
        order: Order,
        *,
        reason: str,
        by_tg_id: int | None = None,
    ) -> Order:
        if order.status in {
            OrderStatus.COMPLETED,
            OrderStatus.CANCELLED,
        }:
            raise OrderError("Заявка уже закрыта")
        # Из любого незавершённого — в cancelled (через allowed или force для disputed path)
        if not can_transition(order.status, OrderStatus.CANCELLED):
            # completed/cancelled already handled; expired can cancel
            if order.status == OrderStatus.EXPIRED:
                pass
            else:
                raise OrderError("Эту заявку нельзя отменить")
        note = reason
        if by_tg_id is not None:
            note = f"{reason} (by {by_tg_id})"
        return await self.db.update_fields(
            order.id,
            status=OrderStatus.CANCELLED,
            cancel_reason=note,
        )

    @_notifies
    async def mark_disputed(self, order: Order, *, reason: str) -> Order:
        await self._transition(order, OrderStatus.DISPUTED)
        return await self.db.update_fields(
            order.id,
            status=OrderStatus.DISPUTED,
            support_note=reason,
        )

    @_notifies
    async def submit_receipt(
        self,
        order: Order,
        *,
        file_id: str,
        file_unique_id: str,
        file_bytes: bytes,
        filename: str,
        mime_type: str | None,
        video_file_id: str | None = None,
        video_kind: str | None = None,
    ) -> tuple[Order, ReceiptCheckResult]:
        if order.status not in {
            OrderStatus.AWAITING_PAYMENT,
            OrderStatus.RECEIPT_REJECTED,
            OrderStatus.PAYMENT_TIMEOUT,  # оплатил с опозданием
        }:
            raise OrderError(
                "Сейчас чек по этой заявке загрузить нельзя"
            )

        await self._transition(order, OrderStatus.CHECKING_RECEIPT)
        extra = dict(order.extra or {})
        extra.pop("pending_pdf", None)  # сохранённый чек ушёл на проверку
        extra.pop("no_video", None)
        order = await self.db.update_fields(
            order.id,
            status=OrderStatus.CHECKING_RECEIPT,
            receipt_file_id=file_id,
            receipt_file_unique_id=file_unique_id,
            receipt_check_status="pending",
            receipt_check_message="Отправлено на автопроверку",
            extra={
                **extra,
                # Видео перевода (у доверенных клиентов — нет)
                "payment_video_file_id": video_file_id,
                "payment_video_kind": video_kind,
            },
        )

        result = await self.receipt_checker.check(
            file_bytes=file_bytes,
            filename=filename,
            mime_type=mime_type,
            expected_amount=order.amount_rub,
            user_id=str(order.client_tg_id),
            order_public_id=order.public_id,
            order=order,
        )
        if getattr(self.receipt_checker, "checks_duplicates", False):
            result = await self._check_duplicate(order, file_bytes, result)

        raw_json = json.dumps(result.raw, ensure_ascii=False)[:8000]
        # Причина для клиента (без технических подробностей) — в карточке клиента
        extra = dict(order.extra or {})
        extra.pop("receipt_client_reason", None)
        if result.client_message:
            extra["receipt_client_reason"] = result.client_message

        # ok (passed / review) → к саппорту; провал → receipt_rejected
        # (саппорт всё равно видит заявку и может подтвердить вручную)
        order = await self.db.update_fields(
            order.id,
            status=(
                OrderStatus.AWAITING_SUPPORT_REVIEW if result.ok else OrderStatus.RECEIPT_REJECTED
            ),
            receipt_check_status=result.status,
            receipt_check_message=result.message,
            receipt_check_raw=raw_json,
            extra=extra,
        )
        return order, result

    async def _check_duplicate(
        self, order: Order, file_bytes: bytes, result: ReceiptCheckResult
    ) -> ReceiptCheckResult:
        """Тот же файл или тот же номер операции уже был в другой заявке → провал."""
        from dataclasses import replace

        from exchange.receipt.base import FAILED
        from exchange.receipt.pdf_check import receipt_fingerprint

        prints = [("sha256", receipt_fingerprint(file_bytes))]
        prints += [("op", op) for op in result.raw.get("operation_ids") or []]
        found = await self.db.find_receipt_print(prints, exclude_order_id=order.id)
        await self.db.save_receipt_prints(order.id, prints)
        if found is None:
            return result
        kind, other_id = found
        other = await self.db.get_order_by_id(other_id)
        other_name = other.public_id if other else f"#{other_id}"
        what = "тот же файл" if kind == "sha256" else "тот же номер операции"
        note = f"повтор ❌ {what}, что в заявке {other_name}"
        raw = {**result.raw, "duplicate_of": other_name, "verdict": FAILED}
        return replace(
            result,
            ok=False,
            verdict=FAILED,
            message=f"{note} · {result.message}" if result.message else note,
            client_message="этот чек уже использовался в другой заявке",
            raw=raw,
        )

    @_notifies
    async def support_approve(
        self,
        order: Order,
        *,
        support_tg_id: int,
        note: str = "",
    ) -> Order:
        if order.status == OrderStatus.RECEIPT_REJECTED:
            # Ручной override: саппорт забирает отклонённый автопроверкой чек.
            await self._transition(order, OrderStatus.AWAITING_SUPPORT_REVIEW)
            order = await self.db.update_fields(
                order.id,
                status=OrderStatus.AWAITING_SUPPORT_REVIEW,
                support_note=note or "Одобрено вручную, хотя автопроверка не прошла",
            )

        await self._transition(order, OrderStatus.AWAITING_PAYOUT)
        return await self.db.update_fields(
            order.id,
            status=OrderStatus.AWAITING_PAYOUT,
            support_reviewed_by=support_tg_id,
            support_reviewed_at=iso(utcnow()),
            support_note=note or order.support_note,
        )

    @_notifies
    async def support_reject_receipt(
        self,
        order: Order,
        *,
        support_tg_id: int,
        note: str,
    ) -> Order:
        await self._transition(order, OrderStatus.RECEIPT_REJECTED)
        return await self.db.update_fields(
            order.id,
            status=OrderStatus.RECEIPT_REJECTED,
            support_reviewed_by=support_tg_id,
            support_reviewed_at=iso(utcnow()),
            support_note=note,
            receipt_check_status=order.receipt_check_status or "failed",
            receipt_check_message=note,
        )

    @_notifies
    async def support_request_new_payment(
        self,
        order: Order,
        *,
        support_tg_id: int,
        note: str = "",
    ) -> Order:
        """Вернуть на ожидание оплаты (те же или будет перевыдача реквизитов)."""
        await self._transition(order, OrderStatus.AWAITING_PAYMENT)
        # Новый срок оплаты от текущего момента, иначе заявка сразу истечёт
        deadline = utcnow() + timedelta(minutes=self.settings.payment_ttl_minutes)
        return await self.db.update_fields(
            order.id,
            status=OrderStatus.AWAITING_PAYMENT,
            support_reviewed_by=support_tg_id,
            support_reviewed_at=iso(utcnow()),
            support_note=note or "Нужна повторная оплата / новый чек",
            receipt_file_id=None,
            receipt_file_unique_id=None,
            receipt_check_status=None,
            receipt_check_message=None,
            payment_deadline_at=iso(deadline),
        )

    @_notifies
    async def set_client_trusted(
        self, order: Order, *, trusted: bool, by_tg_id: int
    ) -> Order:
        """
        Сделать клиента доверенным (видео перевода не нужно) или убрать из доверенных.
        Флаг video_required обновляется в этой заявке и в активной заявке клиента.
        """
        if trusted:
            await self.db.set_trusted(
                order.client_tg_id, username=order.client_username, added_by=by_tg_id
            )
        else:
            await self.db.remove_trusted(order.client_tg_id)

        async def _apply(target: Order) -> Order:
            extra = dict(target.extra or {})
            extra["video_required"] = not trusted
            return await self.db.update_fields(target.id, extra=extra)

        updated = await _apply(order)
        active = await self.db.active_client_order(order.client_tg_id)
        if active is not None and active.id != order.id:
            active = await _apply(active)
            if self.on_change is not None:
                try:
                    await self.on_change(active)
                except Exception:
                    logger.exception("on_change failed for %s", active.public_id)
        return updated

    @_notifies
    async def waive_video_once(self, order: Order, *, by_tg_id: int) -> Order:
        """
        Принять эту заявку без видео перевода — разово (клиент не становится доверенным).
        Запоминаем: в следующей заявке клиента предупредим, что видео обязательно.
        """
        if order.status not in {
            OrderStatus.AWAITING_PAYMENT,
            OrderStatus.RECEIPT_REJECTED,
            OrderStatus.AWAITING_SUPPORT_REVIEW,
        }:
            raise OrderError("Сейчас по заявке нельзя отменить видео")
        if (order.extra or {}).get("video_required") is False:
            raise OrderError("По этой заявке видео и так не нужно")
        extra = dict(order.extra or {})
        extra.update({"video_required": False, "video_waived_once": True,
                      "video_waived_by": by_tg_id})
        await self.db.add_video_waiver(order.client_tg_id, order.id, by_tg_id=by_tg_id)
        return await self.db.update_fields(order.id, extra=extra)

    @_notifies
    async def reopen_payment(self, order: Order, *, support_tg_id: int) -> Order:
        """Время оплаты вышло → саппорт даёт ещё PAYMENT_TTL_MINUTES (от текущего момента)."""
        if order.status != OrderStatus.PAYMENT_TIMEOUT:
            raise OrderError("Продлить можно только заявку, у которой вышло время оплаты")
        await self._transition(order, OrderStatus.AWAITING_PAYMENT)
        deadline = utcnow() + timedelta(minutes=self.settings.payment_ttl_minutes)
        extra = dict(order.extra or {})
        for key in ("reminder_at", "reminder_msg_id"):
            extra.pop(key, None)  # напоминания — заново от продления
        extra["payment_reopened"] = int(extra.get("payment_reopened") or 0) + 1
        extra["payment_reopened_by"] = support_tg_id
        return await self.db.update_fields(
            order.id, status=OrderStatus.AWAITING_PAYMENT,
            payment_deadline_at=iso(deadline), extra=extra,
        )

    @_notifies
    async def extend_payment(self, order: Order, *, support_tg_id: int) -> Order:
        """
        Продлить срок оплаты (клиент говорит с банком):
        срок = выдача реквизитов + PAYMENT_TTL_EXTENDED_MINUTES.
        """
        if order.status != OrderStatus.AWAITING_PAYMENT:
            raise OrderError("Продлить можно только заявку, которая ждёт оплату")
        start = order.requisites_at or utcnow()
        deadline = start + timedelta(minutes=self.settings.payment_ttl_extended_minutes)
        if order.payment_deadline_at and deadline <= order.payment_deadline_at:
            raise OrderError(
                f"Срок уже не меньше {self.settings.payment_ttl_extended_minutes} минут"
            )
        extra = dict(order.extra or {})
        extra.update({"deadline_extended": True, "deadline_extended_by": support_tg_id})
        return await self.db.update_fields(
            order.id, payment_deadline_at=iso(deadline), extra=extra
        )

    @_notifies
    async def admin_complete_payout(
        self,
        order: Order,
        *,
        admin_tg_id: int,
        txid: str,
    ) -> Order:
        if not order.has_usdt_address:
            raise OrderError(
                "Сначала укажите кошелёк клиента — кнопка «👛 Кошелёк USDT»"
            )
        await self._transition(order, OrderStatus.COMPLETED)
        # Хеш (64 символа) — сам или из ссылки Tronscan; храним чистый хеш
        clean = extract_txid(txid)
        if clean is None:
            raise OrderError(
                "Не нашёл хеш транзакции. Пришлите хеш (64 символа) "
                "или ссылку на перевод в Tronscan."
            )
        txid = clean
        return await self.db.update_fields(
            order.id,
            status=OrderStatus.COMPLETED,
            payout_txid=txid,
            payout_by=admin_tg_id,
            payout_at=iso(utcnow()),
        )

    @_notifies
    async def expire_overdue(self) -> list[Order]:
        return await self.db.expire_overdue()

    async def handle_stale(
        self, now=None
    ) -> tuple[list[tuple[Order, OrderStatus]], list[Order]]:
        """
        Таймер ORDER_MAX_AGE_HOURS от создания заявки.
        Returns: ([(отменённая, статус до отмены)], [оплаченные «висят» — алерт один раз]).
        """
        hours = self.settings.order_max_age_hours
        if hours <= 0:
            return [], []
        before = (now or utcnow()) - timedelta(hours=hours)
        cancelled: list[tuple[Order, OrderStatus]] = []
        for order in await self.db.list_created_before(STALE_AUTO_CANCEL, before):
            was = order.status
            try:
                order = await self.cancel(
                    order, reason=f"Не оплачена за {hours:g} ч — отменена автоматически"
                )
            except OrderError:
                continue
            logger.info("Заявка %s отменена по таймеру %g ч", order.public_id, hours)
            cancelled.append((order, was))
        stale: list[Order] = []
        for order in await self.db.list_created_before(STALE_ALERT_ONLY, before):
            extra = dict(order.extra or {})
            if extra.get("stale_alerted"):
                continue
            extra["stale_alerted"] = True
            stale.append(await self.db.update_fields(order.id, extra=extra))
        return cancelled, stale
