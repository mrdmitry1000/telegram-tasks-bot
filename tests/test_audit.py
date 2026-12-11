"""Регрессии по AUDIT.md (07–09.10.2026): каждый тест сначала воспроизводил дефект.

Сценарии чатового интерфейса (ввод в личке и группе, черновики, очистка
подсказок) удалены вместе с ним 18.10.2026 — они в теге
tasks-before-mini-app-only-20261018."""

from datetime import datetime, timedelta
from pathlib import Path

from aiogram.types import Message, Update, User

from app import reminders, rules, service, settings
from app.timeutil import now, to_db

from .test_bot import ADMIN, BARISTA, COOK, GROUP, MANAGER, Base, _tg_len, chat
from .test_web import WebBase


def u(conn, uid):
    return service.get_user(conn, uid)


class Admins(Base):
    """P0: нельзя остаться без действующего администратора."""

    async def test_last_admin_cannot_disable_self(self):
        c = self.conn
        with self.assertRaises(service.Denied):
            service.disable_user(c, u(c, ADMIN), ADMIN, None)
        self.assertEqual(u(c, ADMIN)["state"], "active")

    async def test_disabled_admin_does_not_count(self):
        c = self.conn
        service.set_admin(c, u(c, ADMIN), COOK, True)
        service.disable_user(c, u(c, ADMIN), COOK, None)       # у повара нет задач
        with self.assertRaises(service.Denied):
            service.set_admin(c, u(c, ADMIN), ADMIN, False)     # повар отключён — не замена
        with self.assertRaises(service.Denied):
            service.set_admin(c, u(c, ADMIN), COOK, True)       # отключённого не назначить

    async def test_disabled_admin_loses_powers(self):
        c = self.conn
        service.set_admin(c, u(c, ADMIN), COOK, True)
        service.disable_user(c, u(c, ADMIN), COOK, None)
        with self.assertRaises(service.Denied):
            service.set_role(c, u(c, COOK), BARISTA, "director")
        await self.press(COOK, "set:digest_time")
        self.assertEqual(self.tg.alerts[-1], "Это может только администратор.")

    async def test_bootstrap_restores_when_only_disabled_admins(self):
        c = self.conn
        with c:  # состояние из аудита: флаг есть, но администратор отключён
            c.execute("UPDATE users SET state = 'disabled' WHERE id = ?", (ADMIN,))
        self.assertTrue(service.bootstrap_admin(c, ADMIN))
        self.assertEqual((u(c, ADMIN)["is_admin"], u(c, ADMIN)["state"]), (1, "active"))


class Reminders(Base):
    async def test_backup_retried_after_failure(self):
        """P1: неудачный снимок не считается сделанным."""
        local = now().astimezone(settings.tz(self.conn)).replace(hour=4, minute=5)
        good = self.ctx.cfg.backup_dir
        bad = Path(good) / "file"
        bad.parent.mkdir(parents=True, exist_ok=True)
        bad.write_text("не каталог")
        object.__setattr__(self.ctx.cfg, "backup_dir", str(bad / "sub"))
        await reminders.maybe_backup(self.ctx, local)
        object.__setattr__(self.ctx.cfg, "backup_dir", good)
        await reminders.maybe_backup(self.ctx, local)
        self.assertEqual(len(list(Path(good).glob("tasks-*.db"))), 1)
        self.assertTrue(any(m == "SendDocument" and c == ADMIN for m, c, _ in self.tg.sent))

    async def test_due_notice_retried_after_network_error(self):
        """P1: временная ошибка Telegram не съедает «срок наступил»."""
        t = await self.make_public_task_quick()
        with self.conn:
            self.conn.execute("UPDATE tasks SET due_at = ? WHERE id = ?",
                              (to_db(now() - timedelta(minutes=1)), t["id"]))
        self.tg.fail_next = 1
        await reminders.due_reached(self.ctx)
        self.assertEqual(service.get_task(self.conn, t["id"])["due_notified"], 0)
        await reminders.due_reached(self.ctx)
        self.assertEqual(service.get_task(self.conn, t["id"])["due_notified"], 1)
        self.assertTrue(any("Срок наступил" in s for s in self.sent_to(BARISTA)))

    async def test_digest_retried_per_person(self):
        t = await self.make_public_task_quick()
        with self.conn:
            self.conn.execute("UPDATE tasks SET due_at = ? WHERE id = ?",
                              (to_db(now() + timedelta(minutes=30)), t["id"]))
        local = now().astimezone(settings.tz(self.conn)).replace(hour=7, minute=1)
        self.tg.fail_next = 1
        await reminders.digest(self.ctx, local)
        await reminders.digest(self.ctx, local)
        await reminders.digest(self.ctx, local)
        self.assertEqual(sum("Доброе утро" in s for s in self.sent_to(BARISTA)), 1)

    async def test_returned_overdue_task_notified_again(self):
        """P1: возврат просроченной задачи снова включает «срок наступил»."""
        c = self.conn
        t = await self.make_public_task_quick()
        service.accept(c, u(c, BARISTA), t["id"])
        with c:
            c.execute("UPDATE tasks SET due_at = ? WHERE id = ?", (to_db(now() - timedelta(minutes=1)), t["id"]))
        await reminders.due_reached(self.ctx)
        service.complete(c, u(c, BARISTA), t["id"], "сделал", [])
        service.return_task(c, u(c, MANAGER), t["id"], "переделать")
        self.assertEqual(service.get_task(c, t["id"])["due_notified"], 0)
        service.reassign(c, u(c, MANAGER), t["id"], COOK)
        self.assertEqual(service.get_task(c, t["id"])["due_notified"], 0)

    async def make_public_task_quick(self):
        return service.create_task(self.conn, u(self.conn, MANAGER), u(self.conn, BARISTA), "Молоко",
                                   now() + timedelta(days=1), public=True, source="private")


