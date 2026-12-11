"""Чек-листы (11.10.2026): права, жизненный цикл, API, уведомления."""

import itertools
import unittest

from app import checklists as cl
from app.service import Denied

from .test_bot import BARISTA, COOK, MANAGER
from .test_core import make_db, u
from .test_web import WebBase

# make_db: 1 директор, 2 управляющий, 3 руководитель, 4 бариста, 5 повар
DIRECTOR, SETTER, SETTER2, EXEC, EXEC2 = 1, 2, 3, 4, 5


class Rules(unittest.TestCase):
    def setUp(self):
        self.c = make_db()

    def mk(self, author, assignee=None, public=False):
        return cl.create(self.c, u(self.c, author), "Закупка", ["молоко", "стаканы"],
                         public=public, assignee_id=assignee)

    def test_private_visibility(self):
        x = self.mk(EXEC, EXEC2)
        c = self.c
        self.assertTrue(cl.can_see(u(c, EXEC), x))        # автор
        self.assertTrue(cl.can_see(u(c, EXEC2), x))       # назначенный
        self.assertTrue(cl.can_see(u(c, DIRECTOR), x))    # директор
        self.assertFalse(cl.can_see(u(c, SETTER), x))     # постановщик — нет
        self.assertTrue(cl.can_mark(u(c, EXEC2), x))
        self.assertFalse(cl.can_mark(u(c, DIRECTOR), x))  # директор видит, но не отмечает чужой личный
        self.assertTrue(cl.can_manage(u(c, DIRECTOR), x))
        self.assertFalse(cl.can_manage(u(c, EXEC2), x))   # назначенный не правит состав

    def test_public_anyone_marks(self):
        x = self.mk(EXEC, public=True)
        for uid in (DIRECTOR, SETTER, SETTER2, EXEC, EXEC2):
            self.assertTrue(cl.can_see(u(self.c, uid), x))
            self.assertTrue(cl.can_mark(u(self.c, uid), x))
        self.assertFalse(cl.can_manage(u(self.c, SETTER), x))

    def test_sql_matches_python(self):
        for author, assignee, public in itertools.product(range(1, 6), (None, 1, 4), (True, False)):
            self.mk(author, assignee, public)
        rows = self.c.execute("SELECT * FROM checklists").fetchall()
        for uid in range(1, 6):
            viewer = u(self.c, uid)
            by_sql = {r["id"] for r in cl.listing(self.c, viewer, status="all", limit=1000)}
            by_py = {r["id"] for r in rows if cl.can_see(viewer, r)}
            self.assertEqual(by_sql, by_py, f"сотрудник {uid}")


