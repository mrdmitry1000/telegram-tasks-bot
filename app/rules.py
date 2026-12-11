"""Кто что видит и кто что может. Единственное место, где это решается.

Таблицы — в README, раздел «Роли и права». Поменять правило — поменять
функцию здесь; бот, кнопки в группе и Mini App зовут только её.

Команда задачи: ответственный (tasks.executor_id) и до двух соисполнителей
(task_members). Задачу для этих функций отдаёт service.get_task: в ней есть
ключ members. У строки без него (сырой SELECT) соисполнителей просто нет.
"""

OPEN = ("new", "accepted")
MAX_CO = 2  # соисполнителей на задачу

ROLE_NAMES = {"director": "Директор", "setter": "Постановщик", "executor": "Исполнитель"}


def is_active(user) -> bool:
    return user is not None and user["state"] == "active"


def members_of(task) -> list:
    try:
        return task["members"]
    except (KeyError, IndexError):
        return []


def member(user, task):
    """Строка соисполнителя этого человека в задаче или None."""
    for m in members_of(task):
        if m["user_id"] == user["id"]:
            return m
    return None


def is_self_task(task) -> bool:
    """Личная задача: автор и исполнитель совпадают и больше никого нет."""
    return task["author_id"] == task["executor_id"] and not members_of(task)


def can_see(user, task) -> bool:
    if not is_active(user):
        return False
    if task["public"]:
        return True
    if user["id"] in (task["author_id"], task["executor_id"]) or member(user, task):
        return True
    # Директор видит чужие личные задачи, но не чужие задачи себе.
    return user["role"] == "director" and not is_self_task(task)


def visible_sql(user, alias: str = "t") -> tuple[str, dict]:
    """То же, что can_see, условием для WHERE. Тесты проверяют, что они совпадают."""
    a = alias
    mine = f"EXISTS (SELECT 1 FROM task_members m WHERE m.task_id = {a}.id AND m.user_id = :vis_uid)"
    anyone = f"EXISTS (SELECT 1 FROM task_members m WHERE m.task_id = {a}.id)"
    return (
        f"({a}.public = 1 OR {a}.author_id = :vis_uid OR {a}.executor_id = :vis_uid OR {mine}"
        f" OR (:vis_dir AND ({a}.author_id <> {a}.executor_id OR {anyone})))",
        {"vis_uid": user["id"], "vis_dir": int(user["role"] == "director")},
    )


def can_assign(author, executor) -> bool:
    """Может ли author поставить задачу executor."""
    if not is_active(author) or not is_active(executor):
        return False
    return assignment_fits_role(author, executor)


def assignment_fits_role(author, executor) -> bool:
    """Разрешённая пара ролей; активность проверяется для текущего действия."""
    if author["role"] in ("director", "setter"):
        return True
    return executor["id"] == author["id"] or executor["role"] == "executor"


def is_horizontal(author, executor) -> bool:
    return author["role"] == "executor" and executor["id"] != author["id"]


def _manages(user, task) -> bool:
    return user["id"] == task["author_id"] or user["role"] == "director"


def allowed(user, task, action: str) -> bool:
    if not can_see(user, task):
        return False
    status = task["status"]
    executes = user["id"] == task["executor_id"]
    manages = _manages(user, task)
    mine = member(user, task)
    match action:
        case "comment":
            return True
        case "accept":
            return executes and status == "new"
        case "reject":
            return executes and status == "new" and bool(task["horizontal"])
        case "done" | "fail":
            return executes and status == "accepted"
        case "request_due":
            # Автор переносит сам, ему просить незачем. Просит только ответственный:
            # соисполнитель договаривается с ним в обсуждении задачи.
            return executes and status in OPEN and user["id"] != task["author_id"]
        case "answer_due":
            return manages and status in OPEN and task["requested_due_at"] is not None
        case "return":
            return manages and status in ("done", "failed")
        case "cancel" | "reschedule" | "reassign" | "edit" | "visibility" | "team":
            return manages and status in OPEN
        # Соисполнитель: принять участие, отказаться (если позвал коллега), отметить свою часть.
        case "co_accept":
            return bool(mine) and mine["state"] == "new" and status in OPEN
        case "co_reject":
            return bool(mine) and mine["state"] == "new" and bool(mine["horizontal"]) and status in OPEN
        case "co_done":
            return bool(mine) and mine["state"] == "accepted" and status in OPEN
        case "co_undo":
            return bool(mine) and mine["state"] == "done" and status in OPEN
    raise ValueError(f"неизвестное действие {action}")