class Web(WebBase):
    async def test_open_tasks_sorted_by_due(self):
        """P1: срочное — сверху, а не новое."""
        c = self.conn
        # Создаём не в порядке срока, чтобы «новые сверху» дали другой порядок.
        old = service.create_task(c, u(c, MANAGER), u(c, BARISTA), "проспали", now() + timedelta(hours=2),
                                  public=True, source="private")
        late = service.create_task(c, u(c, MANAGER), u(c, BARISTA), "потом", now() + timedelta(days=5),
                                   public=True, source="private")
        soon = service.create_task(c, u(c, MANAGER), u(c, BARISTA), "сейчас", now() + timedelta(hours=1),
                                   public=True, source="private")
        with c:
            c.execute("UPDATE tasks SET due_at = ? WHERE id = ?", (to_db(now() - timedelta(days=1)), old["id"]))
        code, rows = await self.call(MANAGER, "api/tasks?status=open")
        self.assertEqual([r["id"] for r in rows], [old["id"], soon["id"], late["id"]])

    async def test_discard_web_report_parts(self):
        """P1: отменённый отчёт в Mini App не оставляет частей."""
        t = await self.new_task()
        await self.call(BARISTA, f"api/tasks/{t['id']}/accept", {})
        _, part = await self.call(BARISTA, f"api/tasks/{t['id']}/files", raw=b"x",
                                  headers={"Content-Type": "image/jpeg"})
        code, _ = await self.call(COOK, f"api/tasks/{t['id']}/discard", {"parts": [part["part_id"]]})
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM report_parts").fetchone()[0], 1)  # чужие не трогает
        code, _ = await self.call(BARISTA, f"api/tasks/{t['id']}/discard", {"parts": [part["part_id"]]})
        self.assertEqual(code, 200)
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM report_parts").fetchone()[0], 0)

    async def test_bad_json_is_400_not_500(self):
        t = await self.new_task()
        await self.call(BARISTA, f"api/tasks/{t['id']}/accept", {})
        code, _ = await self.call(BARISTA, f"api/tasks/{t['id']}/done", {"text": "x", "parts": ["abc"]})
        self.assertEqual(code, 400)


