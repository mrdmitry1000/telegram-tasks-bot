"""Общее для обработчиков: контекст, отправка, карточка в группе, уведомления.

Граница с 18.10.2026: Telegram показывает, Mini App изменяет. В группе —
одна обновляемая карточка публичной задачи без кнопок действий; в личке —
уведомления, которые только дописываются: старые не правятся и не удаляются.
"""

import logging
import sqlite3
from dataclasses import dataclass

from aiogram import Bot
from aiogram.types import InlineKeyboardMarkup
from aiogram.exceptions import TelegramAPIError, TelegramBadRequest, TelegramForbiddenError, TelegramNotFound

from .. import rules, service, settings
from ..config import Config
from . import views

log = logging.getLogger(__name__)

NO_KB = InlineKeyboardMarkup(inline_keyboard=[])  # правка с явным снятием клавиатуры


@dataclass
class Ctx:
    conn: sqlite3.Connection
    bot: Bot
    cfg: Config
    bot_username: str

    def tz(self):
        return settings.tz(self.conn)

    def app_link(self, task_id: int) -> str | None:
        if not self.cfg.webapp_name:
            return None
        return f"https://t.me/{self.bot_username}/{self.cfg.webapp_name}?startapp=task_{task_id}"


DELETED, GONE_FOREVER, RETRY = "deleted", "gone", "retry"


async def try_delete(ctx: Ctx, chat_id: int, message_id: int) -> str:
    """Удалить сообщение. Исход: deleted; gone — не удалить никогда (старше
    48 часов, нет прав, сообщения уже нет); retry — сеть или сбой Telegram."""
    try:
        await ctx.bot.delete_message(chat_id, message_id)
        return DELETED
    except (TelegramBadRequest, TelegramForbiddenError, TelegramNotFound) as e:
        log.info("не удалить %s/%s никогда: %s", chat_id, message_id, e)
        return GONE_FOREVER
    except TelegramAPIError as e:
        log.warning("временный сбой удаления %s/%s: %s", chat_id, message_id, e)
        return RETRY


# --- отправка ---------------------------------------------------------------


async def send(ctx: Ctx, chat_id: int, text: str, kb=None, **kw):
    """Отправка, которая не роняет обработчик: человек мог заблокировать бота."""
    try:
        return await ctx.bot.send_message(chat_id, views.fit(text), reply_markup=kb, **kw)
    except TelegramAPIError as e:
        log.warning("не отправилось в %s: %s", chat_id, e)
        return None


# Ошибки BadRequest, после которых доставлять некому — повтор бессмыслен.
GONE = ("chat not found", "user is deactivated", "bot was blocked", "bot can't initiate")


async def settle(chat_id: int, sending) -> bool:
    """Для напоминаний и копий: True — доставлено или не доставить в принципе
    (человек заблокировал бота, чата нет), False — временный сбой, повторить позже.

    Отметку «отправлено» ставят только после True — иначе сбой сети съедал
    напоминание навсегда (AUDIT.md, P1).
    """
    try:
        await sending
        return True
    except (TelegramForbiddenError, TelegramNotFound) as e:
        log.warning("не доставить в %s, повторять не буду: %s", chat_id, e)
        return True
    except TelegramBadRequest as e:
        if any(s in str(e) for s in GONE):
            log.warning("адресата %s нет, повторять не буду: %s", chat_id, e)
            return True
        # «message is too long», ошибка разметки и т. п.: сообщение НЕ создано —
        # не отмечаем как доставленное (09.10.2026).
        log.error("сообщение в %s не создано: %s", chat_id, e)
        return False
    except TelegramAPIError as e:
        log.warning("временный сбой доставки в %s, повторю: %s", chat_id, e)
        return False


async def deliver(ctx: Ctx, chat_id: int, text: str, kb=None) -> bool:
    """settle для текста."""
    return await settle(chat_id, ctx.bot.send_message(chat_id, views.fit(text), reply_markup=kb))


async def send_file(ctx: Ctx, chat_id: int, kind: str, file_id: str) -> bool:
    """Отправить файл по file_id. True — файл в чате; False — не отправлен."""
    method = {
        "photo": ctx.bot.send_photo,
        "video": ctx.bot.send_video,
        "voice": ctx.bot.send_voice,
    }.get(kind, ctx.bot.send_document)
    try:
        await method(chat_id, file_id)
        return True
    except TelegramAPIError as e:
        log.warning("файл не отправился в %s: %s", chat_id, e)
        return False


