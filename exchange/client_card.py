"""
Карточка заявки для клиента.

Два стиля (переключаются константой CLIENT_CARD_STYLE):
  "minimal" — статус крупно, цифры во врезке, внизу подсказка «что дальше»
  "steps"   — сумма сверху и список этапов, где клиент сейчас

Карточка саппорта/админа — exchange/staff_card.py.
"""

from __future__ import annotations

import math
import re
from datetime import datetime
from html import escape
from zoneinfo import ZoneInfo

from exchange.tron import txid_link
from exchange.models import Order, utcnow
from exchange.rates.pricing import round_usdt_amount
from exchange.statuses import OrderStatus

# Какой стиль показывать клиенту: "minimal" или "steps"
CLIENT_CARD_STYLE = "minimal"

MOSCOW_TZ = ZoneInfo("Europe/Moscow")
NBSP = " "

# Значок и заголовок для каждого статуса
STATUS_VIEW: dict[OrderStatus, tuple[str, str]] = {
    OrderStatus.AWAITING_REQUISITES: ("🕐", "Подбираем реквизиты"),
    OrderStatus.AWAITING_PAYMENT: ("💳", "Ожидаем оплату"),
    OrderStatus.CHECKING_RECEIPT: ("🔎", "Проверяем чек"),
    OrderStatus.RECEIPT_REJECTED: ("⚠️", "Чек не прошёл проверку"),
    OrderStatus.AWAITING_SUPPORT_REVIEW: ("🔎", "Проверяем оплату"),
    OrderStatus.AWAITING_PAYOUT: ("✅", "Оплата подтверждена"),
    OrderStatus.COMPLETED: ("🎉", "Обмен завершён"),
    OrderStatus.CANCELLED: ("❌", "Заявка отменена"),
    OrderStatus.EXPIRED: ("⌛", "Время оплаты истекло"),
    OrderStatus.PAYMENT_TIMEOUT: ("⌛", "Время на оплату вышло"),
    OrderStatus.DISPUTED: ("⚖️", "Заявка на разборе"),
}

# Этапы для стиля "steps": (название, статусы, на которых этот этап — текущий)
STEPS: list[tuple[str, frozenset[OrderStatus]]] = [
    ("Заявка создана", frozenset()),
    ("Подбор реквизитов", frozenset({OrderStatus.AWAITING_REQUISITES})),
    ("Оплата", frozenset({OrderStatus.AWAITING_PAYMENT, OrderStatus.PAYMENT_TIMEOUT})),
    (
        "Проверка оплаты",
        frozenset(
            {
                OrderStatus.CHECKING_RECEIPT,
                OrderStatus.RECEIPT_REJECTED,
                OrderStatus.AWAITING_SUPPORT_REVIEW,
            }
        ),
    ),
    ("Отправка USDT", frozenset({OrderStatus.AWAITING_PAYOUT})),
]


def fmt_rub(value: float) -> str:
    """25000 → «25 000», 25000.5 → «25 000.50»."""
    text = f"{value:,.2f}".replace(",", NBSP)
    if text.endswith(".00"):
        text = text[:-3]
    return text


def fmt_rub_plain(value: float) -> str:
    """Сумма для копирования, без пробелов: 25000 / 25000.50."""
    text = f"{value:.2f}"
    return text[:-3] if text.endswith(".00") else text


def fmt_usdt(value: float) -> str:
    """229.3 → «229.3», 229.28 → «229.28», 229.0 → «229»."""
    return f"{round_usdt_amount(value):.2f}".rstrip("0").rstrip(".")


def _clean_reason(reason: str | None) -> str:
    """Убираем служебное «(by 123456)» из причины отмены."""
    if not reason:
        return ""
    reason = re.sub(r"\s*\(by \d+\)\s*$", "", reason).strip()
    return "" if reason == CLIENT_CANCEL_REASON else reason


# Причина, с которой клиент сам отменяет заявку (клиенту её не показываем)
CLIENT_CANCEL_REASON = "Отменена клиентом"


def _fee_line(order: Order) -> str:
    """«(399.63 − 1 USDT комиссия сети)» — откуда сумма к получению."""
    if order.network_fee <= 0:
        return ""
    return (
        f"<i>{fmt_usdt(order.amount_usdt)} − {order.network_fee:g} USDT комиссия сети</i>\n"
    )