class AppendOnly(Base):
    """С 18.10.2026 уведомление — новое сообщение; прежние не правятся и не удаляются
    (до этого жила одна карточка на человека — task_messages, remember_latest)."""

    async def test_notifications_only_appended(self):
        from app.bot.common import after_change

        c = self.conn
        t = service.create_task(c, u(c, MANAGER), u(c, BARISTA), "Протереть полы",
                                now() + timedelta(days=1), public=True, source="private")
        await after_change(self.ctx, t, u(c, MANAGER), "created")   # «новая задача» баристе
        with c:
            c.execute("UPDATE tasks SET due_at = ? WHERE id = ?", (to_db(now() - timedelta(minutes=1)), t["id"]))
        await reminders.due_reached(self.ctx)                         # «срок наступил» обоим
        t = service.accept(c, u(c, BARISTA), t["id"])
        await after_change(self.ctx, t, u(c, BARISTA), "accepted")    # постановщику — новое
        t = service.cancel(c, u(c, MANAGER), t["id"])
        await after_change(self.ctx, t, u(c, MANAGER), "cancelled")   # исполнителю — новое
        self.assertEqual(self.private_rewrites(), [])
        barista = [m.text for m in self.calls_to(BARISTA, "SendMessage") if "Протереть полы" in m.text]
        manager = [m.text for m in self.calls_to(MANAGER, "SendMessage") if "Протереть полы" in m.text]
        self.assertEqual(len(barista), 3)                             # создана, срок, отменена
        self.assertEqual(len(manager), 2)                             # срок, принята
        self.assertIn("Новая", barista[0])                            # первое так и осталось «Новая»


class MoveGroup(Base):
    """/bindgroup в новой группе — переезд: открытые карточки переносятся (08.10.2026)."""

    async def test_open_cards_move_closed_stay(self):
        from app.bot.common import refresh_card

        c = self.conn
        NEW = -2002
        open_t = service.create_task(c, u(c, MANAGER), u(c, BARISTA), "Открытая", now() + timedelta(days=1),
                                     public=True, source="private")
        done_t = service.create_task(c, u(c, MANAGER), u(c, MANAGER), "Закрытая", now() + timedelta(days=1),
                                     public=True, source="private")
        await refresh_card(self.ctx, open_t)
        await refresh_card(self.ctx, done_t)
        service.complete(c, u(c, MANAGER), done_t["id"], "сделано", [])
        old_card = service.get_task(c, open_t["id"])["card_message_id"]

        before = len(self.tg.sent)
        await self.say(ADMIN, "/bindgroup", cid=NEW)
        sent = self.tg.sent[before:]
        self.assertEqual(settings.group_chat_id(c), NEW)
        moved = service.get_task(c, open_t["id"])
        self.assertEqual(moved["card_chat_id"], NEW)
        self.assertNotEqual(moved["card_message_id"], old_card)
        self.assertTrue(any(m == "EditMessageText" and ch == GROUP and "переехала" in t for m, ch, t in sent))
        self.assertEqual(service.get_task(c, done_t["id"])["card_chat_id"], GROUP)   # история — на месте
        self.assertIn("перенесено открытых задач: 1", self.sent_to(NEW)[-1])


class KickedGroup(WebBase):
    """Карточка в группе, откуда бота удалили: правка в Mini App не падает (09.10.2026)."""

    async def test_edit_task_with_card_in_kicked_group(self):
        c = self.conn
        OLD = -3003
        t = service.create_task(c, u(c, MANAGER), u(c, BARISTA), "Старый текст", now() + timedelta(days=1),
                                public=True, source="private")
        service.set_card(c, t["id"], OLD, 7)
        self.tg.kicked.add(OLD)
        code, out = await self.call(MANAGER, f"api/tasks/{t['id']}/edit", {"text": "Новый текст"})
        self.assertEqual(code, 200, out)
        moved = service.get_task(c, t["id"])
        self.assertEqual(moved["card_chat_id"], GROUP)                 # карточка — в текущей группе
        self.assertTrue(any("Новый текст" in s for s in self.sent_to(GROUP)))
        self.assertTrue(any("Новый текст" in s for s in self.sent_to(BARISTA)))  # уведомление дошло
        edited = [e for e in out["events"] if e["kind"] == "edited"][-1]
        self.assertEqual(edited["what"], "изменён текст")
        self.assertEqual(edited["note"], "Старый текст")  # прежний текст — в пояснении события

    async def test_reminders_survive_kicked_group(self):
        c = self.conn
        OLD = -3003
        t = service.create_task(c, u(c, MANAGER), u(c, BARISTA), "Просрочка", now() + timedelta(days=1),
                                public=True, source="private")
        service.set_card(c, t["id"], OLD, 7)
        self.tg.kicked.add(OLD)
        with c:
            c.execute("UPDATE tasks SET due_at = ? WHERE id = ?", (to_db(now() - timedelta(minutes=1)), t["id"]))
        await reminders.due_reached(self.ctx)                          # не должно бросить исключение
        self.assertEqual(service.get_task(c, t["id"])["due_notified"], 1)


