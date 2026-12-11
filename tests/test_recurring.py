"""Расписания через HTTP, календарный цикл, доставка через тестовый Telegram."""

from datetime import datetime, timedelta

from app import db, recurring, reminders, service
from .test_web import WebBase
from .test_bot import ADMIN, BARISTA, COOK, MANAGER


class Recurring(WebBase):
    async def schedule(self, due, **overrides):
        data = {"text": "Оплатить интернет", "executor_id": BARISTA, "due_at": due,
                "repeat": {"frequency": "monthly", "lead_days": 1}}
        code, result = await self.call(MANAGER, "api/tasks", data | overrides)
        self.assertEqual(code, 200, result)
        return result["schedule"]

    async def test_month_end_restart_and_independent_reports(self):
        due = datetime(2032, 1, 31, 18, tzinfo=self.ctx.tz())
        s = await self.schedule(recurring.stamp(due))
        c = self.conn
        reminders.issue_recurring(c, due - timedelta(days=1, minutes=1))
        self.assertEqual(c.execute("SELECT COUNT(*) FROM tasks").fetchone()[0], 0)
        reminders.issue_recurring(c, due - timedelta(days=1))
        first = c.execute("SELECT * FROM tasks").fetchone()["id"]
        # Новое соединение имитирует перезапуск после записи, до отправки.
        path = c.execute("PRAGMA database_list").fetchone()["file"]
        self.ctx.conn = db.connect(path)
        try:
            reminders.issue_recurring(self.ctx.conn, due)
            await reminders.send_recurring(self.ctx)
            await reminders.send_recurring(self.ctx)
        finally:
            self.ctx.conn.close()
            self.ctx.conn = c
        self.assertEqual(sum("по расписанию" in m for m in self.sent_to(BARISTA)), 1)
        await self.call(MANAGER, f"api/tasks/{first}/reschedule", {"due_at":"2032-02-02T18:00"})
        reminders.issue_recurring(c, due.replace(month=2, day=28))
        self.assertEqual(recurring.get(c, s["id"])["next_local"], "2032-03-31T18:00")
        second = c.execute("SELECT MAX(id) FROM tasks").fetchone()[0]
        self.assertNotEqual(first, second)
        self.assertEqual(service.get_task(c, first)["status"], "new")
        await self.call(BARISTA, f"api/tasks/{first}/accept", {})
        self.assertEqual((await self.call(BARISTA, f"api/tasks/{first}/done", {}))[0], 409)
        self.assertEqual((await self.call(BARISTA, f"api/tasks/{first}/done", {"text":"Квитанция за январь"}))[0], 200)
        self.assertIsNone(service.get_task(c, second)["resolution"])
        self.assertEqual(service.get_task(c, second)["status"], "new")

    async def test_manage_stop_and_visibility(self):
        s = await self.schedule("2032-01-08T18:00", executor_id=MANAGER)
        path = f"api/schedules/{s['id']}"
        for uid in (ADMIN, COOK):
            self.assertEqual((await self.call(uid, "api/schedules"))[1], [])
            self.assertEqual((await self.call(uid, path, {"stop":True, "revision":1}))[0], 404)
        edit = {"frequency":"weekly", "due_at":"2032-01-09T12:00", "lead_days":0, "revision":1}
        self.assertEqual((await self.call(MANAGER, path, edit))[0], 200)
        self.assertEqual((await self.call(MANAGER, path, edit))[0], 409)
        local = datetime(2032, 1, 9, 8, tzinfo=self.ctx.tz())
        reminders.issue_recurring(self.conn, local)
        await reminders.send_recurring(self.ctx)
        self.assertTrue(any("по расписанию" in m for m in self.sent_to(MANAGER)))
        series = (await self.call(MANAGER, "api/schedules"))[1][0]
        self.assertEqual(series["next_local"], "2032-01-16T12:00")
        self.assertEqual((await self.call(MANAGER, path, {"stop":True, "revision":series["revision"]}))[0], 200)
        reminders.issue_recurring(self.conn, local + timedelta(days=20))
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM tasks").fetchone()[0], 1)

    async def test_daily_team_and_partial_delivery(self):
        due = datetime(2032, 5, 6, 9, tzinfo=self.ctx.tz())
        s = await self.schedule(recurring.stamp(due), co_ids=[COOK], public=True,
                                repeat={"frequency": "daily", "lead_days": 0})
        reminders.issue_recurring(self.conn, due)
        self.tg.fail_for[COOK] = 1
        await reminders.send_recurring(self.ctx)
        self.assertEqual([r["recipient"] for r in self.conn.execute("SELECT recipient FROM occurrence_notices")],
                         [COOK])
        await reminders.send_recurring(self.ctx)
        self.assertEqual(sum("по расписанию" in m for m in self.sent_to(BARISTA)), 1)
        self.assertEqual(sum("по расписанию" in m for m in self.sent_to(COOK)), 1)
        self.assertEqual(recurring.get(self.conn, s["id"])["next_local"], "2032-05-07T09:00")
        self.assertEqual(self.conn.execute("SELECT state FROM task_members").fetchone()[0], "new")

    async def test_departing_author_keeps_schedule_and_existing_task(self):
        due = datetime(2032, 1, 8, 18, tzinfo=self.ctx.tz())
        schedule = await self.schedule(recurring.stamp(due), co_ids=[COOK])
        first = recurring.issue(self.conn, schedule["id"], due)
        await self.press(ADMIN, f"usr:{MANAGER}:off")
        self.assertEqual(service.get_user(self.conn, MANAGER)["state"], "disabled")
        second = recurring.issue(self.conn, schedule["id"], due.replace(month=2))
        for tid in (first["id"], second["id"]):
            t = service.get_task(self.conn, tid)
            self.assertEqual((t["author_id"], t["executor_id"]), (MANAGER, BARISTA))
            self.assertEqual([m["user_id"] for m in t["members"]], [COOK])
        await reminders.send_recurring(self.ctx)
        self.assertFalse(any("по расписанию" in m for m in self.sent_to(MANAGER)))
        self.assertEqual((await self.call(MANAGER, "api/schedules"))[0], 403)
        self.assertEqual((await self.call(ADMIN, "api/schedules"))[1][0]["id"], schedule["id"])
        await self.call(BARISTA, f"api/tasks/{second['id']}/accept", {})
        self.assertEqual((await self.call(BARISTA, f"api/tasks/{second['id']}/done", {"text": "Оплачено"}))[0], 200)

    async def test_self_schedule_alone_requires_successor(self):
        due = datetime(2032, 1, 8, 18, tzinfo=self.ctx.tz())
        code, result = await self.call(BARISTA, "api/tasks", {
            "text": "Оплата", "executor_id": BARISTA, "due_at": recurring.stamp(due),
            "repeat": {"frequency": "monthly", "lead_days": 1}})
        self.assertEqual(code, 200)
        sid = result["schedule"]["id"]
        await self.press(ADMIN, f"usr:{BARISTA}:off")
        self.assertEqual(service.get_user(self.conn, BARISTA)["state"], "active")
        await self.press(ADMIN, f"usr:{BARISTA}:off:{MANAGER}")
        task = recurring.issue(self.conn, sid, due)
        self.assertEqual((task["author_id"], task["executor_id"], task["status"]), (BARISTA, MANAGER, "new"))

    async def test_transfer_to_admin_member_and_preserve_closed(self):
        due = datetime(2032, 1, 8, 18, tzinfo=self.ctx.tz())
        service.set_admin(self.conn, service.get_user(self.conn, ADMIN), COOK, True)
        s = await self.schedule(recurring.stamp(due), co_ids=[COOK])
        closed = recurring.issue(self.conn, s["id"], due)
        await self.call(BARISTA, f"api/tasks/{closed['id']}/accept", {})
        await self.call(BARISTA, f"api/tasks/{closed['id']}/done", {"text": "За январь"})
        active = recurring.issue(self.conn, s["id"], due.replace(month=2))
        await self.press(ADMIN, f"usr:{BARISTA}:off:{COOK}")
        future = recurring.issue(self.conn, s["id"], due.replace(month=3))
        for tid in (active["id"], future["id"]):
            t = service.get_task(self.conn, tid)
            self.assertEqual((t["executor_id"], t["members"]), (COOK, []))
        t = service.get_task(self.conn, closed["id"])
        self.assertEqual((t["executor_id"], t["resolution"]), (BARISTA, "За январь"))
