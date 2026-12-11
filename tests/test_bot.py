"""Бот целиком, без Telegram: транспорт aiogram подменён, исходящие запросы копятся в списке.

С 18.10.2026 бот задач не меняет: здесь — регистрация, администрирование,
уведомления со ссылкой и то, что чат больше ничего не создаёт и не меняет."""

import asyncio
import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path

from aiogram import Bot
from aiogram.client.default import DefaultBotProperties
from aiogram.client.session.base import BaseSession
from aiogram.exceptions import TelegramBadRequest, TelegramForbiddenError, TelegramNetworkError
from aiogram.methods import (AnswerCallbackQuery, DeleteMessage, DeleteMyCommands, EditMessageText, GetFile,
                             GetMe, PinChatMessage, SetMyCommands, UnpinChatMessage)
from aiogram.methods import SendDocument, SendPhoto, SendVideo
from aiogram.types import (CallbackQuery, Chat, Document, File, MessageOriginUser, Message, MessageEntity, PhotoSize,
                           Update, User, Video)

from app import bot as bot_pkg
from app import db, reminders, service, settings
from app.__main__ import set_commands
from app.bot.common import Ctx, after_change
from app.bot.legacy import ASK, MOVED
from app.config import Config
from app.timeutil import now, to_db

GROUP = -1001
BOT = User(id=1, is_bot=True, first_name="Bot", username="test_bot")
ADMIN, BARISTA, MANAGER, COOK = 100, 200, 300, 400
DP = None  # один диспетчер на все тесты — см. app/bot/__init__.py
NAMES = {ADMIN: "Админ", BARISTA: "Бариста", MANAGER: "Управляющий", COOK: "Повар"}


def _tg_len(html_text):
    import html
    import re
    visible = html.unescape(re.sub(r"<[^>]+>", "", html_text))
    return len(visible.encode("utf-16-le")) // 2


def chat(cid):
    return Chat(id=cid, type="private" if cid > 0 else "supergroup")


class FakeTelegram(BaseSession):
    def __init__(self):
        super().__init__()
        self.sent = []      # (метод, chat_id, текст)
        self.alerts = []    # ответы на кнопки
        self.next_id = 1000
        self.fail_next = 0
        self.deleted = []   # (chat_id, message_id), что бот удалил
        self.kicked = set()  # группы, откуда бота удалили
        self.too_long_next = 0  # столько следующих отправок Telegram отклонит как «too long»
        self.fail_delete_next = 0  # столько следующих удалений упадут сетевой ошибкой
        self.refuse_delete = False  # удаление запрещено навсегда (старше 48 часов, нет прав)
        self.edits = []  # (chat_id, message_id, text, reply_markup) — что бот правил
        self.fail_for = {}  # chat_id → столько следующих отправок туда упадут сетевой ошибкой
        self.calls = []  # все доставленные запросы целиком — чтобы смотреть кнопки

    async def make_request(self, bot, method, timeout=None):
        if isinstance(method, GetMe):
            return BOT
        if isinstance(method, AnswerCallbackQuery):
            if method.text:
                self.alerts.append(method.text)
            return True
        if isinstance(method, GetFile):  # Mini App показывает фото отчёта; содержимое — stream_content
            return File(file_id=method.file_id, file_unique_id=method.file_id, file_path=f"f/{method.file_id}.jpg")
        if isinstance(method, (SetMyCommands, DeleteMyCommands)):
            self.calls.append(method)
            return True
        if isinstance(method, (PinChatMessage, UnpinChatMessage)) and method.chat_id not in self.kicked:
            self.calls.append(method)
            return True
        if getattr(method, "chat_id", None) in self.kicked:
            raise TelegramForbiddenError(method=method, message="bot was kicked from the group chat")
        if isinstance(method, DeleteMessage):
            if self.fail_delete_next:
                self.fail_delete_next -= 1
                raise TelegramNetworkError(method=method, message="тестовый сбой сети")
            if self.refuse_delete:
                raise TelegramBadRequest(method=method, message="Bad Request: message can't be deleted")
            self.deleted.append((method.chat_id, method.message_id))
            self.calls.append(method)
            return True
        if isinstance(method, EditMessageText):
            self.edits.append((method.chat_id, method.message_id, method.text, method.reply_markup))
        text_ = getattr(method, "text", None) or getattr(method, "caption", None)
        if text_ and self.too_long_next:
            self.too_long_next -= 1
            raise TelegramBadRequest(method=method, message="Bad Request: message is too long")
        if text_ and _tg_len(text_) > 4096:
            # Как настоящий Telegram: длину считает по видимому тексту в UTF-16.
            raise TelegramBadRequest(method=method, message="Bad Request: message is too long")
        target = getattr(method, "chat_id", None)
        if self.fail_for.get(target):
            self.fail_for[target] -= 1
            raise TelegramNetworkError(method=method, message="тестовый сбой сети")
        if self.fail_next:
            self.fail_next -= 1
            raise TelegramNetworkError(method=method, message="тестовый сбой сети")
        cid = getattr(method, "chat_id", None)
        text = getattr(method, "text", None) or getattr(method, "caption", None) or ""
        self.sent.append((type(method).__name__, cid, text))
        self.calls.append(method)
        self.next_id += 1
        media = {}
        fid = f"F{self.next_id}"
        if isinstance(method, SendPhoto):
            media["photo"] = [PhotoSize(file_id=fid, file_unique_id=fid, width=1, height=1)]
        elif isinstance(method, SendVideo):
            media["video"] = Video(file_id=fid, file_unique_id=fid, width=1, height=1, duration=1)
        elif isinstance(method, SendDocument):
            media["document"] = Document(file_id=fid, file_unique_id=fid)
        return Message(message_id=getattr(method, "message_id", None) or self.next_id,
                       date=datetime.now(), chat=chat(cid), from_user=BOT, text=text, **media)

    async def stream_content(self, *a, **k):
        yield b""

    async def close(self):
        pass