class Lifecycle(unittest.TestCase):
    def setUp(self):
        self.c = make_db()
        self.x = cl.create(self.c, u(self.c, EXEC), "  Генеральная   уборка ", ["полы", "окна", " "],
                           public=True)
        self.items = cl.items(self.c, self.x["id"])

    def test_create_normalizes(self):
        self.assertEqual(self.x["title"], "Генеральная уборка")
        self.assertEqual([i["text"] for i in self.items], ["полы", "окна"])  # пустой пропущен
        with self.assertRaises(Denied):
            cl.create(self.c, u(self.c, EXEC), "", ["x"], public=True)
        with self.assertRaises(Denied):
            cl.create(self.c, u(self.c, EXEC), "Пусто", ["  "], public=True)

    def test_mark_skip_needs_reason_and_close(self):
        c, x, it = self.c, self.x, self.items
        cl.mark(c, u(c, EXEC2), x["id"], it[0]["id"], "done")
        with self.assertRaises(Denied):
            cl.close(c, u(c, EXEC2), x["id"])                 # «окна» не отмечены
        with self.assertRaises(Denied):
            cl.mark(c, u(c, EXEC2), x["id"], it[1]["id"], "skipped")   # без причины
        cl.mark(c, u(c, EXEC2), x["id"], it[1]["id"], "skipped", "нет средства")
        done = cl.close(c, u(c, EXEC2), x["id"])
        self.assertEqual((done["status"], done["closed_by"]), ("done", EXEC2))
        with self.assertRaises(Denied):
            cl.mark(c, u(c, EXEC), x["id"], it[0]["id"], "todo")       # выполненный — только чтение
        with self.assertRaises(Denied):
            cl.add_item(c, u(c, EXEC), x["id"], "ещё")
        marked = cl.items(c, x["id"])
        self.assertEqual((marked[0]["state"], marked[0]["marked_by"]), ("done", EXEC2))
        self.assertEqual(marked[1]["note"], "нет средства")

    def test_unmark_clears(self):
        c, x, it = self.c, self.x, self.items
        cl.mark(c, u(c, EXEC), x["id"], it[0]["id"], "done")
        cl.mark(c, u(c, EXEC), x["id"], it[0]["id"], "todo")
        row = cl.items(c, x["id"])[0]
        self.assertEqual((row["state"], row["marked_by"], row["marked_at"]), ("todo", None, None))

    def test_edit_rights(self):
        c, x = self.c, self.x
        with self.assertRaises(Denied):
            cl.add_item(c, u(c, EXEC2), x["id"], "чужой")      # не автор
        cl.add_item(c, u(c, EXEC), x["id"], "двери")
        cl.add_item(c, u(c, DIRECTOR), x["id"], "плинтусы")
        self.assertEqual([i["text"] for i in cl.items(c, x["id"])], ["полы", "окна", "двери", "плинтусы"])
        cl.rename(c, u(c, EXEC), x["id"], "Уборка 11.10")
        cl.set_visibility(c, u(c, EXEC), x["id"], False)
        self.assertFalse(cl.can_see(u(c, SETTER), cl.get(c, x["id"])))
        last = cl.items(c, x["id"])
        for i in last[:-1]:
            cl.delete_item(c, u(c, EXEC), x["id"], i["id"])
        with self.assertRaises(Denied):
            cl.delete_item(c, u(c, EXEC), x["id"], last[-1]["id"])    # последний — нельзя
        cl.delete(c, u(c, DIRECTOR), x["id"])
        self.assertIsNone(cl.get(c, x["id"]))
        self.assertEqual(c.execute("SELECT COUNT(*) FROM checklist_items").fetchone()[0], 0)

    def test_suggestions_skip_foreign_private(self):
        c = self.c
        cl.create(c, u(c, SETTER), "Личный", ["секретный пункт"], public=False)
        cl.create(c, u(c, EXEC), "Закупка", ["Молоко", "молоко"], public=True)
        mine = cl.suggestions(c, u(c, EXEC2))
        self.assertNotIn("секретный пункт", mine)
        self.assertEqual(sum(1 for s in mine if s.lower() == "молоко"), 1)  # без дублей по регистру
        self.assertIn("секретный пункт", cl.suggestions(c, u(c, SETTER)))


if __name__ == "__main__":
    unittest.main()


