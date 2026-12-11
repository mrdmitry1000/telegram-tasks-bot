"""Текст из лички → кнопки «Задача» / «Список» → форма Mini App с этим текстом (03.11.2026).

Чат по-прежнему ничего не создаёт: создаёт форма, и заготовка после этого исчезает."""

import unittest
from datetime import timedelta
from urllib.parse import parse_qs, urlparse

from app import inbox, service
from app.bot.legacy import ASK, MOVED
from app.timeutil import now, to_db

from .test_bot import BARISTA, COOK, MANAGER
from .test_web import WebBase


class Parse(unittest.TestCase):
    def test_as_list(self):
        self.assertEqual(inbox.as_list("Закупка:\n- молоко 6 л\n\n• сахар\n2) сиропы\n☐ стаканы"),
                         {"title": "Закупка", "items": ["молоко 6 л", "сахар", "сиропы", "стаканы"]})
        self.assertEqual(inbox.as_list("молоко\nсахар"), {"title": "", "items": ["молоко", "сахар"]})
        self.assertEqual(inbox.as_list("Позвонить мастеру:"), {"title": "", "items": ["Позвонить мастеру:"]})
        self.assertEqual(inbox.as_list("10 кг кофе\n-5 чашек"), {"title": "", "items": ["10 кг кофе", "5 чашек"]})


class InboxFlow(WebBase):

    def offer(self, uid):
        """Последний ответ бота в личке и (задача, список) — ?inbox=&as= из кнопок."""
        m = self.calls_to(uid, "SendMessage")[-1]
        urls = [urlparse(b.web_app.url) for b in self.buttons(m)]
        return m, [parse_qs(u.query) for u in urls]

    async def test_forward_offers_task_or_list_and_creates_nothing(self):
        before = self.counts()
        await self.say(MANAGER, "Купить:\n- молоко\n- сахар", forwarded=True)
        m, (task_q, list_q) = self.offer(MANAGER)
        self.assertEqual(m.text, ASK)
        self.assertIsNotNone(m.reply_parameters or m.reply_to_message_id)  # ответ на само сообщение
        self.assertEqual((task_q["as"], list_q["as"]), (["task"], ["list"]))
        self.assertEqual(task_q["inbox"], list_q["inbox"])
        self.assertEqual(self.counts(), before)  # чат ничего не создал

        iid = int(task_q["inbox"][0])
        code, d = await self.call(MANAGER, f"api/inbox/{iid}")
        self.assertEqual(code, 200, d)
        self.assertEqual(d["note"], "Переслано от Повар")
        self.assertEqual(d["list"], {"title": "Купить", "items": ["молоко", "сахар"]})
        code, _ = await self.call(BARISTA, f"api/inbox/{iid}")
        self.assertEqual(code, 404)  # чужая заготовка не видна

        code, t = await self.call(MANAGER, "api/tasks", {
            "text": d["text"], "executor_id": BARISTA, "due_at": self.due(), "public": False, "inbox_id": iid})
        self.assertEqual(code, 200, t)
        stored = service.get_task(self.conn, t["id"])
        self.assertEqual((stored["source"], stored["source_note"]), ("forward", "Переслано от Повар"))
        code, _ = await self.call(MANAGER, f"api/inbox/{iid}")
        self.assertEqual(code, 404)  # использована — повторный тап откроет пустую форму
        code, t2 = await self.call(MANAGER, "api/tasks", {
            "text": "ещё раз", "executor_id": BARISTA, "due_at": self.due(), "public": False, "inbox_id": iid})
        self.assertEqual(code, 200, t2)  # исчезнувшая заготовка создание не ломает
        self.assertEqual(service.get_task(self.conn, t2["id"])["source"], "private")

    async def test_own_text_to_checklist(self):
        await self.say(COOK, "молоко\nсахар")
        _, (task_q, _) = self.offer(COOK)
        iid = int(task_q["inbox"][0])
        code, d = await self.call(COOK, f"api/inbox/{iid}")
        self.assertIsNone(d["note"])
        code, c = await self.call(COOK, "api/checklists", {
            "title": "Закупка", "items": d["list"]["items"], "public": False, "inbox_id": iid})
        self.assertEqual(code, 200, c)
        self.assertEqual([i["text"] for i in c["items"]], ["молоко", "сахар"])
        code, _ = await self.call(COOK, f"api/inbox/{iid}")
        self.assertEqual(code, 404)

    async def test_photo_caption_and_no_text(self):
        await self.say(COOK, "Сломана ручка", photo=True)
        self.assertEqual(self.sent_to(COOK)[-1], ASK)
        await self.say(COOK, "", photo=True)  # фото без подписи — делать нечего
        self.assertEqual(self.sent_to(COOK)[-1], MOVED)

    async def test_expire(self):
        await self.say(COOK, "Позвонить мастеру")
        _, (task_q, _) = self.offer(COOK)
        iid = int(task_q["inbox"][0])
        with self.conn:
            self.conn.execute("UPDATE inbox SET created_at = ?", (to_db(now() - timedelta(days=8)),))
        code, _ = await self.call(COOK, f"api/inbox/{iid}")
        self.assertEqual(code, 404)
        inbox.expire(self.conn)
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM inbox").fetchone()[0], 0)


if __name__ == "__main__":
    unittest.main()
