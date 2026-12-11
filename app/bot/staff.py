"""/start, /help, заявки, сотрудники, настройки, привязка группы. Всё, что делает администратор."""

import asyncio
from html import escape

from aiogram import F, Router
from aiogram.filters import Command, CommandObject, CommandStart
from aiogram.types import CallbackQuery, ForceReply, Message
from aiogram.types import InlineKeyboardButton as Btn

from .. import rules, service, settings
from .common import Ctx, after_change, edit, ensure_app_pin, send, sync_cards, try_delete
from .views import app_link_kb, kb, open_kb

router = Router()
private = F.chat.type == "private"

HELP = (
    "<b>Все действия с задачами — в приложении «Задачи»</b> (кнопка слева от поля ввода): "
    "поставить, принять, закрыть с отчётом, перенести срок, найти, посмотреть историю. "
    "Там же чек-листы.\n\n"
    "Здесь бот присылает уведомления и напоминания со ссылкой на задачу, "
    "в рабочей группе — карточки публичных задач.\n\n"
    "Перешлите боту сообщение или напишите текст — он предложит сделать из него задачу или список: "
    "откроется форма с этим текстом.\n\n"
    "/help — эта справка"
)
ADMIN_HELP = (
    "\n\n<b>Администратору</b>\n"
    "/staff — сотрудники и роли\n"
    "/settings — время сводки, напоминаний, тихие часы\n"
    "/bindgroup — в группе: сделать её группой задач"
)


def help_text(me) -> str:
    return HELP + (ADMIN_HELP if service.is_admin(me) else "")


@router.message(CommandStart(), private)
async def start(message: Message, command: CommandObject, ctx: Ctx, me):
    u = message.from_user
    if me is None or me["state"] == "pending":
        # Из tasks.env — только пока в боте нет администраторов (см. bootstrap_admin).
        is_admin = ctx.cfg.admin_id == u.id and not service.has_admins(ctx.conn)
        first = me is None
        me = service.register(ctx.conn, u.id, u.full_name, u.username, is_admin)
        if first:
            await notify_admins(ctx, me)
        await message.answer("Заявка отправлена администратору. Когда он подтвердит, бот напишет.")
        return
    if me["state"] != "active":
        await message.answer("Доступа нет. Обратитесь к администратору.")
        return
    service.register(ctx.conn, u.id, u.full_name, u.username, False)  # обновить имя
    arg = command.args or ""
    if arg.startswith("t") and arg[1:].isdigit():
        # Ссылка «Открыть в боте» со старых карточек — ведём в приложение.
        task = service.get_task(ctx.conn, int(arg[1:]))
        if task and rules.can_see(me, task):
            await message.answer(f"Задача #{task['id']} — в приложении.", reply_markup=open_kb(ctx, task["id"]))
        else:
            await message.answer("Задача не найдена.")
        return
    await message.answer(help_text(me))


@router.message(Command("help"), private)
async def help_(message: Message, me):
    await message.answer(help_text(me))


# --- заявки -----------------------------------------------------------------


def _request_kb(uid: int):
    return kb([
        [Btn(text=name, callback_data=f"reg:{uid}:{role}") for role, name in rules.ROLE_NAMES.items()],
        [Btn(text="Отклонить", callback_data=f"reg:{uid}:no")],
    ])


async def notify_admins(ctx: Ctx, user):
    who = escape(user["name"]) + (f" (@{user['username']})" if user["username"] else "")
    for a in service.admins(ctx.conn):
        await send(ctx, a["id"], f"Заявка: {who}. Какая роль?", _request_kb(user["id"]))


@router.callback_query(F.data.startswith("reg:"))
async def answer_request(call: CallbackQuery, ctx: Ctx, me):
    _, uid, role = call.data.split(":")
    uid = int(uid)
    try:
        if role == "no":
            user = service.reject_user(ctx.conn, me, uid)
            await edit(call.message, f"{escape(user['name'])}: заявка отклонена.")
        else:
            user = service.set_role(ctx.conn, me, uid, role)
            await edit(call.message, f"{escape(user['name'])}: {rules.ROLE_NAMES[role]}.")
            await send(ctx, uid, f"Доступ открыт. Ваша роль: {rules.ROLE_NAMES[role]}.\n\n"
                       + help_text(user))
    except service.Denied as e:
        await call.answer(str(e), show_alert=True)
        return
    await call.answer()


# --- сотрудники -------------------------------------------------------------

STATE_NAMES = {"pending": "ждёт", "active": "", "disabled": "отключён", "rejected": "отклонён"}


def _staff_list_kb(conn):
    users = conn.execute("SELECT * FROM users ORDER BY state <> 'active', name").fetchall()
    rows = []
    for u in users:
        label = u["name"]
        extra = [rules.ROLE_NAMES.get(u["role"], ""), STATE_NAMES[u["state"]], "админ" if u["is_admin"] else ""]
        extra = ", ".join(x for x in extra if x)
        rows.append([Btn(text=f"{label} · {extra}" if extra else label, callback_data=f"usr:{u['id']}")])
    return kb(rows)


