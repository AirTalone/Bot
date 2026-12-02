"""
Telegram-бот обмена RUB → USDT.

Запуск:
  1. Создай бота у @BotFather
  2. Скопируй .env.example → .env и заполни BOT_TOKEN, ADMIN_IDS, SUPPORT_IDS
  3. pip install -r requirements.txt
  4. python bot.py
"""

from __future__ import annotations

import asyncio
import logging
import os
from typing import Awaitable, Callable

from aiogram import Bot, Dispatcher
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.fsm.strategy import FSMStrategy
from aiogram.types import BotCommand, MenuButtonCommands
from dotenv import load_dotenv

from exchange.client_card import client_card
from exchange.keyboards import client_order_kb
from exchange.config import load_settings
from exchange.context import AppContext, ContextMiddleware
from exchange.db import Database
from exchange.handlers import setup_routers
from exchange.rates import RateService
from exchange.rates.cryptocards import CcStore, default_cc_store_path
from exchange.payment_reminders import send_payment_reminders
from exchange.payment_timer import setup_payment_timer
from exchange.receipt import build_receipt_checker
from exchange.receipt.factory import set_alert_handler
from exchange.accounting import daily_reports_tick
from exchange.cc_transfers import CcLinker
from exchange.gsheet import SheetExporter, sync_orders
from exchange.notify import Notifier
from exchange.premium_emoji import setup_premium_emoji
from exchange.team import TEAM
from exchange.screen import setup_screen
from exchange.services import OrderService
from exchange.staff_card import stale_cancel_alert, stale_hold_alert
from exchange.staff_panel import StaffPanel
from exchange.statuses import CLIENT_VISIBLE_ACTIVE

# Какой файл настроек читать. По умолчанию .env (боевой).
# Для тестов: ENV_FILE=.env.test (так делает start_test.bat).
ENV_FILE = os.getenv("ENV_FILE", ".env")
# utf-8-sig: не ломаемся, если Блокнот сохранил файл с невидимым BOM в начале
load_dotenv(ENV_FILE, encoding="utf-8-sig")

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
)
logger = logging.getLogger(__name__)
if not os.path.exists(ENV_FILE):
    logger.warning("Файл настроек %s не найден — берутся только переменные окружения", ENV_FILE)
logger.info("Настройки загружены из %s", ENV_FILE)


async def _notify_client(bot: Bot, order) -> None:
    try:
        await bot.send_message(
            order.client_tg_id,
            client_card(order),
            parse_mode="HTML",
            reply_markup=client_order_kb(order),
        )
    except Exception:
        logger.exception("client notify failed for %s", order.public_id)


async def expire_loop(
    orders: OrderService,
    bot: Bot,
    db: Database,
    send_info: Callable[[str], Awaitable[None]],
    send_owner: Callable[[str], Awaitable[None]] | None = None,
    sheet: SheetExporter | None = None,
    cc_linker: CcLinker | None = None,
    interval_sec: int = 60,
) -> None:
    hours = orders.settings.order_max_age_hours
    while True:
        # 1. Не оплатил за 30 (60) мин после реквизитов → «Истекла»
        try:
            for order in await orders.expire_overdue():
                await _notify_client(bot, order)
        except Exception:
            logger.exception("expire_loop: payment deadline error")

        # 2. Ждёт оплату → напоминание клиенту каждые PAYMENT_REMINDER_MINUTES
        try:
            await send_payment_reminders(bot, db, orders.settings)
        except Exception:
            logger.exception("expire_loop: payment reminders error")

        # 3. Заявке больше ORDER_MAX_AGE_HOURS (8 ч): не оплачена → отмена,
        #    оплачена (чек / выплата / спор) → только алерт, один раз
        try:
            cancelled, stale = await orders.handle_stale()
            for order, was in cancelled:
                await _notify_client(bot, order)
                await send_info(stale_cancel_alert(order, hours=hours, was=was))
            for order in stale:
                owner = await db.get_owner(order.id)
                await send_info(
                    stale_hold_alert(order, hours=hours, owner=owner[1] if owner else None)
                )
        except Exception:
            logger.exception("expire_loop: stale orders error")

        # 4. Бухгалтерия: в 00:05 МСК сводка за вчера (1-го — и за месяц) главному админу
        if send_owner is not None:
            try:
                await daily_reports_tick(db, orders.settings, send_owner, exporter=sheet)
            except Exception:
                logger.exception("expire_loop: daily report error")
        # 5. Фактический доход CC: связать оплаченные заявки с заявками в кабинете CC
        if cc_linker is not None:
            try:
                for order, transfer in await cc_linker.run(db):
                    logger.info("%s ↔ CC #%s (аккаунт %s): доход %.3f $ (%.2f%%)",
                                order.public_id, transfer.id, transfer.account,
                                transfer.income, transfer.percent)
            except Exception:
                logger.exception("expire_loop: CC history error")
        # 6. Google Таблица: дописать новые завершённые заявки
        if sheet is not None and sheet.enabled:
            try:
                await sync_orders(sheet, db, orders.settings)
            except Exception:
                logger.exception("expire_loop: google sheet sync error")
        await asyncio.sleep(interval_sec)


async def rates_loop(rates: RateService, interval_sec: int) -> None:
    """Проверка курса строго раз в interval_sec (по часам, а не «пауза после запроса»)."""
    interval = max(15, interval_sec)
    loop = asyncio.get_running_loop()
    next_run = loop.time() + interval  # первый раз курс уже обновлён при старте
    while True:
        await asyncio.sleep(max(0.0, next_run - loop.time()))
        try:
            await rates.refresh()
        except Exception:
            logger.exception("rates_loop error")
        next_run += interval
        if next_run < loop.time():
            # Проверка заняла дольше интервала — следующую не откладываем в очередь
            next_run = loop.time()


