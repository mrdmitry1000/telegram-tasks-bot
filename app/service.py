"""Операции с задачами и сотрудниками. Каждая проверяет права и пишет журнал.

Бот и Mini App меняют данные только через эти функции.
"""

import sqlite3
from datetime import datetime, timedelta

from . import rules, settings
from .timeutil import from_db, now, to_db

STATUS_NAMES = {
    "new": "Новая",
    "accepted": "Принята",
    "done": "Выполнена",
    "failed": "Не выполнена",
    "rejected": "Отклонена",
    "cancelled": "Отменена",
}

EVENT_NAMES = {
    "created": "создана",
    "accepted": "принята",
    "rejected": "отклонена",
    "done": "выполнена",
    "failed": "не выполнена",
    "returned": "возвращена на доработку",
    "cancelled": "отменена",
    "due_changed": "срок перенесён",
    "due_requested": "запрошен перенос срока",
    "due_declined": "перенос срока не согласован",
    "reassigned": "сменён исполнитель",
    "edited": "изменён текст",  # в note — прежний текст
    "visibility": "изменена видимость",
    "comment": "комментарий",
    "team_changed": "изменён состав команды",
    "co_accepted": "принял участие",
    "co_rejected": "отказался от участия",
    "co_done": "своя часть готова",
    "co_undone": "снял отметку «часть готова»",
}

# Состояние соисполнителя внутри задачи.
MEMBER_STATES = {"new": "ждёт принятия", "accepted": "в работе", "done": "часть готова"}


class Denied(Exception):
    """Действие запрещено или невозможно. Текст — для человека."""


# --- сотрудники -------------------------------------------------------------


def get_user(conn: sqlite3.Connection, user_id: int):
    return conn.execute("SELECT * FROM users WHERE id = ?", (user_id,)).fetchone()


def active_users(conn: sqlite3.Connection) -> list:
    return conn.execute("SELECT * FROM users WHERE state = 'active' ORDER BY name").fetchall()


# Администратор действует, только пока он сам работает: отключённый или
# отклонённый с флагом is_admin не считается и ничего не может (AUDIT.md, P0).
WORKING_ADMIN = "is_admin = 1 AND state IN ('active', 'pending')"


def is_admin(user) -> bool:
    return bool(user) and bool(user["is_admin"]) and user["state"] in ("active", "pending")


def admins(conn: sqlite3.Connection) -> list:
    return conn.execute(f"SELECT * FROM users WHERE {WORKING_ADMIN}").fetchall()


def _other_admins(conn, user_id: int) -> int:
    return conn.execute(
        f"SELECT COUNT(*) FROM users WHERE {WORKING_ADMIN} AND id <> ?", (user_id,)
    ).fetchone()[0]


def register(conn, user_id: int, name: str, username: str | None, is_admin: bool):
    """Первый /start: заявка. Повторный — обновляет имя."""
    with conn:
        conn.execute(
            "INSERT INTO users (id, name, username, is_admin, created_at) VALUES (?, ?, ?, ?, ?)"
            " ON CONFLICT(id) DO UPDATE SET name = excluded.name, username = excluded.username,"
            " is_admin = MAX(is_admin, excluded.is_admin)",
            (user_id, name, username, int(is_admin), to_db(now())),
        )
    return get_user(conn, user_id)


def bootstrap_admin(conn, admin_id: int | None) -> bool:
    """Администратор из tasks.env — только если в боте нет ни одного администратора.

    Нужен для первого запуска и аварийного восстановления. Когда администраторы
    есть, передача прав — только в боте (/staff), и снятый не вернётся сам
    после перезапуска.
    """
    if not admin_id:
        return False
    with conn:
        # Восстановление аварийное — возвращаем и доступ: отключённый снова работает.
        cur = conn.execute(
            "UPDATE users SET is_admin = 1, state = CASE state"
            " WHEN 'disabled' THEN 'active' WHEN 'rejected' THEN 'pending' ELSE state END"
            f" WHERE id = ? AND NOT EXISTS (SELECT 1 FROM users WHERE {WORKING_ADMIN})",
            (admin_id,),
        )
    return cur.rowcount == 1


