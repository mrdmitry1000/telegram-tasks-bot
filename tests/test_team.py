"""Микрокоманда задачи: ответственный и до двух соисполнителей.

Правила и операции (без Telegram), затем Mini App и напоминания через подменённый транспорт.
"""

import asyncio
import itertools
import unittest
from datetime import timedelta
from unittest.mock import patch

from app import reminders, rules, service, settings
from app.bot import common
from app.timeutil import now, to_db

from .test_bot import ADMIN, BARISTA, COOK, GROUP, MANAGER, TASK_WEB_APP_URL
from .test_core import TZ, later, make_db, u
from .test_web import WebBase


def make_team_db():
    """Справочник test_core (1 директор, 2–3 постановщики, 4–5 исполнители) и ещё исполнитель 6."""
    conn = make_db()
    with conn:
        conn.execute("INSERT INTO users (id, name, role, state, created_at) VALUES (6, 'Кассир', 'executor', 'active', '')")
    return conn


class TeamCore(unittest.TestCase):
    def setUp(self):
        self.c = make_team_db()

    def task(self, author=2, executor=4, co=(5, 6), public=False):
        c = self.c
        return service.create_task(c, u(c, author), u(c, executor), "Разобрать склад", later(), public=public,
                                   source="private", co_executors=[u(c, i) for i in co])

    def state(self, tid, uid):
        return next(m["state"] for m in service.get_task(self.c, tid)["members"] if m["user_id"] == uid)

    def test_limits_and_who_can_be_added(self):
        c = self.c
        t = self.task()
        self.assertEqual([m["user_id"] for m in t["members"]], [5, 6])
        self.assertEqual({m["state"] for m in t["members"]}, {"new"})
        with self.assertRaises(service.Denied):
            self.task(co=(5, 6, 1))                  # третий — нельзя
        with self.assertRaises(service.Denied):
            self.task(co=(4,))                       # ответственный уже в задаче
        with self.assertRaises(service.Denied):
            self.task(co=(2,))                       # автор уже в задаче
        with self.assertRaises(service.Denied):
            service.create_task(c, u(c, 4), u(c, 5), "х", later(), public=False, source="private",
                                co_executors=[u(c, 2)])  # исполнитель не зовёт постановщика
        self.assertEqual(len(self.task(co=(5, 5))["members"]), 1)  # повтор схлопывается

    def test_visibility_python_matches_sql(self):
        c = self.c
        private = self.task(2, 4, co=(5,))
        self.assertTrue(rules.can_see(u(c, 5), private))             # соисполнитель видит личную
        self.assertFalse(rules.can_see(u(c, 6), private))
        self.assertTrue(rules.can_see(u(c, 1), private))             # директор — как раньше
        self_with_team = self.task(2, 2, co=(5,))
        self.assertTrue(rules.can_see(u(c, 5), self_with_team))
        self.assertTrue(rules.can_see(u(c, 1), self_with_team))      # с командой это уже не «задача себе»
        self.assertFalse(rules.can_see(u(c, 1), service.get_task(c, self.task(3, 3, co=())["id"])))
        for author, executor, co in itertools.product((2, 4), (2, 4, 5), ((), (5,), (6,), (5, 6))):
            try:
                self.task(author, executor, co)
            except service.Denied:
                pass
        for uid in range(1, 7):
            viewer = u(c, uid)
            rows = [service.get_task(c, r["id"]) for r in c.execute("SELECT id FROM tasks")]
            by_sql = {t["id"] for t in service.query_tasks(c, viewer, limit=1000)}
            self.assertEqual(by_sql, {t["id"] for t in rows if rules.can_see(viewer, t)}, f"пользователь {uid}")

    def test_member_lifecycle(self):
        c = self.c
        t = self.task()
        tid = t["id"]
        with self.assertRaises(service.Denied):
            service.co_done(c, u(c, 5), tid, None)       # сначала принять участие
        with self.assertRaises(service.Denied):
            service.co_accept(c, u(c, 4), tid)           # ответственный — не соисполнитель
        service.co_accept(c, u(c, 5), tid)
        self.assertEqual(self.state(tid, 5), "accepted")
        self.assertIsNone(c.execute("SELECT next_nag_at FROM task_members WHERE user_id = 5").fetchone()[0])
        service.co_done(c, u(c, 5), tid, "  ")           # пояснение необязательно
        self.assertEqual(self.state(tid, 5), "done")
        self.assertIsNone(service.events(c, tid)[-1]["note"])
        service.co_undo(c, u(c, 5), tid)
        self.assertEqual(self.state(tid, 5), "accepted")
        with self.assertRaises(service.Denied):
            service.request_due(c, u(c, 5), tid, later(48), TZ)  # перенос просит только ответственный
        with self.assertRaises(service.Denied):
            service.complete(c, u(c, 5), tid, "сделал", [])      # закрывает только ответственный
        self.assertEqual([e["kind"] for e in service.events(c, tid)],
                         ["created", "team_changed", "co_accepted", "co_done", "co_undone"])

    def test_reject_only_when_colleague_called(self):
        c = self.c
        vertical = self.task(2, 4, co=(5,))
        with self.assertRaises(service.Denied):
            service.co_reject(c, u(c, 5), vertical["id"], "не хочу")      # позвал постановщик
        horizontal = self.task(4, 5, co=(6,))
        with self.assertRaises(service.Denied):
            service.co_reject(c, u(c, 6), horizontal["id"], " ")           # причина обязательна
        t = service.co_reject(c, u(c, 6), horizontal["id"], "занят")
        self.assertEqual(t["members"], [])
        self.assertEqual(service.events(c, t["id"])[-1]["note"], "занят")
        accepted = self.task(4, 5, co=(6,))
        service.co_accept(c, u(c, 6), accepted["id"])
        with self.assertRaises(service.Denied):
            service.co_reject(c, u(c, 6), accepted["id"], "передумал")     # после принятия — уже нет

    def test_return_puts_whole_team_back_to_work(self):
        c = self.c
        t = service.accept(c, u(c, 4), self.task()["id"])
        service.co_accept(c, u(c, 5), t["id"])
        service.co_done(c, u(c, 5), t["id"], "моя часть")
        service.complete(c, u(c, 4), t["id"], "готово", [])
        t = service.return_task(c, u(c, 2), t["id"], "доделайте")
        self.assertEqual({m["user_id"]: m["state"] for m in t["members"]}, {5: "accepted", 6: "new"})

    def test_set_team(self):
        c = self.c
        t = self.task(co=(5,))
        with self.assertRaises(service.Denied):
            service.set_team(c, u(c, 4), t["id"], [5, 6])    # состав меняют автор и директор
        with self.assertRaises(service.Denied):
            service.set_team(c, u(c, 2), t["id"], [5])       # не изменился
        t = service.set_team(c, u(c, 2), t["id"], [6])
        self.assertEqual([m["user_id"] for m in t["members"]], [6])
        self.assertEqual(service.events(c, t["id"])[-1]["note"], "добавлены: Кассир; убраны: Повар")
        t = service.set_team(c, u(c, 1), t["id"], [])        # директор тоже
        self.assertEqual(t["members"], [])
        service.cancel(c, u(c, 2), t["id"])
        with self.assertRaises(service.Denied):
            service.set_team(c, u(c, 2), t["id"], [5])       # закрытая — нельзя

    def test_reassign_keeps_team_consistent(self):
        c = self.c
        t = service.accept(c, u(c, 4), self.task()["id"])
        with self.assertRaises(service.Denied):
            service.reassign(c, u(c, 2), t["id"], 1, keep=True)  # двое соисполнителей — места для прежнего нет
        t = service.reassign(c, u(c, 2), t["id"], 5)             # новый ответственный выходит из соисполнителей
        self.assertEqual((t["executor_id"], [m["user_id"] for m in t["members"]]), (5, [6]))
        t = service.reassign(c, u(c, 2), t["id"], 4, keep=True)  # прежний (5) остаётся
        self.assertEqual((t["executor_id"], [m["user_id"] for m in t["members"]]), (4, [6, 5]))
        self.assertEqual(self.state(t["id"], 5), "new")          # задача сменилась и не принята — как и она

    def test_team_form_without_changes_keeps_member_assigned_by_director(self):
        """Дефект 1: исполнитель-автор не вправе заново позвать постановщика, но тот уже в команде.
        Форма отдаёт состав как есть: без правок — «не изменился», удаление соседа не трогает
        его состояние, а нового постановщика исполнитель по-прежнему позвать не может."""
        c = self.c
        t = service.create_task(c, u(c, 4), u(c, 5), "Помочь с поставкой", later(), public=False, source="private")
        t = service.set_team(c, u(c, 1), t["id"], [6, 2])            # директор позвал Кассира и постановщика
        service.co_accept(c, u(c, 2), t["id"])
        service.co_accept(c, u(c, 6), t["id"])
        service.co_done(c, u(c, 6), t["id"], "готово")
        self.assertFalse(rules.can_assign(u(c, 4), u(c, 2)))
        with self.assertRaises(service.Denied):
            service.set_team(c, u(c, 4), t["id"], [6, 2])            # то, что показала форма: без изменений
        self.assertEqual({m["user_id"]: m["state"] for m in service.get_task(c, t["id"])["members"]},
                         {6: "done", 2: "accepted"})
        t = service.set_team(c, u(c, 4), t["id"], [2])               # убрали только Кассира
        self.assertEqual({m["user_id"]: m["state"] for m in t["members"]}, {2: "accepted"})
        with self.assertRaises(service.Denied):
            service.set_team(c, u(c, 4), t["id"], [2, 3])            # нового постановщика — по-прежнему нельзя

    def test_set_team_keeps_remaining_states(self):
        """Дефект 2 на стороне сервера: убрать первого — второй остаётся с тем же состоянием."""
        c = self.c
        t = self.task(co=(5, 6))
        service.co_accept(c, u(c, 6), t["id"])
        service.co_done(c, u(c, 6), t["id"], None)
        t = service.set_team(c, u(c, 2), t["id"], [6])
        self.assertEqual({m["user_id"]: m["state"] for m in t["members"]}, {6: "done"})
        self.assertEqual(c.execute("SELECT COUNT(*) FROM task_members WHERE next_nag_at IS NOT NULL").fetchone()[0], 0)

    def test_disable_member_leaves_open_tasks(self):
        c = self.c
        with c:
            c.execute("UPDATE users SET is_admin = 1 WHERE id = 1")
        t = self.task()
        self.assertEqual([x["id"] for x in service.member_tasks_of(c, 6)], [t["id"]])
        service.disable_user(c, u(c, 1), 6, None)                # своих задач нет — заменять некого
        self.assertEqual([m["user_id"] for m in service.get_task(c, t["id"])["members"]], [5])

    def test_executor_filter_includes_member(self):
        c = self.c
        t = self.task(co=(5,), public=True)
        got = {x["id"] for x in service.query_tasks(c, u(c, 1), executor_id=5)}
        self.assertEqual(got, {t["id"]})
        self.assertEqual([r["executor"] for r in service.summary(c, u(c, 1))], ["Бариста"])  # сводка — по ответственным


