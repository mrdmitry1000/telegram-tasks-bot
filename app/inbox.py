"""Текст из лички бота — заготовка для формы Mini App (03.11.2026).

Человек пересылает боту сообщение или пишет его сам. Бот сохраняет текст здесь
и отвечает кнопками «Задача» / «Список». Кнопка открывает форму с этим текстом,
а создаёт задачу или чек-лист сама форма. Сам чат по-прежнему ничего не создаёт.
Текст хранится на сервере, потому что в ссылку Mini App он не помещается.
Строка удаляется, когда по ней что-то создали, или через неделю.
"""

import re
from datetime import timedelta

from .timeutil import now, to_db

TTL = timedelta(days=7)
# Маркеры пунктов в начале строки: «- », «• », «* », «— », «1. », «1) », галочки.
BULLET = re.compile(r"^\s*(?:[-–—•*·▪●○◦☐☑✅✔️]+|\d{1,3}[.)])\s*")


def save(conn, user_id: int, text: str, note: str | None) -> int:
    with conn:
        cur = conn.execute("INSERT INTO inbox (user_id, text, note, created_at) VALUES (?, ?, ?, ?)",
                           (user_id, text.strip(), note, to_db(now())))
    return cur.lastrowid


def get(conn, user_id: int, inbox_id: int):
    """Только своя и не устаревшая заготовка, иначе None."""
    return conn.execute("SELECT * FROM inbox WHERE id = ? AND user_id = ? AND created_at >= ?",
                        (inbox_id, user_id, to_db(now() - TTL))).fetchone()


def drop(conn, user_id: int, inbox_id: int):
    with conn:
        conn.execute("DELETE FROM inbox WHERE id = ? AND user_id = ?", (inbox_id, user_id))


def expire(conn):
    with conn:
        conn.execute("DELETE FROM inbox WHERE created_at < ?", (to_db(now() - TTL),))


def as_list(text: str) -> dict:
    """Строки текста как пункты чек-листа: маркеры срезаны, пустые убраны.
    Первая строка с двоеточием на конце («Закупка:») становится названием."""
    lines = [BULLET.sub("", s).strip() for s in text.splitlines()]
    lines = [s for s in lines if s]
    title = ""
    if len(lines) > 1 and lines[0].endswith(":"):
        title = lines.pop(0).rstrip(":").strip()
    return {"title": title, "items": lines}
