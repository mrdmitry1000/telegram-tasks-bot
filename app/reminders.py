"""Раз в минуту: утренняя сводка, наступивший срок, непринятые задачи, резервная копия.

Что уже отправлено — отмечено в базе, поэтому перезапуск ничего не дублирует.
"""

import asyncio
import logging
from datetime import datetime, timedelta
from html import escape
from urllib.parse import quote

from aiohttp import ClientError
from aiogram.types import FSInputFile, InlineKeyboardButton, InlineKeyboardMarkup

from . import backup, inbox, recurring, releases, rules, service, settings
from .bot import views
from .bot.common import Ctx, deliver, refresh_card, settle
from .timeutil import fmt, in_quiet, now, parse_hhmm, to_db

log = logging.getLogger(__name__)


def _mark(conn, key: str) -> bool:
    """Отметить разовое действие. False — уже было."""
    with conn:
        cur = conn.execute("INSERT OR IGNORE INTO marks (key, created_at) VALUES (?, ?)", (key, to_db(now())))
    return cur.rowcount == 1


def _marked(conn, key: str) -> bool:
    return conn.execute("SELECT 1 FROM marks WHERE key = ?", (key,)).fetchone() is not None


async def run(ctx: Ctx):
    while True:
        try:
            await tick(ctx)
        except Exception:
            log.exception("напоминания")
        await asyncio.sleep(60)


async def tick(ctx: Ctx):
    conn = ctx.conn
    tz = settings.tz(conn)
    local = now().astimezone(tz)
    await maybe_backup(ctx, local)
    expire_parts(ctx)
    inbox.expire(ctx.conn)
    quiet = in_quiet(local.time(), parse_hhmm(settings.get(conn, "quiet_from")),
                     parse_hhmm(settings.get(conn, "quiet_to")))
    issue_recurring(conn, local)
    if quiet:
        return
    await send_recurring(ctx)
    await digest(ctx, local)
    await due_reached(ctx)
    await nag_unaccepted(ctx)
    await nag_members(ctx)
    await maybe_release_notice(ctx, local)


async def maybe_release_notice(ctx: Ctx, local: datetime):
    revision = ctx.cfg.release_revision
    conn = ctx.conn
    if not revision or not service.admins(conn) or not _mark(conn, f"release_checked:{local.date()}"):
        return
    try:
        tag = await releases.newer_release(revision)
    except (ClientError, TimeoutError, ValueError):
        log.warning("Не удалось проверить релиз GitHub. Следующая проверка завтра.")
        return
    if not tag:
        return
    instructions = f"{releases.REPOSITORY}/blob/main/deploy/docker/README.md"
    kb = InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text="Что изменилось", url=f"{releases.REPOSITORY}/releases/tag/{tag}"),
        InlineKeyboardButton(text="Как обновить", url=f"{instructions}#{quote('обновление')}"),
    ]])
    text = f"Доступно обновление бота задач <code>{tag.removeprefix('docker-')}</code>."
    for admin in service.admins(conn):
        uid = admin["id"]
        key = f"release_sent:{tag}:{uid}"
        if not _marked(conn, key) and service.is_admin(service.get_user(conn, uid)):
            if await deliver(ctx, uid, text, kb):
                _mark(conn, key)


def issue_recurring(conn, local):
    for row in conn.execute("SELECT id FROM schedules WHERE next_local IS NOT NULL").fetchall():
        try:
            recurring.issue(conn, row["id"], local)
        except service.Denied as e:
            # Например, изменились роли. Остальные серии продолжают работать.
            with conn:
                conn.execute("UPDATE schedules SET issue_error=? WHERE id=?", (str(e), row["id"]))


async def send_recurring(ctx):
    """После перезапуска продолжаем с недоставленных адресатов."""
    conn = ctx.conn
    for row in conn.execute("SELECT * FROM occurrence_notices ORDER BY task_id, recipient").fetchall():
        task = service.get_task(conn, row["task_id"])
        uid = row["recipient"]
        if uid == 0:
            if task["public"] and settings.group_chat_id(conn) and not task["card_message_id"]:
                await refresh_card(ctx, task)
                if not service.get_task(conn, task["id"])["card_message_id"]:
                    continue
        else:
            user = service.get_user(conn, uid)
            participants = {task["author_id"], task["executor_id"], *(m["user_id"] for m in task["members"])}
            if uid in participants and rules.can_see(user, task):
                text = "↻ Задача по расписанию\n\n" + views.task_text(ctx, task, group=False)
                if not await deliver(ctx, uid, text, views.open_kb(ctx, task["id"])):
                    continue
        with conn:
            conn.execute("DELETE FROM occurrence_notices WHERE task_id=? AND recipient=?", (task["id"], uid))


