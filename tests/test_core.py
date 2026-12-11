"""python -m unittest — из папки tasks/. Без Telegram: правила, операции, время."""

import itertools
import unittest
from datetime import time, timedelta
from zoneinfo import ZoneInfo

from app import db, rules, service, settings
from app.timeutil import in_quiet, now

TZ = ZoneInfo("Asia/Tbilisi")


def make_db():
    conn = db.connect(":memory:")
    people = [
        (1, "Директор", "director"),
        (2, "Управляющий", "setter"),
        (3, "Руководитель", "setter"),
        (4, "Бариста", "executor"),
        (5, "Повар", "executor"),
    ]
    with conn:
        for uid, name, role in people:
            conn.execute(
                "INSERT INTO users (id, name, role, state, created_at) VALUES (?, ?, ?, 'active', '')",
                (uid, name, role),
            )
    return conn


def u(conn, uid):
    return service.get_user(conn, uid)


def later(hours=2):
    return now() + timedelta(hours=hours)


class Visibility(unittest.TestCase):
    def setUp(self):
        self.conn = make_db()

    def task(self, author, executor, public):
        return service.create_task(self.conn, u(self.conn, author), u(self.conn, executor), "т",
                                   later(), public=public, source="private")

    def test_table_from_readme(self):
        c = self.conn
        private_2_to_4 = self.task(2, 4, False)   # управляющий → бариста, личная
        self_task_2 = self.task(2, 2, False)      # управляющий себе
        public = self.task(4, 5, True)

        self.assertTrue(rules.can_see(u(c, 1), private_2_to_4))   # директор — чужую личную
        self.assertFalse(rules.can_see(u(c, 1), self_task_2))     # но не чужую «себе»
        self.assertFalse(rules.can_see(u(c, 3), private_2_to_4))  # второй постановщик — нет
        self.assertFalse(rules.can_see(u(c, 5), private_2_to_4))  # другой исполнитель — нет
        self.assertTrue(rules.can_see(u(c, 4), private_2_to_4))   # исполнитель — свою
        self.assertTrue(rules.can_see(u(c, 2), self_task_2))      # автор — свою
        for uid in range(1, 6):
            self.assertTrue(rules.can_see(u(c, uid), public))

    def test_sql_matches_python(self):
        c = self.conn
        for author, executor, public in itertools.product(range(1, 6), range(1, 6), (True, False)):
            try:
                self.task(author, executor, public)
            except service.Denied:
                pass  # исполнитель не может поставить постановщику — и не надо
        all_tasks = c.execute("SELECT * FROM tasks").fetchall()
        self.assertGreater(len(all_tasks), 30)
        for uid in range(1, 6):
            viewer = u(c, uid)
            by_sql = {t["id"] for t in service.query_tasks(c, viewer, limit=1000)}
            by_py = {t["id"] for t in all_tasks if rules.can_see(viewer, t)}
            self.assertEqual(by_sql, by_py, f"пользователь {uid}")

    def test_disabled_sees_nothing(self):
        c = self.conn
        t = self.task(2, 4, True)
        with c:
            c.execute("UPDATE users SET state = 'disabled' WHERE id = 5")
        self.assertFalse(rules.can_see(u(c, 5), t))
        self.assertEqual(service.query_tasks(c, u(c, 5)), [])


