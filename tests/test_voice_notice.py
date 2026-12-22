import logging
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from cogs.voice import VoiceCog
from services.child_pool import ChildPool


class FakeVoiceClient:
    def __init__(self):
        self.connected = True

    def is_connected(self):
        return self.connected

    def is_playing(self):
        return False

    async def disconnect(self):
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
        self.name = "guild"
        self.channels = {}
        self.me = SimpleNamespace(id=100)

    def get_channel(self, channel_id):
        return self.channels.get(channel_id)


def make_member(member_id=501, guild=None, display_name="たろう"):
    return SimpleNamespace(
        id=member_id,
        bot=False,
        guild=guild,
        display_name=display_name,
    )


def make_state(channel, self_video=False, self_stream=False):
    return SimpleNamespace(
        channel=channel, self_video=self_video, self_stream=self_stream
    )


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
    cog.audio_engine.wait_engine_ready = mock.AsyncMock(return_value=True)
    cog.audio_engine.enqueue = mock.AsyncMock()
    cog.config_store = mock.Mock()
    cog.config_store.get_auto_join_config = lambda guild_id: None
    cog.user_dict_manager = mock.Mock()
    cog.user_dict_manager.get_user_data = lambda user_id: ("たろうさん", None)
    cog.dict_manager = mock.Mock()
    cog.get_style = lambda user_id, guild_id=None: ("uuid", 0)
    guild = FakeGuild(1)
    guild.channels = {
        10: FakeChannel(10, "入口VC"),
        11: FakeChannel(11, "vc1-chat"),
        20: FakeChannel(20, "生成VC"),
        21: FakeChannel(21, "vc2-chat"),
    }
    cog.bot = mock.Mock()
    cog.bot.user = SimpleNamespace(id=100)
    cog.bot.get_guild = lambda guild_id: guild if guild_id == 1 else None
    return cog, guild


def enqueued(cog):
    return [
        (call.args[0]["voice_channel_id"], call.args[0]["content"])
        for call in cog.audio_engine.enqueue.call_args_list
    ]


class VoiceNoticeTest(unittest.IsolatedAsyncioTestCase):
    async def test_move_in_announces_join(self):
        """temp-voice: 入口VCから生成VCへの移動でも参加通知を読む。"""
        cog, guild = make_cog()
        member = make_member(guild=guild)
        await cog.start_internal_session(1, 20, 21)
        await cog._pending_internal_starts[(1, 20)]
        cog.audio_engine.enqueue.reset_mock()

        await cog.on_voice_state_update(
            member,
            make_state(guild.channels[10]),
            make_state(guild.channels[20]),
        )
        self.assertEqual(enqueued(cog), [(20, "たろうさんが参加しました")])

    async def test_move_out_announces_leave(self):
        """対象VCから別のVCへの移動でも退出通知を読む。"""
        cog, guild = make_cog()
        member = make_member(guild=guild)
        other = make_member(502, guild=guild)
        guild.channels[20].members = [member, other]
        await cog.start_internal_session(1, 20, 21)
        await cog._pending_internal_starts[(1, 20)]
        cog.audio_engine.enqueue.reset_mock()

        guild.channels[20].members = [other]
        await cog.on_voice_state_update(
            member,
            make_state(guild.channels[20]),
            make_state(guild.channels[10]),
        )
        self.assertEqual(enqueued(cog), [(20, "たろうさんが退出しました")])

    async def test_move_between_sessions_announces_both(self):
        """移動元・移動先の両方にセッションがあれば退出と参加の両方。"""
        cog, guild = make_cog()
        member = make_member(guild=guild)
        other = make_member(502, guild=guild)
        guild.channels[10].members = [member, other]
        await cog.connect_session(guild, guild.channels[10], guild.channels[11])
        # 子が足りないので2つ目は手動でセッション状態だけ作る
        cog.voice_clients[(1, 20)] = FakeVoiceClient()
        cog.voice_channels[(1, 20)] = guild.channels[20]
        cog.announced_members[(1, 20)] = set()
        cog.audio_engine.enqueue.reset_mock()

        guild.channels[10].members = [other]
        await cog.on_voice_state_update(
            member,
            make_state(guild.channels[10]),
            make_state(guild.channels[20]),
        )
        self.assertEqual(
            enqueued(cog),
            [(10, "たろうさんが退出しました"), (20, "たろうさんが参加しました")],
        )

    async def test_internal_start_announces_present_members_once(self):
        """開始時点で在室している人間は開始時に1回だけ通知する。

        入室イベントが後から届いても二重に読まない。
        """
        cog, guild = make_cog()
        member = make_member(guild=guild)
        guild.channels[20].members = [member]

        result, status = await cog.start_internal_session(1, 20, 21)
        await cog._pending_internal_starts[(1, 20)]
        self.assertEqual((result["status"], status), ("accepted", 202))
        self.assertEqual(enqueued(cog), [(20, "たろうさんが参加しました")])

        # 遅れて届いた入室イベントでは二重に読まない
        await cog.on_voice_state_update(
            member,
            make_state(guild.channels[10]),
            make_state(guild.channels[20]),
        )
        self.assertEqual(enqueued(cog), [(20, "たろうさんが参加しました")])

        # already_active の再送でも増えない
        result, _ = await cog.start_internal_session(1, 20, 21)
        self.assertEqual(result["status"], "already_active")
        self.assertEqual(len(enqueued(cog)), 1)

    async def test_rejoin_after_leave_announces_again(self):
        cog, guild = make_cog()
        member = make_member(guild=guild)
        other = make_member(502, guild=guild)
        guild.channels[20].members = [member, other]
        await cog.start_internal_session(1, 20, 21)
        await cog._pending_internal_starts[(1, 20)]
        cog.audio_engine.enqueue.reset_mock()

        guild.channels[20].members = [other]
        await cog.on_voice_state_update(
            member, make_state(guild.channels[20]), make_state(None)
        )
        guild.channels[20].members = [member, other]
        await cog.on_voice_state_update(
            member, make_state(None), make_state(guild.channels[20])
        )
        self.assertEqual(
            enqueued(cog),
            [(20, "たろうさんが退出しました"), (20, "たろうさんが参加しました")],
        )

    async def test_manual_join_does_not_announce_present_members(self):
        """手動/join の接続アナウンスと二重にしない。"""
        cog, guild = make_cog()
        member = make_member(guild=guild)
        guild.channels[10].members = [member]
        await cog.connect_session(guild, guild.channels[10], guild.channels[11])
        self.assertEqual(enqueued(cog), [])
        # 遅れて届いた入室イベントでも読まない
        await cog.on_voice_state_update(
            member, make_state(None), make_state(guild.channels[10])
        )
        self.assertEqual(enqueued(cog), [])

    async def test_camera_notice_still_works(self):
        cog, guild = make_cog()
        member = make_member(guild=guild)
        guild.channels[20].members = [member]
        await cog.start_internal_session(1, 20, 21)
        await cog._pending_internal_starts[(1, 20)]
        cog.audio_engine.enqueue.reset_mock()

        await cog.on_voice_state_update(
            member,
            make_state(guild.channels[20], self_video=False),
            make_state(guild.channels[20], self_video=True),
        )
        self.assertEqual(
            enqueued(cog), [(20, "たろうさんがカメラを開始しました")]
        )


if __name__ == "__main__":
    unittest.main()
