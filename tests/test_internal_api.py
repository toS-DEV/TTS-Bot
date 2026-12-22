import logging
import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from aiohttp.test_utils import TestClient, TestServer

from cogs.voice import VoiceCog
from services.child_pool import ChildEntry, ChildPool
from services.internal_api import InternalApiServer

SECRET = "test-internal-secret"


class FakeVoiceClient:
    def __init__(self):
        self.connected = True
        self.disconnect_calls = 0

    def is_connected(self):
        return self.connected

    def is_playing(self):
        return False

    async def disconnect(self):
        self.disconnect_calls += 1
        self.connected = False


class FakeChannel:
    def __init__(self, channel_id, name="vc"):
        self.id = channel_id
        self.name = name
        self.members = []
        self.voice_client = FakeVoiceClient()

    async def connect(self):
        self.voice_client.connected = True
        return self.voice_client

    def __str__(self):
        return self.name


class FakeGuild:
    def __init__(self, guild_id=1):
        self.id = guild_id
        self.channels = {}

    def get_channel(self, channel_id):
        return self.channels.get(channel_id)


def make_cog():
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
    cog.audio_engine.enqueue = mock.AsyncMock()
    cog.audio_engine.wait_engine_ready = mock.AsyncMock(return_value=True)
    cog.user_dict_manager = None
    cog.dict_manager = mock.Mock()
    cog.get_style = lambda user_id, guild_id=None: ("uuid", 0)
    guild = FakeGuild(1)
    guild.channels = {
        10: FakeChannel(10, "vc1"),
        11: FakeChannel(11, "vc1-chat"),
        20: FakeChannel(20, "vc2"),
        21: FakeChannel(21, "vc2-chat"),
        30: FakeChannel(30, "vc3"),
        31: FakeChannel(31, "vc3-chat"),
    }
    cog.bot = mock.Mock()
    cog.bot.get_guild = lambda guild_id: guild if guild_id == 1 else None
    return cog, guild


class InternalSessionTest(unittest.IsolatedAsyncioTestCase):
    async def test_start_stop_idempotent(self):
        cog, _guild = make_cog()
        result, status = await cog.start_internal_session(1, 10, 11)
        # 起床待ち〜接続は背景タスク。応答は即返る
        self.assertEqual((result["status"], status), ("accepted", 202))
        await cog._pending_internal_starts[(1, 10)]
        self.assertEqual(cog.session_origin[(1, 10)], "internal")
        # 再送しても二重接続しない。聞き専が作り直されたら差し替える
        result, status = await cog.start_internal_session(1, 10, 11)
        self.assertEqual(result["status"], "already_active")
        result, _ = await cog.stop_internal_session(1, 10)
        self.assertEqual(result["status"], "stopped")
        result, status = await cog.stop_internal_session(1, 10)
        self.assertEqual((result["status"], status), ("not_active", 200))

    async def test_manual_session_not_overwritten_or_stopped(self):
        cog, guild = make_cog()
        await cog.connect_session(guild, guild.channels[10], guild.channels[11])
        result, status = await cog.start_internal_session(1, 10, 21)
        self.assertEqual((result["status"], status), ("conflict", 409))
        self.assertEqual(cog.text_channels[(1, 10)].id, 11)
        result, status = await cog.stop_internal_session(1, 10)
        self.assertEqual((result["status"], status), ("conflict", 409))
        self.assertIn((1, 10), cog.voice_clients)

    async def test_no_free_child(self):
        cog, _guild = make_cog()
        await cog.start_internal_session(1, 10, 11)  # 親フォールバック
        await cog._pending_internal_starts[(1, 10)]
        result, status = await cog.start_internal_session(1, 20, 21)
        self.assertEqual((result["status"], status), ("accepted", 202))
        await cog._pending_internal_starts[(1, 20)]
        # 空きが無ければ接続されずログのみ（応答は背景化のため先に返る）
        self.assertNotIn((1, 20), cog.voice_clients)

    async def test_not_found(self):
        cog, _guild = make_cog()
        result, status = await cog.start_internal_session(404, 10, 11)
        self.assertEqual((result["status"], status), ("guild_not_found", 404))
        result, status = await cog.start_internal_session(1, 999, 11)
        self.assertEqual(result["status"], "voice_channel_not_found")
        result, status = await cog.start_internal_session(1, 10, 999)
        self.assertEqual(result["status"], "text_channel_not_found")


