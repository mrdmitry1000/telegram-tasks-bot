from dataclasses import replace
from datetime import timedelta
from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock, patch
from urllib.parse import unquote

from app import reminders, releases, service
from app.timeutil import now

from .test_bot import ADMIN, COOK, MANAGER, Base

REVISION = "a" * 40
UPDATE = "docker-" + "b" * 12


class ReleaseLookup(IsolatedAsyncioTestCase):
    async def test_only_a_newer_release_with_both_archives(self):
        assets = [{"name": name, "state": "uploaded"} for name in sorted(releases.ARCHIVES)]
        for tag, files, status, expected in (
            (UPDATE, assets, "ahead", UPDATE),
            (UPDATE, assets, "behind", None),
            (UPDATE, assets[:1], "ahead", None),
            ("docker-" + REVISION[:12], assets, "ahead", None),
        ):
            with self.subTest(tag=tag, files=len(files), status=status):
                get = AsyncMock(side_effect=[{"tag_name": tag, "assets": files}, {"status": status}])
                with patch.object(releases, "_get", get):
                    self.assertEqual(await releases.newer_release(REVISION), expected)
                if tag == UPDATE and len(files) == 2:
                    self.assertIn(f"{REVISION}...{UPDATE}", get.call_args.args[1])
                else:
                    self.assertEqual(get.await_count, 1)


class ReleaseNotices(Base):
    async def test_only_current_admins_and_one_message_for_each_release(self):
        self.ctx.cfg = replace(self.ctx.cfg, release_revision=REVISION)
        admin = service.get_user(self.conn, ADMIN)
        service.set_admin(self.conn, admin, MANAGER, True)
        service.set_admin(self.conn, admin, COOK, True)
        service.disable_user(self.conn, admin, COOK, None)
        first = now()
        lookup = AsyncMock(side_effect=[UPDATE, UPDATE, "docker-" + "c" * 12])
        with patch.object(releases, "newer_release", lookup):
            for day in (0, 0, 1, 2):
                await reminders.maybe_release_notice(self.ctx, first + timedelta(days=day))
        self.assertEqual(lookup.await_count, 3)
        messages = self.tg.calls[self.setup_calls:]
        self.assertCountEqual([m.chat_id for m in messages if "Доступно обновление" in (m.text or "")],
                              [ADMIN, MANAGER, ADMIN, MANAGER])
        buttons = messages[-1].reply_markup.inline_keyboard[0]
        self.assertEqual([b.text for b in buttons], ["Что изменилось", "Как обновить"])
        self.assertTrue(buttons[0].url.endswith("/releases/tag/docker-" + "c" * 12))
        self.assertTrue(unquote(buttons[1].url).endswith("#обновление"))

    async def test_failed_delivery_retried_on_next_day(self):
        self.ctx.cfg = replace(self.ctx.cfg, release_revision=REVISION)
        first = now()
        self.tg.fail_next = 1
        with patch.object(releases, "newer_release", AsyncMock(return_value=UPDATE)):
            await reminders.maybe_release_notice(self.ctx, first)
            self.assertFalse(any("Доступно обновление" in m for m in self.sent_to(ADMIN)))
            await reminders.maybe_release_notice(self.ctx, first + timedelta(days=1))
        self.assertEqual(sum("Доступно обновление" in m for m in self.sent_to(ADMIN)), 1)

    async def test_local_build_skips_github(self):
        with patch.object(releases, "newer_release", AsyncMock()) as lookup:
            await reminders.maybe_release_notice(self.ctx, now())
        lookup.assert_not_awaited()