# --- Повторный аудит 09.10.2026, этап 2: жизненный цикл отчёта Mini App ------


class WebReportLifecycle(WebBase):
    PHOTO = {"Content-Type": "image/jpeg"}

    async def accepted(self):
        c = self.conn
        t = service.create_task(c, u(c, MANAGER), u(c, BARISTA), "Фото", now() + timedelta(days=1),
                                public=True, source="private")
        return service.accept(c, u(c, BARISTA), t["id"])

    async def upload(self, t, n):
        ids = []
        for i in range(n):
            code, p = await self.call(BARISTA, f"api/tasks/{t['id']}/files", raw=b"x",
                                      headers={**self.PHOTO, "X-File-Name": f"f{i}.jpg"})
            self.assertEqual(code, 200)
            ids.append(p["part_id"])
        return ids

    def parts(self):
        return self.conn.execute("SELECT COUNT(*) FROM report_parts").fetchone()[0]

    async def test_reopen_restores_uploaded_parts(self):
        t = await self.accepted()
        ids = await self.upload(t, 2)
        code, got = await self.call(BARISTA, f"api/tasks/{t['id']}/parts")
        self.assertEqual(code, 200)
        self.assertEqual([p["part_id"] for p in got], ids)
        self.assertEqual([p["name"] for p in got], ["f0.jpg", "f1.jpg"])
        code, other = await self.call(COOK, f"api/tasks/{t['id']}/parts")
        self.assertEqual((code, other), (200, []))                    # чужие части не видны

    async def test_partial_send_cleans_rest(self):
        t = await self.accepted()
        ids = await self.upload(t, 3)
        code, out = await self.call(BARISTA, f"api/tasks/{t['id']}/done", {"text": "", "parts": ids[:1]})
        self.assertEqual((code, len(out["files"])), (200, 1))
        self.assertEqual(self.parts(), 0)                              # два неотправленных — удалены

    async def test_other_action_cleans_parts(self):
        t = await self.accepted()
        await self.upload(t, 2)
        code, _ = await self.call(BARISTA, f"api/tasks/{t['id']}/fail", {"text": "не успел"})
        self.assertEqual(code, 200)
        self.assertEqual(self.parts(), 0)

    async def test_abandoned_parts_expire(self):
        t = await self.accepted()
        await self.upload(t, 1)
        with self.conn:
            self.conn.execute("UPDATE report_parts SET created_at = ?", (to_db(now() - timedelta(days=8)),))
        reminders.expire_parts(self.ctx)
        self.assertEqual(self.parts(), 0)
        await self.upload(t, 1)
        reminders.expire_parts(self.ctx)
        self.assertEqual(self.parts(), 1)                              # свежие не трогаем


# --- Повторный аудит 09.10.2026, этап 4: лимиты Telegram ---------------------