def _user_card(conn, user):
    text = (
        f"<b>{escape(user['name'])}</b>"
        + (f" @{escape(user['username'])}" if user["username"] else "")
        + f"\nРоль: {rules.ROLE_NAMES.get(user['role'], 'не назначена')}"
        + (f"\nСостояние: {STATE_NAMES[user['state']]}" if user["state"] != "active" else "")
        + ("\nАдминистратор" if user["is_admin"] else "")
    )
    open_n = len(service.open_tasks_of(conn, user["id"]))
    if open_n:
        text += f"\nОткрытых задач: {open_n}"
    uid = user["id"]
    rows = [[
        Btn(text=("• " if user["role"] == r else "") + n, callback_data=f"usr:{uid}:role:{r}")
        for r, n in rules.ROLE_NAMES.items()
    ]]
    rows.append([Btn(
        text="Снять администратора" if user["is_admin"] else "Сделать администратором",
        callback_data=f"usr:{uid}:adm",
    )])
    if user["state"] == "active":
        rows.append([Btn(text="Отключить (уволен)", callback_data=f"usr:{uid}:off")])
    elif user["state"] == "disabled":
        rows.append([Btn(text="Включить снова", callback_data=f"usr:{uid}:on")])
    rows.append([Btn(text="← Все сотрудники", callback_data="usr:list")])
    return text, kb(rows)


@router.message(Command("staff"), private)
async def staff(message: Message, ctx: Ctx, me):
    if not service.is_admin(me):
        return
    await message.answer("Сотрудники:", reply_markup=_staff_list_kb(ctx.conn))


@router.callback_query(F.data.startswith("usr:"))
async def staff_action(call: CallbackQuery, ctx: Ctx, me):
    if not service.is_admin(me):
        await call.answer("Это может только администратор.", show_alert=True)
        return
    parts = call.data.split(":")
    conn = ctx.conn
    if parts[1] == "list":
        await edit(call.message, "Сотрудники:", _staff_list_kb(conn))
        await call.answer()
        return
    uid = int(parts[1])
    op = parts[2] if len(parts) > 2 else None
    try:
        if op == "role":
            service.set_role(conn, me, uid, parts[3])
        elif op == "adm":
            user = service.get_user(conn, uid)
            service.set_admin(conn, me, uid, not user["is_admin"])
        elif op == "on":
            service.enable_user(conn, me, uid)
        elif op == "off" and len(parts) == 3:
            if service.open_tasks_of(conn, uid) or service.has_assigned_schedules(conn, uid):
                people = service.handover_candidates(conn, uid)
                if not people:
                    raise service.Denied("Некому передать работу. Сначала назначьте другого действующего "
                                         "постановщика или администратора.")
                rows = [[Btn(text=u["name"], callback_data=f"usr:{uid}:off:{u['id']}")] for u in people]
                rows.append([Btn(text="← Назад", callback_data=f"usr:{uid}")])
                await edit(call.message, "Кому из постановщиков или администраторов передать открытые задачи и расписания сотрудника?", kb(rows))
                await call.answer()
                return
            member_of = [t["id"] for t in service.member_tasks_of(conn, uid)]
            service.disable_user(conn, me, uid, None)
            for tid in member_of:  # соисполнитель вышел из команды — остальные узнают
                await after_change(ctx, service.get_task(conn, tid), me, "team_changed")
        elif op == "off":
            member_of = [t["id"] for t in service.member_tasks_of(conn, uid)]
            moved = service.disable_user(conn, me, uid, int(parts[3]))
            for t in moved:
                await after_change(ctx, t, me, "reassigned", also=(uid,), full=(t["executor_id"],))
            for tid in member_of:
                await after_change(ctx, service.get_task(conn, tid), me, "team_changed")
    except service.Denied as e:
        await call.answer(str(e), show_alert=True)
        return
    text, markup = _user_card(conn, service.get_user(conn, uid))
    await edit(call.message, text, markup)
    await call.answer()


# --- настройки --------------------------------------------------------------


def _settings_view(conn):
    lines = ["<b>Настройки</b>"]
    rows = []
    for key, label in settings.LABELS.items():
        value = settings.get(conn, key)
        lines.append(f"{label}: <b>{escape(value)}</b>")
        rows.append([Btn(text=label, callback_data=f"set:{key}")])
    group = settings.group_chat_id(conn)
    lines.append(f"Группа задач: {'привязана' if group else 'не привязана (/bindgroup в группе)'}")
    return "\n".join(lines), kb(rows)


@router.message(Command("settings"), private)
async def settings_cmd(message: Message, ctx: Ctx, me):
    if not service.is_admin(me):
        return
    text, markup = _settings_view(ctx.conn)
    await message.answer(text, reply_markup=markup)


