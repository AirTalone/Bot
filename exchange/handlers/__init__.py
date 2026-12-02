from aiogram import Dispatcher, F
from aiogram.filters import Filter
from aiogram.types import Message

from exchange.handlers import (
    admin,
    cc_admin,
    client,
    client_chat,
    common,
    emoji_tools,
    fallback,
    reports,
    staff,
    support,
    team,
    wallet,
)


class PrivateOrTopicInput(Filter):
    """
    Личка — всегда. Группа — только если сотрудник сейчас что-то вводит
    в этой теме (реквизиты, курс, причина, TxID…): кнопку нажали в теме,
    ответы пишутся туда же.
    """

    async def __call__(self, message: Message, raw_state: str | None = None) -> bool:
        if message.chat.type == "private":
            return True
        return raw_state is not None and message.chat.type in {"group", "supergroup"}


def setup_routers(dp: Dispatcher) -> None:
    # Сообщения клиентов — только в личке с ботом.
    # В рабочей группе: кнопки карточек, команды /stats, /chatid (роутер staff),
    # переписка в теме клиента (client_chat) и ввод сотрудника в теме (support/admin/wallet).
    for module in (common, client, fallback):
        module.router.message.filter(F.chat.type == "private")
    for module in (wallet, support, admin):
        module.router.message.filter(PrivateOrTopicInput())

    dp.include_router(staff.router)
    # /cc и /cctoken — раньше всех: работают в любом состоянии диалога
    dp.include_router(cc_admin.router)
    # /emoji — ID премиум-эмодзи и стикеров (админ, личка)
    dp.include_router(emoji_tools.router)
    # /team (главный админ), /myid — тоже в любом состоянии диалога
    dp.include_router(team.router)
    # /report — деньги за период (админы, личка)
    dp.include_router(reports.router)
    # Ответы сотрудников из темы клиента → клиенту (группа-форум).
    # Пока сотрудник вводит что-то в теме, его сообщения идут дальше — в support/admin/wallet
    dp.include_router(client_chat.router)
    dp.include_router(common.router)
    dp.include_router(client.router)
    dp.include_router(wallet.router)
    dp.include_router(support.router)
    dp.include_router(admin.router)
    # Последним: любое «непонятное» сообщение вне сценария → меню как /start
    dp.include_router(fallback.router)