def has_admins(conn) -> bool:
    return conn.execute(f"SELECT 1 FROM users WHERE {WORKING_ADMIN} LIMIT 1").fetchone() is not None


def _need_admin(admin):
    if not is_admin(admin):
        raise Denied("Это может только администратор.")


def set_role(conn, admin, user_id: int, role: str):
    _need_admin(admin)
    if role not in rules.ROLE_NAMES:
        raise Denied("Нет такой роли.")
    with conn:
        conn.execute("UPDATE users SET role = ?, state = 'active' WHERE id = ?", (role, user_id))
    return get_user(conn, user_id)


def reject_user(conn, admin, user_id: int):
    _need_admin(admin)
    with conn:
        conn.execute("UPDATE users SET state = 'rejected' WHERE id = ? AND state = 'pending'", (user_id,))
    return get_user(conn, user_id)


def set_admin(conn, admin, user_id: int, value: bool):
    _need_admin(admin)
    if value and get_user(conn, user_id)["state"] != "active":
        raise Denied("Администратором можно назначить только работающего сотрудника.")
    if not value and not _other_admins(conn, user_id):
        raise Denied("Это единственный администратор. Сначала назначьте другого.")
    with conn:
        conn.execute("UPDATE users SET is_admin = ? WHERE id = ?", (int(value), user_id))
    return get_user(conn, user_id)


def open_tasks_of(conn, user_id: int) -> list:
    return conn.execute(
        "SELECT * FROM tasks WHERE executor_id = ? AND status IN ('new', 'accepted') ORDER BY id",
        (user_id,),
    ).fetchall()


def has_assigned_schedules(conn, user_id):
    return conn.execute("SELECT 1 FROM schedules WHERE executor_id=? AND next_local IS NOT NULL"
                        " LIMIT 1", (user_id,)).fetchone() is not None


def handover_candidates(conn, user_id):
    """Доступные получатели при увольнении. Используется и формой, и операцией."""
    return [u for u in active_users(conn)
            if u["id"] != user_id and (u["role"] == "setter" or u["is_admin"])]


def disable_user(conn, admin, user_id: int, replacement_id: int | None) -> list:
    """Передаёт открытые задачи и действующие расписания ответственного. Авторство сохраняется."""
    _need_admin(admin)
    if is_admin(get_user(conn, user_id)) and not _other_admins(conn, user_id):
        raise Denied("Это единственный администратор. Сначала назначьте другого.")
    open_ = open_tasks_of(conn, user_id)
    needs_replacement = bool(open_) or has_assigned_schedules(conn, user_id)
    replacement = None
    if needs_replacement:
        replacement = next((u for u in handover_candidates(conn, user_id) if u["id"] == replacement_id), None)
        if replacement is None:
            raise Denied("Выберите действующего постановщика или администратора для передачи задач и расписаний.")
    moved = []
    with conn:
        for t in open_:
            moved.append(_reassign(conn, admin, t, replacement))
        # Соисполнитель просто выходит из открытых задач — заменять его не нужно.
        for t in member_tasks_of(conn, user_id):
            conn.execute("DELETE FROM task_members WHERE task_id = ? AND user_id = ?", (t["id"], user_id))
            log(conn, t["id"], admin["id"], "team_changed", f"убраны: {get_user(conn, user_id)['name']} (отключён)")
        # У будущих задач тоже должен оставаться действующий ответственный.
        conn.execute("DELETE FROM schedule_members WHERE user_id=?", (user_id,))
        if replacement is not None:
            conn.execute("DELETE FROM schedule_members WHERE user_id=? AND schedule_id IN"
                         " (SELECT id FROM schedules WHERE executor_id=? AND next_local IS NOT NULL)", (replacement_id, user_id))
            conn.execute("UPDATE schedules SET executor_id=?, executor_handed_over=1, issue_error=NULL,"
                         " revision=revision+1 WHERE executor_id=? AND next_local IS NOT NULL", (replacement_id, user_id))
        conn.execute("UPDATE users SET state = 'disabled' WHERE id = ?", (user_id,))
    return moved


