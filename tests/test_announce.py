import logging
import math
import struct
import sys
import tempfile
import unittest
import wave
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from aiohttp.test_utils import TestClient, TestServer

from cogs.voice import VoiceCog
from services.announce_sound import (
    MAX_VOLUME,
    MIN_VOLUME,
    clamp_repeat,
    clamp_volume,
    cuckoo_duration_sec,
    ensure_cuckoo_wav,
    render_cuckoo_samples,
)
from services.audio_engine import build_playback_ffmpeg_options
from services.internal_api import InternalApiServer

SECRET = "test-internal-secret"


class CuckooSoundTest(unittest.TestCase):
    def test_duration_and_peak(self):
        samples = render_cuckoo_samples()
        duration = len(samples) / 48000
        self.assertAlmostEqual(duration, cuckoo_duration_sec(), places=2)
        # 鳩1回（二音＋間＋余韻）は1秒未満に収める
        self.assertLess(duration, 1.0)
        peak = max(abs(s) for s in samples)
        # ピークは 0.7 に正規化（音量は再生側 volume でさらに絞る）
        self.assertAlmostEqual(peak, 0.7, places=3)
        # 冒頭と末尾は無音寄り（クリックノイズ防止のエンベロープ）
        self.assertLess(abs(samples[0]), 0.01)
        self.assertEqual(samples[-1], 0.0)

    def test_ensure_wav_generates_and_caches(self):
        with tempfile.TemporaryDirectory() as d:
            path = ensure_cuckoo_wav(Path(d))
            self.assertTrue(path.exists())
            with wave.open(str(path), "rb") as wav:
                self.assertEqual(wav.getnchannels(), 1)
                self.assertEqual(wav.getsampwidth(), 2)
                self.assertEqual(wav.getframerate(), 48000)
                frames = wav.readframes(wav.getnframes())
                self.assertAlmostEqual(
                    wav.getnframes() / 48000, cuckoo_duration_sec(), places=2
                )
            values = struct.unpack(f"<{len(frames) // 2}h", frames)
            peak = max(abs(v) for v in values) / 32767
            self.assertAlmostEqual(peak, 0.7, places=2)
            # 2回目はキャッシュを再利用（mtime が変わらない）
            mtime = path.stat().st_mtime_ns
            again = ensure_cuckoo_wav(Path(d))
            self.assertEqual(again, path)
            self.assertEqual(path.stat().st_mtime_ns, mtime)


class ClampTest(unittest.TestCase):
    def test_clamp_volume(self):
        self.assertEqual(clamp_volume(0.15), 0.15)
        self.assertEqual(clamp_volume(1.0), MAX_VOLUME)
        self.assertEqual(clamp_volume(0.0), MIN_VOLUME)
        self.assertIsNone(clamp_volume("0.15"))
        self.assertIsNone(clamp_volume(True))
        self.assertIsNone(clamp_volume(math.nan))
        self.assertIsNone(clamp_volume(math.inf))
        self.assertIsNone(clamp_volume(None))

    def test_clamp_repeat(self):
        self.assertEqual(clamp_repeat(2), 2)
        self.assertEqual(clamp_repeat(99), 4)
        self.assertEqual(clamp_repeat(0), 1)
        self.assertIsNone(clamp_repeat(1.5))
        self.assertIsNone(clamp_repeat("2"))
        self.assertIsNone(clamp_repeat(True))
        self.assertIsNone(clamp_repeat(None))


class PlaybackOptionsTest(unittest.TestCase):
    def test_no_volume_no_filter(self):
        self.assertEqual(build_playback_ffmpeg_options(), "-loglevel panic")
        self.assertEqual(
            build_playback_ffmpeg_options(None, None), "-loglevel panic"
        )
        self.assertEqual(
            build_playback_ffmpeg_options(None, 1.0), "-loglevel panic"
        )

    def test_volume_filter(self):
        self.assertEqual(
            build_playback_ffmpeg_options(None, 0.15),
            '-loglevel panic -af "volume=0.150"',
        )

    def test_volume_merges_with_effects_into_single_af(self):
        options = build_playback_ffmpeg_options({"loud": True}, 0.15)
        self.assertEqual(options.count("-af"), 1)
        self.assertIn("volume=1.3", options)
        self.assertIn("volume=0.150", options)

    def test_invalid_volume_ignored(self):
        for bad in (0, -0.5, 2.0, True, "0.15"):
            self.assertEqual(
                build_playback_ffmpeg_options(None, bad), "-loglevel panic"
            )


class AnnounceHttpTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.calls = []

        async def announce_func(guild_id, voice_channel_id, sound, repeat, volume):
            self.calls.append((guild_id, voice_channel_id, sound, repeat, volume))
            if voice_channel_id == 999:
                return {"status": "no_session"}, 409
            return {"status": "queued"}, 200

        self.server = InternalApiServer(
            mock.AsyncMock(),
            mock.AsyncMock(),
            announce_func=announce_func,
            secret=SECRET,
        )
        self.client = TestClient(TestServer(self.server.app))
        await self.client.start_server()
        self.headers = {"X-TTS-Internal-Secret": SECRET}

    async def asyncTearDown(self):
        await self.client.close()

    async def test_auth_required(self):
        body = {
            "guild_id": "1",
            "voice_channel_id": "10",
            "sound": "cuckoo",
            "repeat": 2,
            "volume": 0.15,
        }
        resp = await self.client.post("/internal/tts/announce", json=body)
        self.assertEqual(resp.status, 401)
        resp = await self.client.post(
            "/internal/tts/announce",
            json=body,
            headers={"X-TTS-Internal-Secret": "wrong"},
        )
        self.assertEqual(resp.status, 401)
        self.assertEqual(self.calls, [])

    async def test_queued_with_string_ids(self):
        # NENELoBo #204 の tts-link.js announce() と同じペイロード形
        resp = await self.client.post(
            "/internal/tts/announce",
            json={
                "guild_id": "1",
                "voice_channel_id": "10",
                "sound": "cuckoo",
                "repeat": 2,
                "volume": 0.15,
            },
            headers=self.headers,
        )
        self.assertEqual(resp.status, 200)
        self.assertEqual((await resp.json())["status"], "queued")
        self.assertEqual(self.calls, [(1, 10, "cuckoo", 2, 0.15)])

    async def test_no_session_passthrough(self):
        resp = await self.client.post(
            "/internal/tts/announce",
            json={
                "guild_id": "1",
                "voice_channel_id": "999",
                "sound": "cuckoo",
                "repeat": 1,
                "volume": 0.15,
            },
            headers=self.headers,
        )
        self.assertEqual(resp.status, 409)
        self.assertEqual((await resp.json())["status"], "no_session")

    async def test_repeat_volume_clamped_server_side(self):
        resp = await self.client.post(
            "/internal/tts/announce",
            json={
                "guild_id": 1,
                "voice_channel_id": 10,
                "sound": "cuckoo",
                "repeat": 99,
                "volume": 1.0,
            },
            headers=self.headers,
        )
        self.assertEqual(resp.status, 200)
        self.assertEqual(self.calls, [(1, 10, "cuckoo", 4, MAX_VOLUME)])

    async def test_defaults(self):
        resp = await self.client.post(
            "/internal/tts/announce",
            json={"guild_id": 1, "voice_channel_id": 10, "sound": "cuckoo"},
            headers=self.headers,
        )
        self.assertEqual(resp.status, 200)
        self.assertEqual(self.calls, [(1, 10, "cuckoo", 1, 0.15)])

    async def test_invalid_inputs(self):
        cases = [
            ({"guild_id": "x", "voice_channel_id": 10, "sound": "cuckoo"}, "invalid_id"),
            ({"guild_id": 1, "voice_channel_id": 10, "sound": "../etc/passwd"}, "unsupported_sound"),
            ({"guild_id": 1, "voice_channel_id": 10, "sound": "bell"}, "unsupported_sound"),
            ({"guild_id": 1, "voice_channel_id": 10}, "unsupported_sound"),
            (
                {"guild_id": 1, "voice_channel_id": 10, "sound": "cuckoo", "repeat": "2"},
                "invalid_repeat",
            ),
            (
                {"guild_id": 1, "voice_channel_id": 10, "sound": "cuckoo", "volume": "loud"},
                "invalid_volume",
            ),
        ]
        for body, status in cases:
            resp = await self.client.post(
                "/internal/tts/announce", json=body, headers=self.headers
            )
            self.assertEqual(resp.status, 400, body)
            self.assertEqual((await resp.json())["status"], status, body)
        self.assertEqual(self.calls, [])

    async def test_not_available_without_announce_func(self):
        server = InternalApiServer(mock.AsyncMock(), mock.AsyncMock(), secret=SECRET)
        client = TestClient(TestServer(server.app))
        await client.start_server()
        try:
            resp = await client.post(
                "/internal/tts/announce",
                json={"guild_id": 1, "voice_channel_id": 10, "sound": "cuckoo"},
                headers=self.headers,
            )
            self.assertEqual(resp.status, 501)
        finally:
            await client.close()


