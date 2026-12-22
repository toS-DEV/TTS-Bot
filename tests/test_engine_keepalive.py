import asyncio
import logging
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from cogs.voice import VoiceCog
from services.audio_engine import AudioEngine
from services.child_pool import ChildPool


def make_engine(interval=0.01):
    engine = AudioEngine(
        bot=mock.Mock(),
        cache_manager=mock.Mock(),
        get_style_fn=lambda user_id, guild_id: ("uuid", 0),
        get_voice_client_fn=lambda key: None,
        logger=logging.getLogger("test.keepalive"),
    )
    engine.keepalive_interval = interval
    return engine


class KeepaliveLoopTest(unittest.IsolatedAsyncioTestCase):
    async def test_pings_while_session_active_and_stops_after(self):
        engine = make_engine()
        pings = []

        async def fake_ping():
            pings.append(1)
            return True

        engine.ping_engine = fake_ping
        engine.notify_session_started((1, 10))
        await asyncio.sleep(0.05)
        self.assertGreaterEqual(len(pings), 2)

        engine.notify_session_ended((1, 10))
        await asyncio.sleep(0.02)
        count_after_end = len(pings)
        await asyncio.sleep(0.05)
        self.assertEqual(len(pings), count_after_end)

    async def test_pings_immediately_on_session_start(self):
        engine = make_engine(interval=60)
        pings = []

        async def fake_ping():
            pings.append(1)
            return True

        engine.ping_engine = fake_ping
        engine.notify_session_started((1, 10))
        await asyncio.sleep(0.02)
        self.assertEqual(len(pings), 1)
        engine.notify_session_ended((1, 10))

    async def test_second_session_keeps_loop_alive(self):
        engine = make_engine()
        pings = []

        async def fake_ping():
            pings.append(1)
            return True

        engine.ping_engine = fake_ping
        engine.notify_session_started((1, 10))
        engine.notify_session_started((1, 11))
        engine.notify_session_ended((1, 10))
        await asyncio.sleep(0.05)
        self.assertGreaterEqual(len(pings), 2)
        engine.notify_session_ended((1, 11))

    async def test_disabled_when_interval_not_positive(self):
        engine = make_engine(interval=0)
        engine.notify_session_started((1, 10))
        self.assertIsNone(engine._keepalive_task)

    async def test_ping_failure_does_not_raise(self):
        engine = make_engine()
        with mock.patch(
            "services.audio_engine.requests.get",
            side_effect=ConnectionError("down"),
        ):
            self.assertFalse(await engine.ping_engine())

    async def test_loop_survives_ping_failure(self):
        engine = make_engine()
        calls = []

        async def failing_ping():
            calls.append(1)
            return False

        engine.ping_engine = failing_ping
        engine.notify_session_started((1, 10))
        await asyncio.sleep(0.05)
        self.assertGreaterEqual(len(calls), 2)
        engine.notify_session_ended((1, 10))


class VoiceCogHookTest(unittest.IsolatedAsyncioTestCase):
    async def test_connect_and_cleanup_notify_engine(self):
        cog = object.__new__(VoiceCog)
        cog.logger = logging.getLogger("test.voice")
        cog.text_channels = {}
        cog.voice_clients = {}
        cog.voice_channels = {}
        cog.session_child = {}
        cog.session_origin = {}
        cog.announced_members = {}
        cog.last_speaker_id = {}
        cog.last_speak_time = {}
        cog.child_pool = ChildPool()
        cog.audio_engine = mock.Mock()
        cog.audio_engine.wait_engine_ready = mock.AsyncMock(return_value=True)

        voice_client = SimpleNamespace(is_connected=lambda: True)
        channel = SimpleNamespace(
            id=10, name="vc", members=[], connect=mock.AsyncMock(return_value=voice_client)
        )
        guild = SimpleNamespace(id=1, name="guild")
        text_channel = SimpleNamespace(id=20)

        connected = await cog.connect_session(guild, channel, text_channel)
        self.assertIsNotNone(connected)
        cog.audio_engine.notify_session_started.assert_called_once_with((1, 10))

        cog._cleanup_session((1, 10))
        cog.audio_engine.notify_session_ended.assert_called_once_with((1, 10))


class WaitEngineReadyTest(unittest.IsolatedAsyncioTestCase):
    async def test_ready_immediately(self):
        engine = make_engine()
        engine.wake_timeout = 60
        engine.wake_poll_interval = 0.01
        calls = []

        async def fake_ping(timeout=30):
            calls.append(timeout)
            return True

        engine.ping_engine = fake_ping
        self.assertTrue(await engine.wait_engine_ready())
        self.assertEqual(len(calls), 1)

    async def test_polls_until_ready(self):
        engine = make_engine()
        engine.wake_timeout = 5
        engine.wake_poll_interval = 0.01
        results = iter([False, False, True])
        calls = []

        async def fake_ping(timeout=30):
            calls.append(timeout)
            return next(results)

        engine.ping_engine = fake_ping
        self.assertTrue(await engine.wait_engine_ready())
        self.assertEqual(len(calls), 3)

    async def test_timeout_returns_false(self):
        engine = make_engine()
        engine.wake_timeout = 0.05
        engine.wake_poll_interval = 0.01
        calls = []

        async def fake_ping(timeout=30):
            calls.append(timeout)
            return False

        engine.ping_engine = fake_ping
        self.assertFalse(await engine.wait_engine_ready())
        self.assertGreaterEqual(len(calls), 2)
        # 1回の確認timeoutは残り時間以内に収まる
        self.assertTrue(all(t <= 0.05 for t in calls))

    async def test_disabled_when_timeout_not_positive(self):
        engine = make_engine()
        engine.wake_timeout = 0
        engine.ping_engine = mock.AsyncMock(return_value=False)
        self.assertTrue(await engine.wait_engine_ready())
        engine.ping_engine.assert_not_called()


class ConnectWaitsForEngineTest(unittest.IsolatedAsyncioTestCase):
    def make_cog(self, wait_result):
        cog = object.__new__(VoiceCog)
        cog.logger = logging.getLogger("test.voice")
        cog.text_channels = {}
        cog.voice_clients = {}
        cog.voice_channels = {}
        cog.session_child = {}
        cog.session_origin = {}
        cog.announced_members = {}
        cog.last_speaker_id = {}
        cog.last_speak_time = {}
        cog.child_pool = ChildPool()
        cog.audio_engine = mock.Mock()
        self.order = []

        async def fake_wait():
            self.order.append("wait")
            return wait_result

        cog.audio_engine.wait_engine_ready = fake_wait
        voice_client = SimpleNamespace(is_connected=lambda: True)

        async def fake_connect():
            self.order.append("connect")
            return voice_client

        channel = SimpleNamespace(id=10, name="vc", members=[], connect=fake_connect)
        guild = SimpleNamespace(id=1, name="guild")
        return cog, guild, channel

    async def test_waits_before_connect(self):
        cog, guild, channel = self.make_cog(wait_result=True)
        connected = await cog.connect_session(guild, channel, SimpleNamespace(id=20))
        self.assertIsNotNone(connected)
        self.assertEqual(self.order, ["wait", "connect"])

    async def test_timeout_still_connects(self):
        cog, guild, channel = self.make_cog(wait_result=False)
        connected = await cog.connect_session(guild, channel, SimpleNamespace(id=20))
        self.assertIsNotNone(connected)
        self.assertEqual(self.order, ["wait", "connect"])


if __name__ == "__main__":
    unittest.main()