def enable_user(conn, admin, user_id: int):
    _need_admin(admin)
    with conn:
        conn.execute(
            "UPDATE users SET state = 'active' WHERE id = ? AND role IS NOT NULL", (user_id,)
        )
    return get_user(conn, user_id)


# --- задачи: чтение ---------------------------------------------------------


def team(conn, task_id: int) -> list[dict]:
    """Соисполнители задачи в порядке добавления."""
    return _team_of(conn, [task_id]).get(task_id, [])


def _team_of(conn, task_ids: list[int]) -> dict[int, list[dict]]:
    out: dict[int, list[dict]] = {}
    if not task_ids:
        return out
    marks = ",".join("?" * len(task_ids))
    rows = conn.execute(
        "SELECT m.task_id, m.user_id, m.state, m.horizontal, u.name FROM task_members m"
        f" JOIN users u ON u.id = m.user_id WHERE m.task_id IN ({marks}) ORDER BY m.rowid",
        task_ids,
    ).fetchall()
    for r in rows:
        out.setdefault(r["task_id"], []).append(dict(r))
    return out


def _with_team(conn, rows) -> list[dict]:
    """Строки задач как словари с ключом members — так их понимает rules."""
    rows = [dict(r) for r in rows]
    by_task = _team_of(conn, [r["id"] for r in rows])
    for r in rows:
        r["members"] = by_task.get(r["id"], [])
    return rows


def get_task(conn, task_id: int):
    row = conn.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()
    return _with_team(conn, [row])[0] if row else None


def task_by_card(conn, chat_id: int, message_id: int):
    row = conn.execute(
        "SELECT * FROM tasks WHERE card_chat_id = ? AND card_message_id = ?", (chat_id, message_id)
    ).fetchone()
    return _with_team(conn, [row])[0] if row else None


def member_tasks_of(conn, user_id: int) -> list:
    """Открытые задачи, где человек — соисполнитель."""
    return conn.execute(
        "SELECT t.* FROM tasks t JOIN task_members m ON m.task_id = t.id"
        " WHERE m.user_id = ? AND t.status IN ('new', 'accepted') ORDER BY t.id",
        (user_id,),
    ).fetchall()


def last_note(conn, task_id: int, kind: str, actor_id: int | None = None) -> str | None:
    """Пояснение последнего события этого вида — для уведомления. С actor_id —
    последнего события этого автора: двое участников отмечают части одновременно,
    и у каждого уведомления должно быть его пояснение, а не соседа."""
    sql, args = "SELECT note FROM events WHERE task_id = ? AND kind = ?", [task_id, kind]
    if actor_id is not None:
        sql += " AND actor_id = ?"
        args.append(actor_id)
    row = conn.execute(sql + " ORDER BY id DESC LIMIT 1", args).fetchone()
    return row["note"] if row else None


def events(conn, task_id: int) -> list:
    return conn.execute(
        "SELECT e.*, u.name AS actor_name FROM events e LEFT JOIN users u ON u.id = e.actor_id"
        " WHERE e.task_id = ? ORDER BY e.id",
        (task_id,),
    ).fetchall()


def attachments(conn, task_id: int) -> list:
    return conn.execute(
        "SELECT * FROM attachments WHERE task_id = ? ORDER BY id", (task_id,)
    ).fetchall()


def report_files(conn, task_id: int) -> list:
    """Вложения последнего отчёта (после возврата на доработку отчёт новый)."""
    return conn.execute(
        "SELECT * FROM attachments WHERE event_id = (SELECT MAX(id) FROM events"
        " WHERE task_id = ? AND kind = 'done') ORDER BY id",
        (task_id,),
    ).fetchall()


STATUS_FILTERS = {
    "open": "t.status IN ('new', 'accepted')",
    "overdue": "t.status IN ('new', 'accepted') AND t.due_at < :now",
    "done": "t.status = 'done'",
    "failed": "t.status = 'failed'",
    "closed": "t.status IN ('done', 'failed', 'rejected', 'cancelled')",
    "all": "1",
}