def _wallet_line(order: Order) -> str:
    if order.has_usdt_address:
        return f"Кошелёк USDT: <code>{escape(order.usdt_address)}</code>"
    return "Кошелёк USDT: не указан"


# Как банк называется у нас (кнопки саппорта) → как его видит клиент.
# Сотрудники по-прежнему видят своё название (staff_card).
CLIENT_BANK_NAMES = {
    "тинькофф": "Т-Банк",
    "тиньков": "Т-Банк",
    "tinkoff": "Т-Банк",
    "сбер": "Сбербанк",
}


def client_bank_name(bank: str | None) -> str:
    """
    Название банка для клиента — всегда со словом «Банк»:
    «Тинькофф» → «Т-Банк», «Сбер» → «Сбербанк», «Альфа» → «Альфа Банк».
    """
    name = (bank or "").strip()
    if not name:
        return ""
    name = CLIENT_BANK_NAMES.get(name.lower(), name)
    if "банк" not in name.lower() and "bank" not in name.lower():
        name += " Банк"
    return name


def requisites_label(detail: str | None) -> str:
    """Подпись к реквизиту по количеству цифр: карта 16–19, телефон 10–12."""
    digits = sum(ch.isdigit() for ch in detail or "")
    if 16 <= digits <= 19:
        return "Карта"
    if 10 <= digits <= 12:
        return "Телефон (СБП)"
    return "Номер"


def deadline_timer(order: Order, now: datetime | None = None) -> str:
    """
    «⏳ Осталось 24 мин (до 08:40 МСК)»; меньше 5 минут — 🔥.
    Пересчитывается при каждом показе, а открытую карточку оплаты
    бот сам обновляет (exchange/payment_timer.py).
    """
    if not order.payment_deadline_at:
        return ""
    deadline = order.payment_deadline_at.astimezone(MOSCOW_TZ).strftime("%H:%M")
    left = (order.payment_deadline_at - (now or utcnow())).total_seconds()
    if left <= 0:
        return f"⌛ <b>Время на оплату вышло</b> (до {deadline} МСК)"
    minutes = math.ceil(left / 60)
    icon = "🔥" if minutes <= 5 else "⏳"
    return f"{icon} Осталось <b>{minutes} мин</b> (до {deadline} МСК)"


def _requisites_block(order: Order) -> str:
    lines = []
    if order.requisites_bank:
        lines.append(f"Банк: <b>{escape(client_bank_name(order.requisites_bank))}</b>")
    lines.append(
        f"{requisites_label(order.requisites_detail)}: "
        f"<code>{escape(order.requisites_detail or '')}</code>"
    )
    if order.requisites_holder:
        lines.append(f"Получатель: {escape(order.requisites_holder)}")
    lines.append(f"Сумма: <code>{fmt_rub_plain(order.amount_rub)}</code> ₽")
    text = "<b>Реквизиты для оплаты</b>\n<blockquote>" + "\n".join(lines) + "</blockquote>"
    if order.payment_deadline_at:
        deadline = order.payment_deadline_at.astimezone(MOSCOW_TZ).strftime("%H:%M")
        text += f"\n⏳ Оплатите до <b>{deadline}</b> (МСК)"
    return text


