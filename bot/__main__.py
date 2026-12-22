"""Запуск: python -m bot"""

from __future__ import annotations

import asyncio
import logging
import os

from aiogram import Bot, Dispatcher
from aiogram.client.default import DefaultBotProperties
from aiogram.types import BotCommand, BotCommandScopeAllPrivateChats, BotCommandScopeChat, LinkPreviewOptions

from .app import App
from .catchup import CatchUp
from .config import load_config
from .db import Database
from .forwarder import Forwarder
from .max_client import MaxService
from .posts import Posts
from .rules import RulesStore
from .settings import Settings
from .tg import callbacks, membership, menus, private
from .tg import posts as posts_ui

logger = logging.getLogger("bot")

OWNER_COMMANDS = [
    BotCommand(command="menu", description="Меню настроек"),
    BotCommand(command="status", description="Состояние"),
    BotCommand(command="post", description="Написать в чаты"),
    BotCommand(command="chats", description="Чаты Telegram и источники"),
    BotCommand(command="login", description="Войти в MAX"),
    BotCommand(command="kw", description="Ключевые слова"),
    BotCommand(command="ai", description="ИИ для спорных сообщений"),
    BotCommand(command="pending", description="Сообщения на модерации"),
    BotCommand(command="stats", description="Статистика за 7 дней"),
    BotCommand(command="help", description="Все команды"),
]
TRUSTED_COMMANDS = [
    BotCommand(command="chats", description="Мои чаты и что в них пересылать"),
]


async def cleanup_loop(db: Database) -> None:
    while True:
        await asyncio.sleep(24 * 3600)
        try:
            await db.cleanup()
        except Exception:  # noqa: BLE001
            logger.exception("cleanup failed")


async def main() -> None:
    cfg = load_config()
    logging.basicConfig(
        level=cfg.log_level,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    # Файлы с сессией MAX и настройками доступны только владельцу процесса.
    os.umask(0o077)

    db = Database(cfg.db_path)
    await db.open()
    rules = RulesStore(cfg.rules_path)
    settings = Settings(db, cfg)
    await settings.init_defaults()

    bot = Bot(
        cfg.bot_token,
        default=DefaultBotProperties(parse_mode="HTML", link_preview=LinkPreviewOptions(is_disabled=True)),
    )
    forwarder = Forwarder(bot, db, rules, settings, cfg)
    catchup = CatchUp(db, forwarder, cfg)
    posts = Posts(bot, db, settings, cfg)

    async def on_max_connected() -> None:
        try:
            await posts.resolve_outage()
        except Exception:  # noqa: BLE001 — досылка важнее объявления
            logger.exception("Не удалось закрыть объявление о сбое")
        await catchup.on_connected()

    async def notify_about_max(text: str, outage: bool = False) -> None:
        await forwarder.notify_owner(text, reply_markup=menus.outage_keyboard() if outage else None)

    max_service = MaxService(
        work_dir=cfg.max_dir,
        notify_owner=notify_about_max,
        on_message=forwarder.on_new,
        on_edit=forwarder.on_edit,
        on_delete=forwarder.on_delete,
        show_online=cfg.max_show_online,
        on_connected=on_max_connected,
    )
    forwarder.attach(max_service)
    app = App(cfg, bot, db, rules, settings, forwarder, max_service, posts)

    dp = Dispatcher(app=app)
    dp.include_routers(membership.router, posts_ui.router, private.router, callbacks.router)

    await bot.set_my_commands(TRUSTED_COMMANDS, scope=BotCommandScopeAllPrivateChats())
    await bot.set_my_commands(OWNER_COMMANDS, scope=BotCommandScopeChat(chat_id=cfg.owner_id))

    await catchup.report_downtime()
    phone = await settings.max_phone()
    if phone and max_service.has_session:
        await max_service.start(phone)
    else:
        await forwarder.notify_owner("👋 Бот запущен. Чтобы подключить MAX: /login")

    background = [
        asyncio.create_task(loop) for loop in (cleanup_loop(db), catchup.heartbeat_loop(), posts.timer_loop())
    ]
    try:
        await dp.start_polling(
            bot, allowed_updates=["message", "callback_query", "my_chat_member"]
        )
    finally:
        for task in background:
            task.cancel()
        await max_service.close()
        await db.close()
        await bot.session.close()


if __name__ == "__main__":
    asyncio.run(main())