def query_tasks(
    conn,
    viewer,
    *,
    executor_id: int | None = None,
    task_id: int | None = None,
    status: str = "all",
    since: datetime | None = None,
    until: datetime | None = None,
    text: str | None = None,
    limit: int = 50,
    offset: int = 0,
) -> list:
    """Задачи, видимые viewer, по фильтрам. Период — по дате закрытия для закрытых
    и по дате создания для остальных."""
    if not rules.is_active(viewer):
        return []
    where, params = _filters(viewer, executor_id=executor_id, task_id=task_id, status=status,
                             since=since, until=until, text=text)
    params["limit"], params["offset"] = limit, offset
    sql = (
        "SELECT t.*, a.name AS author_name, x.name AS executor_name FROM tasks t"
        " JOIN users a ON a.id = t.author_id JOIN users x ON x.id = t.executor_id"
        f" WHERE {where}"
        # Открытые — сверху и по сроку (просроченные первыми), закрытые — свежие сверху.
        " ORDER BY t.status IN ('new', 'accepted') DESC,"
        " CASE WHEN t.status IN ('new', 'accepted') THEN t.due_at END,"
        " COALESCE(t.closed_at, t.created_at) DESC, t.id DESC"
        " LIMIT :limit OFFSET :offset"
    )
    return _with_team(conn, conn.execute(sql, params).fetchall())


def summary(conn, viewer, *, since: datetime | None = None, until: datetime | None = None) -> list[dict]:
    """Сводка по исполнителям — подсчёт в SQL (раньше до 100 000 строк в память),
    тот же фильтр видимости и периода, что у списка."""
    if not rules.is_active(viewer):
        return []
    where, params = _filters(viewer, since=since, until=until)
    rows = conn.execute(
        "SELECT x.name AS executor, COUNT(*) AS total,"
        " SUM(t.status IN ('new', 'accepted')) AS open,"
        " SUM(t.status IN ('new', 'accepted') AND t.due_at < :now) AS overdue,"
        " SUM(t.status = 'done') AS done, SUM(t.status = 'failed') AS failed,"
        " SUM(t.status IN ('rejected', 'cancelled')) AS other"
        " FROM tasks t JOIN users x ON x.id = t.executor_id"
        f" WHERE {where} GROUP BY t.executor_id ORDER BY x.name",
        params,
    ).fetchall()
    return [dict(r) for r in rows]


def _filters(viewer, *, executor_id=None, task_id=None, status="all", since=None, until=None,
             text=None) -> tuple[str, dict]:
    """Условие WHERE и параметры: видимость viewer плюс фильтры списка."""
    vis, params = rules.visible_sql(viewer)
    params["now"] = to_db(now())
    where = [vis, STATUS_FILTERS[status]]
    if executor_id:
        # Человек в фильтре — ответственный или соисполнитель.
        where.append("(t.executor_id = :ex OR EXISTS (SELECT 1 FROM task_members m"
                     " WHERE m.task_id = t.id AND m.user_id = :ex))")
        params["ex"] = executor_id
    if task_id:
        where.append("t.id = :id")
        params["id"] = task_id
    when = "COALESCE(t.closed_at, t.created_at)"
    if since:
        where.append(f"{when} >= :since")
        params["since"] = to_db(since)
    if until:
        where.append(f"{when} < :until")
        params["until"] = to_db(until)
    if text and text.strip():
        where.append("t.text_lc LIKE :q ESCAPE '\\'")
        q = text.strip().lower().replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
        params["q"] = f"%{q}%"
    return " AND ".join(where), params


# --- задачи: изменения ------------------------------------------------------


def log(conn, task_id: int, actor_id: int | None, kind: str, note: str | None = None) -> int:
    cur = conn.execute(
        "INSERT INTO events (task_id, actor_id, kind, note, created_at) VALUES (?, ?, ?, ?, ?)",
        (task_id, actor_id, kind, note, to_db(now())),
    )
    return cur.lastrowid


