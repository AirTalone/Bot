"""Точные статусы заявки и допустимые переходы."""

from __future__ import annotations

from enum import Enum


class OrderStatus(str, Enum):
    """Жизненный цикл заявки на обмен RUB → USDT."""

    # Клиент создал заявку (сумма + адрес USDT). Ждём реквизиты от саппорта.
    AWAITING_REQUISITES = "awaiting_requisites"

    # Саппорт выдал реквизиты с площадки выплат. Ждём оплату и чек от клиента.
    AWAITING_PAYMENT = "awaiting_payment"

    # Клиент загрузил чек. Идёт автоматическая проверка (Fraudex / провайдер).
    CHECKING_RECEIPT = "checking_receipt"

    # Автопроверка не прошла. Клиент может загрузить другой чек; саппорт может
    # всё равно взять в ручной разбор или отклонить.
    RECEIPT_REJECTED = "receipt_rejected"

    # Автопроверка прошла (или саппорт забрал в ручной разбор). Ждём одобрение саппорта.
    AWAITING_SUPPORT_REVIEW = "awaiting_support_review"

    # Саппорт подтвердил оплату. Ждём, пока админ отправит USDT.
    AWAITING_PAYOUT = "awaiting_payout"

    # Админ отметил выплату (есть txid / подтверждение).
    COMPLETED = "completed"

    # Заявка отменена клиентом, саппортом или админом.
    CANCELLED = "cancelled"

    # Истёк таймер оплаты после выдачи реквизитов (старый финальный статус).
    EXPIRED = "expired"

    # Время оплаты вышло — заявка НЕ закрыта: саппорт решает (продлить / отменить),
    # клиент, который уже оплатил, может прислать чек.
    PAYMENT_TIMEOUT = "payment_timeout"

    # Спор: клиент/саппорт эскалировали, нужна ручная разборка админом.
    DISPUTED = "disputed"


STATUS_LABELS_RU: dict[OrderStatus, str] = {
    OrderStatus.AWAITING_REQUISITES: "Ожидает реквизиты",
    OrderStatus.AWAITING_PAYMENT: "Ожидает оплату",
    OrderStatus.CHECKING_RECEIPT: "Проверка чека",
    OrderStatus.RECEIPT_REJECTED: "Чек не прошёл проверку",
    OrderStatus.AWAITING_SUPPORT_REVIEW: "Проверка оплаты",
    OrderStatus.AWAITING_PAYOUT: "Ожидает выплату USDT",
    OrderStatus.COMPLETED: "Завершена",
    OrderStatus.CANCELLED: "Отменена",
    OrderStatus.EXPIRED: "Истекла",
    OrderStatus.PAYMENT_TIMEOUT: "Время оплаты вышло",
    OrderStatus.DISPUTED: "Спор",
}