class Base(unittest.IsolatedAsyncioTestCase):
    """Справочник из четырёх человек и привязанная группа; тестов здесь нет."""

    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.conn = db.connect(str(Path(self.tmp.name) / "t.db"))
        self.tg = FakeTelegram()
        cfg = Config(token="1:T", db_path="", host="127.0.0.1", port=0, admin_id=ADMIN,
                     webapp_url="https://app.test/tasks/", webapp_name="tasks",
                     backup_dir=str(Path(self.tmp.name) / "backups"))
        self.bot = Bot("1:T", session=self.tg, default=DefaultBotProperties(parse_mode="HTML"))
        self.ctx = Ctx(conn=self.conn, bot=self.bot, cfg=cfg, bot_username="test_bot")
        global DP
        if DP is None:
            DP = bot_pkg.build(self.ctx)
        DP["ctx"] = self.ctx
        self.dp = DP
        self.n = 0
        await self.say(ADMIN, "/start")
        await self.press(ADMIN, f"reg:{ADMIN}:director")
        for uid, role in ((BARISTA, "executor"), (MANAGER, "setter"), (COOK, "executor")):
            await self.say(uid, "/start")
            await self.press(ADMIN, f"reg:{uid}:{role}")
        await self.say(ADMIN, "/bindgroup", cid=GROUP)
        self.setup_calls = len(self.tg.calls)  # дальше — только то, что делает тест

    async def asyncTearDown(self):
        self.conn.close()
        self.tmp.cleanup()

    def _id(self):
        self.n += 1
        return self.n

    async def say(self, uid, text, cid=None, photo=False, reply_to=None, forwarded=False):
        cid = cid or uid
        entities = None
        if text.startswith("/") and not photo:
            entities = [MessageEntity(type="bot_command", offset=0, length=len(text.split()[0]))]
        m = Message(
            message_id=self._id() + 5000, date=datetime.now(), chat=chat(cid),
            from_user=User(id=uid, is_bot=False, first_name=NAMES[uid]),
            text=None if photo else text, caption=text if photo else None, entities=entities,
            photo=[PhotoSize(file_id="PHOTO", file_unique_id="u", width=1, height=1)] if photo else None,
            reply_to_message=reply_to,
            forward_origin=MessageOriginUser(date=datetime.now(), sender_user=User(
                id=COOK, is_bot=False, first_name="Повар")) if forwarded else None,
        )
        await self.dp.feed_update(self.bot, Update(update_id=self._id(), message=m))

    async def press(self, uid, data, cid=None, message_id=1):
        cid = cid or uid
        msg = Message(message_id=message_id, date=datetime.now(), chat=chat(cid), from_user=BOT, text="x")
        cq = CallbackQuery(id=str(self._id()), from_user=User(id=uid, is_bot=False, first_name=NAMES[uid]),
                           chat_instance="c", message=msg, data=data)
        await self.dp.feed_update(self.bot, Update(update_id=self._id(), callback_query=cq))

    def sent_to(self, cid):
        return [text for _, c, text in self.tg.sent if c == cid]

    def calls_to(self, cid, *kinds):
        """Запросы в чат cid; kinds — имена методов (SendMessage, EditMessageText…)."""
        return [m for m in self.tg.calls if getattr(m, "chat_id", None) == cid
                and (not kinds or type(m).__name__ in kinds)]

    @staticmethod
    def buttons(method):
        markup = getattr(method, "reply_markup", None)
        return [b for row in getattr(markup, "inline_keyboard", None) or [] for b in row]

    def private_rewrites(self):
        """Правки и удаления в личках после подготовки (там — заявки администратору):
        уведомления только дописываются."""
        return [m for m in self.tg.calls[self.setup_calls:] if type(m).__name__ in
                ("EditMessageText", "EditMessageReplyMarkup", "DeleteMessage") and m.chat_id > 0]

    def counts(self):
        c = self.conn
        return {t: c.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0]
                for t in ("tasks", "events", "report_parts")}

    async def public_task(self, text="Купить молоко"):
        """Как из Mini App: управляющий ставит баристе публичную задачу на завтра."""
        c = self.conn
        t = service.create_task(c, service.get_user(c, MANAGER), service.get_user(c, BARISTA), text,
                                now() + timedelta(days=1), public=True, source="private")
        await after_change(self.ctx, t, service.get_user(c, MANAGER), "created")
        return service.get_task(c, t["id"])