def _first_nag(conn) -> str:
    return to_db(now() + timedelta(minutes=settings.get_int(conn, "nag_first_min")))


def _clean_team(actor, author_id: int, executor_id: int, users: list, *, already=()) -> list:
    """Соисполнители из формы: без повторов, не больше двух, не автор и не ответственный,
    и actor вправе поставить им задачу. already — те, кто в команде уже (их не проверяем)."""
    out = []
    for x in users:
        if x is None:
            raise Denied("Нет такого сотрудника.")
        if any(x["id"] == o["id"] for o in out):
            continue
        if x["id"] in (author_id, executor_id):
            raise Denied(f"{x['name']} уже в задаче — как постановщик или как ответственный.")
        if x["id"] not in already and not rules.can_assign(actor, x):
            raise Denied(f"{x['name']}: этому сотруднику вы поставить задачу не можете.")
        out.append(x)
    if len(out) > rules.MAX_CO:
        raise Denied(f"Соисполнителей не больше {rules.MAX_CO}.")
    return out


def _add_member(conn, task_id: int, user, actor, *, state: str = "new"):
    conn.execute(
        "INSERT INTO task_members (task_id, user_id, state, horizontal, next_nag_at, added_at)"
        " VALUES (?, ?, ?, ?, ?, ?)",
        (task_id, user["id"], state, int(actor["role"] == "executor"),
         _first_nag(conn) if state == "new" else None, to_db(now())),
    )


def create_task(
    conn,
    author,
    executor,
    text: str,
    due_at: datetime,
    *,
    public: bool,
    source: str,
    source_note: str | None = None,
    co_executors: list = (),
):
    team = validate_assignment(author, executor, text, co_executors)
    with conn:
        return insert_assigned_task(conn, author, executor, text, due_at, public=public, source=source,
                                    source_note=source_note, co_executors=team)


def validate_assignment(author, executor, text, co_executors):
    if not rules.can_assign(author, executor):
        raise Denied("Этому сотруднику вы поставить задачу не можете.")
    text = text.strip()
    if not text:
        raise Denied("Пустая задача.")
    return _clean_team(author, author["id"], executor["id"], list(co_executors))


def insert_assigned_task(conn, author, executor, text, due_at, *, public, source, source_note, co_executors):
    """Запись проверенного назначения в транзакции вызывающего."""
    text = text.strip()
    self_task = author["id"] == executor["id"]
    cur = conn.execute(
        "INSERT INTO tasks (text, text_lc, author_id, executor_id, horizontal, public, status,"
        " due_at, source, source_note, created_at, next_nag_at)"
        " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            text,
            text.lower(),
            author["id"],
            executor["id"],
            int(rules.is_horizontal(author, executor)),
            int(public),
            "accepted" if self_task else "new",
            to_db(due_at),
            source,
            source_note,
            to_db(now()),
            None if self_task else _first_nag(conn),
        ),
    )
    log(conn, cur.lastrowid, author["id"], "created")
    for x in co_executors:
        _add_member(conn, cur.lastrowid, x, author)
    if co_executors:
        log(conn, cur.lastrowid, author["id"], "team_changed", "добавлены: " + ", ".join(x["name"] for x in co_executors))
    return get_task(conn, cur.lastrowid)


def _clear_due_marks(conn, task_id: int):
    """Отметки «срок наступил — доставлено адресату» относятся к одному циклу:
    закрытие, возврат, перенос, смена исполнителя начинают новый (09.10.2026)."""
    conn.execute("DELETE FROM marks WHERE key LIKE ?", (f"due:{task_id}:%",))


def _drop_parts(conn, task_id: int):
    """Задача вышла из «Принята» — незавершённые части отчёта (чат и Mini App)
    больше не понадобятся."""
    conn.execute("DELETE FROM report_parts WHERE task_id = ?", (task_id,))


def _update(conn, task_id: int, **fields):
    cols = ", ".join(f"{k} = ?" for k in fields)
    conn.execute(f"UPDATE tasks SET {cols} WHERE id = ?", (*fields.values(), task_id))