class BotUserIdsTest(unittest.TestCase):
    def test_parent_and_ready_children_only(self):
        cog, _guild = make_cog()
        cog.bot.user = mock.Mock(id=100)
        cog.child_pool.add(ChildEntry(child_id=201, name="子1", token="x", ready=True))
        cog.child_pool.add(ChildEntry(child_id=202, name="子2", token="x", ready=False))
        self.assertEqual(cog.bot_user_ids(), [100, 201])
        # /child add・remove 相当の増減が即反映される
        cog.child_pool.get(202).ready = True
        cog.child_pool.remove(201)
        self.assertEqual(cog.bot_user_ids(), [100, 202])


class InternalApiHttpTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.calls = []

        async def start_func(guild_id, voice_channel_id, text_channel_id):
            self.calls.append(("start", guild_id, voice_channel_id, text_channel_id))
            return {"status": "started"}, 200

        async def stop_func(guild_id, voice_channel_id):
            self.calls.append(("stop", guild_id, voice_channel_id))
            return {"status": "stopped"}, 200

        self.bot_ids = [100, 201]
        self.server = InternalApiServer(
            start_func,
            stop_func,
            bots_func=lambda: list(self.bot_ids),
            secret=SECRET,
        )
        self.client = TestClient(TestServer(self.server.app))
        await self.client.start_server()

    async def asyncTearDown(self):
        await self.client.close()

    async def test_auth_required(self):
        resp = await self.client.post(
            "/internal/tts/start",
            json={"guild_id": 1, "voice_channel_id": 10, "text_channel_id": 11},
        )
        self.assertEqual(resp.status, 401)
        resp = await self.client.post(
            "/internal/tts/start",
            json={"guild_id": 1, "voice_channel_id": 10, "text_channel_id": 11},
            headers={"X-TTS-Internal-Secret": "wrong"},
        )
        self.assertEqual(resp.status, 401)
        self.assertEqual(self.calls, [])

    async def test_start_stop_and_string_ids(self):
        headers = {"X-TTS-Internal-Secret": SECRET}
        resp = await self.client.post(
            "/internal/tts/start",
            json={
                "guild_id": "1",
                "voice_channel_id": "10",
                "text_channel_id": "11",
            },
            headers=headers,
        )
        self.assertEqual(resp.status, 200)
        self.assertEqual((await resp.json())["status"], "started")
        resp = await self.client.post(
            "/internal/tts/stop",
            json={"guild_id": 1, "voice_channel_id": 10},
            headers=headers,
        )
        self.assertEqual(resp.status, 200)
        self.assertEqual(
            self.calls, [("start", 1, 10, 11), ("stop", 1, 10)]
        )

    async def test_invalid_id(self):
        headers = {"X-TTS-Internal-Secret": SECRET}
        resp = await self.client.post(
            "/internal/tts/start",
            json={"guild_id": "abc", "voice_channel_id": 10, "text_channel_id": 11},
            headers=headers,
        )
        self.assertEqual(resp.status, 400)
        self.assertEqual(self.calls, [])

    async def test_bots_requires_auth_and_reflects_current_pool(self):
        resp = await self.client.get("/internal/tts/bots")
        self.assertEqual(resp.status, 401)
        resp = await self.client.get(
            "/internal/tts/bots",
            headers={"X-TTS-Internal-Secret": "wrong"},
        )
        self.assertEqual(resp.status, 401)
        headers = {"X-TTS-Internal-Secret": SECRET}
        resp = await self.client.get("/internal/tts/bots", headers=headers)
        self.assertEqual(resp.status, 200)
        # IDは文字列（JS側の精度落ち回避）
        self.assertEqual((await resp.json())["bot_user_ids"], ["100", "201"])
        # 子の増減が次の取得に即反映される
        self.bot_ids = [100, 202]
        resp = await self.client.get("/internal/tts/bots", headers=headers)
        self.assertEqual((await resp.json())["bot_user_ids"], ["100", "202"])

    async def test_disabled_without_secret(self):
        server = InternalApiServer(
            mock.AsyncMock(), mock.AsyncMock(), secret=""
        )
        self.assertFalse(await server.start())
        self.assertIsNone(server.runner)


if __name__ == "__main__":
    unittest.main()
