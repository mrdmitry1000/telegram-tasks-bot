"""SQLite: схема и подключение. Один процесс пишет в один файл."""

import sqlite3

SCHEMA = """
CREATE TABLE IF NOT EXISTS users (
    id          INTEGER PRIMARY KEY,          -- Telegram user id
    name        TEXT NOT NULL,
    username    TEXT,
    role        TEXT CHECK (role IN ('director', 'setter', 'executor')),
    state       TEXT NOT NULL DEFAULT 'pending'
                CHECK (state IN ('pending', 'active', 'disabled', 'rejected')),
    is_admin    INTEGER NOT NULL DEFAULT 0,
    created_at  TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS tasks (
    id               INTEGER PRIMARY KEY,
    text             TEXT NOT NULL,
    text_lc          TEXT NOT NULL,           -- для поиска: LIKE в SQLite не понижает кириллицу
    author_id        INTEGER NOT NULL REFERENCES users(id),
    executor_id      INTEGER NOT NULL REFERENCES users(id),
    horizontal       INTEGER NOT NULL DEFAULT 0,  -- исполнитель поставил другому исполнителю
    public           INTEGER NOT NULL,
    status           TEXT NOT NULL CHECK (status IN
                     ('new', 'accepted', 'done', 'failed', 'rejected', 'cancelled')),
    due_at           TEXT NOT NULL,
    resolution       TEXT,                    -- отчёт или причина
    requested_due_at TEXT,                    -- исполнитель просит перенести срок
    source           TEXT NOT NULL CHECK (source IN ('group', 'private', 'forward')),
    source_note      TEXT,
    card_chat_id     INTEGER,
    card_message_id  INTEGER,
    created_at       TEXT NOT NULL,
    closed_at        TEXT,
    due_notified     INTEGER NOT NULL DEFAULT 0,
    next_nag_at      TEXT                     -- следующее напоминание о непринятой
);
CREATE INDEX IF NOT EXISTS tasks_executor ON tasks(executor_id, status);
CREATE INDEX IF NOT EXISTS tasks_author ON tasks(author_id);
CREATE INDEX IF NOT EXISTS tasks_card ON tasks(card_chat_id, card_message_id);

CREATE TABLE IF NOT EXISTS schedules (
    id INTEGER PRIMARY KEY,
    author_id INTEGER NOT NULL REFERENCES users(id),
    executor_id INTEGER NOT NULL REFERENCES users(id),
    text TEXT NOT NULL, public INTEGER NOT NULL,
    source TEXT NOT NULL, source_note TEXT,
    frequency TEXT NOT NULL CHECK (frequency IN ('daily','weekly','monthly')),
    lead_days INTEGER NOT NULL CHECK (lead_days IN (0,1,7)),
    anchor_day INTEGER NOT NULL,
    next_local TEXT, -- местное время следующего срока; NULL после остановки
    executor_handed_over INTEGER NOT NULL DEFAULT 0,
    issue_error TEXT,
    revision INTEGER NOT NULL DEFAULT 1
);
CREATE TABLE IF NOT EXISTS schedule_members (
    schedule_id INTEGER NOT NULL REFERENCES schedules(id),
    user_id INTEGER NOT NULL REFERENCES users(id),
    PRIMARY KEY (schedule_id, user_id)
);
CREATE TABLE IF NOT EXISTS occurrences (
    task_id INTEGER PRIMARY KEY REFERENCES tasks(id),
    schedule_id INTEGER NOT NULL REFERENCES schedules(id),
    due_local TEXT NOT NULL,
    UNIQUE (schedule_id, due_local)
);

CREATE TABLE IF NOT EXISTS occurrence_notices (
    task_id INTEGER NOT NULL REFERENCES tasks(id),
    recipient INTEGER NOT NULL, -- 0: карточка группы; положительный id: личное сообщение
    PRIMARY KEY (task_id, recipient)
);

CREATE TABLE IF NOT EXISTS events (
    id          INTEGER PRIMARY KEY,
    task_id     INTEGER NOT NULL REFERENCES tasks(id),
    actor_id    INTEGER REFERENCES users(id),     -- NULL — сам бот
    kind        TEXT NOT NULL,
    note        TEXT,
    created_at  TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS events_task ON events(task_id);

-- Соисполнители (микрокоманда задачи): до двух на задачу, лимит — в service.
-- Ответственный остаётся в tasks.executor_id; здесь у каждого соисполнителя
-- своё состояние: new — ждёт принятия, accepted — в работе, done — часть готова.
CREATE TABLE IF NOT EXISTS task_members (
    task_id      INTEGER NOT NULL REFERENCES tasks(id),
    user_id      INTEGER NOT NULL REFERENCES users(id),
    state        TEXT NOT NULL DEFAULT 'new' CHECK (state IN ('new', 'accepted', 'done')),
    horizontal   INTEGER NOT NULL DEFAULT 0,      -- позвал коллега-исполнитель: можно отказаться
    next_nag_at  TEXT,                            -- следующее напоминание, пока не принял
    added_at     TEXT NOT NULL,
    PRIMARY KEY (task_id, user_id)
);
CREATE INDEX IF NOT EXISTS task_members_user ON task_members(user_id);

CREATE TABLE IF NOT EXISTS attachments (
    id          INTEGER PRIMARY KEY,
    task_id     INTEGER NOT NULL REFERENCES tasks(id),
    event_id    INTEGER NOT NULL REFERENCES events(id),
    kind        TEXT NOT NULL,                    -- photo | document | video | voice
    file_id     TEXT NOT NULL,
    file_name   TEXT
);
CREATE INDEX IF NOT EXISTS attachments_task ON attachments(task_id);

-- Отчёт, пока исполнитель его собирает.
CREATE TABLE IF NOT EXISTS report_parts (
    id          INTEGER PRIMARY KEY,
    task_id     INTEGER NOT NULL,
    user_id     INTEGER NOT NULL,
    kind        TEXT NOT NULL,                    -- text | photo | document | video | voice
    text        TEXT,
    file_id     TEXT,
    file_name   TEXT,
    source      TEXT NOT NULL DEFAULT 'chat',     -- web — Mini App; chat — отчёт в чате до 18.10.2026
    created_at  TEXT                              -- для срока жизни брошенных частей
);

-- Чек-листы (11.10.2026): отдельная от задач сущность — закупка, уборка, что угодно.
-- Общие с задачами только сотрудники. Логика и права — app/checklists.py.
CREATE TABLE IF NOT EXISTS checklists (
    id           INTEGER PRIMARY KEY,
    title        TEXT NOT NULL,
    author_id    INTEGER NOT NULL REFERENCES users(id),
    assignee_id  INTEGER REFERENCES users(id),        -- «кому»; NULL — без назначения
    public       INTEGER NOT NULL,
    status       TEXT NOT NULL DEFAULT 'open' CHECK (status IN ('open', 'done')),
    created_at   TEXT NOT NULL,
    closed_at    TEXT,
    closed_by    INTEGER REFERENCES users(id)
);

CREATE TABLE IF NOT EXISTS checklist_items (
    id            INTEGER PRIMARY KEY,
    checklist_id  INTEGER NOT NULL REFERENCES checklists(id) ON DELETE CASCADE,
    position      INTEGER NOT NULL,
    text          TEXT NOT NULL,
    state         TEXT NOT NULL DEFAULT 'todo' CHECK (state IN ('todo', 'done', 'skipped')),
    note          TEXT,                              -- почему «не сделано»
    marked_by     INTEGER REFERENCES users(id),
    marked_at     TEXT
);
CREATE INDEX IF NOT EXISTS checklist_items_list ON checklist_items(checklist_id, position);

-- Текст из лички бота, пока его не открыли формой задачи или чек-листа (03.11.2026).
-- Логика — app/inbox.py.
CREATE TABLE IF NOT EXISTS inbox (
    id          INTEGER PRIMARY KEY,
    user_id     INTEGER NOT NULL REFERENCES users(id),
    text        TEXT NOT NULL,
    note        TEXT,                                -- «Переслано от …»
    created_at  TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS settings (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

-- Разовые действия, которые нельзя повторить: сводка за день, резервная копия за день.
CREATE TABLE IF NOT EXISTS marks (
    key         TEXT PRIMARY KEY,
    created_at  TEXT NOT NULL
);
"""