def _check(actor, task, action: str):
    if task is None:
        raise Denied("Задача не найдена.")
    if not rules.allowed(actor, task, action):
        raise Denied("Это действие сейчас недоступно.")


def accept(conn, actor, task_id: int):
    task = get_task(conn, task_id)
    _check(actor, task, "accept")
    with conn:
        _update(conn, task_id, status="accepted", next_nag_at=None)
        log(conn, task_id, actor["id"], "accepted")
    return get_task(conn, task_id)


def _need_text(text: str | None, what: str) -> str:
    if not text or not text.strip():
        raise Denied(f"Без {what} нельзя.")
    return text.strip()


def reject(conn, actor, task_id: int, reason: str):
    task = get_task(conn, task_id)
    _check(actor, task, "reject")
    reason = _need_text(reason, "причины")
    with conn:
        _update(conn, task_id, status="rejected", resolution=reason,
                closed_at=to_db(now()), next_nag_at=None)
        log(conn, task_id, actor["id"], "rejected", reason)
        _clear_due_marks(conn, task_id)
    return get_task(conn, task_id)


def complete(conn, actor, task_id: int, report_text: str | None, files: list[dict]):
    """files: [{kind, file_id, file_name}]. Отчёт — текст или хотя бы одно вложение."""
    task = get_task(conn, task_id)
    _check(actor, task, "done")
    report_text = (report_text or "").strip() or None
    if not report_text and not files:
        raise Denied("Без отчёта задача не закрывается.")
    with conn:
        _update(conn, task_id, status="done", resolution=report_text, closed_at=to_db(now()),
                requested_due_at=None)
        ev = log(conn, task_id, actor["id"], "done", report_text)
        _clear_due_marks(conn, task_id)
        _drop_parts(conn, task_id)  # неотправленные части больше не нужны
        for f in files:
            conn.execute(
                "INSERT INTO attachments (task_id, event_id, kind, file_id, file_name)"
                " VALUES (?, ?, ?, ?, ?)",
                (task_id, ev, f["kind"], f["file_id"], f.get("file_name")),
            )
    return get_task(conn, task_id)


def fail(conn, actor, task_id: int, reason: str):
    task = get_task(conn, task_id)
    _check(actor, task, "fail")
    reason = _need_text(reason, "причины")
    with conn:
        _update(conn, task_id, status="failed", resolution=reason, closed_at=to_db(now()),
                requested_due_at=None)
        log(conn, task_id, actor["id"], "failed", reason)
        _clear_due_marks(conn, task_id)
        _drop_parts(conn, task_id)
    return get_task(conn, task_id)


def return_task(conn, actor, task_id: int, comment: str):
    task = get_task(conn, task_id)
    _check(actor, task, "return")
    comment = _need_text(comment, "комментария")
    with conn:
        _update(conn, task_id, status="accepted", resolution=None, closed_at=None, due_notified=0)
        log(conn, task_id, actor["id"], "returned", comment)
        # Вернули на доработку всю команду: отмеченные части снова в работе.
        conn.execute("UPDATE task_members SET state = 'accepted' WHERE task_id = ? AND state = 'done'", (task_id,))
        _clear_due_marks(conn, task_id)
    return get_task(conn, task_id)


def cancel(conn, actor, task_id: int):
    task = get_task(conn, task_id)
    _check(actor, task, "cancel")
    with conn:
        _update(conn, task_id, status="cancelled", closed_at=to_db(now()),
                next_nag_at=None, requested_due_at=None)
        log(conn, task_id, actor["id"], "cancelled")
        _clear_due_marks(conn, task_id)
        _drop_parts(conn, task_id)
    return get_task(conn, task_id)


def _check_future(due_at: datetime):
    if due_at <= now():
        raise Denied("Срок уже прошёл — выберите время позже.")