def expire_parts(ctx: Ctx):
    """Части отчёта, брошенные больше недели назад (закрыли вкладку, не дописали)."""
    with ctx.conn:
        ctx.conn.execute("DELETE FROM report_parts WHERE created_at < ?",
                         (to_db(now() - timedelta(days=7)),))


def _days(n: int) -> str:
    return "день" if n % 10 == 1 and n % 100 != 11 else (
        "дня" if 2 <= n % 10 <= 4 and not 12 <= n % 100 <= 14 else "дней")


async def digest(ctx: Ctx, local: datetime):
    """Сводка — каждому один раз в день: просрочено, сегодня, ближайшие N дней
    (настройка digest_ahead_days, 03.11.2026). Отметка на человека ставится после
    доставки (или если показывать нечего): сбой у одного не лишает сводки других
    и повторяется через минуту."""
    conn = ctx.conn
    if local.time() < parse_hhmm(settings.get(conn, "digest_time")):
        return
    end_of_day = local.replace(hour=0, minute=0, second=0, microsecond=0) + timedelta(days=1)
    ahead = settings.get_int(conn, "digest_ahead_days")
    until = end_of_day + timedelta(days=ahead)
    tz = local.tzinfo
    for user in service.active_users(conn):
        key = f"digest:{local.date()}:{user['id']}"
        if _marked(conn, key):
            continue
        rows = conn.execute(
            "SELECT * FROM tasks WHERE executor_id = ? AND status IN ('new', 'accepted')"
            " AND due_at < ? ORDER BY due_at",
            (user["id"], to_db(until)),
        ).fetchall()
        # Где человек соисполнитель и свою часть ещё не отметил — отдельным блоком.
        co_rows = conn.execute(
            "SELECT t.*, m.state AS my_state FROM tasks t JOIN task_members m ON m.task_id = t.id"
            " WHERE m.user_id = ? AND m.state <> 'done' AND t.status IN ('new', 'accepted')"
            " AND t.due_at < ? ORDER BY t.due_at",
            (user["id"], to_db(until)),
        ).fetchall()
        if rows or co_rows:
            current, tomorrow = to_db(now()), to_db(end_of_day)
            blocks = (
                ("⚠️ Просрочено", [t for t in rows if t["due_at"] < current]),
                ("📌 Сегодня", [t for t in rows if current <= t["due_at"] < tomorrow]),
                (f"🗓 Ближайшие {ahead} {_days(ahead)}", [t for t in rows if t["due_at"] >= tomorrow]),
            )
            parts = ["<b>Доброе утро! Ваши задачи</b>"]
            for title, group in blocks:
                if group:
                    parts.append(f"\n<b>{title}</b>")
                    parts += [f"{views.task_ref(ctx, t['id'])} {fmt(t['due_at'], tz)} — "
                              f"{escape(views.short(t['text']))}" for t in group]
            if co_rows:
                parts.append("\n<b>🤝 Вы соисполнитель</b>")
                parts += [f"{views.task_ref(ctx, t['id'])} {fmt(t['due_at'], tz)} — "
                          f"{escape(views.short(t['text']))}"
                          + (" · ждёт вашего принятия" if t["my_state"] == "new" else "") for t in co_rows]
            if not await deliver(ctx, user["id"], "\n".join(parts)):
                continue
        _mark(conn, key)