class FakeVoiceClient:
    def __init__(self, connected=True):
        self.connected = connected

    def is_connected(self):
        return self.connected


def make_cog():
    cog = object.__new__(VoiceCog)
    cog.logger = logging.getLogger("test.voice.announce")
    cog.voice_clients = {}
    cog.audio_engine = mock.Mock()
    cog.audio_engine.enqueue_play_waiting = mock.AsyncMock()
    cog.audio_engine.generate_group_id = lambda guild_id: f"group-{guild_id}"
    return cog


class AnnounceSoundCogTest(unittest.IsolatedAsyncioTestCase):
    async def test_no_session(self):
        cog = make_cog()
        result, status = await cog.announce_sound(1, 10, "cuckoo", 2, 0.15)
        self.assertEqual((result["status"], status), ("no_session", 409))
        cog.audio_engine.enqueue_play_waiting.assert_not_awaited()

    async def test_disconnected_session_is_no_session(self):
        cog = make_cog()
        cog.voice_clients[(1, 10)] = FakeVoiceClient(connected=False)
        result, status = await cog.announce_sound(1, 10, "cuckoo", 1, 0.15)
        self.assertEqual((result["status"], status), ("no_session", 409))

    async def test_unsupported_sound(self):
        cog = make_cog()
        cog.voice_clients[(1, 10)] = FakeVoiceClient()
        result, status = await cog.announce_sound(1, 10, "bell", 1, 0.15)
        self.assertEqual((result["status"], status), ("unsupported_sound", 400))
        cog.audio_engine.enqueue_play_waiting.assert_not_awaited()

    async def test_queued_repeat_items_carry_voice_channel_id_and_volume(self):
        cog = make_cog()
        cog.voice_clients[(1, 10)] = FakeVoiceClient()
        with tempfile.TemporaryDirectory() as d:
            with mock.patch.dict("os.environ", {"TTS_ANNOUNCE_SOUND_DIR": d}):
                result, status = await cog.announce_sound(1, 10, "cuckoo", 3, 0.15)
            self.assertEqual((result["status"], status), ("queued", 200))
            calls = cog.audio_engine.enqueue_play_waiting.await_args_list
            self.assertEqual(len(calls), 3)
            for seq, call in enumerate(calls):
                item = call.args[0]
                # voice_channel_id 欠落は過去2回の無音バグ。必ず固定する
                self.assertEqual(item["guild_id"], 1)
                self.assertEqual(item["voice_channel_id"], 10)
                self.assertEqual(item["group_id"], "group-1")
                self.assertEqual(item["sequence_number"], seq)
                self.assertEqual(item["total_segments"], 3)
                self.assertEqual(item["volume"], 0.15)
                self.assertTrue(Path(item["file_path"]).exists())


if __name__ == "__main__":
    unittest.main()