class TelegramLimits(Base):
    async def long_task(self):
        c = self.conn
        t = service.create_task(c, u(c, MANAGER), u(c, BARISTA), "Ж" * 3000, now() + timedelta(days=1),
                                public=False, source="private")
        t = service.accept(c, u(c, BARISTA), t["id"])
        return service.complete(c, u(c, BARISTA), t["id"], "сделано", [])

    async def test_long_notification_is_delivered_trimmed(self):
        """3000 символов задачи + комментарий 1000 + шапка > 4096 — уведомление всё равно приходит."""
        from app.bot.common import after_change

        c = self.conn
        t = await self.long_task()
        t = service.return_task(c, u(c, MANAGER), t["id"], "К" * 1000)
        await after_change(self.ctx, t, u(c, MANAGER), "returned", "К" * 1000)
        got = [s for s in self.sent_to(BARISTA) if "возвращена на доработку" in s]
        self.assertEqual(len(got), 1)                                  # доставлено, а не потеряно
        self.assertLessEqual(_tg_len(got[0]), 4096)
        self.assertTrue(got[0].rstrip().endswith("…") or "…" in got[0])

    async def test_too_long_is_not_delivery(self):
        """Если Telegram всё же отказал «too long» — срок не отмечен как сообщённый."""
        from aiogram.exceptions import TelegramBadRequest
        from aiogram.methods import SendMessage

        from app.bot.common import settle

        async def rejected():
            raise TelegramBadRequest(method=SendMessage(chat_id=1, text="x"),
                                     message="Bad Request: message is too long")

        self.assertFalse(await settle(1, rejected()))

    async def test_due_not_marked_when_not_created(self):
        c = self.conn
        t = service.create_task(c, u(c, MANAGER), u(c, BARISTA), "Срок", now() + timedelta(days=1),
                                public=False, source="private")
        with c:
            c.execute("UPDATE tasks SET due_at = ? WHERE id = ?", (to_db(now() - timedelta(minutes=1)), t["id"]))
        self.tg.too_long_next = 1
        await reminders.due_reached(self.ctx)
        self.assertEqual(service.get_task(c, t["id"])["due_notified"], 0)
        await reminders.due_reached(self.ctx)
        self.assertEqual(service.get_task(c, t["id"])["due_notified"], 1)


# --- Повторный аудит 09.10.2026, этап 6: синхронизация каналов --------------


class DuePartialDelivery(Base):
    def due_sends(self, uid):
        """Только новые сообщения: правки старых карточек тоже содержат «Срок наступил»."""
        return sum(1 for m, c, t in self.tg.sent if m == "SendMessage" and c == uid and "Срок наступил" in t)
    async def test_retry_only_undelivered(self):
        c = self.conn
        t = service.create_task(c, u(c, MANAGER), u(c, BARISTA), "Частично", now() + timedelta(days=1),
                                public=False, source="private")
        with c:
            c.execute("UPDATE tasks SET due_at = ? WHERE id = ?", (to_db(now() - timedelta(minutes=1)), t["id"]))
        self.tg.fail_for[MANAGER] = 1                                     # автору — временный сбой
        await reminders.due_reached(self.ctx)
        self.assertEqual(service.get_task(c, t["id"])["due_notified"], 0)
        await reminders.due_reached(self.ctx)
        await reminders.due_reached(self.ctx)
        self.assertEqual(self.due_sends(BARISTA), 1)   # без дубля
        self.assertEqual(self.due_sends(MANAGER), 1)   # дослано
        self.assertEqual(service.get_task(c, t["id"])["due_notified"], 1)

    async def test_returned_task_notifies_both_again(self):
        c = self.conn
        t = service.create_task(c, u(c, MANAGER), u(c, BARISTA), "Возврат", now() + timedelta(days=1),
                                public=False, source="private")
        t = service.accept(c, u(c, BARISTA), t["id"])
        with c:
            c.execute("UPDATE tasks SET due_at = ? WHERE id = ?", (to_db(now() - timedelta(minutes=1)), t["id"]))
        await reminders.due_reached(self.ctx)
        service.complete(c, u(c, BARISTA), t["id"], "сделал", [])
        service.return_task(c, u(c, MANAGER), t["id"], "переделать")
        await reminders.due_reached(self.ctx)
        self.assertEqual(self.due_sends(BARISTA), 2)
        self.assertEqual(self.due_sends(MANAGER), 2)


