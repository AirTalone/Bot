"""
Бухгалтерия: деньги по каждой завершённой заявке и итоги за период.

Модель (CryptoCards): клиент платит рубли R; мы закрываем ими выплаты на CryptoCards,
и CC начисляет USDT по своему курсу + CC_EDGE_PERCENT (2%) сверху:
    себестоимость 1 USDT  cost = CC / (1 + 2%)   (в заявке: extra.effective_cost)
    начислено CC          R / cost               USDT
    доход площадки (2%)   R / cost − R / CC      USDT
Клиенту по курсу полагается amount_usdt; из них NETWORK_FEE_USDT (1 USDT) — комиссия
сети, её платит клиент: отправляем amount_usdt − 1, ещё 1 уходит сети. Итого уходит
ровно amount_usdt, поэтому:
    прибыль до тимлида    начислено CC − amount_usdt
    наша наценка          прибыль до тимлида − доход площадки (может быть < 0)
    тимлиду               TEAMLEAD_PERCENT (10%) от дохода площадки
    чистая прибыль        прибыль до тимлида − тимлиду
Всё в USDT; рубли — ≈ по курсу CC заявки. Курс CC берётся на момент создания заявки
(extra.cryptocards / effective_cost). Заявки без курса CC (запасная формула Rapira)
в прибыль не входят — считаются отдельно («без курса CC»).
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from html import escape
from zoneinfo import ZoneInfo

from exchange.client_card import fmt_rub
from exchange.models import Order

MSK = ZoneInfo("Europe/Moscow")


def _num(value: object) -> float | None:
    try:
        number = float(value) if value is not None else None
    except (TypeError, ValueError):
        return None
    return number if number and number > 0 else None


@dataclass
class OrderMoney:
    order: Order
    known: bool  # есть курс CC → можно посчитать прибыль
    actual: bool = False  # цифры с карточки заявки CC (а не расчёт по 2%)
    cc_rate: float | None = None
    usdt_from_cc: float = 0.0
    platform_income: float = 0.0
    markup: float = 0.0
    profit_before_teamlead: float = 0.0
    teamlead: float = 0.0
    net_profit: float = 0.0

    @property
    def net_profit_rub(self) -> float:
        return self.net_profit * (self.cc_rate or 0.0)


def order_money(order: Order, teamlead_percent: float) -> OrderMoney:
    """
    Фактические цифры заявки CC (extra.cc_usd — «сумма, $», extra.cc_income — «доход, $»)
    важнее расчёта: CC платит не всегда 2% (бывает 1.27%). Нет их — оценка по курсу CC
    на момент создания заявки и CC_EDGE_PERCENT.
    """
    extra = order.extra or {}
    cc_usd = _num(extra.get("cc_usd"))
    cc_income = _num(extra.get("cc_income"))
    if cc_usd is not None and cc_income is not None:
        before = cc_usd + cc_income - order.amount_usdt
        teamlead = cc_income * teamlead_percent / 100
        return OrderMoney(
            order=order, known=True, actual=True,
            cc_rate=order.amount_rub / cc_usd,
            usdt_from_cc=cc_usd + cc_income,
            platform_income=cc_income,
            markup=before - cc_income,
            profit_before_teamlead=before,
            teamlead=teamlead,
            net_profit=before - teamlead,
        )
    cc = _num(extra.get("cryptocards"))
    cost = _num(extra.get("effective_cost"))
    if cc is None or cost is None:
        return OrderMoney(order=order, known=False)
    usdt_from_cc = order.amount_rub / cost
    platform = usdt_from_cc - order.amount_rub / cc
    before = usdt_from_cc - order.amount_usdt
    teamlead = platform * teamlead_percent / 100
    return OrderMoney(
        order=order,
        known=True,
        cc_rate=cc,
        usdt_from_cc=usdt_from_cc,
        platform_income=platform,
        markup=before - platform,
        profit_before_teamlead=before,
        teamlead=teamlead,
        net_profit=before - teamlead,
    )


@dataclass
class Report:
    title: str
    completed: int = 0
    cancelled: int = 0
    turnover_rub: float = 0.0
    sent_usdt: float = 0.0  # отправлено клиентам (за вычетом комиссии сети)
    network_fees: float = 0.0
    usdt_from_cc: float = 0.0
    platform_income: float = 0.0
    markup: float = 0.0
    profit_before_teamlead: float = 0.0
    teamlead: float = 0.0
    net_profit: float = 0.0
    net_profit_rub: float = 0.0
    unknown: int = 0  # завершены без курса CC — прибыль не посчитана
    estimated: int = 0  # посчитаны по 2% (нет фактических цифр заявки CC)
    by_staff: dict[str, list[float]] = field(default_factory=dict)  # имя → [заявок, ₽]
    # аккаунт CC → [заявок, ₽, доход площадки USDT]; «?» — заявка CC ещё не найдена
    by_account: dict[str, list[float]] = field(default_factory=dict)


def build_report(
    title: str,
    completed: list[Order],
    cancelled_count: int,
    teamlead_percent: float,
    owners: dict[int, tuple[int, str]] | None = None,
) -> Report:
    rep = Report(title=title, completed=len(completed), cancelled=cancelled_count)
    for order in completed:
        rep.turnover_rub += order.amount_rub
        rep.sent_usdt += order.payout_usdt
        rep.network_fees += order.amount_usdt - order.payout_usdt
        money = order_money(order, teamlead_percent)
        if money.known:
            if not money.actual:
                rep.estimated += 1
            rep.usdt_from_cc += money.usdt_from_cc
            rep.platform_income += money.platform_income
            rep.markup += money.markup
            rep.profit_before_teamlead += money.profit_before_teamlead
            rep.teamlead += money.teamlead
            rep.net_profit += money.net_profit
            rep.net_profit_rub += money.net_profit_rub
        else:
            rep.unknown += 1
        account = str((order.extra or {}).get("cc_account") or "?")
        acc = rep.by_account.setdefault(account, [0, 0.0, 0.0])
        acc[0] += 1
        acc[1] += order.amount_rub
        acc[2] += money.platform_income if money.known else 0.0
        owner = (owners or {}).get(order.id)
        name = owner[1] if owner else "—"
        item = rep.by_staff.setdefault(name, [0, 0.0])
        item[0] += 1
        item[1] += order.amount_rub
    return rep


def _usdt(value: float) -> str:
    return f"{value:,.2f}".replace(",", " ")


def format_report(rep: Report, teamlead_percent: float) -> str:
    if not rep.completed and not rep.cancelled:
        return f"📊 <b>{escape(rep.title)}</b>\nЗаявок не было."
    lines = [
        f"📊 <b>{escape(rep.title)}</b>",
        f"Заявок: <b>{rep.completed}</b> завершено · {rep.cancelled} отменено / истекло",
        "",
        "<blockquote>"
        f"💵 Оборот: <b>{fmt_rub(round(rep.turnover_rub))} ₽</b>\n"
        f"📤 Отправлено клиентам: <b>{_usdt(rep.sent_usdt)} USDT</b>\n"
        f"🌐 Комиссия сети (платят клиенты): {_usdt(rep.network_fees)} USDT\n"
        f"🏦 Начислено CryptoCards: {_usdt(rep.usdt_from_cc)} USDT"
        "</blockquote>",
        "<blockquote>"
        f"🏷 Доход площадки: <b>{_usdt(rep.platform_income)} USDT</b>\n"
        f"💹 Наша наценка: {rep.markup:+.2f} USDT\n"
        f"🧮 Прибыль до тимлида: {_usdt(rep.profit_before_teamlead)} USDT\n"
        f"👤 Тимлиду {teamlead_percent:g}% от дохода площадки: −{_usdt(rep.teamlead)} USDT\n"
        f"💰 <b>Чистая прибыль: {_usdt(rep.net_profit)} USDT</b>"
        f" ≈ {fmt_rub(round(rep.net_profit_rub))} ₽"
        "</blockquote>",
    ]
    if rep.estimated:
        lines.append(
            f"ℹ️ {rep.estimated} из {rep.completed} — оценка по 2% "
            "(заявка CC ещё не найдена в кабинете)"
        )
    if rep.unknown:
        lines.append(
            f"⚠️ {rep.unknown} заявк. без курса CC (запасная формула) — в прибыль не вошли"
        )
    if any(name != "?" for name in rep.by_account):
        accounts = "\n".join(
            (f"• Аккаунт {escape(name)} — {int(c)} · {fmt_rub(round(rub))} ₽ · доход {_usdt(inc)} USDT"
             if name != "?" else f"• Заявка CC не найдена — {int(c)} · {fmt_rub(round(rub))} ₽")
            for name, (c, rub, inc) in sorted(rep.by_account.items())
        )
        lines += ["", "<b>По аккаунтам CC</b>", accounts]
    if rep.by_staff:
        staff = "\n".join(
            f"• {escape(name)} — {int(count)} · {fmt_rub(round(rub))} ₽"
            for name, (count, rub) in sorted(rep.by_staff.items(), key=lambda x: -x[1][1])
        )
        lines += ["", "<b>По сотрудникам</b>", staff]
    return "\n".join(lines)


# ───────────── периоды (по Москве) ─────────────

def day_bounds(day: datetime) -> tuple[datetime, datetime]:
    """Начало и конец суток по Москве (в UTC)."""
    start = day.astimezone(MSK).replace(hour=0, minute=0, second=0, microsecond=0)
    return start.astimezone(timezone.utc), (start + timedelta(days=1)).astimezone(timezone.utc)


def month_bounds(day: datetime) -> tuple[datetime, datetime]:
    """Календарный месяц по Москве, в котором лежит day (в UTC)."""
    local = day.astimezone(MSK)
    start = local.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    nxt = (start + timedelta(days=32)).replace(day=1)
    return start.astimezone(timezone.utc), nxt.astimezone(timezone.utc)


MONTHS = ("январь", "февраль", "март", "апрель", "май", "июнь", "июль",
          "август", "сентябрь", "октябрь", "ноябрь", "декабрь")


async def period_data(db, settings, start: datetime, end: datetime, title: str) -> Report:
    completed = await db.list_completed_between(start, end)
    cancelled = await db.count_cancelled_between(start, end)
    owners = await db.owners_for(o.id for o in completed)
    return build_report(title, completed, cancelled, settings.teamlead_percent, owners)


async def period_report(db, settings, start: datetime, end: datetime, title: str) -> str:
    rep = await period_data(db, settings, start, end, title)
    return format_report(rep, settings.teamlead_percent)


def period_title(kind: str, now: datetime) -> tuple[str, datetime, datetime]:
    """kind: today | yesterday | week | month | prev_month → (заголовок, начало, конец)."""
    local = now.astimezone(MSK)
    if kind == "yesterday":
        start, end = day_bounds(now - timedelta(days=1))
        return f"Итоги за {(local - timedelta(days=1)):%d.%m}", start, end
    if kind == "week":
        _, end = day_bounds(now)
        start = end - timedelta(days=7)
        return "Итоги за 7 дней", start, end
    if kind == "month":
        start, end = month_bounds(now)
        return f"Итоги за {MONTHS[local.month - 1]} (с начала месяца)", start, end
    if kind == "prev_month":
        prev = local.replace(day=1) - timedelta(days=1)
        start, end = month_bounds(prev)
        return f"Итоги за {MONTHS[prev.month - 1]} {prev.year}", start, end
    start, end = day_bounds(now)
    return f"Итоги за сегодня, {local:%d.%m}", start, end


# ───────────── автоматические сводки ─────────────

DAILY_AT = (0, 5)  # 00:05 МСК — сводка за вчера; 1-го числа — ещё и за прошлый месяц


async def daily_reports_tick(
    db, settings, send, now: datetime | None = None, exporter=None
) -> list[str]:
    """
    Раз в минуту (из expire_loop): после 00:05 МСК отправить сводку за вчера
    и 1-го числа — за прошлый месяц. Что уже отправлено — в app_meta, поэтому
    перезапуск бота не шлёт повторно и не теряет пропущенную сводку.
    Возвращает отправленные тексты (для тестов).
    """
    now = now or datetime.now(timezone.utc)
    local = now.astimezone(MSK)
    if (local.hour, local.minute) < DAILY_AT:
        return []
    sent: list[str] = []
    yesterday = (local - timedelta(days=1)).strftime("%Y-%m-%d")
    if await db.get_meta("daily_report_day") != yesterday:
        title, start, end = period_title("yesterday", now)
        rep = await period_data(db, settings, start, end, title)
        text = format_report(rep, settings.teamlead_percent)
        await send(text)
        await db.set_meta("daily_report_day", yesterday)
        sent.append(text)
        if exporter is not None:
            from exchange.gsheet import DAILY_HEADER, DAILY_SHEET, daily_row

            day = (local - timedelta(days=1)).strftime("%d.%m.%Y")
            await exporter.append(DAILY_SHEET, DAILY_HEADER, [daily_row(day, rep)])
    if local.day == 1:
        prev = (local.replace(day=1) - timedelta(days=1)).strftime("%Y-%m")
        if await db.get_meta("monthly_report") != prev:
            title, start, end = period_title("prev_month", now)
            text = await period_report(db, settings, start, end, title)
            await send(text)
            await db.set_meta("monthly_report", prev)
            sent.append(text)
    return sent
