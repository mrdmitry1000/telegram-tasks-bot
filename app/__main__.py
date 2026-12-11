"""Запуск: `python -m app`. Бот, Mini App и напоминания — в одном процессе,
чтобы в базу писал кто-то один."""

import asyncio
import logging

import uvicorn
from aiogram import Bot
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.exceptions import TelegramAPIError
from aiogram.types import (BotCommand, BotCommandScopeAllGroupChats,
                           BotCommandScopeAllPrivateChats, MenuButtonWebApp, WebAppInfo)

from . import bot as bot_pkg
from . import config, db, reminders, service, web
from .bot import common as bot_common
from .bot.common import Ctx


async def set_commands(bot: Bot):
    """Подсказки при наборе «/». Команд задач нет (18.10.2026): всё в Mini App.
    Команды администратора — только в /help у него; в группе — ссылка на приложение."""
    try:
        await bot.set_my_commands(
            [BotCommand(command="app", description="Открыть приложение «Задачи»")],
            scope=BotCommandScopeAllGroupChats(),
        )
        await bot.set_my_commands(
            [BotCommand(command="help", description="Как пользоваться")],
            scope=BotCommandScopeAllPrivateChats(),
        )
    except TelegramAPIError as e:
        logging.warning("список команд не поставился: %s", e)


async def main():
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    cfg = config.load()
    conn = db.connect(cfg.db_path)
    if service.bootstrap_admin(conn, cfg.admin_id):
        logging.info("администраторов не было — назначен %s из TASKS_ADMIN_ID", cfg.admin_id)
    bot = Bot(cfg.token, default=DefaultBotProperties(parse_mode=ParseMode.HTML,
                                                      link_preview_is_disabled=True))
    me = await bot.get_me()
    if cfg.webapp_url:
        # Кнопка слева от поля ввода в личке — Mini App без команд и ссылок.
        try:
            await bot.set_chat_menu_button(menu_button=MenuButtonWebApp(
                text="Задачи", web_app=WebAppInfo(url=cfg.webapp_url)))
        except TelegramAPIError as e:
            logging.warning("кнопка Mini App не поставилась: %s", e)
    await set_commands(bot)
    ctx = Ctx(conn=conn, bot=bot, cfg=cfg, bot_username=me.username)
    # Прерванный перенос карточек в группу (сбой посреди /bindgroup) — доделать;
    # закрепа со ссылкой на приложение в группе нет — опубликовать.
    try:
        await bot_common.sync_cards(ctx)
        await bot_common.ensure_app_pin(ctx)
    except Exception:
        logging.exception("карточки и закреп группы при запуске")
    dp = bot_pkg.build(ctx)
    server = uvicorn.Server(uvicorn.Config(web.create_app(ctx), host=cfg.host, port=cfg.port,
                                           log_level="warning"))
    jobs = [
        asyncio.create_task(dp.start_polling(bot, handle_signals=False,
                                             allowed_updates=dp.resolve_used_update_types())),
        asyncio.create_task(server.serve()),
        asyncio.create_task(reminders.run(ctx)),
    ]
    try:
        # Если одна часть остановилась, завершаем процесс для перезапуска.
        done, pending = await asyncio.wait(jobs, return_when=asyncio.FIRST_COMPLETED)
        for job in pending:
            job.cancel()
        for job in done:
            job.result()
    finally:
        await bot.session.close()
        conn.close()


if __name__ == "__main__":
    asyncio.run(main())
