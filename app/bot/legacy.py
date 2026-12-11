"""Остатки чатового интерфейса задач (до 18.10.2026) — без изменения задач.

С 18.10.2026 задачи создаются и меняются только в Mini App. Здесь:
- ответ на нажатия старых кнопок (`t:`, `d:`, `p:`, `rp:`, `f:`, `in:cancel`…):
  задача не меняется, человеку — что действия теперь в приложении;
- ответ на сообщения в личке: текст (свой или пересланный) — кнопки «Задача» /
  «Список», которые открывают форму Mini App с этим текстом (03.11.2026, app/inbox.py);
  остальное — подсказка, что действия в приложении.

Клавиатуры с известных старых сообщений сняты один раз при выкатке 18.10.2026
(отметка chat_ui_retired в marks), затем таблицы прежнего интерфейса удалены
(db.LEGACY_TABLES). Остальные старые кнопки ловит old_button.
"""

import logging

from aiogram import F, Router
from aiogram.exceptions import TelegramAPIError
from aiogram.types import CallbackQuery, Message
from aiogram.types import InlineKeyboardButton as Btn
from aiogram.types import WebAppInfo

from .. import inbox, rules, service
from .common import NO_KB, Ctx, refresh_card
from .views import kb

log = logging.getLogger(__name__)
router = Router()

MOVED = "Действия с задачами теперь в приложении «Задачи» — кнопка слева от поля ввода в чате с ботом."


def app_kb(ctx: Ctx):
    if not ctx.cfg.webapp_url:
        return None
    return kb([[Btn(text="📱 Открыть «Задачи»", web_app=WebAppInfo(url=ctx.cfg.webapp_url))]])


@router.callback_query()
async def old_button(call: CallbackQuery, ctx: Ctx):
    """Любая кнопка, которую не забрал staff, — из прежнего интерфейса. Задачу
    не трогаем; клавиатуру снимаем, чтобы на неё больше не нажимали, а карточку
    группы приводим к нынешнему виду (там остаётся ссылка на задачу)."""
    await call.answer(MOVED, show_alert=True)
    message = call.message
    if message is None or not hasattr(message, "chat"):
        return
    task = service.task_by_card(ctx.conn, message.chat.id, message.message_id)
    try:
        if task is not None:
            await refresh_card(ctx, task)
        else:
            await ctx.bot.edit_message_reply_markup(chat_id=message.chat.id, message_id=message.message_id,
                                                    reply_markup=NO_KB)
    except TelegramAPIError as e:
        log.info("старые кнопки %s/%s не снять: %s", message.chat.id, message.message_id, e)


def forward_note(message: Message) -> str | None:
    """«Переслано от …» — как в чатовой версии до 18.10.2026."""
    o = message.forward_origin
    if o is None:
        return None
    name = (
        getattr(o, "sender_user", None) and o.sender_user.full_name
        or getattr(o, "sender_user_name", None)
        or getattr(getattr(o, "chat", None) or getattr(o, "sender_chat", None), "title", None)
    )
    return f"Переслано от {name}" if name else "Переслано"


ASK = "Что сделать из этого сообщения? Кнопка откроет форму с этим текстом — останется выбрать исполнителя и срок."


@router.message(F.chat.type == "private")
async def not_here(message: Message, ctx: Ctx, me):
    """Текст или подпись в личке — предложить задачу или список формой Mini App.
    Команды (/task, /tasks, /find, /t12…) и сообщения без текста — подсказка."""
    if not rules.is_active(me):
        await message.answer("Нажмите /start, чтобы получить доступ.")
        return
    text = (message.text or message.caption or "").strip()
    if not text or text.startswith("/") or not ctx.cfg.webapp_url:
        await message.answer(MOVED, reply_markup=app_kb(ctx))
        return
    inbox_id = inbox.save(ctx.conn, me["id"], text, forward_note(message))
    url = f"{ctx.cfg.webapp_url}?inbox={inbox_id}&as="
    await message.reply(ASK, reply_markup=kb([[
        Btn(text="📝 Задача", web_app=WebAppInfo(url=url + "task")),
        Btn(text="📋 Список", web_app=WebAppInfo(url=url + "list")),
    ]]))
