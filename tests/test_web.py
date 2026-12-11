"""Mini App на запись: настоящий HTTP-сервер на случайном порту, Telegram подменён."""

import asyncio
import hashlib
import hmac
import json
import socket
import time
import urllib.error
import urllib.request
from datetime import timedelta
from urllib.parse import quote, urlencode

import uvicorn

from app import service, settings, web
from app.timeutil import fmt, now

from .test_bot import ADMIN, BARISTA, COOK, GROUP, LINK, MANAGER, TASK_WEB_APP_URL, Base

TOKEN = "1:T"  # тот же, что у бота в Base


def init_data(uid: int) -> str:
    fields = {"auth_date": str(int(time.time())), "user": json.dumps({"id": uid, "first_name": "x"})}
    check = "\n".join(f"{k}={v}" for k, v in sorted(fields.items()))
    secret = hmac.new(b"WebAppData", TOKEN.encode(), hashlib.sha256).digest()
    fields["hash"] = hmac.new(secret, check.encode(), hashlib.sha256).hexdigest()
    return urlencode(fields)


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class WebBase(Base):
    """Base + живой HTTP-сервер Mini App; тестов здесь нет."""

    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.port = free_port()
        self.server = uvicorn.Server(uvicorn.Config(web.create_app(self.ctx), host="127.0.0.1",
                                                   port=self.port, log_level="warning"))
        self.serving = asyncio.create_task(self.server.serve())
        while not self.server.started:
            await asyncio.sleep(0.01)

    async def asyncTearDown(self):
        self.server.should_exit = True
        await self.serving
        await super().asyncTearDown()

    async def call(self, uid, path, payload=None, raw=None, headers=None):
        """(код, ответ). Сервер живёт в этом же event loop — urllib уводим в поток."""
        def go():
            data = raw if raw is not None else (json.dumps(payload).encode() if payload is not None else None)
            req = urllib.request.Request(f"http://127.0.0.1:{self.port}/{path}", data=data)
            req.add_header("Authorization", "tma " + init_data(uid))
            if payload is not None:
                req.add_header("Content-Type", "application/json")
            for k, v in (headers or {}).items():
                req.add_header(k, v)
            try:
                with urllib.request.urlopen(req) as r:
                    return r.status, json.loads(r.read())
            except urllib.error.HTTPError as e:
                return e.code, json.loads(e.read())
        return await asyncio.to_thread(go)

    def due(self, days=1, hhmm="10:00"):
        d = (now().astimezone(settings.tz(self.conn)) + timedelta(days=days)).date()
        return f"{d:%Y-%m-%d}T{hhmm}"

    async def new_task(self, public=True, executor=BARISTA, author=MANAGER):
        code, t = await self.call(author, "api/tasks", {
            "text": "Протереть витрину", "executor_id": executor, "due_at": self.due(), "public": public})
        self.assertEqual(code, 200, t)
        return t