class TeamWeb(WebBase):
    async def team_task(self, public=False, co=(COOK, ADMIN)):
        code, t = await self.call(MANAGER, "api/tasks", {
            "text": "Разобрать склад", "executor_id": BARISTA, "co_ids": list(co), "due_at": self.due(),
            "public": public})
        self.assertEqual(code, 200, t)
        return t

    def mails(self, uid, needle):
        return [m for m in self.calls_to(uid, "SendMessage") if needle in m.text]

    async def test_create_shows_team_and_notifies_everyone_with_full_card(self):
        t = await self.team_task(public=True)
        self.assertEqual([(m["name"], m["state"]) for m in t["team"]], [("Повар", "new"), ("Админ", "new")])
        for uid in (BARISTA, COOK, ADMIN):
            got = self.mails(uid, "создана")
            self.assertEqual(len(got), 1, uid)
            self.assertIn("Соисполнители:", got[0].text)                # новую задачу узнают целиком
            self.assertEqual([b.web_app.url for b in self.buttons(got[0])], [TASK_WEB_APP_URL.format(t["id"])])
        self.assertEqual(self.mails(MANAGER, "создана"), [])
        card = [s for s in self.sent_to(GROUP) if "Разобрать склад" in s][0]
        self.assertIn("Соисполнители:", card)
        self.assertIn("⏳", card)
        code, _ = await self.call(MANAGER, "api/tasks", {
            "text": "x", "executor_id": BARISTA, "co_ids": [COOK, ADMIN, MANAGER], "due_at": self.due()})
        self.assertEqual(code, 409)                                      # третий (и автор) — нельзя
        code, _ = await self.call(MANAGER, "api/tasks", {
            "text": "x", "executor_id": BARISTA, "co_ids": "5", "due_at": self.due()})
        self.assertEqual(code, 400)

    async def test_member_actions_and_compact_notifications(self):
        t = await self.team_task()
        tid = t["id"]
        code, out = await self.call(COOK, f"api/tasks/{tid}")
        self.assertEqual(code, 200)                                      # личная, но он в команде
        self.assertEqual(out["can"], ["co_accept", "comment"])
        code, out = await self.call(COOK, f"api/tasks/{tid}/co_accept", {})
        self.assertEqual((code, out["team"][0]["state"]), (200, "accepted"))
        self.assertIn("co_done", out["can"])
        before = len(self.tg.sent)
        code, out = await self.call(COOK, f"api/tasks/{tid}/co_done", {"text": "Полки разобрал"})
        self.assertEqual((code, out["team"][0]["state"]), (200, "done"))
        self.assertEqual(len(self.tg.sent) - before, 3)                  # автору, ответственному, второму соисполнителю
        for uid in (MANAGER, BARISTA, ADMIN):
            got = self.mails(uid, "своя часть готова")[-1]
            self.assertIn("Полки разобрал", got.text)
            self.assertNotIn("Срок:", got.text)                          # две строки, без повтора карточки
            self.assertEqual([b.web_app.url for b in self.buttons(got)], [TASK_WEB_APP_URL.format(tid)])
        self.assertEqual(self.mails(COOK, "своя часть готова"), [])      # о своём действии не уведомляют

    async def test_comment_notifies_team_not_author(self):
        t = await self.team_task()
        tid = t["id"]
        code, _ = await self.call(COOK, f"api/tasks/{tid}/comment", {"text": "Нужен ключ от склада"})
        self.assertEqual(code, 200)
        for uid in (MANAGER, BARISTA, ADMIN):
            got = self.mails(uid, "Нужен ключ от склада")
            self.assertEqual(len(got), 1, uid)
            self.assertNotIn("Срок:", got[0].text)
            self.assertIn("комментарий — Повар", got[0].text)
        self.assertEqual(self.mails(COOK, "Нужен ключ от склада"), [])
        code, _ = await self.call(MANAGER, f"api/tasks/{tid}/comment", {"text": "x" * 1000})
        long = self.mails(COOK, "x" * 50)[-1].text
        self.assertLess(len(long), 500)                                  # длинное сокращено, целиком — в ленте

    async def test_plain_task_comment_notifies_both(self):
        t = await self.new_task(public=False)
        await self.call(BARISTA, f"api/tasks/{t['id']}/comment", {"text": "Вопрос по витрине"})
        self.assertEqual(len(self.mails(MANAGER, "Вопрос по витрине")), 1)
        self.assertEqual(self.mails(BARISTA, "Вопрос по витрине"), [])

    async def test_team_change_and_reassign_notifications(self):
        t = await self.new_task(public=False)
        tid = t["id"]
        code, out = await self.call(BARISTA, f"api/tasks/{tid}/team", {"ids": [COOK]})
        self.assertEqual(code, 409)                                      # состав — автор и директор
        code, out = await self.call(MANAGER, f"api/tasks/{tid}/team", {"ids": [COOK]})
        self.assertEqual((code, [m["name"] for m in out["team"]]), (200, ["Повар"]))
        self.assertIn("Соисполнители:", self.mails(COOK, "состав команды")[0].text)  # позвали — карточка целиком
        self.assertNotIn("Соисполнители:", self.mails(BARISTA, "состав команды")[0].text)
        code, out = await self.call(MANAGER, f"api/tasks/{tid}/team", {"ids": []})
        self.assertEqual(code, 200)
        self.assertEqual(len(self.mails(COOK, "состав команды")), 1)     # убранному — не head, а нейтральная строка
        self.assertEqual(len(self.mails(COOK, "убрали из команды")), 1)
        code, _ = await self.call(MANAGER, f"api/tasks/{tid}/team", {"ids": []})
        self.assertEqual(code, 409)
        await self.call(MANAGER, f"api/tasks/{tid}/team", {"ids": [COOK]})
        code, out = await self.call(MANAGER, f"api/tasks/{tid}/reassign", {"executor_id": COOK, "keep": True})
        self.assertEqual((code, out["executor"], [m["name"] for m in out["team"]]), (200, "Повар", ["Бариста"]))

    async def test_parallel_co_done_notifications_keep_own_notes(self):
        """Дефект 3: пока карточка обновляется, второй участник отмечает свою часть —
        у каждого уведомления остаётся пояснение своего события."""
        c = self.conn
        user = lambda uid: service.get_user(c, uid)
        t = service.create_task(c, user(MANAGER), user(BARISTA), "Параллельная работа", now() + timedelta(days=1),
                                public=True, source="private", co_executors=[user(COOK), user(ADMIN)])
        for uid in (COOK, ADMIN):
            service.co_accept(c, user(uid), t["id"])

        def pairs(uid):
            """(кто отметил, пояснение) по уведомлениям uid."""
            return sorted(("Повар" if "— Повар" in m.text else "Админ", m.text.split("\n", 1)[1])
                          for m in self.mails(uid, "своя часть готова"))

        want = [("Админ", "Админ: касса готова"), ("Повар", "Повар: полки разобраны")]

        # 3а. Второе событие записано, пока первое уведомление ждёт Telegram.
        waiting, resume = asyncio.Event(), asyncio.Event()
        calls = 0

        async def slow_card(*args):
            nonlocal calls
            calls += 1
            if calls == 1:
                waiting.set()
                await resume.wait()

        with patch.object(common, "refresh_card", slow_card):
            first = service.co_done(c, user(COOK), t["id"], "Повар: полки разобраны")
            pending = asyncio.create_task(common.after_change(self.ctx, first, user(COOK), "co_done"))
            await waiting.wait()
            second = service.co_done(c, user(ADMIN), t["id"], "Админ: касса готова")
            await common.after_change(self.ctx, second, user(ADMIN), "co_done")
            resume.set()
            await pending
        for uid in (MANAGER, BARISTA):
            self.assertEqual(pairs(uid), want, uid)
        self.assertEqual(pairs(COOK), [("Админ", "Админ: касса готова")])   # о своём не уведомляют
        self.assertEqual(pairs(ADMIN), [("Повар", "Повар: полки разобраны")])

        # 3б. Оба события уже записаны, уведомления идут одновременно и обгоняют друг друга.
        for uid in (COOK, ADMIN):
            service.co_undo(c, user(uid), t["id"])
        before = len(self.tg.calls)
        first = service.co_done(c, user(COOK), t["id"], "Повар: вторая партия")
        second = service.co_done(c, user(ADMIN), t["id"], "Админ: вторая касса")

        async def jittery_card(*args):
            await asyncio.sleep(0)
            await asyncio.sleep(0)

        with patch.object(common, "refresh_card", jittery_card):
            await asyncio.gather(common.after_change(self.ctx, first, user(COOK), "co_done"),
                                 common.after_change(self.ctx, second, user(ADMIN), "co_done"))
        got = sorted(m.text.split("\n", 1)[1] for m in self.tg.calls[before:]
                     if type(m).__name__ == "SendMessage" and m.chat_id == MANAGER and "своя часть готова" in m.text)
        self.assertEqual(got, ["Админ: вторая касса", "Повар: вторая партия"])

    async def test_lost_access_gets_neutral_line(self):
        """Дефект 4: у убранного из личной задачи и у прежнего ответственного нет доступа —
        им уходит нейтральная строка без текста задачи, пояснения, состава и ссылки."""
        t = await self.team_task(public=False, co=(COOK,))
        tid = t["id"]
        secret = ("Разобрать склад", "убраны", "добавлены", "Повар →", "→", "startapp")

        def assert_neutral(uid, needle):
            got = self.mails(uid, needle)
            self.assertEqual(len(got), 1, (uid, needle))
            self.assertIn(f"#{tid}", got[0].text)
            for word in secret:
                self.assertNotIn(word, got[0].text, word)
            self.assertEqual(self.buttons(got[0]), [])              # ни ссылки, ни кнопок
            self.assertIsNone(getattr(got[0], "reply_markup", None))

        # Исключение из команды: ADMIN вместо COOK.
        code, _ = await self.call(MANAGER, f"api/tasks/{tid}/team", {"ids": [ADMIN]})
        self.assertEqual(code, 200)
        assert_neutral(COOK, "убрали из команды")
        self.assertEqual(self.mails(COOK, "изменён состав команды"), [])   # прежнего head нет
        self.assertEqual(len(self.mails(BARISTA, "изменён состав команды")), 1)  # остальным — обычное
        self.assertEqual([b.web_app.url for b in self.buttons(self.mails(BARISTA, "изменён состав команды")[0])],
                         [TASK_WEB_APP_URL.format(tid)])

        # Смена ответственного: Бариста — не автор и не в команде, личная задача уходит от него.
        code, _ = await self.call(MANAGER, f"api/tasks/{tid}/reassign", {"executor_id": COOK})
        self.assertEqual(code, 200)
        assert_neutral(BARISTA, "передали другому исполнителю")
        self.assertEqual(self.mails(BARISTA, "сменён исполнитель"), [])
        self.assertIn("Разобрать склад", self.mails(COOK, "сменён исполнитель")[0].text)  # новому — карточка

        # Прежний остаётся соисполнителем — доступ есть, уведомление обычное, со ссылкой.
        code, _ = await self.call(MANAGER, f"api/tasks/{tid}/reassign", {"executor_id": BARISTA, "keep": True})
        self.assertEqual(code, 200)
        kept = self.mails(COOK, "сменён исполнитель")[-1]
        self.assertEqual([b.web_app.url for b in self.buttons(kept)], [TASK_WEB_APP_URL.format(tid)])

    async def test_removed_from_public_task_still_gets_link(self):
        """Публичную задачу убранный по-прежнему видит — обычное короткое уведомление со ссылкой."""
        t = await self.team_task(public=True, co=(COOK,))
        code, _ = await self.call(MANAGER, f"api/tasks/{t['id']}/team", {"ids": []})
        self.assertEqual(code, 200)
        got = self.mails(COOK, "изменён состав команды")[-1]
        self.assertIn("убраны: Повар", got.text)
        self.assertEqual([b.web_app.url for b in self.buttons(got)], [TASK_WEB_APP_URL.format(t["id"])])

    async def test_executor_cannot_call_manager_into_team(self):
        """Исполнитель зовёт только исполнителей — как и ставит задачи."""
        code, _ = await self.call(COOK, "api/tasks", {
            "text": "x", "executor_id": BARISTA, "co_ids": [ADMIN], "due_at": self.due()})
        self.assertEqual(code, 409)

    async def test_member_rejects_and_loses_access(self):
        c = self.conn
        a = service.create_task(c, service.get_user(c, MANAGER), service.get_user(c, BARISTA), "Поставка",
                                now() + timedelta(days=1), public=False, source="private")
        service.set_team(c, service.get_user(c, MANAGER), a["id"], [COOK])
        with c:
            c.execute("UPDATE task_members SET horizontal = 1")          # как будто позвал коллега
        code, out = await self.call(COOK, f"api/tasks/{a['id']}/co_reject", {"text": "Не успею"})
        self.assertEqual((code, out), (200, {"id": a["id"], "left": True}))
        self.assertEqual(len(self.mails(MANAGER, "Не успею")), 1)
        self.assertEqual(len(self.mails(BARISTA, "Не успею")), 1)
        code, _ = await self.call(COOK, f"api/tasks/{a['id']}")
        self.assertEqual(code, 404)

    async def test_executor_filter_in_list(self):
        t = await self.team_task(public=True)
        code, rows = await self.call(MANAGER, f"api/tasks?executor={COOK}&status=open")
        self.assertEqual([r["id"] for r in rows], [t["id"]])
        self.assertEqual([m["name"] for m in rows[0]["team"]], ["Повар", "Админ"])