class DueMarksLifecycle(Base):
    def due_sends(self, uid):
        return sum(1 for m, c, t in self.tg.sent if m == "SendMessage" and c == uid and "Срок наступил" in t)

    async def test_partial_then_close_and_return(self):
        c = self.conn
        t = service.create_task(c, u(c, MANAGER), u(c, BARISTA), "Цикл", now() + timedelta(days=1),
                                public=False, source="private")
        t = service.accept(c, u(c, BARISTA), t["id"])
        with c:
            c.execute("UPDATE tasks SET due_at = ? WHERE id = ?", (to_db(now() - timedelta(minutes=1)), t["id"]))
        self.tg.fail_for[MANAGER] = 1
        await reminders.due_reached(self.ctx)                         # исполнителю дошло, автору — нет
        service.complete(c, u(c, BARISTA), t["id"], "сделал", [])
        service.return_task(c, u(c, MANAGER), t["id"], "переделать")
        await reminders.due_reached(self.ctx)                         # новый цикл
        self.assertEqual(self.due_sends(BARISTA), 2)
        self.assertEqual(self.due_sends(MANAGER), 1)
        self.assertIsNone(c.execute("SELECT 1 FROM marks WHERE key LIKE ?", (f"due:{t['id']}:%",)).fetchone())

    async def test_marks_cleared_by_reschedule(self):
        c = self.conn
        t = service.create_task(c, u(c, MANAGER), u(c, BARISTA), "Перенос", now() + timedelta(days=1),
                                public=False, source="private")
        with c:
            c.execute("UPDATE tasks SET due_at = ? WHERE id = ?", (to_db(now() - timedelta(minutes=1)), t["id"]))
        self.tg.fail_for[MANAGER] = 1
        await reminders.due_reached(self.ctx)
        service.reschedule(c, u(c, MANAGER), t["id"], now() + timedelta(days=2), settings.tz(c))
        self.assertIsNone(c.execute("SELECT 1 FROM marks WHERE key LIKE ?", (f"due:{t['id']}:%",)).fetchone())

    async def test_accept_keeps_partial_marks(self):
        """«Принять» — не новый цикл: недоставленному дошлём, исполнителю не дублируем."""
        c = self.conn
        t = service.create_task(c, u(c, MANAGER), u(c, BARISTA), "Принять", now() + timedelta(days=1),
                                public=False, source="private")
        with c:
            c.execute("UPDATE tasks SET due_at = ? WHERE id = ?", (to_db(now() - timedelta(minutes=1)), t["id"]))
        self.tg.fail_for[MANAGER] = 1
        await reminders.due_reached(self.ctx)
        service.accept(c, u(c, BARISTA), t["id"])
        await reminders.due_reached(self.ctx)
        self.assertEqual(self.due_sends(BARISTA), 1)
        self.assertEqual(self.due_sends(MANAGER), 1)


# --- Повторный аудит 09.10.2026, этап 7: группы ------------------------------


class GroupMoves(Base):
    def open_public(self, text="Открытая"):
        c = self.conn
        return service.create_task(c, u(c, MANAGER), u(c, BARISTA), text, now() + timedelta(days=1),
                                   public=True, source="private")

    async def test_migrate_to_supergroup_moves_cards(self):
        from app.bot.common import refresh_card

        c = self.conn
        NEW = -1009999
        t = self.open_public()
        await refresh_card(self.ctx, t)
        m = Message(message_id=self._id() + 5000, date=datetime.now(), chat=chat(GROUP),
                    from_user=User(id=ADMIN, is_bot=False, first_name="Админ"), migrate_to_chat_id=NEW)
        await self.dp.feed_update(self.bot, Update(update_id=self._id(), message=m))
        self.assertEqual(settings.group_chat_id(c), NEW)
        self.assertEqual(service.get_task(c, t["id"])["card_chat_id"], NEW)
        self.assertTrue(any("Открытая" in s for s in self.sent_to(NEW)))

    async def test_bindgroup_publishes_tasks_without_card(self):
        c = self.conn
        NEW = -2002
        with c:
            c.execute("UPDATE settings SET value = '' WHERE key = 'group_chat_id'")   # группы не было
        t = self.open_public("Без карточки")
        self.assertIsNone(service.get_task(c, t["id"])["card_chat_id"])
        await self.say(ADMIN, "/bindgroup", cid=NEW)
        self.assertEqual(service.get_task(c, t["id"])["card_chat_id"], NEW)
        self.assertTrue(any("Без карточки" in s for s in self.sent_to(NEW)))

    async def test_repeated_bindgroup_resumes_partial_move(self):
        from app.bot.common import refresh_card

        c = self.conn
        NEW = -2002
        t = self.open_public("Недоперенесённая")
        await refresh_card(self.ctx, t)                                   # карточка в старой группе
        settings.set_value(c, "group_chat_id", str(NEW))                  # процесс упал после смены группы
        await self.say(ADMIN, "/bindgroup", cid=NEW)                      # та же группа ещё раз
        self.assertEqual(service.get_task(c, t["id"])["card_chat_id"], NEW)
        self.assertTrue(any(m == "EditMessageText" and ch == GROUP and "переехала" in tx
                            for m, ch, tx in self.tg.sent))