# Таблицы чатового интерфейса задач (до 18.10.2026): ввод, вопросы в личке,
# промежуточные сообщения группы, черновики, личные карточки. Прежняя схема —
# тег tasks-before-mini-app-only-20261018.
LEGACY_TABLES = ("inputs", "prompts", "trash", "drafts", "task_messages")


def connect(path: str) -> sqlite3.Connection:
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA journal_mode = WAL")
    conn.executescript(SCHEMA)
    if "executor_handed_over" not in {r["name"] for r in conn.execute("PRAGMA table_info(schedules)")}:
        with conn:
            conn.execute("ALTER TABLE schedules ADD COLUMN executor_handed_over INTEGER NOT NULL DEFAULT 0")
    # Базы до 09.10.2026: колонки источника части отчёта ещё нет. Части активного
    # чат-отчёта (inputs.kind = 'report' по той же задаче) — chat, остальные
    # загружены через Mini App — web.
    if "source" not in {r["name"] for r in conn.execute("PRAGMA table_info(report_parts)")}:
        with conn:
            conn.execute("ALTER TABLE report_parts ADD COLUMN source TEXT NOT NULL DEFAULT 'chat'")
            conn.execute(
                "UPDATE report_parts SET source = 'web' WHERE NOT EXISTS (SELECT 1 FROM inputs i"
                " WHERE i.user_id = report_parts.user_id AND i.kind = 'report'"
                " AND i.ref_id = report_parts.task_id)"
            )
    # Базы до 09.10.2026: даты загрузки части нет — считаем, что загружены сейчас.
    if "created_at" not in {r["name"] for r in conn.execute("PRAGMA table_info(report_parts)")}:
        with conn:
            conn.execute("ALTER TABLE report_parts ADD COLUMN created_at TEXT")
            conn.execute("UPDATE report_parts SET created_at = strftime('%Y-%m-%dT%H:%M:%S', 'now')")
    # Чатовый интерфейс задач снят 18.10.2026, его таблицы — следом. После
    # миграций выше: для баз до 09.10.2026 разметка source читает inputs.
    with conn:
        for table in LEGACY_TABLES:
            conn.execute(f"DROP TABLE IF EXISTS {table}")
    return conn
