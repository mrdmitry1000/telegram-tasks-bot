"""Чек-листы: отдельная от задач сущность (11.10.2026).

Название даёт автор («Закупка 11.10», «Генеральная уборка»), пункты — текст.
Ролей нет: создаёт любой сотрудник, для себя или для кого угодно.

Права:
- видеть: публичный — все; личный — автор, назначенный, директор;
- отмечать пункты и закрывать: публичный — любой, кто видит; личный — автор и назначенный;
- менять название, пункты, видимость, удалять — автор и директор.
Выполненный чек-лист только для чтения.
"""

from . import rules
from .service import Denied, get_user
from .timeutil import now, to_db

TITLE_LIMIT = 200
ITEM_LIMIT = 500
ITEMS_MAX = 200


# --- права ------------------------------------------------------------------


def can_see(user, cl) -> bool:
    if not rules.is_active(user):
        return False
    if cl["public"] or user["id"] in (cl["author_id"], cl["assignee_id"]):
        return True
    return user["role"] == "director"


def can_mark(user, cl) -> bool:
    if not can_see(user, cl) or cl["status"] != "open":
        return False
    return bool(cl["public"]) or user["id"] in (cl["author_id"], cl["assignee_id"])


def can_manage(user, cl) -> bool:
    return can_see(user, cl) and (user["id"] == cl["author_id"] or user["role"] == "director")


def can_edit(user, cl) -> bool:
    """Название, пункты, видимость — пока не выполнен."""
    return can_manage(user, cl) and cl["status"] == "open"


def visible_sql(user, alias: str = "c") -> tuple[str, dict]:
    """То же, что can_see, условием для WHERE (тест сверяет)."""
    a = alias
    return (
        f"({a}.public = 1 OR {a}.author_id = :cv_uid OR {a}.assignee_id = :cv_uid OR :cv_dir)",
        {"cv_uid": user["id"], "cv_dir": int(user["role"] == "director")},
    )


# --- чтение -----------------------------------------------------------------


def get(conn, cl_id: int):
    return conn.execute("SELECT * FROM checklists WHERE id = ?", (cl_id,)).fetchone()


def items(conn, cl_id: int) -> list:
    return conn.execute(
        "SELECT i.*, u.name AS marked_by_name FROM checklist_items i"
        " LEFT JOIN users u ON u.id = i.marked_by WHERE i.checklist_id = ? ORDER BY i.position, i.id",
        (cl_id,),
    ).fetchall()


def listing(conn, viewer, status: str = "open", limit: int = 100, offset: int = 0) -> list:
    """Видимые viewer чек-листы со счётчиками. Открытые — свежие сверху,
    выполненные — по дате закрытия."""
    if not rules.is_active(viewer):
        return []
    vis, params = visible_sql(viewer)
    where = [vis]
    if status in ("open", "done"):
        where.append("c.status = :st")
        params["st"] = status
    params["limit"], params["offset"] = limit, offset
    return conn.execute(
        "SELECT c.*, a.name AS author_name, x.name AS assignee_name,"
        " (SELECT COUNT(*) FROM checklist_items i WHERE i.checklist_id = c.id) AS total,"
        " (SELECT COUNT(*) FROM checklist_items i WHERE i.checklist_id = c.id AND i.state <> 'todo') AS marked"
        " FROM checklists c JOIN users a ON a.id = c.author_id LEFT JOIN users x ON x.id = c.assignee_id"
        f" WHERE {' AND '.join(where)}"
        " ORDER BY c.status = 'open' DESC, COALESCE(c.closed_at, c.created_at) DESC, c.id DESC"
        " LIMIT :limit OFFSET :offset",
        params,
    ).fetchall()


def suggestions(conn, viewer, limit: int = 300) -> list[str]:
    """Пункты из видимых viewer чек-листов — подсказки при наборе («молоко»
    не печатать каждый раз). Чужие личные списки не подсказываются."""
    if not rules.is_active(viewer):
        return []
    vis, params = visible_sql(viewer)
    rows = conn.execute(
        "SELECT i.text FROM checklist_items i JOIN checklists c ON c.id = i.checklist_id"
        f" WHERE {vis} ORDER BY i.id DESC LIMIT 5000",
        params,
    ).fetchall()
    # Повторы убираем в Python: lower() в SQLite не понижает кириллицу.
    seen, out = set(), []
    for r in rows:
        key = r["text"].lower()
        if key not in seen:
            seen.add(key)
            out.append(r["text"])
            if len(out) >= limit:
                break
    return out


# --- изменения --------------------------------------------------------------


def _need(ok: bool):
    if not ok:
        raise Denied("Это действие сейчас недоступно.")


def _visible(conn, user, cl_id: int):
    cl = get(conn, cl_id)
    if cl is None or not can_see(user, cl):
        raise Denied("Чек-лист не найден.")
    return cl


def _title(title) -> str:
    title = " ".join(str(title or "").split())
    if not title:
        raise Denied("Нужно название.")
    return title[:TITLE_LIMIT]


def _item_text(text) -> str:
    text = " ".join(str(text or "").split())
    if not text:
        raise Denied("Пустой пункт.")
    return text[:ITEM_LIMIT]


