import logging
import sys
import unittest
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import discord

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import cogs.voice as voice_module
from cogs.voice import VoiceCog
from services.audio_engine import _SEGMENT_SKIP_TIMEOUT


class RecordingEngine:
    def __init__(self):
        self.play_waiting_items = []
        self.enqueued_items = []
        self.cache_manager = SimpleNamespace(
            get_cache_path=lambda *args: Path("/nonexistent/cache.wav")
        )

    def generate_group_id(self, guild_id):
        return f"group-{guild_id}"

    async def enqueue_play_waiting(self, item):
        self.play_waiting_items.append(item)

    async def enqueue(self, item):
        self.enqueued_items.append(item)


class ExVoiceTest(unittest.IsolatedAsyncioTestCase):
    async def test_ex_keyword_item_carries_voice_channel_id(self):
        guild_id = 1
        voice_channel_id = 10
        author_id = 501
        key = (guild_id, voice_channel_id)
        text_channel = SimpleNamespace(id=99)

        cog = object.__new__(VoiceCog)
        cog.logger = logging.getLogger("test.ex_voice")
        cog.voice_clients = {key: SimpleNamespace()}
        cog.text_channels = {key: text_channel}
        # 連続発言扱いにして名前セグメントを付けない
        cog.last_speaker_id = {key: author_id}
        cog.last_speak_time = {key: datetime.now(timezone.utc)}
        cog.se_keywords = {"やったぜ": "Extra/EX_Voice/やったぜ.wav"}
        cog.dict_manager = mock.MagicMock()
        cog.user_dict_manager = None
        cog.audio_engine = RecordingEngine()
        cog.bot = SimpleNamespace(process_commands=mock.AsyncMock())
        cog.get_style = lambda user_id, gid: ("uuid", 0)

        member = mock.MagicMock(spec=discord.Member)
        member.id = author_id
        member.bot = False
        member.display_name = "たろう"
        member.voice = SimpleNamespace(channel=SimpleNamespace(id=voice_channel_id))

        message = SimpleNamespace(
            author=member,
            guild=SimpleNamespace(id=guild_id),
            channel=text_channel,
            content="やったぜ",
        )

        with mock.patch.object(
            voice_module.logic,
            "process_text",
            side_effect=lambda text, *args, **kwargs: text,
        ):
            await cog.on_message(message)

        self.assertEqual(len(cog.audio_engine.play_waiting_items), 1)
        item = cog.audio_engine.play_waiting_items[0]
        self.assertEqual(item["file_path"], "Extra/EX_Voice/やったぜ.wav")
        # 再生側は voice_channel_id でセッションを引くため必須
        self.assertEqual(item.get("voice_channel_id"), voice_channel_id)

    def test_segment_skip_timeout_covers_cold_start_synthesis(self):
        # 合成APIのtimeoutは60秒。再生側がそれより先に諦めると
        # スリープ明けのコールドスタートでセグメントが捨てられる。
        self.assertGreaterEqual(_SEGMENT_SKIP_TIMEOUT, 90.0)


if __name__ == "__main__":
    unittest.main()