async def due_reached(ctx: Ctx):
    conn = ctx.conn
    rows = conn.execute(
        "SELECT * FROM tasks WHERE status IN ('new', 'accepted') AND due_notified = 0 AND due_at <= ?",
        (to_db(now()),),
    ).fetchall()
    for task in rows:
        executor = service.get_user(conn, task["executor_id"])
        author = service.get_user(conn, task["author_id"])
        head = "⏰ Срок наступил, задача не закрыта."
        text = f"{head}\n\n{views.task_text(ctx, task, group=False)}"
        ok = True
        # Вся команда: ответственный, автор и соисполнители, чья часть ещё не готова.
        recipients = [executor] + ([author] if author["id"] != executor["id"] else []) + [
            service.get_user(conn, m["user_id"]) for m in service.team(conn, task["id"]) if m["state"] != "done"]
        for user in recipients:
            if not rules.is_active(user):
                continue
            # Отметка на адресата: при повторе после частичного сбоя — только тому,
            # кому не дошло (09.10.2026).
            key = f"due:{task['id']}:{user['id']}"
            if _marked(conn, key):
                continue
            if await deliver(ctx, user["id"], text, views.open_kb(ctx, task["id"])):
                _mark(conn, key)
            else:
                ok = False
        if not ok:
            continue  # временный сбой — через минуту дошлём недоставленным
        with conn:
            conn.execute("UPDATE tasks SET due_notified = 1 WHERE id = ?", (task["id"],))
            # Отметки адресатов нужны только на время повторов: после возврата
            # на доработку «срок наступил» должен снова прийти обоим.
            conn.execute("DELETE FROM marks WHERE key LIKE ?", (f"due:{task['id']}:%",))
        # «просрочена» — в карточке группы; прежние сообщения в личке не правим
        await refresh_card(ctx, service.get_task(conn, task["id"]))


async def nag_unaccepted(ctx: Ctx):
    conn = ctx.conn
    current = now()
    rows = conn.execute(
        "SELECT * FROM tasks WHERE status = 'new' AND next_nag_at IS NOT NULL AND next_nag_at <= ?",
        (to_db(current),),
    ).fetchall()
    repeat = timedelta(minutes=settings.get_int(conn, "nag_repeat_min"))
    for task in rows:
        executor = service.get_user(conn, task["executor_id"])
        if rules.is_active(executor):
            head = "🔔 Задача ждёт, когда вы её примете."
            text = f"{head}\n\n{views.task_text(ctx, task, group=False)}"
            if not await deliver(ctx, executor["id"], text, views.open_kb(ctx, task["id"])):
                continue  # временный сбой — следующая попытка через минуту, а не через час
        with conn:
            conn.execute("UPDATE tasks SET next_nag_at = ? WHERE id = ?", (to_db(current + repeat), task["id"]))


async def nag_members(ctx: Ctx):
    """Соисполнитель ещё не подтвердил участие — те же сроки и повтор, что у ответственного."""
    conn = ctx.conn
    current = now()
    rows = conn.execute(
        "SELECT m.task_id, m.user_id FROM task_members m JOIN tasks t ON t.id = m.task_id"
        " WHERE m.state = 'new' AND m.next_nag_at IS NOT NULL AND m.next_nag_at <= ?"
        " AND t.status IN ('new', 'accepted')",
        (to_db(current),),
    ).fetchall()
    repeat = timedelta(minutes=settings.get_int(conn, "nag_repeat_min"))
    for m in rows:
        user = service.get_user(conn, m["user_id"])
        task = service.get_task(conn, m["task_id"])
        if rules.is_active(user):
            text = f"🔔 Вас позвали в команду задачи — подтвердите участие.\n\n{views.task_text(ctx, task, group=False)}"
            if not await deliver(ctx, user["id"], text, views.open_kb(ctx, task["id"])):
                continue
        with conn:
            conn.execute("UPDATE task_members SET next_nag_at = ? WHERE task_id = ? AND user_id = ?",
                         (to_db(current + repeat), m["task_id"], m["user_id"]))


async def maybe_backup(ctx: Ctx, local: datetime):
    """Снимок и отправка отмечаются отдельно и только после успеха:
    неудача повторяется каждую минуту (AUDIT.md, P1)."""
    conn = ctx.conn
    if local.time() < parse_hhmm(settings.get(conn, "backup_time")):
        return
    day = local.date()
    if not _marked(conn, f"backup:{day}"):
        try:
            path = backup.make(conn, ctx.cfg.backup_dir, day)
        except Exception:
            log.exception("резервная копия не сделалась, повторю через минуту")
            return
        _mark(conn, f"backup:{day}")
        log.info("резервная копия: %s", path)
    path = backup.path_for(ctx.cfg.backup_dir, day)
    if not path.exists():
        return
    for admin in service.admins(conn):
        key = f"backup_sent:{day}:{admin['id']}"
        if _marked(conn, key):
            continue
        sending = ctx.bot.send_document(
            admin["id"], FSInputFile(path), caption=f"Резервная копия базы задач, {local:%d.%m.%Y}",
            disable_notification=True,
        )
        if await settle(admin["id"], sending):
            _mark(conn, key)