class Flow(unittest.TestCase):
    def setUp(self):
        self.conn = make_db()
        self.c = self.conn

    def create(self, author, executor, public=False):
        return service.create_task(self.c, u(self.c, author), u(self.c, executor), "Купить молоко",
                                   later(), public=public, source="private")

    def test_assign_rules(self):
        with self.assertRaises(service.Denied):
            self.create(4, 2)                    # исполнитель → постановщику нельзя
        t = self.create(4, 5)                    # исполнитель → исполнителю можно
        self.assertTrue(t["horizontal"])
        self.assertFalse(self.create(2, 4)["horizontal"])

    def test_self_task_starts_accepted(self):
        t = self.create(4, 4)
        self.assertEqual(t["status"], "accepted")
        self.assertIsNone(t["next_nag_at"])

    def test_happy_path_and_return(self):
        c = self.c
        t = self.create(2, 4)
        self.assertEqual(t["status"], "new")
        self.assertIsNotNone(t["next_nag_at"])
        with self.assertRaises(service.Denied):
            service.accept(c, u(c, 5), t["id"])   # чужой не примет
        t = service.accept(c, u(c, 4), t["id"])
        self.assertIsNone(t["next_nag_at"])
        with self.assertRaises(service.Denied):
            service.complete(c, u(c, 4), t["id"], "  ", [])  # без отчёта нельзя
        t = service.complete(c, u(c, 4), t["id"], None,
                             [{"kind": "photo", "file_id": "F1", "file_name": None}])
        self.assertEqual(t["status"], "done")
        self.assertEqual(len(service.report_files(c, t["id"])), 1)
        with self.assertRaises(service.Denied):
            service.return_task(c, u(c, 3), t["id"], "ещё раз")  # другой постановщик не видит
        t = service.return_task(c, u(c, 2), t["id"], "ещё раз")
        self.assertEqual(t["status"], "accepted")
        self.assertIsNone(t["closed_at"])
        t = service.complete(c, u(c, 4), t["id"], "сделано", [])
        self.assertEqual(service.report_files(c, t["id"]), [])  # новый отчёт без файлов
        kinds = [e["kind"] for e in service.events(c, t["id"])]
        self.assertEqual(kinds, ["created", "accepted", "done", "returned", "done"])

    def test_fail_needs_reason(self):
        c = self.c
        t = service.accept(c, u(c, 4), self.create(2, 4)["id"])
        with self.assertRaises(service.Denied):
            service.fail(c, u(c, 4), t["id"], "")
        self.assertEqual(service.fail(c, u(c, 4), t["id"], "нет молока")["status"], "failed")

    def test_reject_only_horizontal(self):
        c = self.c
        vertical = self.create(2, 4)
        with self.assertRaises(service.Denied):
            service.reject(c, u(c, 4), vertical["id"], "не хочу")
        horizontal = self.create(5, 4)
        t = service.reject(c, u(c, 4), horizontal["id"], "не моё")
        self.assertEqual(t["status"], "rejected")

    def test_cancel_and_director(self):
        c = self.c
        t = self.create(2, 4, public=True)
        with self.assertRaises(service.Denied):
            service.cancel(c, u(c, 3), t["id"])   # другой постановщик — не автор
        with self.assertRaises(service.Denied):
            service.cancel(c, u(c, 4), t["id"])   # исполнитель — не автор
        self.assertEqual(service.cancel(c, u(c, 1), t["id"])["status"], "cancelled")

    def test_director_cannot_touch_foreign_self_task(self):
        c = self.c
        t = self.create(2, 2)
        with self.assertRaises(service.Denied):
            service.cancel(c, u(c, 1), t["id"])

    def test_due_request(self):
        c = self.c
        t = service.accept(c, u(c, 4), self.create(2, 4)["id"])
        new_due = later(48)
        with self.assertRaises(service.Denied):
            service.reschedule(c, u(c, 4), t["id"], new_due, TZ)  # исполнитель сам не переносит
        t = service.request_due(c, u(c, 4), t["id"], new_due, TZ)
        self.assertIsNotNone(t["requested_due_at"])
        t = service.answer_due(c, u(c, 2), t["id"], True, TZ)
        self.assertIsNone(t["requested_due_at"])
        self.assertEqual(t["due_at"], service.to_db(new_due))
        with self.assertRaises(service.Denied):
            service.reschedule(c, u(c, 2), t["id"], now() - timedelta(hours=1), TZ)

    def test_reassign_and_disable(self):
        c = self.c
        t = service.accept(c, u(c, 4), self.create(2, 4)["id"])
        t = service.reassign(c, u(c, 2), t["id"], 5)
        self.assertEqual((t["executor_id"], t["status"]), (5, "new"))
        with c:
            c.execute("UPDATE users SET is_admin = 1 WHERE id = 1")
        with self.assertRaises(service.Denied):
            service.disable_user(c, u(c, 1), 5, None)  # есть открытые — нужно кому передать
        with self.assertRaises(service.Denied):
            service.disable_user(c, u(c, 1), 5, 4)  # обычному исполнителю не передают
        moved = service.disable_user(c, u(c, 1), 5, 3)
        self.assertEqual([m["executor_id"] for m in moved], [3])
        self.assertEqual(u(c, 5)["state"], "disabled")

    def test_env_admin_only_when_none(self):
        c = self.c
        self.assertTrue(service.bootstrap_admin(c, 1))       # никого не было — назначен
        service.set_admin(c, u(c, 1), 2, True)
        service.set_admin(c, u(c, 2), 1, False)              # передал права и снял себя
        self.assertFalse(service.bootstrap_admin(c, 1))      # перезапуск не возвращает
        self.assertEqual(u(c, 1)["is_admin"], 0)
        self.assertFalse(service.bootstrap_admin(c, None))

    def test_last_admin_stays(self):
        c = self.c
        with c:
            c.execute("UPDATE users SET is_admin = 1 WHERE id = 1")
        with self.assertRaises(service.Denied):
            service.set_admin(c, u(c, 1), 1, False)
        service.set_admin(c, u(c, 1), 2, True)
        self.assertEqual(service.set_admin(c, u(c, 1), 1, False)["is_admin"], 0)

    def test_search_cyrillic_case_and_endings(self):
        c = self.c
        self.create(2, 4, public=True)  # «Купить молоко»
        viewer = u(c, 5)
        self.assertEqual(len(service.query_tasks(c, viewer, text="МОЛОК")), 1)
        self.assertEqual(len(service.query_tasks(c, viewer, text="молока")), 0)  # подстрока, не морфология
        self.assertEqual(len(service.query_tasks(c, viewer, text="%")), 0)