def create(conn, author, title, item_texts, *, public: bool, assignee_id: int | None = None):
    if not rules.is_active(author):
        raise Denied("Нет доступа.")
    title = _title(title)
    texts = [_item_text(t) for t in item_texts if str(t or "").strip()]
    if not texts:
        raise Denied("Нужен хотя бы один пункт.")
    if len(texts) > ITEMS_MAX:
        raise Denied(f"Не больше {ITEMS_MAX} пунктов.")
    if assignee_id is not None and not rules.is_active(get_user(conn, assignee_id)):
        raise Denied("Назначить можно только работающего сотрудника.")
    with conn:
        cur = conn.execute(
            "INSERT INTO checklists (title, author_id, assignee_id, public, created_at) VALUES (?, ?, ?, ?, ?)",
            (title, author["id"], assignee_id, int(public), to_db(now())),
        )
        conn.executemany(
            "INSERT INTO checklist_items (checklist_id, position, text) VALUES (?, ?, ?)",
            [(cur.lastrowid, i, t) for i, t in enumerate(texts)],
        )
    return get(conn, cur.lastrowid)


def _item(conn, cl, item_id: int):
    item = conn.execute("SELECT * FROM checklist_items WHERE id = ? AND checklist_id = ?",
                        (item_id, cl["id"])).fetchone()
    if item is None:
        raise Denied("Пункт не найден.")
    return item


def mark(conn, actor, cl_id: int, item_id: int, state: str, note: str | None = None):
    """state: done | todo | skipped (с причиной)."""
    cl = _visible(conn, actor, cl_id)
    _need(can_mark(actor, cl))
    _item(conn, cl, item_id)
    if state not in ("done", "todo", "skipped"):
        raise Denied("Неизвестная отметка.")
    note = " ".join(str(note or "").split())[:ITEM_LIMIT] or None
    if state == "skipped" and not note:
        raise Denied("Напишите, почему не сделано.")
    with conn:
        if state == "todo":
            conn.execute("UPDATE checklist_items SET state = 'todo', note = NULL, marked_by = NULL,"
                         " marked_at = NULL WHERE id = ?", (item_id,))
        else:
            conn.execute("UPDATE checklist_items SET state = ?, note = ?, marked_by = ?, marked_at = ?"
                         " WHERE id = ?", (state, note if state == "skipped" else None, actor["id"],
                                           to_db(now()), item_id))
    return get(conn, cl_id)


def add_item(conn, actor, cl_id: int, text):
    cl = _visible(conn, actor, cl_id)
    _need(can_edit(actor, cl))
    text = _item_text(text)
    with conn:
        n, last = conn.execute("SELECT COUNT(*), COALESCE(MAX(position), -1) FROM checklist_items"
                               " WHERE checklist_id = ?", (cl_id,)).fetchone()
        if n >= ITEMS_MAX:
            raise Denied(f"Не больше {ITEMS_MAX} пунктов.")
        conn.execute("INSERT INTO checklist_items (checklist_id, position, text) VALUES (?, ?, ?)",
                     (cl_id, last + 1, text))
    return get(conn, cl_id)


def edit_item(conn, actor, cl_id: int, item_id: int, text):
    cl = _visible(conn, actor, cl_id)
    _need(can_edit(actor, cl))
    _item(conn, cl, item_id)
    with conn:
        conn.execute("UPDATE checklist_items SET text = ? WHERE id = ?", (_item_text(text), item_id))
    return get(conn, cl_id)


def delete_item(conn, actor, cl_id: int, item_id: int):
    cl = _visible(conn, actor, cl_id)
    _need(can_edit(actor, cl))
    _item(conn, cl, item_id)
    if len(items(conn, cl_id)) <= 1:
        raise Denied("Последний пункт не удалить — удалите чек-лист целиком.")
    with conn:
        conn.execute("DELETE FROM checklist_items WHERE id = ?", (item_id,))
    return get(conn, cl_id)


def rename(conn, actor, cl_id: int, title):
    cl = _visible(conn, actor, cl_id)
    _need(can_edit(actor, cl))
    with conn:
        conn.execute("UPDATE checklists SET title = ? WHERE id = ?", (_title(title), cl_id))
    return get(conn, cl_id)


def set_visibility(conn, actor, cl_id: int, public: bool):
    cl = _visible(conn, actor, cl_id)
    _need(can_edit(actor, cl))
    with conn:
        conn.execute("UPDATE checklists SET public = ? WHERE id = ?", (int(public), cl_id))
    return get(conn, cl_id)


def delete(conn, actor, cl_id: int):
    cl = _visible(conn, actor, cl_id)
    _need(can_manage(actor, cl))
    with conn:
        conn.execute("DELETE FROM checklists WHERE id = ?", (cl_id,))


def close(conn, actor, cl_id: int):
    """«Готово»: все пункты отмечены — сделаны или «не сделано» с причиной."""
    cl = _visible(conn, actor, cl_id)
    _need(can_mark(actor, cl))
    left = conn.execute("SELECT COUNT(*) FROM checklist_items WHERE checklist_id = ? AND state = 'todo'",
                        (cl_id,)).fetchone()[0]
    if left:
        raise Denied(f"Не отмечено пунктов: {left}. Отметьте их или «не сделано» с причиной.")
    with conn:
        conn.execute("UPDATE checklists SET status = 'done', closed_at = ?, closed_by = ? WHERE id = ?",
                     (to_db(now()), actor["id"], cl_id))
    return get(conn, cl_id)