class WebFlow(WebBase):
    async def test_create_notifies_and_posts_card(self):
        t = await self.new_task()
        self.assertEqual((t["status"], t["executor"]), ("new", "Бариста"))
        stored = service.get_task(self.conn, t["id"])["due_at"]  # в базе UTC
        self.assertTrue(fmt(stored, settings.tz(self.conn)).endswith("10:00"))  # по Тбилиси — как в форме
        self.assertTrue(any("Протереть витрину" in s for s in self.sent_to(GROUP)))
        note = [m for m in self.calls_to(BARISTA, "SendMessage") if "Протереть витрину" in m.text]
        self.assertEqual(len(note), 1)                                      # исполнителю — уведомление
        self.assertEqual([b.web_app.url for b in self.buttons(note[0])], [TASK_WEB_APP_URL.format(t["id"])])
        self.assertFalse(any("Протереть витрину" in s for s in self.sent_to(MANAGER)))  # автору — нет
        code, _ = await self.call(BARISTA, "api/tasks", {
            "text": "x", "executor_id": MANAGER, "due_at": self.due(), "public": False})
        self.assertEqual(code, 409)  # исполнитель не ставит постановщику
        code, _ = await self.call(MANAGER, "api/tasks", {
            "text": "x", "executor_id": BARISTA, "due_at": self.due(-1), "public": False})
        self.assertEqual(code, 409)  # срок в прошлом

    async def test_full_lifecycle_one_card_append_only(self):
        """Mini App — весь путь задачи. В группе — одна карточка, она правится на месте
        и без кнопок действий; в личках — только новые сообщения со ссылкой на задачу."""
        t = await self.new_task()
        tid = t["id"]
        link = LINK.format(tid)
        steps = [
            (BARISTA, "accept", {}),
            (BARISTA, "request_due", {"due_at": self.due(2, "12:00")}),
            (MANAGER, "answer_due", {"ok": True}),
            (MANAGER, "edit", {"text": "Протереть витрину и полки"}),
        ]
        for uid, action, body in steps:
            code, out = await self.call(uid, f"api/tasks/{tid}/{action}", body)
            self.assertEqual(code, 200, (action, out))
        code, part = await self.call(BARISTA, f"api/tasks/{tid}/files", raw=b"jpeg",
                                     headers={"Content-Type": "image/jpeg"})
        code, out = await self.call(BARISTA, f"api/tasks/{tid}/done", {"text": "Готово", "parts": [part["part_id"]]})
        self.assertEqual((code, out["status"]), (200, "done"))
        code, out = await self.call(MANAGER, f"api/tasks/{tid}/return", {"text": "Полки в пыли"})
        self.assertEqual((code, out["status"]), (200, "accepted"))
        code, out = await self.call(BARISTA, f"api/tasks/{tid}/done", {"text": "Протёр ещё раз"})
        self.assertEqual((code, out["status"]), (200, "done"))

        group = [m for m in self.calls_to(GROUP) if f"#{tid}" in (getattr(m, "text", None) or "")]
        posted = [m for m in group if type(m).__name__ == "SendMessage"]
        self.assertEqual(len(posted), 1)                                    # ровно одна карточка
        card = service.get_task(self.conn, tid)["card_message_id"]
        edits = [m for m in group if type(m).__name__ == "EditMessageText"]
        self.assertEqual({m.message_id for m in edits}, {card})            # дальше только правки её
        self.assertIn("Протереть витрину и полки", edits[-1].text)
        self.assertIn("Выполнена", edits[-1].text)
        for m in group:
            self.assertEqual([(b.url, b.callback_data) for b in self.buttons(m)], [(link, None)])

        self.assertEqual(self.private_rewrites(), [])                       # личное задним числом не правится
        for uid in (BARISTA, MANAGER):
            notes = [m for m in self.calls_to(uid, "SendMessage") if f"#{tid}" in m.text]
            self.assertGreaterEqual(len(notes), 3, uid)
            for m in notes:
                self.assertEqual([b.web_app.url for b in self.buttons(m)], [TASK_WEB_APP_URL.format(tid)])
        self.assertTrue(any(m == "SendPhoto" and c == MANAGER for m, c, _ in self.tg.sent))  # фото отчёта

    async def test_actions_and_rights(self):
        t = await self.new_task()
        tid = t["id"]
        self.assertEqual(t["can"], ["reschedule", "reassign", "team", "edit", "cancel", "visibility", "comment"])
        code, _ = await self.call(COOK, f"api/tasks/{tid}/accept", {})
        self.assertEqual(code, 409)
        code, t = await self.call(BARISTA, f"api/tasks/{tid}/accept", {})
        self.assertEqual((code, t["status"]), (200, "accepted"))
        self.assertIn("done", t["can"])
        code, _ = await self.call(BARISTA, f"api/tasks/{tid}/fail", {"text": " "})
        self.assertEqual(code, 409)
        code, _ = await self.call(BARISTA, f"api/tasks/{tid}/request_due", {"due_at": self.due(2, "12:00")})
        self.assertEqual(code, 200)
        code, t = await self.call(MANAGER, f"api/tasks/{tid}/answer_due", {"ok": True})
        self.assertEqual((code, t["requested_due_at"]), (200, None))
        code, t = await self.call(COOK, f"api/tasks/{tid}/comment", {"text": "помогу"})
        self.assertEqual((code, t["events"][-1]["note"]), (200, "помогу"))
        code, _ = await self.call(ADMIN, f"api/tasks/{tid}/nonsense", {})
        self.assertEqual(code, 404)
        code, t = await self.call(ADMIN, f"api/tasks/{tid}/reassign", {"executor_id": COOK})
        self.assertEqual((code, t["executor"], t["status"]), (200, "Повар", "new"))

    async def test_private_task_hidden(self):
        t = await self.new_task(public=False)
        code, _ = await self.call(COOK, f"api/tasks/{t['id']}")
        self.assertEqual(code, 404)
        code, _ = await self.call(COOK, f"api/tasks/{t['id']}/comment", {"text": "?"})
        self.assertEqual(code, 404)
        code, _ = await self.call(BARISTA, f"api/tasks/{t['id']}/accept", {})
        self.assertEqual(code, 200)
        self.assertFalse(any("Протереть витрину" in s for s in self.sent_to(GROUP)))  # в группу — никогда
        self.assertIsNone(service.get_task(self.conn, t["id"])["card_message_id"])
        note = [m for m in self.calls_to(BARISTA, "SendMessage") if "Протереть витрину" in m.text][-1]
        self.assertEqual([b.web_app.url for b in self.buttons(note)], [TASK_WEB_APP_URL.format(t["id"])])

    async def test_report_with_photo(self):
        t = await self.new_task()
        tid = t["id"]
        photo = {"Content-Type": "image/jpeg", "X-File-Name": quote("чек.jpg")}
        code, _ = await self.call(BARISTA, f"api/tasks/{tid}/files", raw=b"jpeg", headers=photo)
        self.assertEqual(code, 409)  # ещё не принята
        await self.call(BARISTA, f"api/tasks/{tid}/accept", {})
        code, _ = await self.call(COOK, f"api/tasks/{tid}/files", raw=b"jpeg", headers=photo)
        self.assertEqual(code, 409)  # не исполнитель
        code, part = await self.call(BARISTA, f"api/tasks/{tid}/files", raw=b"jpeg", headers=photo)
        self.assertEqual((code, part["kind"], part["name"]), (200, "photo", "чек.jpg"))
        code, _ = await self.call(BARISTA, f"api/tasks/{tid}/done", {"text": "", "parts": []})
        self.assertEqual(code, 409)  # без отчёта
        code, t = await self.call(BARISTA, f"api/tasks/{tid}/done", {"text": "Готово", "parts": [part["part_id"]]})
        self.assertEqual((code, t["status"], len(t["files"])), (200, "done", 1))
        self.assertTrue(any(m == "SendPhoto" and c == MANAGER for m, c, _ in self.tg.sent))  # фото — постановщику
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM report_parts").fetchone()[0], 0)