class Time(unittest.TestCase):
    def test_quiet(self):
        q = (time(22), time(7))
        self.assertTrue(in_quiet(time(23, 30), *q))
        self.assertTrue(in_quiet(time(6, 59), *q))
        self.assertFalse(in_quiet(time(7), *q))
        self.assertFalse(in_quiet(time(21, 59), *q))
        self.assertTrue(in_quiet(time(13), time(12), time(14)))
        self.assertFalse(in_quiet(time(13), time(7), time(7)))


class Settings(unittest.TestCase):
    def test_validation(self):
        c = make_db()
        self.assertEqual(settings.get(c, "digest_time"), "07:00")
        self.assertEqual(settings.set_value(c, "digest_time", "7:05"), "07:05")
        with self.assertRaises(ValueError):
            settings.set_value(c, "quiet_from", "поздно")
        with self.assertRaises(ValueError):
            settings.set_value(c, "nag_repeat_min", "0")
        with self.assertRaises(ValueError):
            settings.set_value(c, "timezone", "Марс/Олимп")
        self.assertEqual(settings.get_int(c, "nag_first_min"), 10)


if __name__ == "__main__":
    unittest.main()


class Migration(unittest.TestCase):
    def test_report_parts_source_from_active_inputs(self):
        """Старые части: активного чат-отчёта — chat, остальные — загруженные в Mini App (web)."""
        import os
        import sqlite3
        import tempfile

        path = os.path.join(tempfile.mkdtemp(), "old.db")
        old = sqlite3.connect(path)
        old.executescript("""
            CREATE TABLE report_parts (id INTEGER PRIMARY KEY, task_id INTEGER NOT NULL,
                user_id INTEGER NOT NULL, kind TEXT NOT NULL, text TEXT, file_id TEXT, file_name TEXT);
            CREATE TABLE inputs (user_id INTEGER PRIMARY KEY, kind TEXT NOT NULL, ref_id INTEGER,
                created_at TEXT NOT NULL);
            INSERT INTO inputs VALUES (2, 'report', 1, '');
            INSERT INTO report_parts (task_id, user_id, kind, file_id) VALUES (1, 2, 'photo', 'chat');
            INSERT INTO report_parts (task_id, user_id, kind, file_id) VALUES (3, 2, 'photo', 'web1');
            INSERT INTO report_parts (task_id, user_id, kind, file_id) VALUES (1, 5, 'photo', 'web2');
        """)
        old.commit()
        old.close()
        conn = db.connect(path)
        got = {r["file_id"]: r["source"] for r in conn.execute("SELECT file_id, source FROM report_parts")}
        self.assertEqual(got, {"chat": "chat", "web1": "web", "web2": "web"})
        db.connect(path)  # повторный запуск ничего не меняет

    def test_legacy_tables_dropped(self):
        """Таблицы чатового интерфейса (до 18.10.2026) удаляются, задачи остаются."""
        import os
        import tempfile

        path = os.path.join(tempfile.mkdtemp(), "old.db")
        conn = db.connect(path)
        with conn:
            conn.execute("INSERT INTO users (id, name, role, state, created_at) VALUES (2, 'У', 'setter', 'active', '')")
        service.create_task(conn, u(conn, 2), u(conn, 2), "Осталась", now() + timedelta(days=1),
                            public=False, source="group")
        conn.executescript("""
            CREATE TABLE inputs (user_id INTEGER PRIMARY KEY, kind TEXT NOT NULL, ref_id INTEGER,
                created_at TEXT NOT NULL, prompt_id INTEGER, prompt_chat_id INTEGER);
            INSERT INTO inputs VALUES (2, 'report', 1, '', NULL, NULL);
            CREATE TABLE prompts (id INTEGER PRIMARY KEY, user_id INTEGER, chat_id INTEGER, message_id INTEGER);
            CREATE TABLE trash (id INTEGER PRIMARY KEY, chat_id INTEGER, message_id INTEGER);
            CREATE TABLE drafts (id INTEGER PRIMARY KEY AUTOINCREMENT, text TEXT);
            INSERT INTO drafts (text) VALUES ('черновик');
            CREATE TABLE task_messages (id INTEGER PRIMARY KEY, task_id INTEGER REFERENCES tasks(id),
                chat_id INTEGER, message_id INTEGER);
            INSERT INTO task_messages (task_id, chat_id, message_id) VALUES (1, 2, 3);
        """)
        conn.close()
        for _ in range(2):  # повторный запуск ничего не меняет
            conn = db.connect(path)
            tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
            self.assertFalse(tables & set(db.LEGACY_TABLES))
            self.assertEqual(conn.execute("SELECT text FROM tasks").fetchone()[0], "Осталась")
            conn.close()
