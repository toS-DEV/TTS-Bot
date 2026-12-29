import asyncio
import logging
import os
from datetime import datetime, timezone
from typing import TypedDict, cast

import discord
from discord import app_commands
from discord.ext import commands

import utils.text_processor as logic
from models.voice_style import Models
from services.announce_sound import SUPPORTED_SOUNDS, ensure_cuckoo_wav
from services.audio_engine import AudioEngine
from services.child_manager import ChildManager
from services.child_pool import ChildEntry, ChildPool, ChildTokenStore, SessionKey
from services.config_store import ConfigStore
from services.dictionary_manager import DictionaryManager
from services.user_dictionary_manager import UserDictionaryManager


class VoiceStyle(TypedDict):
    uuid: str
    style_id: int


class VoiceCog(commands.Cog):
    """VCの参加・切断・読み上げイベント監視を行う Cog"""

    def __init__(
        self,
        bot: commands.Bot,
        audio_engine: AudioEngine,
        logger: logging.Logger,
        user_dict_manager: UserDictionaryManager | None = None,
        dict_manager: DictionaryManager | None = None,
        config_store: ConfigStore | None = None,
    ):
        self.bot = bot
        self.audio_engine = audio_engine
        self.logger = logger.getChild("voice")
        self.config_store = config_store or ConfigStore(logger=self.logger)
        self.dict_manager = dict_manager or DictionaryManager()
        self.user_dict_manager = user_dict_manager or getattr(bot, "user_dict_manager", None)
        # セッションは (guild_id, voice_channel_id) 単位。
        # 同一ギルドの複数VCを子Botで同時に読み上げられる。
        self.text_channels: dict[SessionKey, discord.TextChannel] = {}
        self.voice_clients: dict[SessionKey, discord.VoiceClient] = {}
        self.voice_channels: dict[SessionKey, discord.VoiceChannel] = {}
        self.session_child: dict[SessionKey, ChildEntry] = {}
        # セッションの開始経路: "manual"（/join）/ "autojoin" / "internal"
        # （NENELoBo temp-voice 連携の内部API）。内部APIの停止通知で
        # 手動セッションを切らないための区別。
        self.session_origin: dict[SessionKey, str] = {}
        # セッションごとに「参加通知済み」の人間メンバーID。
        # temp-voice では入室イベントと内部APIの開始通知が競合し、
        # どちらが先でも参加通知が1回だけ読まれるようにするための記録。
        self.announced_members: dict[SessionKey, set[int]] = {}
        # 内部API開始のうち、エンジン起床待ち〜接続を背景で進めている
        # もの。NENELoBo側のHTTPタイムアウト（3秒＋リトライ1回）と
        # 衝突しないよう、開始応答は即返して接続は非同期に行う。
        self._pending_internal_starts: dict[SessionKey, asyncio.Task[None]] = {}
        self.last_speaker_id: dict[SessionKey, int] = {}
        self.last_speak_time: dict[SessionKey, datetime] = {}
        self.child_pool = ChildPool()
        self.child_manager = ChildManager(
            self.child_pool,
            ChildTokenStore(),
            self.logger,
            on_child_voice_disconnect=self._on_child_voice_disconnect,
        )

        self.se_dir = "Extra/EX_Voice"
        self._update_se_keywords()

    def _update_se_keywords(self):
        self.se_keywords = {}
        self._se_dir_mtime = None
        if os.path.exists(self.se_dir):
            self._se_dir_mtime = os.path.getmtime(self.se_dir)
            for file in os.listdir(self.se_dir):
                if file.endswith((".wav", ".mp3")):
                    name = os.path.splitext(file)[0]
                    self.se_keywords[name] = os.path.join(self.se_dir, file)
        self.logger.info(
            f"EXボイス: {len(self.se_keywords)}件を読み込みました ({self.se_dir})"
        )

    def _reload_se_keywords_if_changed(self):
        """EX_Voice フォルダにファイルが増減したら再起動なしで拾う。"""
        try:
            mtime = os.path.getmtime(getattr(self, "se_dir", ""))
        except (OSError, TypeError, ValueError):
            return
        if mtime != getattr(self, "_se_dir_mtime", None):
            self._update_se_keywords()

    @staticmethod
    def _parse_style_pref(value: object) -> tuple[str, int] | None:
        """保存済みスタイル設定 {"uuid": ..., "style_id": ...} を検証して返す。"""
        if not isinstance(value, dict):
            return None
        s_dict = cast(VoiceStyle, value)
        uuid = s_dict.get("uuid")
        if not isinstance(uuid, str) or not uuid:
            return None
        try:
            return uuid, int(s_dict["style_id"])
        except (KeyError, TypeError, ValueError):
            return None

    def get_style(
        self, user_id: int, guild_id: int | None = None
    ) -> tuple[str, int]:
        """実際に使うスタイルを (uuid, style_id) で返す。

        優先順位: ユーザーが明示設定したスタイル > ギルドのデフォルト
        > Models のデフォルト。has_pref で明示設定の有無を見るのは、
        get_pref が未設定時にデフォルトを書き込んでしまい、
        ギルド設定より優先されてしまうのを防ぐため。
        """
        if self.config_store.has_pref(user_id, "style"):
            parsed = self._parse_style_pref(
                self.config_store.get_user_pref(user_id, "style")
            )
            if parsed is not None:
                return parsed
        if guild_id is not None:
            parsed = self._parse_style_pref(
                self.config_store.get_guild_pref(guild_id, "style")
            )
            if parsed is not None:
                return parsed
        return Models.get_default_style()

    def _cleanup_session(self, key: SessionKey) -> None:
        """切断時にセッション単位の状態をすべて破棄する（冪等）。"""
        self.text_channels.pop(key, None)
        self.voice_clients.pop(key, None)
        self.voice_channels.pop(key, None)
        self.session_child.pop(key, None)
        self.session_origin.pop(key, None)
        self.announced_members.pop(key, None)
        self.last_speaker_id.pop(key, None)
        self.last_speak_time.pop(key, None)
        self.child_pool.release(key)
        self.audio_engine.clear_session_data(key)
        self.audio_engine.notify_session_ended(key)

    def _cleanup_guild(self, guild_id: int) -> None:
        for key in [k for k in self.voice_clients if k[0] == guild_id]:
            self._cleanup_session(key)

    async def _on_child_voice_disconnect(self, child_id: int) -> None:
        for key, entry in list(self.session_child.items()):
            if entry.child_id == child_id:
                self._cleanup_session(key)
                self.logger.info(
                    f"Child bot disconnected from VC; cleaned up session {key}"
                )

    def get_voice_client(self, key: SessionKey) -> discord.VoiceClient | None:
        return self.voice_clients.get(key)

    async def connect_session(
        self,
        guild: discord.Guild,
        channel: discord.VoiceChannel,
        text_channel: discord.TextChannel,
        origin: str = "manual",
    ) -> tuple[discord.VoiceClient, ChildEntry] | None:
        """空き子Bot（無ければ親自身）をリースしてVCへ接続する。

        既に同じVCのセッションがあればそれを返す。その場合テキスト
        チャンネルを差し替えるのは手動 /join のときだけ（内部APIや
        自動参加が既存セッションの読み上げ対象を奪わないため）。
        空きが無ければ None。
        """
        key: SessionKey = (guild.id, channel.id)
        existing = self.voice_clients.get(key)
        if existing is not None and existing.is_connected():
            if origin == "manual":
                self.text_channels[key] = text_channel
            return existing, self.session_child[key]

        entry = self.child_pool.acquire(key)
        if entry is None:
            return None
        try:
            # エンジンが生成可能になってからVCへ入る。起きていれば
            # 即座に通り、タイムアウトしても接続自体は続行する
            # （読み上げが全く始まらない事態を避けるため）。
            await self.audio_engine.wait_engine_ready()
            if entry.is_parent:
                vc = await channel.connect()
            else:
                client = entry.client
                if not isinstance(client, discord.Client):
                    raise RuntimeError("child client is not running")
                child_guild = client.get_guild(guild.id)
                if child_guild is None:
                    raise RuntimeError("child bot is not in this guild")
                child_channel = child_guild.get_channel(channel.id)
                if not isinstance(child_channel, discord.VoiceChannel):
                    raise RuntimeError("child bot cannot see the voice channel")
                vc = await child_channel.connect()
        except BaseException:
            self.child_pool.release(key)
            raise
        self.voice_clients[key] = vc
        self.voice_channels[key] = channel
        self.text_channels[key] = text_channel
        self.session_child[key] = entry
        self.session_origin[key] = origin
        # 接続時点で既に居る人間は「通知済み」として記録する。
        # manual / autojoin では接続アナウンスが代わりになり、
        # internal では start_internal_session がこの分を読み上げる。
        # 入室イベントが後から届いても二重に読まない。
        self.announced_members[key] = {
            m.id
            for m in getattr(channel, "members", [])
            if not getattr(m, "bot", False)
        }
        # セッション中はエンジンを寝かせない。開始直後の1回で
        # スリープ明けも兼ねる（失敗してもセッションは壊れない）。
        self.audio_engine.notify_session_started(key)
        return vc, entry

    async def _enqueue_member_notice(
        self,
        member: discord.Member,
        guild_id: int,
        voice_channel_id: int,
        action_text: str,
    ) -> None:
        """「○○さんが参加しました」等のメンバー通知をキューへ入れる。"""
        user_reading, user_effect = (
            self.user_dict_manager.get_user_data(member.id)
            if self.user_dict_manager
            else (None, None)
        )
        name_effects: dict[str, bool] = {}
        if user_effect:
            name_effects[user_effect] = True
        if user_reading:
            name_to_read = user_reading
        else:
            clean_name = logic.process_name(
                member.display_name,
                self.dict_manager,
                guild_id=guild_id,
                user_id=member.id,
            )
            name_to_read = f"{clean_name if clean_name else '名無し'}さん"
        style_uuid, style_id = self.get_style(member.id, guild_id)
        await self.audio_engine.enqueue(
            {
                "guild_id": guild_id,
                "voice_channel_id": voice_channel_id,
                "author_id": member.id,
                "content": f"{name_to_read}{action_text}",
                "style_uuid": style_uuid,
                "style_id": style_id,
                "sequence_number": 0,
                "total_segments": 1,
                "effects": cast(dict[str, bool] | None, name_effects),
            }
        )

    # ------------------------------------------------------------------
    # 内部API（NENELoBo temp-voice 連携）からの開始・停止
    # ------------------------------------------------------------------
    def bot_user_ids(self) -> list[int]:
        """親＋現在ログイン中の子BotのユーザーID一覧。

        NENELoBo が一時VC・聞き専テキストの権限上書きへ含めるための
        一覧。/child add・remove の結果をそのまま反映するので、
        NENELoBo 側にIDを手書きさせる必要がない。ログイン完了
        （ready）前の子はまだVCへ入れないため含めない。
        """
        ids: list[int] = []
        parent_user = getattr(self.bot, "user", None)
        if parent_user is not None and getattr(parent_user, "id", None):
            ids.append(int(parent_user.id))
        for entry in self.child_pool.children():
            if entry.ready and entry.child_id not in ids:
                ids.append(entry.child_id)
        return ids

    async def start_internal_session(
        self, guild_id: int, voice_channel_id: int, text_channel_id: int
    ) -> tuple[dict, int]:
        """一時VCの聞き専テキスト読み上げを開始する（冪等）。

        戻り値は (status dict, HTTP status)。既存セッションがある場合:
        - internal 起源なら聞き専テキストの差し替えだけして already_active
          （聞き専が作り直された場合に追随するため）
        - manual / autojoin 起源なら上書きせず conflict（409）。
          手動で始めた読み上げを自動連携が奪わないため。
        子Bot（親フォールバック含む）が足りなければ no_free_child（503）。
        """
        key: SessionKey = (guild_id, voice_channel_id)
        existing = self.voice_clients.get(key)
        if existing is not None and existing.is_connected():
            origin = self.session_origin.get(key, "manual")
            if origin != "internal":
                return (
                    {"status": "conflict", "origin": origin},
                    409,
                )
            guild = self.bot.get_guild(guild_id)
            text_channel = guild.get_channel(text_channel_id) if guild else None
            if text_channel is None:
                return ({"status": "text_channel_not_found"}, 404)
            self.text_channels[key] = text_channel
            return ({"status": "already_active"}, 200)

        guild = self.bot.get_guild(guild_id)
        if guild is None:
            return ({"status": "guild_not_found"}, 404)
        channel = guild.get_channel(voice_channel_id)
        if channel is None or not hasattr(channel, "connect"):
            return ({"status": "voice_channel_not_found"}, 404)
        text_channel = guild.get_channel(text_channel_id)
        if text_channel is None:
            return ({"status": "text_channel_not_found"}, 404)

        # エンジン起床待ちで接続まで時間がかかることがあるため、
        # 開始は背景タスクで進めて応答は即返す。NENELoBo側のHTTP
        # タイムアウト（3秒＋リトライ1回）と衝突させないためで、
        # 再送が来ても pending 中なら二重に開始しない。
        pending = self._pending_starts()
        task = pending.get(key)
        if task is not None and not task.done():
            return ({"status": "accepted"}, 202)
        self.audio_engine.start()
        task = asyncio.get_running_loop().create_task(
            self._run_internal_start(guild, channel, text_channel),
            name=f"tts-internal-start-{guild_id}-{voice_channel_id}",
        )
        pending[key] = task
        return ({"status": "accepted"}, 202)

    def _pending_starts(self) -> dict[SessionKey, asyncio.Task[None]]:
        pending = getattr(self, "_pending_internal_starts", None)
        if pending is None:
            pending = {}
            self._pending_internal_starts = pending
        return pending

    async def _run_internal_start(self, guild, channel, text_channel) -> None:
        guild_id = guild.id
        voice_channel_id = channel.id
        key: SessionKey = (guild_id, voice_channel_id)
        try:
            # 開始時点で既にVCにいる人間（temp-voice では入口から移動して
            # きた所有者など）は、入室イベントがセッション作成より先に
            # 処理されて参加通知を逃していることがある。開始時に読み上げる。
            present_members = [
                m
                for m in getattr(channel, "members", [])
                if not getattr(m, "bot", False)
            ]
            try:
                connected = await self.connect_session(
                    guild, channel, text_channel, origin="internal"
                )
            except asyncio.CancelledError:
                raise
            except Exception:
                self.logger.exception(
                    f"Internal API: failed to connect to VC {voice_channel_id}"
                )
                return
            if connected is None:
                self.logger.warning(
                    f"Internal API: no free child for VC {voice_channel_id}"
                )
                return
            _vc, entry = connected
            for member in present_members:
                await self._enqueue_member_notice(
                    member, guild_id, voice_channel_id, "が参加しました"
                )
            self.logger.info(
                f"Internal API: started reading #{text_channel} in VC "
                f"{voice_channel_id} (担当: {entry.public_label()})"
            )
        finally:
            self._pending_starts().pop(key, None)

    async def stop_internal_session(
        self, guild_id: int, voice_channel_id: int
    ) -> tuple[dict, int]:
        """内部API起源のセッションだけを止める（冪等）。

        セッションが無ければ not_active。manual / autojoin 起源なら
        切断せず conflict を返す（部屋が空になっても手動セッションは
        従来の無人自動切断に任せる）。
        """
        key: SessionKey = (guild_id, voice_channel_id)
        # 起床待ち〜接続の背景タスクが残っていたら止める。
        # 部屋が空になった後に遅れて入ってこないようにするため。
        pending_task = self._pending_starts().pop(key, None)
        if pending_task is not None and not pending_task.done():
            pending_task.cancel()
            try:
                await pending_task
            except asyncio.CancelledError:
                pass
            self._cleanup_session(key)
            return ({"status": "stopped"}, 200)
        vc = self.voice_clients.get(key)
        if vc is None:
            return ({"status": "not_active"}, 200)
        origin = self.session_origin.get(key, "manual")
        if origin != "internal":
            return ({"status": "conflict", "origin": origin}, 409)
        try:
            if vc.is_connected():
                await vc.disconnect()
        except Exception:
            self.logger.exception(
                f"Internal API: failed to disconnect VC {voice_channel_id}"
            )
        self._cleanup_session(key)
        self.logger.info(
            f"Internal API: stopped reading in VC {voice_channel_id}"
        )
        return ({"status": "stopped"}, 200)

    def session_key_for_member(
        self, guild_id: int, member: discord.Member
    ) -> SessionKey | None:
        """メンバーが居るVCのセッションキー。無ければギルド内唯一のもの。"""
        if member.voice and member.voice.channel:
            key = (guild_id, member.voice.channel.id)
            if key in self.voice_clients:
                return key
        keys = [k for k in self.voice_clients if k[0] == guild_id]
        return keys[0] if len(keys) == 1 else None

    def connected_voice_channel_ids(self, guild_id: int) -> list[int]:
        """読み上げセッションが接続中のVC ID一覧（Bump通知の宛先）。"""
        return [
            key[1]
            for key, vc in self.voice_clients.items()
            if key[0] == guild_id and vc.is_connected()
        ]

    async def announce_sound(
        self,
        guild_id: int,
        voice_channel_id: int,
        sound: str,
        repeat: int,
        volume: float,
    ) -> tuple[dict, int]:
        """通知音（鳩時計）をセッションのあるVCで鳴らす（内部API用）。

        NENELoBo ポモドーロのフェーズ切替通知。セッションが無ければ
        自動入室せず no_session（409）を返す。repeat 回分を1グループの
        セグメントとして順に投入するので、読み上げキュー内でも
        順序が保たれる。再生アイテムには voice_channel_id が必須
        （無いと再生先セッションを引けず捨てられる。EXボイス・Bumpで
        踏んだ不具合の再発防止）。
        """
        if sound not in SUPPORTED_SOUNDS:
            return ({"status": "unsupported_sound"}, 400)
        key: SessionKey = (guild_id, voice_channel_id)
        vc = self.voice_clients.get(key)
        if vc is None or not vc.is_connected():
            return ({"status": "no_session"}, 409)
        try:
            sound_path = str(ensure_cuckoo_wav())
        except OSError:
            self.logger.exception("Failed to prepare announce sound")
            return ({"status": "sound_unavailable"}, 500)
        group_id = self.audio_engine.generate_group_id(guild_id)
        for seq in range(repeat):
            await self.audio_engine.enqueue_play_waiting(
                {
                    "guild_id": guild_id,
                    "voice_channel_id": voice_channel_id,
                    "group_id": group_id,
                    "file_path": sound_path,
                    "sequence_number": seq,
                    "total_segments": repeat,
                    "effects": None,
                    "volume": volume,
                }
            )
        self.logger.info(
            f"Announce sound queued: {sound} x{repeat} volume={volume} "
            f"guild={guild_id} vc={voice_channel_id}"
        )
        return ({"status": "queued"}, 200)

    # ------------------------------------------------------------------
    # 自動参加 & ボイス状態更新イベント
    # ------------------------------------------------------------------
    @commands.Cog.listener()
    async def on_voice_state_update(
        self, member: discord.Member, before: discord.VoiceState, after: discord.VoiceState
    ) -> None:
        """ユーザーのVC入退出を監視し、自動参加および無人切断を行う"""
        # Bot 自身が VC から切断された場合（管理者に切断された等）は、
        # member.bot の早期 return より前に状態をクリーンアップする。
        # 自分で disconnect() した場合もこのイベントが来るが、
        # _cleanup_guild は冪等なので二重実行しても問題ない。
        if (
            self.bot.user is not None
            and member.id == self.bot.user.id
            and before.channel is not None
            and after.channel is None
            and member.guild
        ):
            if before.channel is not None:
                self._cleanup_session((member.guild.id, before.channel.id))
            self.logger.info(
                f"Bot was disconnected from VC in {member.guild.name}; "
                "cleaned up session state"
            )
            return

        if member.bot or not member.guild:
            return

        guild = member.guild
        guild_id = guild.id

        # 1. 自動参加ロジック (VCに入室したとき)
        if after.channel and before.channel != after.channel:
            config = self.config_store.get_auto_join_config(guild_id)
            auto_key = (guild_id, after.channel.id)
            is_connected = auto_key in self.voice_clients and self.voice_clients[auto_key].is_connected()
            if (
                config
                and config.get("voice_channel_id") == after.channel.id
                and not is_connected
            ):
                text_channel = guild.get_channel(config.get("text_channel_id"))
                if isinstance(text_channel, discord.TextChannel) and isinstance(
                    after.channel, discord.VoiceChannel

                ):
                    try:
                        connected = await self.connect_session(
                            guild, after.channel, text_channel, origin="autojoin"
                        )
                        if connected is None:
                            self.logger.warning(
                                "Auto-join skipped: no free child bot"
                            )
                            return

                        style_uuid, style_id = self.get_style(guild.me.id, guild_id)
                        await self.audio_engine.enqueue({
                            "guild_id": guild_id,
                            "voice_channel_id": after.channel.id,
                            "author_id": guild.me.id,
                            "content": f"自動参加しました。【{after.channel.name}】の読み上げを開始します。",
                            "style_uuid": style_uuid,
                            "style_id": style_id,
                            "sequence_number": 0,
                            "total_segments": 1,
                        })
                        self.logger.info(
                            f"Auto-joined {after.channel.name} in {guild.name}"
                        )
                    except Exception:
                        self.logger.exception(
                            f"Failed to auto-join VC in {guild.name}"
                        )

        # 2. 参加・退出・カメラ・配信通知の読み上げロジック
        # temp-voice では入口VCから生成VCへ「移動」して入るため、
        # before.channel が None のときだけを参加とみなすと通知を
        # 逃す。対象VCへ別の場所から入ってきたら参加、対象VCから
        # 別の場所へ出ていったら退出として扱う（移動元・移動先の
        # 両方にセッションがあれば、退出と参加の両方を読む）。
        before_id = before.channel.id if before.channel else None
        after_id = after.channel.id if after.channel else None

        if before_id is not None and before_id != after_id:
            leave_key = (guild_id, before_id)
            if leave_key in self.voice_channels:
                self.announced_members.setdefault(leave_key, set()).discard(
                    member.id
                )
                await self._enqueue_member_notice(
                    member, guild_id, before_id, "が退出しました"
                )

        if after_id is not None and before_id != after_id:
            join_key = (guild_id, after_id)
            if join_key in self.voice_channels:
                announced = self.announced_members.setdefault(join_key, set())
                # セッション開始時点で在室していて開始時に通知済みの
                # メンバーは、遅れて届いた入室イベントで二重に読まない
                if member.id not in announced:
                    announced.add(member.id)
                    await self._enqueue_member_notice(
                        member, guild_id, after_id, "が参加しました"
                    )

        # カメラ・配信（同じVCに居続けているときの状態変化だけ。
        # 移動と同時の変化は参加・退出通知に含めて二重に読まない）
        if after_id is not None and before_id == after_id:
            if (guild_id, after_id) in self.voice_channels:
                b_video = getattr(before, "self_video", False)
                a_video = getattr(after, "self_video", False)
                b_stream = getattr(before, "self_stream", False)
                a_stream = getattr(after, "self_stream", False)

                action_text = ""
                if not b_video and a_video:
                    action_text = "がカメラを開始しました"
                elif b_video and not a_video:
                    action_text = "がカメラを終了しました"
                elif not b_stream and a_stream:
                    action_text = "がライブ配信を開始しました"
                elif b_stream and not a_stream:
                    action_text = "がライブ配信を終了しました"
                if action_text:
                    await self._enqueue_member_notice(
                        member, guild_id, after_id, action_text
                    )

        # 2. 自動切断ロジック (VCにBot以外のメンバーがいなくなったとき)
        if before.channel:
            leave_key = (guild_id, before.channel.id)
            bot_vc = self.voice_channels.get(leave_key)
            if bot_vc is not None:
                # Bot以外のメンバー（非Bot）数をカウント
                non_bot_members = [m for m in bot_vc.members if not m.bot]
                if len(non_bot_members) == 0:
                    vc = self.voice_clients[leave_key]
                    if vc.is_connected():
                        await vc.disconnect()

                    self._cleanup_session(leave_key)
                    self.logger.info(
                        f"Auto-left {bot_vc.name} in {guild.name} (No human members left)"
                    )


    # ------------------------------------------------------------------
    # 自動参加設定コマンド
    # ------------------------------------------------------------------
    @app_commands.command(
        name="autojoin", description="自動参加するボイスチャンネルと読み上げテキストチャンネルを設定します。"
    )
    @app_commands.default_permissions(manage_guild=True)
    @app_commands.describe(
        voice_channel="自動参加対象のボイスチャンネル",
        text_channel="読み上げ対象のテキストチャンネル (指定しない場合は現在のチャンネル)",
    )
    async def set_autojoin(
        self,
        interaction: discord.Interaction,
        voice_channel: discord.VoiceChannel,
        text_channel: discord.TextChannel | None = None,
    ) -> None:
        await interaction.response.defer()
        guild = interaction.guild
        if not guild:
            await interaction.followup.send("サーバー内でのみ実行可能です。", ephemeral=True)
            return

        target_text = text_channel or interaction.channel
        if not isinstance(target_text, discord.TextChannel):
            await interaction.followup.send("有効なテキストチャンネルを指定してください。", ephemeral=True)
            return

        self.config_store.set_auto_join_config(
            guild_id=guild.id,
            voice_channel_id=voice_channel.id,
            text_channel_id=target_text.id,
        )

        await interaction.followup.send(
            f"自動参加設定を更新しました！\n"
            f"・対象VC: **{voice_channel.name}**\n"
            f"・読み上げテキスト: **{target_text.name}**"
        )

    # ------------------------------------------------------------------
    # 既存コマンド (join / skip / leave)
    # ------------------------------------------------------------------
    @app_commands.command(name="join", description="ボイスチャンネルに参加します。")
    async def join(self, interaction: discord.Interaction) -> None:
        await interaction.response.defer()
        guild = interaction.guild
        if guild is None or not isinstance(interaction.user, discord.Member):
            await interaction.followup.send("サーバー内でのみ実行可能です。", ephemeral=True)
            return

        voice_state = interaction.user.voice
        if not voice_state or not voice_state.channel:
            await interaction.followup.send("ボイスチャンネルに接続してから実行してください。", ephemeral=True)
            return

        channel = voice_state.channel
        text_channel = interaction.channel
        if not isinstance(channel, discord.VoiceChannel) or not isinstance(text_channel, discord.TextChannel):
            await interaction.followup.send("有効なテキスト/ボイスチャンネルで実行してください。", ephemeral=True)
            return

        # 1. 音声エンジンのループを開始（安全策）
        self.audio_engine.start()

        # 2. 空き子Bot（無ければ親自身）をリースしてVC接続
        guild_id = guild.id
        key: SessionKey = (guild_id, channel.id)
        already = key in self.voice_clients and self.voice_clients[key].is_connected()
        try:
            connected = await self.connect_session(guild, channel, text_channel)
        except Exception:
            self.logger.exception("Failed to connect to VC")
            await interaction.followup.send(
                "VCへの接続に失敗しました。子Botがこのサーバーに招待されているか確認してください。",
                ephemeral=True,
            )
            return
        if connected is None:
            await interaction.followup.send(
                "空いている子Botがありません。子Botを追加するか、他のVCの読み上げを終了してください。",
                ephemeral=True,
            )
            return
        _vc, entry = connected
        if already:
            await interaction.followup.send("すでに接続しています。", ephemeral=True)
            return
        await interaction.followup.send(
            f"【{channel.name}】に接続しました。（担当: {entry.public_label()}）"
        )

        # 3. スタイルと group_id を取得してキューに投入
        style_uuid, style_id = self.get_style(guild.me.id, guild_id)
        group_id = self.audio_engine.generate_group_id(guild_id)

        await self.audio_engine.enqueue({
            "guild_id": guild_id,
            "voice_channel_id": channel.id,
            "group_id": group_id,
            "author_id": guild.me.id,
            "content": f"【{channel.name}】に参加しました。",
            "style_uuid": style_uuid,
            "style_id": style_id,
            "sequence_number": 0,
            "total_segments": 1,
        })

    @app_commands.command(name="skip", description="未再生の読み上げキューをクリアします。")
    async def skip_my_voice(self, interaction: discord.Interaction):
        await interaction.response.defer()
        guild_id = interaction.guild.id if interaction.guild else None
        if not guild_id:
            await interaction.followup.send("サーバー内でのみ実行可能です。", ephemeral=True)
            return

        is_admin = isinstance(interaction.user, discord.Member) and interaction.user.guild_permissions.administrator
        key = (
            self.session_key_for_member(guild_id, interaction.user)
            if isinstance(interaction.user, discord.Member)
            else None
        )
        vc = self.voice_clients.get(key) if key else None
        if vc and vc.is_playing() and is_admin:
            vc.stop()
            await interaction.followup.send("管理者の権限で現在の再生を停止したよ。")

        self.audio_engine.filter_user_queue(
            guild_id,
            interaction.user.id,
            is_admin,
            voice_channel_id=key[1] if key else None,
        )
        await interaction.followup.send(f"{interaction.user.display_name}さんの未再生キューをクリアしたよ。")

    @app_commands.command(name="leave", description="ボイスチャンネルから切断します。")
    async def leave(self, interaction: discord.Interaction):
        await interaction.response.defer()
        guild = interaction.guild
        key = (
            self.session_key_for_member(guild.id, interaction.user)
            if guild and isinstance(interaction.user, discord.Member)
            else None
        )
        if guild and key is not None:
            await interaction.followup.send("読み上げを終了して切断します。")
            vc = self.voice_clients[key]
            guild_id = guild.id

            style_uuid, style_id = self.get_style(guild.me.id, guild_id)
            await self.audio_engine.enqueue({
                "guild_id": guild_id,
                "voice_channel_id": key[1],
                "author_id": guild.me.id,
                "content": "読み上げを終わります",
                "style_uuid": style_uuid,
                "style_id": style_id,
                "sequence_number": 0,
                "total_segments": 1,
            })
            await asyncio.sleep(0.5)

            wait_count = 0
            while (vc.is_playing() or self.audio_engine.is_reading.get(key, False)) and wait_count < 20:
                await asyncio.sleep(0.5)
                wait_count += 1

            if vc.is_connected():
                await vc.disconnect()

            self._cleanup_session(key)
        else:
            await interaction.followup.send("Botはボイスチャンネルに参加していません。", ephemeral=True)

    @commands.Cog.listener()
    async def on_message(self, message: discord.Message):
        if message.author.bot or not message.guild:
            return

        guild_id = message.guild.id
        if not message.content:
            return

        member = message.author
        if not isinstance(member, discord.Member) or not member.voice or not member.voice.channel:
            return

        # 発言者が居るVCのセッションで、対象テキストチャンネルが一致するもの
        key: SessionKey = (guild_id, member.voice.channel.id)
        if key not in self.voice_clients:
            return
        if self.text_channels.get(key) != message.channel:
            return
        self._reload_se_keywords_if_changed()

        now = discord.utils.utcnow()
        raw_last_time = self.last_speak_time.get(key)
        last_time = raw_last_time if isinstance(raw_last_time, datetime) else datetime.fromtimestamp(0, tz=timezone.utc)

        is_continuous = (self.last_speaker_id.get(key) == message.author.id and (now - last_time).total_seconds() < 60)

        # 1. テキストの基本整形（文字置換や辞書適用）
        processed_text = logic.process_text(
            message.content,
            message.guild,
            self.dict_manager,
            self.bot,
            user_id=message.author.id,
        )

        # 2. 句読点や改行で本文を文ごとに分割
        raw_segments = [s for s in logic.split_text(processed_text) if s.strip()]

        if len(raw_segments) > 50:
            raw_segments = raw_segments[:50]
            raw_segments.append("以下略。")

        segments_with_effects: list[tuple[str, dict[str, bool]]] = []

        # 連続発言でない場合は名前を追加
        if not is_continuous:
            user_reading, user_effect = (
                self.user_dict_manager.get_user_data(message.author.id)
                if self.user_dict_manager
                else (None, None)
            )

            name_effects: dict[str, bool] = {}
            if user_effect:
                name_effects[user_effect] = True

            if user_reading:
                name = f"{user_reading}。 "
            else:
                clean_name = logic.process_name(
                    message.author.display_name,
                    self.dict_manager,
                    guild_id=guild_id,
                    user_id=message.author.id,
                )
                name = f"{clean_name if clean_name else '名無し'}さん。 "

            segments_with_effects.append((name, name_effects))
        lines = message.content.splitlines()

        for line in lines:
            if not line.strip():
                continue

            # 1. 行頭記号 (#, ##, ###, -#, >) の抽出（行全体にかかるエフェクト）
            line_text, line_effects = logic.extract_line_effects(line)

            # 2. 行テキストを装飾区間（スパン）ごとに分解
            spans = logic.parse_inline_spans(line_text)

            # 3. 各スパンごとにテキスト整形 & 句読点分割
            for text_chunk, inline_effects in spans:
                # 行頭エフェクトとスパンのエフェクトを合体
                combined_effects = {**line_effects, **inline_effects}

                # テキストの基本整形（辞書適用や文字置換など）
                processed_chunk = logic.process_text(
                    text_chunk,
                    message.guild,
                    self.dict_manager,
                    self.bot,
                    user_id=message.author.id,
                )

                # 句読点などで細かくセグメント分割
                raw_segments = [s for s in logic.split_text(processed_chunk) if s.strip()]

                for seg in raw_segments:
                    segments_with_effects.append((seg, combined_effects))
                        
        if not segments_with_effects:
            return

        total_segments = len(segments_with_effects)
        group_id = self.audio_engine.generate_group_id(guild_id)
        
        # ユーザーごとのボイススタイルを取得（未設定ならギルドデフォルト）
        style_uuid, style_id = self.get_style(message.author.id, guild_id)

        for seq_idx, (content, effects) in enumerate(segments_with_effects):
            se_path = self.se_keywords.get(content)

            if se_path:
                # 1. SE（効果音）の直接再生
                await self.audio_engine.enqueue_play_waiting(
                    {
                        "guild_id": guild_id,
                        "voice_channel_id": key[1],
                        "group_id": group_id,
                        "file_path": se_path,
                        "sequence_number": seq_idx,
                        "total_segments": total_segments,
                        "effects": cast(dict[str, bool] | None, effects),
                    }
                )
            else:
                cache_path = self.audio_engine.cache_manager.get_cache_path(
                    content, style_uuid, style_id
                )
                if cache_path.exists():
                    # 2. キャッシュが存在する場合は直接再生キューへ
                    await self.audio_engine.enqueue_play_waiting(
                        {
                            "guild_id": guild_id,
                            "voice_channel_id": key[1],
                            "group_id": group_id,
                            "file_path": str(cache_path),
                            "sequence_number": seq_idx,
                            "total_segments": total_segments,
                            "effects": cast(dict[str, bool] | None, effects),
                        }
                    )
                else:
                    await self.audio_engine.enqueue(
                        {
                            "guild_id": guild_id,
                            "voice_channel_id": key[1],
                            "group_id": group_id,
                            "author_id": message.author.id,
                            "content": content,
                            "style_uuid": style_uuid,
                            "style_id": style_id,
                            "sequence_number": seq_idx,
                            "total_segments": total_segments,
                            "effects": cast(dict[str, bool] | None, effects),
                        }
                    )

        self.last_speaker_id[key] = message.author.id
        self.last_speak_time[key] = now

        await self.bot.process_commands(message)

    async def _send_and_delete_warning(self, channel: discord.abc.Messageable) -> None:
            """警告メッセージを送信し、10秒後に自動削除する"""
            try:
                warn_msg = await channel.send(
                    "読み上げをスキップしました。読み上げるためには参加してください"
                )
                await asyncio.sleep(10)
                await warn_msg.delete()
            except discord.NotFound:
                # 10秒経つ前にユーザーがメッセージを消していた場合のクリーンアップ
                pass
            except discord.HTTPException as e:
                self.logger.error(f"Failed to handle warning message: {e}")