class OldGroupReadOnly(Base):
    """Старая карточка не отредактировалась при переезде — её кнопки всё равно
    ничего не меняют (с 18.10.2026 так у любых старых кнопок)."""

    async def test_old_card_buttons_dead_after_move(self):
        from app.bot.common import refresh_card
        from app.bot.legacy import MOVED

        c = self.conn
        NEW = -2002
        t = service.create_task(c, u(c, MANAGER), u(c, BARISTA), "Старая карточка", now() + timedelta(days=1),
                                public=True, source="private")
        await refresh_card(self.ctx, t)
        old_card = service.get_task(c, t["id"])["card_message_id"]
        self.tg.fail_for[GROUP] = 1                                      # правка старой карточки — сбой сети
        await self.say(ADMIN, "/bindgroup", cid=NEW)
        self.assertEqual(service.get_task(c, t["id"])["card_chat_id"], NEW)
        await self.press(BARISTA, f"t:{t['id']}:acc", cid=GROUP, message_id=old_card)
        self.assertEqual(self.tg.alerts[-1], MOVED)
        self.assertEqual(service.get_task(c, t["id"])["status"], "new")


# --- Повторный аудит 09.10.2026, этап 8: Mini App ----------------------------


class MiniAppStage8(WebBase):
    def make(self, author, executor, public, due_hours=24):
        c = self.conn
        return service.create_task(c, u(c, author), u(c, executor), "С", now() + timedelta(hours=due_hours),
                                   public=public, source="private")

    @staticmethod
    def summary_in_python(conn, viewer):
        """Прежний подсчёт (до 09.10.2026) — эталон для SQL-версии."""
        by = {}
        for t in service.query_tasks(conn, viewer, status="all", limit=100_000):
            s = by.setdefault(t["executor_id"], {"executor": t["executor_name"], "total": 0, "open": 0,
                                                 "overdue": 0, "done": 0, "failed": 0, "other": 0})
            s["total"] += 1
            if t["status"] in ("new", "accepted"):
                s["open"] += 1
                s["overdue"] += int(t["due_at"] < to_db(now()))
            elif t["status"] in ("done", "failed"):
                s[t["status"]] += 1
            else:
                s["other"] += 1
        return sorted(by.values(), key=lambda s: s["executor"])

    async def test_summary_sql_matches_python(self):
        c = self.conn
        a = self.make(MANAGER, BARISTA, True)
        self.make(MANAGER, BARISTA, False)                               # личная: видна не всем
        b = self.make(MANAGER, COOK, True)
        self.make(COOK, COOK, False)                                     # задача себе
        d = self.make(MANAGER, BARISTA, True)
        with c:
            c.execute("UPDATE tasks SET due_at = ? WHERE id = ?", (to_db(now() - timedelta(hours=1)), d["id"]))
        service.accept(c, u(c, BARISTA), a["id"])
        service.complete(c, u(c, BARISTA), a["id"], "ok", [])
        service.accept(c, u(c, COOK), b["id"])
        service.fail(c, u(c, COOK), b["id"], "нет")
        self.make(MANAGER, COOK, True)
        service.cancel(c, u(c, MANAGER), self.make(MANAGER, COOK, True)["id"])
        for viewer in (ADMIN, MANAGER, BARISTA, COOK):
            code, got = await self.call(viewer, "api/summary")
            self.assertEqual(code, 200)
            self.assertEqual(got, self.summary_in_python(c, u(c, viewer)), f"смотрит {viewer}")

    async def test_send_file_to_chat(self):
        c = self.conn
        t = self.make(MANAGER, BARISTA, False)
        service.accept(c, u(c, BARISTA), t["id"])
        service.complete(c, u(c, BARISTA), t["id"], None,
                         [{"kind": "document", "file_id": "DOC1", "file_name": "акт.pdf"}])
        att = service.report_files(c, t["id"])[0]
        code, _ = await self.call(COOK, f"api/files/{att['id']}/send", {})
        self.assertEqual(code, 404)                                      # чужая личная задача
        code, out = await self.call(MANAGER, f"api/files/{att['id']}/send", {})
        self.assertEqual(code, 200)
        self.assertTrue(any(m == "SendDocument" and ch == MANAGER for m, ch, _ in self.tg.sent))

    async def test_send_file_failure_is_error(self):
        """Telegram не доставил файл — не 200 «ok», а ошибка; UI не пишет «Отправлено»."""
        c = self.conn
        t = self.make(MANAGER, BARISTA, False)
        service.accept(c, u(c, BARISTA), t["id"])
        service.complete(c, u(c, BARISTA), t["id"], None,
                         [{"kind": "document", "file_id": "DOC1", "file_name": "акт.pdf"}])
        att = service.report_files(c, t["id"])[0]
        self.tg.fail_for[MANAGER] = 1
        code, out = await self.call(MANAGER, f"api/files/{att['id']}/send", {})
        self.assertEqual(code, 502, out)
        self.assertFalse(any(m == "SendDocument" and ch == MANAGER for m, ch, _ in self.tg.sent))