def _setting_prompt(key: str) -> str:
    """Начало вопроса о настройке — по нему ответ узнаёт, что меняем.
    Ожидание не хранится в базе: ответ на вопрос и есть ввод (18.10.2026)."""
    return f"⚙️ {settings.LABELS[key]}:"


async def setting_reply(message: Message, me):
    """Фильтр: администратор ответил на вопрос о настройке — отдаёт её ключ.
    async обязательно: синхронный фильтр aiogram зовёт в другом потоке."""
    replied = message.reply_to_message
    if not service.is_admin(me) or replied is None or not replied.from_user.is_bot:
        return False
    key = next((k for k in settings.LABELS if (replied.text or "").startswith(_setting_prompt(k))), None)
    return {"key": key} if key else False


async def _ask_setting(ctx: Ctx, chat_id: int, key: str, note: str):
    await send(ctx, chat_id, f"{_setting_prompt(key)} {note}\nНапишите новое значение ответом на это сообщение.",
               ForceReply(input_field_placeholder=settings.get(ctx.conn, key)))


@router.callback_query(F.data.startswith("set:"))
async def settings_pick(call: CallbackQuery, ctx: Ctx, me):
    if not service.is_admin(me):
        await call.answer("Это может только администратор.", show_alert=True)
        return
    key = call.data.split(":", 1)[1]
    await _ask_setting(ctx, me["id"], key, f"сейчас <b>{escape(settings.get(ctx.conn, key))}</b>.")
    await call.answer()


@router.message(private, F.text, setting_reply)
async def apply_setting(message: Message, ctx: Ctx, key: str):
    """Новое значение настройки. Ошибка — тот же вопрос заново с причиной."""
    try:
        settings.set_value(ctx.conn, key, message.text)
    except ValueError as e:
        await _ask_setting(ctx, message.chat.id, key, f"{escape(str(e))}.")
        return
    text, markup = _settings_view(ctx.conn)
    await message.answer("Сохранено.\n\n" + text, reply_markup=markup)


# --- группа -----------------------------------------------------------------

APP_REPLY_TTL = 60  # секунд живёт ответ на /app в группе
_pending: set = set()  # отложенные удаления — ссылка, чтобы задачу не собрал сборщик мусора


async def _drop_later(ctx: Ctx, message):
    await asyncio.sleep(APP_REPLY_TTL)
    await try_delete(ctx, message.chat.id, message.message_id)


@router.message(Command("app"), F.chat.type.in_({"group", "supergroup"}))
async def open_app(message: Message, ctx: Ctx):
    """Кнопка «/» в группе задач — ссылка на приложение (18.10.2026), запасной
    путь к закрепу. Задач команда не касается. Команду удаляем сразу (бот —
    администратор с правом «Удаление сообщений»), свой ответ — через минуту,
    чтобы успели нажать."""
    if message.chat.id != settings.group_chat_id(ctx.conn) or not ctx.cfg.webapp_name:
        return
    await try_delete(ctx, message.chat.id, message.message_id)
    sent = await send(ctx, message.chat.id, "Задачи — в приложении:", app_link_kb(ctx))
    if sent is not None:
        job = asyncio.create_task(_drop_later(ctx, sent))
        _pending.add(job)
        job.add_done_callback(_pending.discard)


@router.message(F.pinned_message, F.chat.type.in_({"group", "supergroup"}))
async def own_pin_notice(message: Message, ctx: Ctx):
    """Служебная строка «бот закрепил сообщение» о закрепе со ссылкой на
    приложение — лишняя в чате, убираем. Чужие закрепы не трогаем."""
    if message.from_user is not None and message.from_user.id == ctx.bot.id:
        await try_delete(ctx, message.chat.id, message.message_id)


@router.message(Command("bindgroup"), F.chat.type.in_({"group", "supergroup"}))
async def bind_group(message: Message, ctx: Ctx, me):
    if not service.is_admin(me):
        return
    old = settings.group_chat_id(ctx.conn)
    settings.set_value(ctx.conn, "group_chat_id", str(message.chat.id))
    text = "Эта группа — группа задач. Публичные задачи будут появляться здесь."
    # Всегда, а не только при смене группы: повторный /bindgroup доделывает
    # прерванный перенос и публикует задачи без карточки.
    moved = await sync_cards(ctx)
    if old and old != message.chat.id:
        text += (f"\nИз прежней группы перенесено открытых задач: {moved}. "
                 "Закрытые остались там как история.")
    elif moved:
        text += f"\nОпубликовано открытых задач: {moved}."
    await ensure_app_pin(ctx, again=True)
    await message.answer(text)


@router.message(F.migrate_to_chat_id)
async def group_migrated(message: Message, ctx: Ctx):
    """Группа стала супергруппой — у неё новый id. Старый чат только для чтения:
    карточки публикуем заново в новом."""
    if settings.group_chat_id(ctx.conn) != message.chat.id:
        return
    settings.set_value(ctx.conn, "group_chat_id", str(message.migrate_to_chat_id))
    await sync_cards(ctx)