def reschedule(conn, actor, task_id: int, due_at: datetime, tz):
    task = get_task(conn, task_id)
    _check(actor, task, "reschedule")
    _check_future(due_at)
    note = f"{_local(task['due_at'], tz)} → {due_at.astimezone(tz):%d.%m %H:%M}"
    with conn:
        _update(conn, task_id, due_at=to_db(due_at), due_notified=0, requested_due_at=None)
        log(conn, task_id, actor["id"], "due_changed", note)
        _clear_due_marks(conn, task_id)
    return get_task(conn, task_id)


def request_due(conn, actor, task_id: int, due_at: datetime, tz):
    task = get_task(conn, task_id)
    _check(actor, task, "request_due")
    _check_future(due_at)
    with conn:
        _update(conn, task_id, requested_due_at=to_db(due_at))
        log(conn, task_id, actor["id"], "due_requested", f"на {due_at.astimezone(tz):%d.%m %H:%M}")
    return get_task(conn, task_id)


def answer_due(conn, actor, task_id: int, ok: bool, tz):
    task = get_task(conn, task_id)
    _check(actor, task, "answer_due")
    with conn:
        if ok:
            note = f"{_local(task['due_at'], tz)} → {_local(task['requested_due_at'], tz)}"
            _update(conn, task_id, due_at=task["requested_due_at"], due_notified=0,
                    requested_due_at=None)
            log(conn, task_id, actor["id"], "due_changed", note)
            _clear_due_marks(conn, task_id)
        else:
            _update(conn, task_id, requested_due_at=None)
            log(conn, task_id, actor["id"], "due_declined")
    return get_task(conn, task_id)


def _reassign(conn, actor, task, executor, keep: bool = False):
    """Без проверок прав и транзакции — для reassign и disable_user.

    Новый ответственный выходит из соисполнителей. keep — прежний ответственный
    остаётся соисполнителем (место для него проверяет reassign)."""
    self_task = executor["id"] == task["author_id"]
    author = get_user(conn, task["author_id"])
    old = get_user(conn, task["executor_id"])
    conn.execute("DELETE FROM task_members WHERE task_id = ? AND user_id = ?", (task["id"], executor["id"]))
    stays = keep and old["id"] != task["author_id"] and rules.is_active(old)
    if stays:
        _add_member(conn, task["id"], old, actor, state="accepted" if task["status"] == "accepted" else "new")
    _update(
        conn,
        task["id"],
        executor_id=executor["id"],
        status="accepted" if self_task else "new",
        horizontal=int(rules.is_horizontal(author, executor)),
        next_nag_at=None if self_task else _first_nag(conn),
        requested_due_at=None,
        due_notified=0,  # новый исполнитель получит «срок наступил», если он уже прошёл
    )
    note = f"{old['name']} → {executor['name']}" + (", прежний остаётся соисполнителем" if stays else "")
    log(conn, task["id"], actor["id"], "reassigned", note)
    _clear_due_marks(conn, task["id"])
    _drop_parts(conn, task["id"])
    return get_task(conn, task["id"])


def reassign(conn, actor, task_id: int, executor_id: int, keep: bool = False):
    task = get_task(conn, task_id)
    _check(actor, task, "reassign")
    executor = get_user(conn, executor_id)
    if not rules.can_assign(actor, executor):
        raise Denied("Этому сотруднику вы поставить задачу не можете.")
    if executor["id"] == task["executor_id"]:
        raise Denied("Он и так исполнитель.")
    others = [m for m in task["members"] if m["user_id"] != executor["id"]]
    if keep and task["executor_id"] != task["author_id"] and len(others) >= rules.MAX_CO:
        raise Denied(f"В команде уже {rules.MAX_CO} соисполнителя — прежнему ответственному нет места.")
    with conn:
        return _reassign(conn, actor, task, executor, keep)


# --- соисполнители ----------------------------------------------------------