def _next_step_hint(order: Order) -> str:
    """Что клиенту делать дальше — короткая подсказка под карточкой."""
    status = order.status
    if status == OrderStatus.AWAITING_REQUISITES:
        return "Подбираем реквизиты для оплаты — обычно это занимает несколько минут. Пришлём их сюда."
    if status == OrderStatus.AWAITING_PAYMENT:
        if (order.extra or {}).get("video_required", True) is False:
            # Доверенный клиент — без видео
            return (
                "Переведите точную сумму одним переводом, затем нажмите "
                "«Я оплатил» и пришлите чек в формате PDF."
            )
        warned = (
            "⚠️ <b>В прошлый раз мы приняли оплату без видео — в виде исключения.</b> "
            "В этот раз видео перевода обязательно.\n\n"
            if (order.extra or {}).get("video_warned_after")
            else ""
        )
        return warned + (
            "🎥 Перед переводом включите запись экрана и снимите весь перевод — "
            "от входа в приложение банка до экрана успешной оплаты.\n\n"
            "Переведите точную сумму одним переводом, затем нажмите «Я оплатил» "
            "и пришлите чек в формате PDF и видео."
        )
    if status == OrderStatus.CHECKING_RECEIPT:
        return "Чек получили и проверяем — обычно это пара минут."
    if status == OrderStatus.RECEIPT_REJECTED:
        # Причина для клиента; подробности автопроверки видят только сотрудники
        reason = escape(
            (order.extra or {}).get("receipt_client_reason")
            or ("" if '"provider": "local"' in (order.receipt_check_raw or "")
                else order.receipt_check_message or "")
        )
        reasons = [r.strip() for r in reason.split(";") if r.strip()]
        text = ""
        if reasons:
            text = "Что не так:\n" + "\n".join(
                f"• {r[0].upper()}{r[1:]}" for r in reasons
            ) + "\n\n"
        return text + (
            "Если вы оплатили по реквизитам этой заявки — пришлите оригинальный "
            "PDF-чек из приложения банка кнопкой «Загрузить другой чек».\n"
            "Если считаете, что это ошибка, напишите в чат — оператор проверит "
            "оплату вручную."
        )
    if status == OrderStatus.AWAITING_SUPPORT_REVIEW:
        return "Оператор сверяет поступление оплаты. Осталось совсем немного."
    if status == OrderStatus.AWAITING_PAYOUT:
        if not order.has_usdt_address:
            return (
                "Остался один шаг: укажите кошелёк USDT (TRC-20) кнопкой ниже — "
                "и мы отправим перевод."
            )
        return "Отправляем USDT на ваш кошелёк. Как только перевод уйдёт, пришлём ссылку на него."
    if status == OrderStatus.COMPLETED:
        link = txid_link(order.payout_txid, "Посмотреть перевод в Tronscan")
        text = f"🔗 {link}\n\n" if link else ""
        return text + (
            "🙏 <b>Спасибо, что выбрали нас!</b>\n"
            "Будем рады видеть вас снова — следующий обмен можно начать кнопкой ниже."
        )
    if status == OrderStatus.CANCELLED:
        reason = escape(_clean_reason(order.cancel_reason))
        text = f"Причина: {reason}\n" if reason else ""
        return text + "Если обмен ещё нужен — создайте новую заявку."
    if status == OrderStatus.PAYMENT_TIMEOUT:
        return (
            "Если вы уже оплатили — нажмите «✅ Я оплатил» и пришлите чек.\n"
            "Если ещё не оплатили — пока не переводите: оператор продлит время "
            "или отменит заявку и напишет вам здесь."
        )
    if status == OrderStatus.EXPIRED:
        return (
            "Реквизиты этой заявки больше не действуют — не переводите по ним деньги.\n"
            "Если вы уже оплатили — напишите в чат. Если обмен ещё нужен — создайте новую заявку."
        )
    if status == OrderStatus.DISPUTED:
        return (
            "Оператор разбирается в ситуации и напишет вам здесь. "
            "Если хотите что-то добавить — просто напишите в этот чат."
        )
    return ""


def _show_wallet(order: Order) -> bool:
    # В закрытых заявках без адреса строку «не указан» не показываем
    if order.status in {OrderStatus.CANCELLED, OrderStatus.EXPIRED}:
        return order.has_usdt_address
    return True


def requisites_quote(
    *, bank: str | None, detail: str | None, holder: str | None, amount_rub: float | None
) -> str:
    """
    Врезка с реквизитами: «Банк: …», «Номер: …», (получатель), «Сумма: …».
    Номер и сумма копируются нажатием.
    Тот же вид оператор видит на проверке перед отправкой.
    """
    number_label = "Номер карты" if requisites_label(detail) == "Карта" else "Номер"
    lines = []
    bank_name = client_bank_name(bank)
    if bank_name:
        lines.append(f"Банк: <b>{escape(bank_name)}</b>")
    lines.append(f"{number_label}: <code>{escape(detail or '')}</code>")
    if holder:
        lines.append(f"Получатель: {escape(holder)}")
    if amount_rub is not None:
        lines.append(f"Сумма: <code>{fmt_rub_plain(amount_rub)}</code> ₽")
    return "<blockquote>" + "\n".join(lines) + "</blockquote>"


