"""Резервная копия базы: целостный снимок средствами SQLite, хранятся последние KEEP."""

import sqlite3
from datetime import date
from pathlib import Path

KEEP = 14


def path_for(directory: str, day: date) -> Path:
    return Path(directory) / f"tasks-{day:%Y-%m-%d}.db"


def make(conn: sqlite3.Connection, directory: str, day: date) -> Path:
    d = Path(directory)
    d.mkdir(parents=True, exist_ok=True)
    path = path_for(directory, day)
    dest = sqlite3.connect(path)
    try:
        conn.backup(dest)
    finally:
        dest.close()
    for old in sorted(d.glob("tasks-*.db"))[:-KEEP]:
        old.unlink()
    return path