async def edit(message, text: str, kb=None):
    try:
        await message.edit_text(views.fit(text), reply_markup=kb)
    except TelegramBadRequest as e:
        if "not modified" not in str(e):
            raise


# --- карточка в группе ------------------------------------------------------


async def hide_card(ctx: Ctx, task):
    """Задача стала личной: карточку из группы удалить, а если нельзя (старше
    48 часов) — свернуть без кнопок, чтобы текст задачи не остался на виду."""
    outcome = await try_delete(ctx, task["card_chat_id"], task["card_message_id"])
    if outcome == GONE_FOREVER:
        try:
            await ctx.bot.edit_message_text(
                f"#{task['id']} — задача стала личной.", chat_id=task["card_chat_id"],
                message_id=task["card_message_id"], reply_markup=NO_KB,
            )
        except TelegramAPIError as e:
            log.warning("карточку #%s не свернуть: %s", task["id"], e)
    service.set_card(ctx.conn, task["id"], None, None)


async def sync_cards(ctx: Ctx) -> int:
    """Привести карточки к текущей группе: каждая открытая публичная задача без
    карточки или с карточкой в другом чате получает карточку в текущей группе,
    старая — пометку «переехала» без кнопок. Закрытые — история, не трогаем.

    Идемпотентна: вызывается при /bindgroup (всегда, не только при смене группы),
    при миграции в супергруппу и при запуске — прерванный перенос продолжится
    сам (09.10.2026). Возвращает, сколько карточек опубликовано.
    """
    conn = ctx.conn
    group = settings.group_chat_id(conn)
    if group is None:
        return 0
    rows = conn.execute(
        "SELECT * FROM tasks WHERE public = 1 AND status IN ('new', 'accepted')"
        " AND (card_chat_id IS NULL OR card_chat_id <> ?) ORDER BY id",
        (group,),
    ).fetchall()
    moved = 0
    for task in rows:
        if task["card_chat_id"] is not None and task["card_message_id"] is not None:
            text = views.task_text(ctx, task, group=True) + "\n\n<i>Задача переехала в другую группу.</i>"
            try:
                await ctx.bot.edit_message_text(
                    views.fit(text), chat_id=task["card_chat_id"], message_id=task["card_message_id"],
                    reply_markup=NO_KB,
                )
            except TelegramAPIError as e:
                log.warning("старая карточка #%s не правится: %s", task["id"], e)
        service.set_card(conn, task["id"], None, None)
        await refresh_card(ctx, service.get_task(conn, task["id"]))  # опубликует в текущей
        if service.get_task(conn, task["id"])["card_chat_id"] == group:
            moved += 1
    return moved


async def ensure_app_pin(ctx: Ctx, *, again: bool = False) -> bool:
    """Закреп в группе задач с кнопкой «📱 Открыть «Задачи»» — приложение
    в один тап, без сообщений в чате (18.10.2026). Где он, — в настройке
    app_pin. Есть в текущей группе — ничего не делаем; again (из /bindgroup) —
    прежний снимаем и удаляем, публикуем заново: так администратор вернёт
    закреп, если его сняли, а при переезде он переходит в новую группу."""
    conn = ctx.conn
    group = settings.group_chat_id(conn)
    kb = views.app_link_kb(ctx)
    if group is None or kb is None:
        return False
    old = settings.get(conn, "app_pin")
    if old.startswith(f"{group}:") and not again:
        return False
    if old:
        chat_id, message_id = map(int, old.split(":"))
        try:
            await ctx.bot.unpin_chat_message(chat_id, message_id=message_id)
        except TelegramAPIError as e:
            log.info("прежний закреп %s не снять: %s", old, e)
        await try_delete(ctx, chat_id, message_id)
    msg = await send(ctx, group, "📋 Задачи команды — в приложении.", kb)
    if msg is None:
        return False
    settings.set_value(conn, "app_pin", f"{group}:{msg.message_id}")
    try:
        await ctx.bot.pin_chat_message(group, msg.message_id, disable_notification=True)
    except TelegramAPIError as e:
        log.warning("закреп со ссылкой на приложение не закрепился: %s", e)
    return True


