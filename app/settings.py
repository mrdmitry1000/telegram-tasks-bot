"""Настройки, которые администратор меняет в боте (`/settings`). По умолчанию — здесь."""

import sqlite3
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from .timeutil import parse_hhmm

DEFAULTS = {
    "digest_time": "07:00",
    "digest_ahead_days": "7",
    "nag_first_min": "10",
    "nag_repeat_min": "60",
    "quiet_from": "22:00",
    "quiet_to": "07:00",
    "backup_time": "04:00",
    "timezone": "Asia/Tbilisi",
    "group_chat_id": "",
    "app_pin": "",  # закреп со ссылкой на Mini App в группе: «чат:сообщение»
}

# Что показывать в /settings. group_chat_id задаётся командой /bindgroup, app_pin — ботом.
LABELS = {
    "digest_time": "Утренняя сводка, время",
    "digest_ahead_days": "Утренняя сводка, дней вперёд",
    "nag_first_min": "Первое напоминание о непринятой задаче, минут",
    "nag_repeat_min": "Повтор напоминания о непринятой задаче, минут",
    "quiet_from": "Тихие часы, начало",
    "quiet_to": "Тихие часы, конец",
    "backup_time": "Резервная копия, время",
    "timezone": "Часовой пояс",
}


def _check(key: str, value: str) -> str:
    value = value.strip()
    if key in ("digest_time", "quiet_from", "quiet_to", "backup_time"):
        t = parse_hhmm(value)
        if not t:
            raise ValueError("Нужно время в виде ЧЧ:ММ, например 07:00")
        return t.strftime("%H:%M")
    if key in ("nag_first_min", "nag_repeat_min"):
        if not value.isdigit() or not 1 <= int(value) <= 24 * 60:
            raise ValueError("Нужно число минут от 1 до 1440")
        return str(int(value))
    if key == "digest_ahead_days":
        if not value.isdigit() or int(value) > 60:
            raise ValueError("Нужно число дней от 0 до 60 (0 — без блока «Ближайшие»)")
        return str(int(value))
    if key == "timezone":
        try:
            ZoneInfo(value)
        except (ZoneInfoNotFoundError, ValueError):
            raise ValueError("Нужен пояс вида Asia/Tbilisi") from None
        return value
    if key in ("group_chat_id", "app_pin"):
        return value
    raise ValueError("Нет такой настройки")


def get(conn: sqlite3.Connection, key: str) -> str:
    row = conn.execute("SELECT value FROM settings WHERE key = ?", (key,)).fetchone()
    return row["value"] if row else DEFAULTS[key]


def get_int(conn: sqlite3.Connection, key: str) -> int:
    return int(get(conn, key))


def set_value(conn: sqlite3.Connection, key: str, value: str) -> str:
    """Проверяет и сохраняет. Неправильное значение — ValueError с текстом для человека."""
    value = _check(key, value)
    with conn:
        conn.execute(
            "INSERT INTO settings (key, value) VALUES (?, ?)"
            " ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (key, value),
        )
    return value


def tz(conn: sqlite3.Connection) -> ZoneInfo:
    return ZoneInfo(get(conn, "timezone"))


def group_chat_id(conn: sqlite3.Connection) -> int | None:
    v = get(conn, "group_chat_id")
    return int(v) if v else None