# Откуда → куда разрешено переходить сервисному слою.
ALLOWED_TRANSITIONS: dict[OrderStatus, frozenset[OrderStatus]] = {
    OrderStatus.AWAITING_REQUISITES: frozenset(
        {
            OrderStatus.AWAITING_PAYMENT,
            OrderStatus.CANCELLED,
        }
    ),
    OrderStatus.AWAITING_PAYMENT: frozenset(
        {
            OrderStatus.CHECKING_RECEIPT,
            OrderStatus.CANCELLED,
            OrderStatus.EXPIRED,
            OrderStatus.PAYMENT_TIMEOUT,
            OrderStatus.DISPUTED,
        }
    ),
    OrderStatus.PAYMENT_TIMEOUT: frozenset(
        {
            OrderStatus.AWAITING_PAYMENT,  # саппорт продлил время
            OrderStatus.CHECKING_RECEIPT,  # клиент оплатил с опозданием — прислал чек
            OrderStatus.CANCELLED,
            OrderStatus.DISPUTED,
        }
    ),
    OrderStatus.CHECKING_RECEIPT: frozenset(
        {
            OrderStatus.AWAITING_SUPPORT_REVIEW,
            OrderStatus.RECEIPT_REJECTED,
            OrderStatus.CANCELLED,
            OrderStatus.DISPUTED,
        }
    ),
    OrderStatus.RECEIPT_REJECTED: frozenset(
        {
            OrderStatus.CHECKING_RECEIPT,  # новый чек
            OrderStatus.AWAITING_SUPPORT_REVIEW,  # саппорт взял вручную
            OrderStatus.CANCELLED,
            OrderStatus.DISPUTED,
        }
    ),
    OrderStatus.AWAITING_SUPPORT_REVIEW: frozenset(
        {
            OrderStatus.AWAITING_PAYOUT,  # саппорт одобрил
            OrderStatus.RECEIPT_REJECTED,  # саппорт отклонил чек
            OrderStatus.AWAITING_PAYMENT,  # попросить оплату заново / новые реквизиты
            OrderStatus.CANCELLED,
            OrderStatus.DISPUTED,
        }
    ),
    OrderStatus.AWAITING_PAYOUT: frozenset(
        {
            OrderStatus.COMPLETED,
            OrderStatus.DISPUTED,
            OrderStatus.CANCELLED,
        }
    ),
    OrderStatus.DISPUTED: frozenset(
        {
            OrderStatus.AWAITING_REQUISITES,
            OrderStatus.AWAITING_PAYMENT,
            OrderStatus.AWAITING_SUPPORT_REVIEW,
            OrderStatus.AWAITING_PAYOUT,
            OrderStatus.COMPLETED,
            OrderStatus.CANCELLED,
        }
    ),
    OrderStatus.COMPLETED: frozenset(),
    OrderStatus.CANCELLED: frozenset(),
    OrderStatus.EXPIRED: frozenset(
        {
            OrderStatus.AWAITING_REQUISITES,  # переоткрыть / новая выдача
            OrderStatus.CANCELLED,
        }
    ),
}


# Таймер ORDER_MAX_AGE_HOURS (8 ч от создания):
# не оплаченные — отменяются автоматически (деньги клиент ещё не переводил)
STALE_AUTO_CANCEL: frozenset[OrderStatus] = frozenset(
    {OrderStatus.AWAITING_REQUISITES, OrderStatus.AWAITING_PAYMENT, OrderStatus.PAYMENT_TIMEOUT}
)
# клиент мог уже оплатить — не отменяем, только один алерт «висит больше 8 ч»
STALE_ALERT_ONLY: frozenset[OrderStatus] = frozenset(
    {
        OrderStatus.CHECKING_RECEIPT,
        OrderStatus.RECEIPT_REJECTED,
        OrderStatus.AWAITING_SUPPORT_REVIEW,
        OrderStatus.AWAITING_PAYOUT,
        OrderStatus.DISPUTED,
    }
)

CLIENT_VISIBLE_ACTIVE: frozenset[OrderStatus] = frozenset(
    {
        OrderStatus.AWAITING_REQUISITES,
        OrderStatus.AWAITING_PAYMENT,
        OrderStatus.PAYMENT_TIMEOUT,
        OrderStatus.CHECKING_RECEIPT,
        OrderStatus.RECEIPT_REJECTED,
        OrderStatus.AWAITING_SUPPORT_REVIEW,
        OrderStatus.AWAITING_PAYOUT,
        OrderStatus.DISPUTED,
    }
)


SUPPORT_QUEUES: dict[str, frozenset[OrderStatus]] = {
    "need_requisites": frozenset({OrderStatus.AWAITING_REQUISITES}),
    "need_review": frozenset(
        {
            OrderStatus.AWAITING_SUPPORT_REVIEW,
            OrderStatus.RECEIPT_REJECTED,
        }
    ),
    "in_payment": frozenset(
        {
            OrderStatus.AWAITING_PAYMENT,
            OrderStatus.PAYMENT_TIMEOUT,
            OrderStatus.CHECKING_RECEIPT,
        }
    ),
}


ADMIN_QUEUES: dict[str, frozenset[OrderStatus]] = {
    "need_payout": frozenset({OrderStatus.AWAITING_PAYOUT}),
    "disputed": frozenset({OrderStatus.DISPUTED}),
}


def can_transition(current: OrderStatus, new: OrderStatus) -> bool:
    if current == new:
        return True
    return new in ALLOWED_TRANSITIONS.get(current, frozenset())


def label(status: OrderStatus | str) -> str:
    if isinstance(status, str):
        status = OrderStatus(status)
    return STATUS_LABELS_RU[status]