async def refresh_card(ctx: Ctx, task):
    """Публичная задача: правит карточку в группе, а если её нет — публикует.
    Личная: карточки в группе быть не должно — убираем (стала личной).
    Кнопок действий у карточки нет — только ссылка на задачу в Mini App."""
    if not task["public"]:
        if task["card_message_id"]:
            await hide_card(ctx, task)
        return
    group = settings.group_chat_id(ctx.conn)
    text = views.task_text(ctx, task, group=True)
    kb = views.open_kb(ctx, task["id"], group=True)
    # Карточка в другой группе (переехали, а старую удалили или бота из неё
    # выгнали) — открытую задачу публикуем в текущей. Ошибка Telegram здесь
    # не должна ронять Mini App и напоминания (09.10.2026).
    if task["card_message_id"] and (task["card_chat_id"] == group or task["status"] not in rules.OPEN):
        try:
            await ctx.bot.edit_message_text(
                views.fit(text), chat_id=task["card_chat_id"], message_id=task["card_message_id"],
                reply_markup=kb or NO_KB,
            )
            return
        except TelegramBadRequest as e:
            if "not modified" in str(e):
                return
            log.warning("карточка #%s не правится (%s), публикую заново", task["id"], e)
        except TelegramAPIError as e:
            log.warning("карточка #%s недоступна (%s), публикую заново", task["id"], e)
    elif task["card_message_id"]:
        log.info("карточка #%s в прежней группе — публикую в текущей", task["id"])
    if group is None:
        return
    msg = await send(ctx, group, text, kb)
    if msg:
        service.set_card(ctx.conn, task["id"], msg.chat.id, msg.message_id)


# --- уведомления ------------------------------------------------------------


async def after_change(ctx: Ctx, task, actor, kind: str, note: str | None = None, also=(), full=()):
    """После любого изменения: карточка в группе и уведомления участникам.

    Уведомление уходит всей команде задачи — автору, ответственному и
    соисполнителям, кроме того, кто действовал сам; also — кому ещё (прежний
    ответственный при смене, убранный из команды). Каждое уведомление — новое
    сообщение со ссылкой на задачу; прежние не правятся и не удаляются.

    Полная карточка — только когда человек узнаёт о задаче впервые: при создании
    и у тех, кто в full (новый ответственный, добавленный в команду). Остальным —
    две строки: что произошло и кто, и кнопка. Пояснение (комментарий, отчёт,
    причина, срок) берётся из журнала, если не передано.

    Человеку, у которого задачу забрали (личная, его убрали из команды или сменили
    ответственного), уходит нейтральная строка: без текста задачи, пояснения
    события, состава команды и ссылки.

    Всё содержимое — пояснение события, тексты и кому что — собирается до первого
    await. Пока ждём Telegram (правка карточки, отправка), другой участник может
    записать своё событие того же вида; уведомление об этом событии уже готово
    и чужого пояснения не получит."""
    conn = ctx.conn
    task = service.get_task(conn, task["id"]) or task
    if note is None and kind not in ("created", "edited"):
        note = service.last_note(conn, task["id"], kind, actor["id"])
    recipients = ({task["author_id"], task["executor_id"], *also, *(m["user_id"] for m in task["members"])}
                  - {actor["id"]})
    head = views.event_line(task, actor, kind, note)
    plans = []  # (кому, текст, кнопка, файлы отчёта)
    for uid in recipients:
        user = service.get_user(conn, uid)
        if not rules.is_active(user):
            continue
        if not rules.can_see(user, task):
            plans.append((uid, views.lost_access_line(task, kind), None, []))
            continue
        body = f"{head}\n\n{views.task_text(ctx, task, group=False)}" if kind == "created" or uid in full else head
        files = [(a["kind"], a["file_id"]) for a in service.report_files(conn, task["id"])] if kind == "done" else []
        plans.append((uid, body, views.open_kb(ctx, task["id"]), files))
    if kind != "comment":  # комментарий карточку в группе не меняет
        await refresh_card(ctx, task)
    for uid, body, kb, files in plans:
        await send(ctx, uid, body, kb)
        for file_kind, file_id in files:
            await send_file(ctx, uid, file_kind, file_id)