def set_team(conn, actor, task_id: int, user_ids: list[int]):
    """Новый состав соисполнителей (автор и директор). Возвращает задачу."""
    task = get_task(conn, task_id)
    _check(actor, task, "team")
    before = {m["user_id"]: m for m in task["members"]}
    users = _clean_team(actor, task["author_id"], task["executor_id"], [get_user(conn, i) for i in user_ids],
                        already=tuple(before))
    after = {x["id"]: x for x in users}
    if set(after) == set(before):
        raise Denied("Состав не изменился.")
    added = [x for i, x in after.items() if i not in before]
    removed = [m for i, m in before.items() if i not in after]
    with conn:
        for m in removed:
            conn.execute("DELETE FROM task_members WHERE task_id = ? AND user_id = ?", (task_id, m["user_id"]))
        for x in added:
            _add_member(conn, task_id, x, actor)
        bits = []
        if added:
            bits.append("добавлены: " + ", ".join(x["name"] for x in added))
        if removed:
            bits.append("убраны: " + ", ".join(m["name"] for m in removed))
        log(conn, task_id, actor["id"], "team_changed", "; ".join(bits))
    return get_task(conn, task_id)


def _set_member(conn, task_id: int, user_id: int, **fields):
    cols = ", ".join(f"{k} = ?" for k in fields)
    conn.execute(f"UPDATE task_members SET {cols} WHERE task_id = ? AND user_id = ?",
                 (*fields.values(), task_id, user_id))


def co_accept(conn, actor, task_id: int):
    task = get_task(conn, task_id)
    _check(actor, task, "co_accept")
    with conn:
        _set_member(conn, task_id, actor["id"], state="accepted", next_nag_at=None)
        log(conn, task_id, actor["id"], "co_accepted")
    return get_task(conn, task_id)


def co_reject(conn, actor, task_id: int, reason: str):
    """Отказ от участия: человек выходит из команды, причина — в обсуждении."""
    task = get_task(conn, task_id)
    _check(actor, task, "co_reject")
    reason = _need_text(reason, "причины")
    with conn:
        conn.execute("DELETE FROM task_members WHERE task_id = ? AND user_id = ?", (task_id, actor["id"]))
        log(conn, task_id, actor["id"], "co_rejected", reason)
    return get_task(conn, task_id)


def co_done(conn, actor, task_id: int, note: str | None):
    """Своя часть готова; пояснение необязательно и попадает в ту же ленту."""
    task = get_task(conn, task_id)
    _check(actor, task, "co_done")
    with conn:
        _set_member(conn, task_id, actor["id"], state="done")
        log(conn, task_id, actor["id"], "co_done", (note or "").strip() or None)
    return get_task(conn, task_id)


def co_undo(conn, actor, task_id: int):
    task = get_task(conn, task_id)
    _check(actor, task, "co_undo")
    with conn:
        _set_member(conn, task_id, actor["id"], state="accepted")
        log(conn, task_id, actor["id"], "co_undone")
    return get_task(conn, task_id)


def edit(conn, actor, task_id: int, text: str):
    task = get_task(conn, task_id)
    _check(actor, task, "edit")
    text = _need_text(text, "текста")
    with conn:
        _update(conn, task_id, text=text, text_lc=text.lower())
        log(conn, task_id, actor["id"], "edited", task["text"])
    return get_task(conn, task_id)


def set_visibility(conn, actor, task_id: int, public: bool):
    """Публичная ↔ личная (09.10.2026). Права — как у правки текста."""
    task = get_task(conn, task_id)
    _check(actor, task, "visibility")
    if bool(task["public"]) == public:
        raise Denied("Задача уже публичная." if public else "Задача уже личная.")
    with conn:
        _update(conn, task_id, public=int(public))
        log(conn, task_id, actor["id"], "visibility", "сделана публичной" if public else "сделана личной")
    return get_task(conn, task_id)


def comment(conn, actor, task_id: int, text: str):
    task = get_task(conn, task_id)
    _check(actor, task, "comment")
    with conn:
        log(conn, task_id, actor["id"], "comment", _need_text(text, "текста"))
    return task


def set_card(conn, task_id: int, chat_id: int | None, message_id: int | None):
    with conn:
        _update(conn, task_id, card_chat_id=chat_id, card_message_id=message_id)


def _local(s: str, tz) -> str:
    return from_db(s).astimezone(tz).strftime("%d.%m %H:%M")