class TeamReminders(WebBase):
    async def team(self):
        c = self.conn
        t = service.create_task(c, service.get_user(c, MANAGER), service.get_user(c, BARISTA), "Разобрать склад",
                                now() + timedelta(days=1), public=True, source="private",
                                co_executors=[service.get_user(c, COOK)])
        return t

    async def test_due_reached_goes_to_members_who_are_not_done(self):
        t = await self.team()
        service.co_accept(self.conn, service.get_user(self.conn, COOK), t["id"])
        with self.conn:
            self.conn.execute("UPDATE tasks SET due_at = ? WHERE id = ?", (to_db(now() - timedelta(minutes=1)), t["id"]))
        await reminders.due_reached(self.ctx)
        for uid in (BARISTA, MANAGER, COOK):
            self.assertEqual(len([m for m in self.calls_to(uid, "SendMessage") if "Срок наступил" in m.text]), 1, uid)
        t = await self.team()
        service.co_accept(self.conn, service.get_user(self.conn, COOK), t["id"])
        service.co_done(self.conn, service.get_user(self.conn, COOK), t["id"], None)
        with self.conn:
            self.conn.execute("UPDATE tasks SET due_at = ? WHERE id = ?", (to_db(now() - timedelta(minutes=1)), t["id"]))
        await reminders.due_reached(self.ctx)
        self.assertEqual(len([m for m in self.calls_to(COOK, "SendMessage") if "Срок наступил" in m.text]), 1)  # новому — нет

    async def test_nag_member_until_accepts(self):
        t = await self.team()
        with self.conn:
            self.conn.execute("UPDATE task_members SET next_nag_at = ?", (to_db(now() - timedelta(minutes=1)),))
        await reminders.nag_members(self.ctx)
        await reminders.nag_members(self.ctx)                            # повтор в тот же миг — не дублирует
        got = [m for m in self.calls_to(COOK, "SendMessage") if "подтвердите участие" in m.text]
        self.assertEqual(len(got), 1)
        self.assertEqual([b.web_app.url for b in self.buttons(got[0])], [TASK_WEB_APP_URL.format(t["id"])])
        service.co_accept(self.conn, service.get_user(self.conn, COOK), t["id"])
        with self.conn:
            self.conn.execute("UPDATE task_members SET next_nag_at = ?", (to_db(now() - timedelta(minutes=1)),))
        await reminders.nag_members(self.ctx)
        self.assertEqual(len([m for m in self.calls_to(COOK, "SendMessage") if "подтвердите участие" in m.text]), 1)

    async def test_digest_has_cosigner_block(self):
        t = await self.team()
        local = now().astimezone(settings.tz(self.conn)).replace(hour=7, minute=1)
        await reminders.digest(self.ctx, local)
        digest = [s for s in self.sent_to(COOK) if "Доброе утро" in s]
        self.assertEqual(len(digest), 1)
        self.assertIn("Вы соисполнитель", digest[0])
        self.assertIn("ждёт вашего принятия", digest[0])
        self.assertIn(f'#{t["id"]}', digest[0])
        main = [s for s in self.sent_to(BARISTA) if "Доброе утро" in s][0]
        self.assertNotIn("Вы соисполнитель", main)


if __name__ == "__main__":
    unittest.main()