class Api(WebBase):
    """HTTP API и два уведомления. Сотрудники Base: ADMIN — директор,
    MANAGER — постановщик, BARISTA и COOK — исполнители."""

    async def create(self, author=MANAGER, assignee=BARISTA, public=False, items=("молоко 6 л", "лимоны")):
        code, x = await self.call(author, "api/checklists", {
            "title": "Закупка 11.10", "items": list(items), "public": public, "assignee_id": assignee})
        self.assertEqual(code, 200, x)
        return x

    async def test_create_notifies_assignee_only(self):
        x = await self.create()
        self.assertEqual([i["text"] for i in x["items"]], ["молоко 6 л", "лимоны"])
        got = [t for m, c, t in self.tg.sent if c == BARISTA and "Закупка 11.10" in t]
        self.assertEqual(len(got), 1)
        self.assertIn("пунктов: 2", got[0])
        self.assertFalse([t for m, c, t in self.tg.sent if c == MANAGER and "Закупка" in t])
        before = len(self.tg.sent)
        await self.create(author=BARISTA, assignee=BARISTA)                 # себе — без уведомления
        await self.create(author=BARISTA, assignee=None)                    # без назначения — тоже
        self.assertEqual(len(self.tg.sent), before)

    async def test_mark_close_notifies_author_with_skipped(self):
        x = await self.create()
        a, b = x["items"]
        code, _ = await self.call(BARISTA, f"api/checklists/{x['id']}/close", {})
        self.assertEqual(code, 409)                                        # не всё отмечено
        await self.call(BARISTA, f"api/checklists/{x['id']}/items/{a['id']}", {"state": "done"})
        code, _ = await self.call(BARISTA, f"api/checklists/{x['id']}/items/{b['id']}", {"state": "skipped"})
        self.assertEqual(code, 409)                                        # без причины
        await self.call(BARISTA, f"api/checklists/{x['id']}/items/{b['id']}",
                        {"state": "skipped", "note": "нет в наличии"})
        code, done = await self.call(BARISTA, f"api/checklists/{x['id']}/close", {})
        self.assertEqual((code, done["status"], done["closed_by"]), (200, "done", "Бариста"))
        msg = [t for m, c, t in self.tg.sent if c == MANAGER and "выполнен" in t]
        self.assertEqual(len(msg), 1)
        self.assertIn("сделано 1 из 2", msg[0])
        self.assertIn("лимоны — нет в наличии", msg[0])

    async def test_author_closing_own_sends_nothing(self):
        x = await self.create(assignee=None)
        for i in x["items"]:
            await self.call(MANAGER, f"api/checklists/{x['id']}/items/{i['id']}", {"state": "done"})
        before = len(self.tg.sent)
        code, _ = await self.call(MANAGER, f"api/checklists/{x['id']}/close", {})
        self.assertEqual(code, 200)
        self.assertEqual(len(self.tg.sent), before)

    async def test_private_hidden_public_shared(self):
        x = await self.create()
        code, _ = await self.call(COOK, f"api/checklists/{x['id']}")
        self.assertEqual(code, 404)
        code, rows = await self.call(COOK, "api/checklists")
        self.assertEqual(rows, [])
        code, _ = await self.call(MANAGER, f"api/checklists/{x['id']}/visibility", {"public": True})
        code, card = await self.call(COOK, f"api/checklists/{x['id']}")
        self.assertEqual((code, card["can"]["mark"], card["can"]["edit"]), (200, True, False))
        code, rows = await self.call(COOK, "api/checklists")
        self.assertEqual([(r["id"], r["total"], r["marked"]) for r in rows], [(x["id"], 2, 0)])

    async def test_edit_and_suggest(self):
        x = await self.create(public=True)
        code, _ = await self.call(BARISTA, f"api/checklists/{x['id']}/items", {"text": "чужой пункт"})
        self.assertEqual(code, 409)                                        # назначенный состав не правит
        code, y = await self.call(MANAGER, f"api/checklists/{x['id']}/items", {"text": "Сливки"})
        self.assertEqual([i["text"] for i in y["items"]][-1], "Сливки")
        code, sug = await self.call(COOK, "api/checklists/suggest")
        self.assertEqual(code, 200)
        self.assertIn("Сливки", sug)
        code, _ = await self.call(MANAGER, f"api/checklists/{x['id']}/delete", {})
        code, _ = await self.call(MANAGER, f"api/checklists/{x['id']}")
        self.assertEqual(code, 404)

    async def test_bad_input(self):
        code, _ = await self.call(MANAGER, "api/checklists", {"title": "x", "items": "молоко"})
        self.assertEqual(code, 400)
        code, _ = await self.call(MANAGER, "api/checklists", {"title": "x", "items": ["a"], "assignee_id": "abc"})
        self.assertEqual(code, 400)
        code, _ = await self.call(MANAGER, "api/checklists", {"title": "", "items": ["a"]})
        self.assertEqual(code, 409)