def requisites_title(detail: str | None) -> str:
    """Заголовок раздела реквизитов: «РЕКВИЗИТЫ · СБП» / «· КАРТА»."""
    label = requisites_label(detail)
    if label == "Телефон (СБП)":
        return "РЕКВИЗИТЫ · СБП"
    if label == "Карта":
        return "РЕКВИЗИТЫ · КАРТА"
    return "РЕКВИЗИТЫ"


def _card_payment(order: Order) -> str:
    """
    Экран оплаты — разделы с заголовками капсом:
    шапка с таймером-полоской → РЕКВИЗИТЫ → КАК ОПЛАТИТЬ → ВАЖНО.
    """
    top = f"💳 <b>ЗАЯВКА {order.public_id}</b>"
    timer = deadline_timer(order)
    if timer:
        top += f"\n{timer}"

    requisites = (
        f"<b>{requisites_title(order.requisites_detail)}</b>\n"
        + requisites_quote(
            bank=order.requisites_bank,
            detail=order.requisites_detail,
            holder=order.requisites_holder,
            amount_rub=order.amount_rub,
        )
    )

    pay = (
        f"Ровно <b>{fmt_rub(order.amount_rub)} ₽</b>, "
        "<b>ТОЛЬКО ОДНИМ</b> переводом"
    )
    if (order.extra or {}).get("video_required", True) is False:
        # Доверенный клиент — без видео
        steps = [pay, "Нажмите «Я оплатил» и пришлите чек PDF"]
    else:
        steps = [
            "Включите запись экрана 🎥 — от входа в банк до успешной оплаты",
            pay,
            "Нажмите «Я оплатил» и пришлите чек PDF и видео",
        ]
    how = "<b>КАК ОПЛАТИТЬ</b>\n" + "\n".join(
        f"{i}. {step}" for i, step in enumerate(steps, 1)
    )
    if (order.extra or {}).get("video_warned_after") and len(steps) == 3:
        # Клиенту уже разово прощали отсутствие видео — предупреждаем заранее
        how = (
            "⚠️ <b>В прошлый раз мы приняли оплату без видео — в виде исключения.</b> "
            "В этот раз без видео перевода подтвердить оплату не сможем.\n\n" + how
        )

    bank = client_bank_name(order.requisites_bank)
    target = f"только в <b>{escape(bank)}</b>" if bank else "только по реквизитам выше"
    rules = (
        "<b>ВАЖНО</b>\n"
        f"⛔ Переводите {target}. Перевод в другой банк потеряется — "
        "вернуть его мы не сможем.\n\n"
        "⛔ Только <b>одним переводом</b> на точную сумму — оплату частями "
        "мы не засчитываем. Если уже перевели частями — больше ничего не "
        f"переводите и сразу напишите нам, указав номер заявки {order.public_id}."
    )
    # Строку обмена и «Кошелёк: не указан» здесь не показываем —
    # на шаге оплаты это лишнее (кошелёк — кнопкой под карточкой)
    return "\n\n".join([top, requisites, how, rules])


def _card_minimal(order: Order) -> str:
    if order.status == OrderStatus.AWAITING_PAYMENT and order.requisites_detail:
        return _card_payment(order)
    icon, title = STATUS_VIEW[order.status]
    if (order.extra or {}).get("rate_pending") and order.status == OrderStatus.AWAITING_REQUISITES:
        # Авто-курс на паузе: курс и сумму в USDT покажем, когда их поставит оператор
        parts = [
            f"{icon} <b>{title}</b>\nЗаявка {order.public_id}",
            "<blockquote>"
            f"Отдаёте: <b>{fmt_rub(order.amount_rub)} ₽</b>\n"
            "Курс: <b>уточняет оператор</b>"
            "</blockquote>",
            "Оператор назовёт курс и пришлёт реквизиты — обычно это несколько минут. "
            "Если курс не подойдёт, заявку можно отменить.",
        ]
        if _show_wallet(order):
            parts.insert(2, _wallet_line(order))
        return "\n\n".join(parts)
    parts = [
        f"{icon} <b>{title}</b>\nЗаявка {order.public_id}",
        "<blockquote>"
        f"Отдаёте: <b>{fmt_rub(order.amount_rub)} ₽</b>\n"
        f"Получаете: <b>{fmt_usdt(order.payout_usdt)} USDT</b>\n"
        + _fee_line(order) +
        f"Курс: {order.rate:.2f} ₽ за 1 USDT"
        "</blockquote>",
    ]
    if _show_wallet(order):
        parts.append(_wallet_line(order))
    if order.status == OrderStatus.AWAITING_PAYMENT and order.requisites_detail:
        parts.append(_requisites_block(order))
    hint = _next_step_hint(order)
    if hint:
        parts.append(hint)
    return "\n\n".join(parts)


