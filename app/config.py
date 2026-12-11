"""Запускные параметры — из окружения (на VPS Docker Compose читает их из tasks.env).

Всё, что можно поменять без перезапуска, — в settings.py, а не здесь.
"""

import os
from dataclasses import dataclass


@dataclass(frozen=True)
class Config:
    token: str
    db_path: str
    host: str
    port: int
    admin_id: int | None
    webapp_url: str | None   # https://…/tasks/ — для кнопки Mini App в личке
    webapp_name: str | None  # короткое имя из BotFather /newapp — для ссылок из группы
    backup_dir: str
    release_revision: str | None = None  # SHA коммита, из которого собран образ


def load() -> Config:
    token = os.environ.get("TASKS_BOT_TOKEN", "").strip()
    if not token:
        raise SystemExit("Не задан TASKS_BOT_TOKEN")
    db_path = os.environ.get("TASKS_DB", "tasks.db")
    admin = os.environ.get("TASKS_ADMIN_ID", "").strip()
    return Config(
        token=token,
        db_path=db_path,
        # По умолчанию loopback. На VPS (host network) — 127.0.0.1; локальный
        # bridge-smoke в корневом compose задаёт 0.0.0.0.
        host=os.environ.get("TASKS_HOST", "127.0.0.1").strip() or "127.0.0.1",
        port=int(os.environ.get("TASKS_PORT", "8904")),
        admin_id=int(admin) if admin else None,
        webapp_url=os.environ.get("TASKS_WEBAPP_URL", "").strip() or None,
        webapp_name=os.environ.get("TASKS_WEBAPP_NAME", "").strip() or None,
        backup_dir=os.environ.get("TASKS_BACKUP_DIR")
        or os.path.join(os.path.dirname(os.path.abspath(db_path)), "tasks-backups"),
        release_revision=os.environ.get("TASKS_RELEASE_REVISION") or None,
    )