# --- Смена видимости задачи (09.10.2026) ------------------------------------


class Visibility(WebBase):
    def make(self, public=True, author=MANAGER, executor=BARISTA):
        c = self.conn
        return service.create_task(c, u(c, author), u(c, executor), "Видимость", now() + timedelta(days=1),
                                   public=public, source="private")

    def test_rules(self):
        c = self.conn
        t = self.make()
        self.assertTrue(rules.allowed(u(c, MANAGER), t, "visibility"))    # автор
        self.assertTrue(rules.allowed(u(c, ADMIN), t, "visibility"))      # директор
        self.assertFalse(rules.allowed(u(c, BARISTA), t, "visibility"))   # исполнитель
        self.assertFalse(rules.allowed(u(c, COOK), t, "visibility"))
        t = service.cancel(c, u(c, MANAGER), t["id"])
        self.assertFalse(rules.allowed(u(c, MANAGER), t, "visibility"))   # закрытая — нет

    async def test_public_to_private_removes_card_and_access(self):
        from app.bot.common import refresh_card

        c = self.conn
        t = self.make()
        await refresh_card(self.ctx, t)
        card = service.get_task(c, t["id"])["card_message_id"]
        code, out = await self.call(MANAGER, f"api/tasks/{t['id']}/visibility", {"public": False})
        self.assertEqual(code, 200, out)
        self.assertFalse(out["public"])
        self.assertIn((GROUP, card), self.tg.deleted)                     # карточка из группы убрана
        self.assertIsNone(service.get_task(c, t["id"])["card_message_id"])
        code, _ = await self.call(COOK, f"api/tasks/{t['id']}")
        self.assertEqual(code, 404)
        self.assertEqual(out["events"][-1]["what"], "изменена видимость")
        self.assertTrue(any("изменена видимость" in s for s in self.sent_to(BARISTA)))

    async def test_old_card_collapsed_when_not_deletable(self):
        from app.bot.common import refresh_card

        c = self.conn
        t = self.make()
        await refresh_card(self.ctx, t)
        card = service.get_task(c, t["id"])["card_message_id"]
        self.tg.refuse_delete = True                                      # старше 48 часов
        await self.call(MANAGER, f"api/tasks/{t['id']}/visibility", {"public": False})
        edit = [e for e in self.tg.edits if e[0] == GROUP and e[1] == card][-1]
        self.assertIn("стала личной", edit[2])
        self.assertEqual(edit[3].inline_keyboard, [])

    async def test_private_to_public_publishes_card(self):
        c = self.conn
        t = self.make(public=False)
        code, out = await self.call(MANAGER, f"api/tasks/{t['id']}/visibility", {"public": True})
        self.assertEqual(code, 200)
        self.assertEqual(service.get_task(c, t["id"])["card_chat_id"], GROUP)
        code, _ = await self.call(COOK, f"api/tasks/{t['id']}")
        self.assertEqual(code, 200)

    async def test_only_in_mini_app(self):
        c = self.conn
        t = self.make()
        code, _ = await self.call(BARISTA, f"api/tasks/{t['id']}/visibility", {"public": False})
        self.assertEqual(code, 409)
        await self.press(MANAGER, f"t:{t['id']}:vis")                    # старая кнопка в чате
        self.assertTrue(service.get_task(c, t["id"])["public"])
        code, out = await self.call(MANAGER, f"api/tasks/{t['id']}")
        self.assertIn("visibility", out["can"])
