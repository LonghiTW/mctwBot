"""Tests for per-profile isolation when one bot cannot start."""
import asyncio
import os
import unittest
from unittest.mock import AsyncMock, Mock, patch

import discord

from app.bot_profiles import BotProfile, validate_bot_profiles
from main import run_bots


class FakeBot:
    def __init__(self, profile_id, *, ready=False, error=None, token_env=None):
        self.profile = BotProfile(profile_id, token_env or "MCTW_TEST_TOKEN", "!", {})
        self._mctw_ready = ready
        self._closed = False
        self._error = error
        self._finish = asyncio.Event()
        self.start = AsyncMock(side_effect=self._start)
        self.close = AsyncMock(side_effect=self._close)
        self.is_closed = Mock(side_effect=lambda: self._closed)

    async def _start(self, token):
        if self._error is not None:
            raise self._error
        await self._finish.wait()

    async def _close(self):
        self._closed = True


async def _wait_until(predicate, timeout=2):
    async def poll():
        while not predicate():
            await asyncio.sleep(0.01)

    await asyncio.wait_for(poll(), timeout)


class BotSupervisionTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.env_patch = patch.dict(os.environ, {"MCTW_TEST_TOKEN": "token"})
        self.env_patch.start()
        self.load_patch = patch("main.load_extensions", new_callable=AsyncMock)
        self.load_patch.start()
        self.notify_patch = patch("main.notify_admins", new_callable=AsyncMock)
        self.notify = self.notify_patch.start()

    def tearDown(self):
        self.notify_patch.stop()
        self.load_patch.stop()
        self.env_patch.stop()

    async def test_failed_profile_does_not_stop_running_profile(self):
        failed = FakeBot("relay", error=discord.LoginFailure("invalid token"))
        healthy = FakeBot("ops", ready=True)
        bots = [failed, healthy]
        stopped = []

        task = asyncio.create_task(run_bots(bots, {}, stopped))
        await _wait_until(lambda: bool(stopped))

        self.assertEqual([profile_id for profile_id, _ in stopped], ["relay"])
        self.assertFalse(task.done())
        self.assertTrue(failed._closed)
        self.assertFalse(healthy._closed)
        self.notify.assert_awaited_once()
        self.assertIs(self.notify.await_args.args[0], healthy)
        self.assertIn("relay", self.notify.await_args.args[2])

        healthy._finish.set()
        await asyncio.wait_for(task, 2)
        self.assertTrue(healthy._closed)

    async def test_privileged_intent_failure_is_isolated(self):
        failed = FakeBot("moderation", error=discord.PrivilegedIntentsRequired(None))
        healthy = FakeBot("scheduler", ready=True)
        stopped = []

        task = asyncio.create_task(run_bots([failed, healthy], {}, stopped))
        await _wait_until(lambda: bool(stopped))

        self.assertEqual([profile_id for profile_id, _ in stopped], ["moderation"])
        self.assertFalse(task.done())

        healthy._finish.set()
        await asyncio.wait_for(task, 2)

    async def test_every_failed_profile_is_reported(self):
        bots = [
            FakeBot("one", error=discord.LoginFailure("bad")),
            FakeBot("two", error=RuntimeError("boom")),
        ]
        stopped = []

        await asyncio.wait_for(run_bots(bots, {}, stopped), 2)

        self.assertEqual(sorted(profile_id for profile_id, _ in stopped), ["one", "two"])
        self.assertTrue(all(bot._closed for bot in bots))
        self.notify.assert_not_awaited()

    async def test_missing_token_stops_only_that_profile(self):
        failed = FakeBot("relay", token_env="MCTW_TEST_UNSET_TOKEN")
        healthy = FakeBot("ops", ready=True)
        stopped = []

        task = asyncio.create_task(run_bots([failed, healthy], {}, stopped))
        await _wait_until(lambda: bool(stopped))

        self.assertEqual([profile_id for profile_id, _ in stopped], ["relay"])
        self.assertIn("MCTW_TEST_UNSET_TOKEN", str(stopped[0][1]))
        failed.start.assert_not_awaited()
        self.assertFalse(task.done())

        healthy._finish.set()
        await asyncio.wait_for(task, 2)

    async def test_notification_waits_for_another_profile_to_become_ready(self):
        failed = FakeBot("relay", error=discord.LoginFailure("invalid token"))
        starting = FakeBot("ops")
        stopped = []

        task = asyncio.create_task(run_bots([failed, starting], {}, stopped))
        await _wait_until(lambda: bool(stopped))

        async def become_ready():
            await asyncio.sleep(0.05)
            starting._mctw_ready = True

        readiness = asyncio.create_task(become_ready())
        await asyncio.wait_for(readiness, 2)
        await _wait_until(lambda: self.notify.await_count == 1)

        self.assertIs(self.notify.await_args.args[0], starting)
        self.assertIn("relay", self.notify.await_args.args[2])

        starting._finish.set()
        await asyncio.wait_for(task, 3)

    async def test_shutdown_cancellation_is_not_a_failure(self):
        healthy = FakeBot("ops", ready=True)
        stopped = []

        task = asyncio.create_task(run_bots([healthy], {}, stopped))
        await _wait_until(lambda: healthy.start.await_count == 1)
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task

        self.assertEqual(stopped, [])
        self.notify.assert_not_awaited()
        self.assertTrue(healthy._closed)


class ProfileValidationTests(unittest.TestCase):
    def test_missing_token_is_not_a_global_error(self):
        validate_bot_profiles([
            BotProfile("relay", "MCTW_TEST_UNSET_TOKEN", "!", {"relay": True}),
            BotProfile("ops", "MCTW_TEST_OTHER_TOKEN", "!", {}),
        ])

    def test_multiple_relay_profiles_are_still_rejected(self):
        with self.assertRaisesRegex(RuntimeError, "Only one bot profile"):
            validate_bot_profiles([
                BotProfile("one", "A", "!", {"relay": True}),
                BotProfile("two", "B", "!", {"relay": True}),
            ])


if __name__ == "__main__":
    unittest.main()
