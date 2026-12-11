"""Сборка диспетчера. Порядок роутеров важен: первый подошедший обработчик забирает сообщение.

С 18.10.2026 в чате нет действий с задачами: staff — регистрация, справка,
администрирование; legacy — ответ на старые кнопки и на сообщения в личке."""

from aiogram import BaseMiddleware, Dispatcher

from .. import service
from . import legacy, staff
from .common import Ctx


class Me(BaseMiddleware):
    """Кладёт в обработчик `me` — сотрудника из справочника или None."""

    async def __call__(self, handler, event, data):
        user = data.get("event_from_user")
        data["me"] = service.get_user(data["ctx"].conn, user.id) if user else None
        return await handler(event, data)


def build(ctx: Ctx) -> Dispatcher:
    """Роутеры — объекты модулей, их можно подключить только к одному диспетчеру.
    Поэтому build зовётся один раз на процесс (тесты подменяют dp["ctx"])."""
    dp = Dispatcher()
    dp["ctx"] = ctx
    dp.message.outer_middleware(Me())
    dp.callback_query.outer_middleware(Me())
    dp.include_routers(
        staff.router,   # /start, /help, администрирование, привязка группы
        legacy.router,  # старые кнопки задач и прочее в личке — подсказка про Mini App
    )
    return dp
