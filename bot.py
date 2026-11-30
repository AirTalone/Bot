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

from aiogram import Bot, Dispatcher
from aiogram.fsm.storage.memory import MemoryStorage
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
from exchange.payment_timer import setup_payment_timer
from exchange.receipt import build_receipt_checker
from exchange.screen import setup_screen
from exchange.services import OrderService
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


async def expire_loop(orders: OrderService, bot: Bot, interval_sec: int = 60) -> None:
    while True:
        try:
            expired = await orders.expire_overdue()
            for order in expired:
                try:
                    await bot.send_message(
                        order.client_tg_id,
                        client_card(order),
                        parse_mode="HTML",
                        reply_markup=client_order_kb(order),
                    )
                except Exception:
                    logger.exception("expire notify failed for %s", order.public_id)
        except Exception:
            logger.exception("expire_loop error")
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
    if not settings.admin_ids:
        logger.warning("ADMIN_IDS пуст — выплачивать USDT через /admin будет некому")

    db = Database(settings.database_path)
    await db.connect()
    receipt_checker = build_receipt_checker(settings)
    # Токен из /cctoken и последний хороший курс CC — data/cryptocards.json
    cc_store = CcStore(default_cc_store_path(settings.database_path))
    rate_service = RateService(settings, cc_store=cc_store)
    bot = Bot(token=settings.bot_token)

    async def cc_alert(text: str) -> None:
        # Курс CC сломался / починился → чат инфы (INFO_CHAT_ID);
        # не задан или не получилось — всем админам в личку
        if settings.info_chat_id is not None:
            try:
                await bot.send_message(settings.info_chat_id, text, parse_mode="HTML")
                return
            except Exception:
                logger.exception(
                    "CC alert to INFO_CHAT_ID=%s failed — шлю админам",
                    settings.info_chat_id,
                )
        for admin_id in settings.admin_ids:
            try:
                await bot.send_message(admin_id, text, parse_mode="HTML")
            except Exception:
                logger.exception("CC alert to admin %s failed", admin_id)

    rate_service.on_alert = cc_alert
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
        panel=panel,
    )

    dp = Dispatcher(storage=MemoryStorage())
    dp.update.middleware(ContextMiddleware(ctx))
    # Каждое действие пользователя заменяет прошлое сообщение бота
    setup_screen(bot, dp)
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

    expire_task = asyncio.create_task(expire_loop(order_service, bot))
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
        settings.receipt_provider,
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