LINK = "https://t.me/test_bot/tasks?startapp=task_{}"
TASK_WEB_APP_URL = "https://app.test/tasks/?task={}"


class BotFlow(Base):

    async def test_registration_and_help(self):
        roles = {u["id"]: (u["role"], u["state"]) for u in service.active_users(self.conn)}
        self.assertEqual(roles[ADMIN], ("director", "active"))
        self.assertEqual(roles[COOK], ("executor", "active"))
        self.assertEqual(settings.group_chat_id(self.conn), GROUP)
        self.assertIn("Доступ открыт", self.sent_to(COOK)[-1])
        for uid in (COOK, ADMIN):
            await self.say(uid, "/help")
            self.assertIn("Все действия с задачами — в приложении", self.sent_to(uid)[-1])
        self.assertIn("/staff", self.sent_to(ADMIN)[-1])
        self.assertNotIn("/staff", self.sent_to(COOK)[-1])
        self.assertNotIn("/task", self.sent_to(COOK)[-1])

    async def test_chat_creates_and_changes_nothing(self):
        """Прежние команды в личке — только подсказка; текст и пересылка — вопрос
        «задача или список» (tests/test_inbox.py), но тоже ничего не создают;
        в группе бот молчит; ответ под карточкой не попадает в журнал."""
        t = await self.public_task()
        before, sent_group = self.counts(), len(self.sent_to(GROUP))
        for text in ("/task Купить", "/tasks", "/find молоко", f"/t{t['id']}", "/cancel"):
            await self.say(MANAGER, text)
            self.assertEqual(self.sent_to(MANAGER)[-1], MOVED, text)
        app = self.buttons(self.calls_to(MANAGER, "SendMessage")[-1])
        self.assertEqual([b.web_app.url for b in app], ["https://app.test/tasks/"])
        await self.say(MANAGER, "Купить сиропы")
        await self.say(MANAGER, "Переслали задачу", forwarded=True)
        self.assertEqual(self.sent_to(MANAGER)[-1], ASK)
        card = Message(message_id=t["card_message_id"], date=datetime.now(), chat=chat(GROUP), from_user=BOT, text="c")
        await self.say(BARISTA, "Мастер придёт в 11", cid=GROUP, reply_to=card)
        await self.say(MANAGER, "/task Сломалась кофемашина", cid=GROUP)
        await self.say(MANAGER, "/cancel", cid=GROUP)
        self.assertEqual(self.counts(), before)
        self.assertEqual(len(self.sent_to(GROUP)), sent_group)
        self.assertEqual(service.get_task(self.conn, t["id"])["status"], "new")

    async def test_old_buttons_change_nothing(self):
        t = await self.public_task()
        tid, card = t["id"], t["card_message_id"]
        before = self.counts()
        tomorrow = (now().astimezone(settings.tz(self.conn)) + timedelta(days=1)).date()
        old = [(BARISTA, f"t:{tid}:acc"), (BARISTA, f"t:{tid}:rej"), (MANAGER, f"t:{tid}:cxl2"),
               (MANAGER, f"t:{tid}:vis"), (MANAGER, f"t:{tid}:as:{COOK}"), (MANAGER, f"t:{tid}:ed"),
               (MANAGER, f"p:r:{tid}:tm:{tomorrow:%Y%m%d}1500"), (BARISTA, f"rp:{tid}:ok"),
               (MANAGER, "d:1:ok"), (MANAGER, "f:0:open:0:1"), (MANAGER, "fx:open:0"), (MANAGER, "in:cancel")]
        for i, (uid, data) in enumerate(old):
            await self.press(uid, data, message_id=700 + i)
            self.assertEqual(self.tg.alerts[-1], MOVED, data)
            strip = self.calls_to(uid, "EditMessageReplyMarkup")[-1]
            self.assertEqual((strip.message_id, strip.reply_markup.inline_keyboard), (700 + i, []))
        await self.press(BARISTA, f"t:{tid}:acc", cid=GROUP, message_id=card)
        self.assertEqual(self.tg.alerts[-1], MOVED)
        redrawn = self.calls_to(GROUP, "EditMessageText")[-1]              # карточка — к нынешнему виду
        self.assertEqual(redrawn.message_id, card)
        self.assertEqual([b.url for b in self.buttons(redrawn)], [LINK.format(tid)])
        self.assertEqual(self.counts(), before)
        t = service.get_task(self.conn, tid)
        self.assertEqual((t["status"], t["public"], t["executor_id"], t["text"]), ("new", 1, BARISTA, "Купить молоко"))

    async def test_notification_and_card_link_to_task(self):
        t = await self.public_task()
        cards = [m for m in self.calls_to(GROUP, "SendMessage") if f"#{t['id']}" in m.text]
        self.assertEqual(len(cards), 1)
        self.assertEqual([(b.url, b.callback_data) for b in self.buttons(cards[0])], [(LINK.format(t["id"]), None)])
        note = self.calls_to(BARISTA, "SendMessage")[-1]
        self.assertIn("Купить молоко", note.text)
        self.assertEqual([b.web_app.url for b in self.buttons(note)], [TASK_WEB_APP_URL.format(t["id"])])
        await self.say(BARISTA, f"/start t{t['id']}")                     # «Открыть в боте» со старых карточек
        self.assertEqual([b.web_app.url for b in self.buttons(self.calls_to(BARISTA, "SendMessage")[-1])],
                         [TASK_WEB_APP_URL.format(t["id"])])

    async def test_settings_by_reply(self):
        await self.press(BARISTA, "set:digest_time")
        self.assertEqual(self.tg.alerts[-1], "Это может только администратор.")
        await self.press(ADMIN, "set:digest_time")
        ask = self.calls_to(ADMIN, "SendMessage")[-1]
        self.assertTrue(ask.text.startswith("⚙️ Утренняя сводка, время:"))
        self.assertEqual(type(ask.reply_markup).__name__, "ForceReply")
        prompt = Message(message_id=9000, date=datetime.now(), chat=chat(ADMIN), from_user=BOT,
                         text="⚙️ Утренняя сводка, время: сейчас 07:00.")
        await self.say(ADMIN, "08:00")                                      # не ответом — не настройка
        self.assertEqual(settings.get(self.conn, "digest_time"), "07:00")
        await self.say(BARISTA, "08:00", reply_to=prompt)                   # не администратор
        self.assertEqual(settings.get(self.conn, "digest_time"), "07:00")
        await self.say(ADMIN, "8 утра", reply_to=prompt)
        self.assertIn("ЧЧ:ММ", self.sent_to(ADMIN)[-1])                     # спросили заново с причиной
        await self.say(ADMIN, "08:00", reply_to=prompt)
        self.assertEqual(settings.get(self.conn, "digest_time"), "08:00")
        self.assertIn("Сохранено", self.sent_to(ADMIN)[-1])

    async def test_commands_list(self):
        await set_commands(self.bot)
        cmds = [m for m in self.tg.calls if isinstance(m, (SetMyCommands, DeleteMyCommands))]
        self.assertEqual([c.command for c in cmds[0].commands], ["app"])   # в группе — ни /task, ни /cancel
        self.assertEqual([c.command for c in cmds[1].commands], ["help"])

    async def test_app_command_in_group(self):
        from app.bot import staff

        self.addCleanup(setattr, staff, "APP_REPLY_TTL", staff.APP_REPLY_TTL)
        staff.APP_REPLY_TTL = 0
        before = self.counts()
        await self.say(COOK, "/app@test_bot", cid=GROUP)
        command = self.n - 1 + 5000                                         # id сообщения в заглушке (см. say)
        self.assertIn((GROUP, command), self.tg.deleted)                    # команду — сразу
        reply = self.calls_to(GROUP, "SendMessage")[-1]
        self.assertEqual([b.url for b in self.buttons(reply)], ["https://t.me/test_bot/tasks"])
        for _ in range(3):
            await asyncio.sleep(0)
        self.assertIn((GROUP, self.tg.next_id), self.tg.deleted)          # ответ — через APP_REPLY_TTL
        sent = len(self.tg.sent)
        await self.say(COOK, "/app", cid=-777)                              # не группа задач — молчит
        self.assertEqual(len(self.tg.sent), sent)
        self.assertEqual(self.counts(), before)

    async def test_app_pin(self):
        """Закреп со ссылкой на приложение: /bindgroup в setUp его опубликовал,
        запуск не дублирует, повторный /bindgroup — заново, прежний убран."""
        from app.bot.common import ensure_app_pin

        pins = [m for m in self.tg.calls if isinstance(m, PinChatMessage)]
        self.assertEqual(len(pins), 1)
        self.assertTrue(pins[0].disable_notification)
        pin = next(m for m in self.calls_to(GROUP, "SendMessage") if "в приложении" in m.text)
        self.assertEqual([b.url for b in self.buttons(pin)], ["https://t.me/test_bot/tasks"])
        first = settings.get(self.conn, "app_pin")
        self.assertEqual(first, f"{GROUP}:{pins[0].message_id}")
        start = len(self.tg.calls)
        self.assertFalse(await ensure_app_pin(self.ctx))                   # при запуске — не дублирует
        self.assertEqual(self.tg.calls[start:], [])
        await self.say(ADMIN, "/bindgroup", cid=GROUP)
        unpinned = [m for m in self.tg.calls[start:] if isinstance(m, UnpinChatMessage)]
        self.assertEqual([m.message_id for m in unpinned], [pins[0].message_id])
        self.assertIn((GROUP, pins[0].message_id), self.tg.deleted)
        self.assertNotEqual(settings.get(self.conn, "app_pin"), first)
        self.assertEqual(len([m for m in self.tg.calls if isinstance(m, PinChatMessage)]), 2)

    async def test_own_pin_notice_removed(self):
        pinned = Message(message_id=57, date=datetime.now(), chat=chat(GROUP), from_user=BOT, text="📋")
        for uid, mid in ((BOT.id, 58), (MANAGER, 59)):                   # бот и человек закрепили
            m = Message(message_id=mid, date=datetime.now(), chat=chat(GROUP), pinned_message=pinned,
                        from_user=BOT if uid == BOT.id else User(id=uid, is_bot=False, first_name="У"))
            await self.dp.feed_update(self.bot, Update(update_id=self._id(), message=m))
        self.assertIn((GROUP, 58), self.tg.deleted)
        self.assertNotIn((GROUP, 59), self.tg.deleted)                    # чужой закреп не трогаем

    async def test_reminders_once_with_links(self):
        t = await self.public_task()
        with self.conn:
            self.conn.execute("UPDATE tasks SET next_nag_at = ?, due_at = ? WHERE id = ?",
                              (to_db(now() - timedelta(minutes=1)), to_db(now() - timedelta(minutes=1)), t["id"]))
        before = len(self.tg.sent)
        await reminders.nag_unaccepted(self.ctx)
        await reminders.due_reached(self.ctx)
        first = len(self.tg.sent) - before
        await reminders.nag_unaccepted(self.ctx)
        await reminders.due_reached(self.ctx)
        self.assertEqual(len(self.tg.sent) - before, first)  # повтор не дублирует
        for uid, head in ((BARISTA, "ждёт, когда вы её примете"), (BARISTA, "Срок наступил"),
                          (MANAGER, "Срок наступил")):
            got = [m for m in self.calls_to(uid, "SendMessage") if head in m.text]
            self.assertEqual(len(got), 1, (uid, head))
            self.assertEqual([b.web_app.url for b in self.buttons(got[0])], [TASK_WEB_APP_URL.format(t["id"])])
        self.assertIn("просрочена", self.calls_to(GROUP, "EditMessageText")[-1].text)

        local = now().astimezone(settings.tz(self.conn)).replace(hour=7, minute=1)
        await reminders.digest(self.ctx, local)
        await reminders.digest(self.ctx, local)
        digest = [s for s in self.sent_to(BARISTA) if "Доброе утро" in s]
        self.assertEqual(len(digest), 1)
        self.assertIn(f'<a href="{LINK.format(t["id"])}">#{t["id"]}</a>', digest[0])
        self.assertNotIn(f"/t{t['id']}", digest[0])                         # команды /tN больше нет
        await reminders.maybe_backup(self.ctx, local.replace(hour=4, minute=5))
        self.assertEqual(len(list(Path(self.ctx.cfg.backup_dir).glob("tasks-*.db"))), 1)
        self.assertEqual(self.private_rewrites(), [])

    async def test_digest_three_blocks(self):
        """Просрочено, сегодня, ближайшие N дней (03.11.2026); дальше горизонта — нет."""
        c, tz = self.conn, settings.tz(self.conn)
        manager, barista = service.get_user(c, MANAGER), service.get_user(c, BARISTA)
        local = now().astimezone(tz)
        midnight = local.replace(hour=0, minute=0, second=0, microsecond=0)
        dues = {
            "Просроченная": now() - timedelta(hours=1),
            "Сегодняшняя": now() + (midnight + timedelta(days=1) - local) / 2,
            "Через три дня": midnight + timedelta(days=3, hours=10),
            "Через десять дней": midnight + timedelta(days=10, hours=10),
        }
        for text, due in dues.items():
            t = service.create_task(c, manager, barista, text, now() + timedelta(days=1), public=False,
                                    source="private")
            with c:
                c.execute("UPDATE tasks SET due_at = ? WHERE id = ?", (to_db(due), t["id"]))
        await reminders.digest(self.ctx, local.replace(hour=7, minute=1))
        digest = [s for s in self.sent_to(BARISTA) if "Доброе утро" in s][-1]
        blocks = {}
        for line in digest.split("\n"):
            if line.startswith("<b>") and "Доброе утро" not in line:
                head = line
            elif line.strip() and "Доброе утро" not in line:
                blocks.setdefault(head, []).append(line)
        heads = list(blocks)
        self.assertEqual(len(heads), 3, digest)
        self.assertIn("Просрочено", heads[0])
        self.assertIn("Сегодня", heads[1])
        self.assertIn("Ближайшие 7 дней", heads[2])
        self.assertIn("Просроченная", blocks[heads[0]][0])
        self.assertIn("Сегодняшняя", blocks[heads[1]][0])
        self.assertEqual(len(blocks[heads[2]]), 1)
        self.assertIn("Через три дня", blocks[heads[2]][0])
        self.assertNotIn("Через десять дней", digest)

        # 0 — блока «Ближайшие» нет; сводка на завтра — новая отметка дня
        settings.set_value(c, "digest_ahead_days", "0")
        tomorrow = local.replace(hour=7, minute=1) + timedelta(days=1)
        with c:
            c.execute("DELETE FROM marks")
        await reminders.digest(self.ctx, tomorrow)
        last = [s for s in self.sent_to(BARISTA) if "Доброе утро" in s][-1]
        self.assertNotIn("Ближайшие", last)
        self.assertNotIn("Через три дня", last)
        with self.assertRaises(ValueError):
            settings.set_value(c, "digest_ahead_days", "61")

    async def test_disable_moves_tasks(self):
        t = await self.public_task()
        await self.press(ADMIN, f"usr:{BARISTA}:off")
        self.assertEqual(service.get_user(self.conn, BARISTA)["state"], "active")  # сначала — кому передать
        choices = [
            b for row in self.tg.edits[-1][3].inline_keyboard for b in row]
        self.assertEqual({b.callback_data for b in choices}, {
            f"usr:{BARISTA}:off:{ADMIN}", f"usr:{BARISTA}:off:{MANAGER}", f"usr:{BARISTA}"})
        await self.press(ADMIN, f"usr:{BARISTA}:off:{COOK}")
        self.assertEqual(service.get_user(self.conn, BARISTA)["state"], "active")
        await self.press(ADMIN, f"usr:{BARISTA}:off:{MANAGER}")
        self.assertEqual(service.get_user(self.conn, BARISTA)["state"], "disabled")
        self.assertEqual(service.get_task(self.conn, t["id"])["executor_id"], MANAGER)
        self.assertTrue(any("Купить молоко" in s for s in self.sent_to(MANAGER)))


if __name__ == "__main__":
    unittest.main()