async def main() -> None:
    settings = load_settings()
    if not settings.bot_token:
        raise SystemExit(
            "Не задан BOT_TOKEN.\n"
            "Создайте бота у @BotFather и пропишите токен в .env"
        )
    db = Database(settings.database_path)
    await db.connect()
    # Админы и саппорты, добавленные главным админом через /team
    TEAM.load(await db.list_team())
    if not settings.all_admin_ids():
        logger.warning("Нет ни одного админа — выплачивать USDT через /admin будет некому")
    if not settings.owner_ids:
        logger.warning("OWNER_IDS пуст — управлять командой через /team будет некому")
    receipt_checker = build_receipt_checker(settings)
    # Токен из /cctoken и последний хороший курс CC — data/cryptocards.json
    cc_store = CcStore(default_cc_store_path(settings.database_path))
    rate_service = RateService(settings, cc_store=cc_store)
    bot = Bot(token=settings.bot_token)

    # Алерты → чат инфы (+ копия в канал главного админа); команда → главному админу
    notifier = Notifier(bot, settings)
    send_info = notifier.info

    rate_service.on_alert = send_info
    # Алерты проверки чеков (кончился баланс FraudEx, неверный ключ) — туда же
    set_alert_handler(receipt_checker, send_info)
    await rate_service.refresh()
    order_service = OrderService(
        db=db,
        settings=settings,
        receipt_checker=receipt_checker,
        rates=rate_service,
    )

    # Панель сотрудников в рабочей группе: карточка заявки обновляется
    # после каждого изменения заявки
    panel = StaffPanel(bot, settings, db)
    order_service.on_change = panel.sync
    if panel.enabled:
        logger.info("Рабочая группа сотрудников: %s", settings.staff_chat_id)
        if await panel.topics_enabled():
            logger.info("В группе включены темы — у каждой заявки своя тема")
        else:
            logger.info("Темы в группе выключены — карточки заявок в общем чате")
        # Обновить карточки активных заявок (новый вид после обновления бота)
        for order in await db.list_by_statuses(CLIENT_VISIBLE_ACTIVE, limit=200):
            await panel.sync(order)
    else:
        logger.info("STAFF_CHAT_ID не задан — уведомления сотрудникам идут в личку")

    ctx = AppContext(
        settings=settings, db=db, orders=order_service, rates=rate_service,
        panel=panel, notify=notifier,
    )

    # Ввод сотрудника в теме группы — своё состояние для каждой темы
    dp = Dispatcher(storage=MemoryStorage(), fsm_strategy=FSMStrategy.USER_IN_TOPIC)
    dp.update.middleware(ContextMiddleware(ctx))
    # Каждое действие пользователя заменяет прошлое сообщение бота
    setup_screen(bot, dp)
    # Премиум-эмодзи: если Telegram их не даёт боту — те же сообщения с обычными
    setup_premium_emoji(bot)
    # Таймер «Осталось N мин» на карточке оплаты обновляется сам
    payment_timer = setup_payment_timer(bot, db)
    setup_routers(dp)

    # Меню команд слева от поля ввода в Telegram (без обязательного набора /start)
    await bot.set_my_commands(
        [
            BotCommand(command="start", description="Открыть меню"),
            BotCommand(command="menu", description="Открыть меню"),
            BotCommand(command="exchange", description="Новая заявка"),
            BotCommand(command="orders", description="Мои заявки"),
            BotCommand(command="rate", description="Курс"),
            BotCommand(command="help", description="Помощь"),
            BotCommand(command="support", description="Панель саппорта"),
            BotCommand(command="admin", description="Панель администратора"),
            BotCommand(command="stats", description="Статистика (сотрудники)"),
            BotCommand(command="trusted", description="Доверенные клиенты (сотрудники)"),
        ]
    )
    await bot.set_chat_menu_button(menu_button=MenuButtonCommands())

    # Бухгалтерия в Google Таблицу (GSHEET_ID + ключ сервисного аккаунта)
    sheet = SheetExporter(settings.gsheet_id, settings.gsheet_credentials)
    if settings.gsheet_id and not sheet.enabled:
        logger.warning("GSHEET_ID задан, но нет файла ключа %s — таблица не обновляется",
                       settings.gsheet_credentials)
    expire_task = asyncio.create_task(
        expire_loop(
            order_service, bot, db, send_info, send_owner=notifier.owner, sheet=sheet,
            cc_linker=CcLinker(
                rate_service.cc, rates=rate_service, accounts=settings.cc_history_accounts
            ),
        )
    )
    rates_task = asyncio.create_task(
        rates_loop(rate_service, settings.rate_refresh_sec)
    )
    timer_task = asyncio.create_task(payment_timer.loop())

    me = await bot.get_me()
    snap = rate_service.snapshot()
    logger.info(
        "Exchange bot @%s started; client_rate=%.4f mode=%s receipt=%s db=%s",
        me.username,
        snap.client,
        snap.mode,
        settings.receipt_provider
        + (
            f"+{receipt_checker.external.provider}"
            if getattr(receipt_checker, "external", None) is not None
            else ""
        ),
        settings.database_path,
    )
    try:
        await dp.start_polling(bot)
    finally:
        expire_task.cancel()
        rates_task.cancel()
        timer_task.cancel()
        await db.close()


if __name__ == "__main__":
    asyncio.run(main())