def _steps_list(order: Order) -> str:
    current = next(
        (i for i, (_, statuses) in enumerate(STEPS) if order.status in statuses),
        None,
    )
    if order.status == OrderStatus.COMPLETED:
        current = len(STEPS)  # все этапы пройдены
    lines = []
    for i, (name, _) in enumerate(STEPS):
        if current is not None and i < current:
            lines.append(f"✅ {name}")
        elif i == current:
            mark = "⚠️" if order.status == OrderStatus.RECEIPT_REJECTED else "🔄"
            lines.append(f"{mark} <b>{name}</b>")
        else:
            lines.append(f"▫️ {name}")
    if order.status == OrderStatus.COMPLETED:
        lines.append("🎉 <b>Обмен завершён</b>")
    return "\n".join(lines)


def _card_steps(order: Order) -> str:
    parts = [
        f"<b>Заявка {order.public_id}</b>",
        f"<b>{fmt_rub(order.amount_rub)} ₽ → {fmt_usdt(order.payout_usdt)} USDT</b>\n"
        f"по курсу {order.rate:.2f} ₽",
    ]
    if order.status in {
        OrderStatus.CANCELLED,
        OrderStatus.EXPIRED,
        OrderStatus.DISPUTED,
    }:
        icon, title = STATUS_VIEW[order.status]
        parts.append(f"{icon} <b>{title}</b>")
    else:
        parts.append(_steps_list(order))
    if order.status == OrderStatus.AWAITING_PAYMENT and order.requisites_detail:
        parts.append(_requisites_block(order))
    hint = _next_step_hint(order)
    bottom = []
    if hint:
        bottom.append(f"👉 {hint}")
    if _show_wallet(order):
        bottom.append("👛 " + _wallet_line(order))
    if bottom:
        parts.append("\n".join(bottom))
    return "\n\n".join(parts)


def status_icon(order: Order) -> str:
    return STATUS_VIEW.get(order.status, ("•", ""))[0]


MONTHS_SHORT = ("янв", "фев", "мар", "апр", "мая", "июн",
                "июл", "авг", "сен", "окт", "ноя", "дек")

# Закрытые заявки — идут в «Историю»; остальные — «В работе»
CLOSED_STATUSES = frozenset(
    {OrderStatus.COMPLETED, OrderStatus.CANCELLED, OrderStatus.EXPIRED}
)


def short_date(order: Order) -> str:
    """Дата создания по Москве: «13 ноя»."""
    dt = order.created_at.astimezone(MOSCOW_TZ)
    return f"{dt.day}{NBSP}{MONTHS_SHORT[dt.month - 1]}"


def _exchange_line(order: Order) -> str:
    return f"{fmt_rub(order.amount_rub)} ₽ → {fmt_usdt(order.payout_usdt)} USDT"


def client_orders_list(active: list[Order], history: list[Order]) -> str:
    """«Мои заявки»: сверху заявки в работе, ниже короткая история."""
    parts = ["📋 <b>Ваши заявки</b>"]
    if active:
        lines = ["<b>В работе</b>"]
        for order in active:
            icon, title = STATUS_VIEW.get(order.status, ("•", order.status_label))
            lines.append(f"{icon} {_exchange_line(order)}\n{NBSP * 6}<i>{title}</i>")
        parts.append("\n".join(lines))
    if history:
        lines = ["<b>История</b>"]
        for order in history:
            lines.append(f"{status_icon(order)} {_exchange_line(order)} · {short_date(order)}")
        parts.append("\n".join(lines))
    return "\n\n".join(parts)


def client_card(order: Order, *, style: str | None = None) -> str:
    """Текст заявки для клиента (HTML)."""
    style = style or CLIENT_CARD_STYLE
    if style == "steps":
        return _card_steps(order)
    return _card_minimal(order)
