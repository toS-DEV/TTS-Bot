#!/usr/bin/env python3
import logging
import os
import sys

import coloredlogs
import discord
from discord.ext import commands
from dotenv import load_dotenv

from cogs.child import ChildCog
from cogs.config import ConfigCog
from cogs.dictionary import DictionaryCog
from cogs.user_dictionary import UserDictionaryCog
from cogs.voice import VoiceCog
from services.audio_engine import AudioEngine
from services.bump_server import BumpServer
from services.cache_manager import VoiceCacheManager
from services.config_store import ConfigStore
from services.internal_api import InternalApiServer
from services.dictionary_manager import DictionaryManager
from services.user_dictionary_manager import UserDictionaryManager

_ = load_dotenv()


class MyBot(commands.Bot):
    logger: logging.Logger

    def __init__(self):
        super().__init__(command_prefix="!", intents=discord.Intents.all())
        self._setup_logger()

        # 共通マネージャー・サービスの初期化
        # キャッシュ削除の担当: 既定は従来通り bot 側（tts-api 未導入の
        # 環境でキャッシュが無制限に増えないようにするため）。
        # tts-api と voice_cache を共有し始めたら、削除担当を API 側に
        # 一本化するため .env で CACHE_CLEANUP_ENABLED=false にすること。
        cleanup_enabled = os.getenv("CACHE_CLEANUP_ENABLED", "true").strip().lower() in (
            "1",
            "true",
            "yes",
            "on",
        )
        self.cache_manager = VoiceCacheManager(
            max_size_mb=2048, cleanup_enabled=cleanup_enabled
        )
        self.config_store = ConfigStore(logger=self.logger)
        self.dict_manager = DictionaryManager()
        self.user_dict_manager = UserDictionaryManager()
        self.voice_cog: VoiceCog | None = None
        # BumpServer はデフォルト無効。有効化された場合のみ setup_hook で作る。
        self.bump_server: BumpServer | None = None
        # 内部API（NENELoBo temp-voice 連携）もシークレット設定時のみ。
        self.internal_api_server: InternalApiServer | None = None

        # AudioEngine の初期化（VoiceCog の voice_clients を安全に参照）
        self.audio_engine = AudioEngine(
            bot=self,
            cache_manager=self.cache_manager,
            get_style_fn=self._get_user_style,
            get_voice_client_fn=self._get_voice_client,
            logger=self.logger,
        )

    def _setup_logger(self):
        self.logger = logging.getLogger("bot")
        std_handler = logging.StreamHandler(stream=sys.stdout)
        std_handler.setLevel(logging.DEBUG)
        self.logger.addHandler(std_handler)
        
        coloredlogs.install(
            level="DEBUG",
            logger=self.logger,
            fmt="%(asctime)s %(levelname)-8s %(name)s %(message)s",
            datefmt="%Y-%m-%d %H:%M:%S",
        )

    def _get_voice_client(self, key) -> discord.VoiceClient | None:
        if self.voice_cog:
            return self.voice_cog.get_voice_client(key)
        return None

    def _get_user_style(
        self, user_id: int, guild_id: int | None = None
    ) -> tuple[str, int]:
        if self.voice_cog:
            return self.voice_cog.get_style(user_id, guild_id)
        return ("default_uuid", 0)

    async def setup_hook(self):
        """ボット起動時の初期化処理"""
        logger = self.logger.getChild("setup_hook")

        # 1. 音声エンジンのスタート
        self.audio_engine.start()

        # 2. Cog の追加（明示的にインスタンス化して追加）
        config_cog = ConfigCog(self, self.logger, config_store=self.config_store)
        dict_cog = DictionaryCog(self, dict_manager=self.dict_manager)
        user_dict_cog = UserDictionaryCog(self, user_dict_manager=self.user_dict_manager)
        
        self.voice_cog = VoiceCog(
            self,
            self.audio_engine,
            self.logger,
            user_dict_manager=self.user_dict_manager,
            dict_manager=self.dict_manager,
            config_store=self.config_store,
        )

        await self.add_cog(config_cog)
        await self.add_cog(dict_cog)
        await self.add_cog(user_dict_cog)
        await self.add_cog(self.voice_cog)
        await self.add_cog(ChildCog(self, self.logger))

        # 暗号化保存された子Botを復元する。親のログインを待たせないよう
        # バックグラウンドで進め、失敗しても親は通常通り動かす。
        import asyncio

        asyncio.get_running_loop().create_task(
            self.voice_cog.child_manager.restore(),
            name="tts-child-restore",
        )
        logger.info("Successfully loaded ConfigCog and VoiceCog")

        # 3. BumpServer の起動（デフォルト無効）
        await self._start_bump_server(logger)

        # 4. 内部APIの起動（シークレット未設定なら無効）
        await self._start_internal_api_server(logger)

    async def _start_bump_server(self, logger: logging.Logger) -> None:
        """環境変数に基づいて BumpServer を起動する。

        BUMP_SERVER_ENABLED が true/1/yes のときだけ有効。有効でも
        BUMP_SERVER_SECRET が未設定なら起動せず、エラーログだけ出して
        bot 自体は通常通り動かす。起動失敗（ポート競合など）でも同様。
        """
        enabled = os.getenv("BUMP_SERVER_ENABLED", "").strip().lower() in {
            "true",
            "1",
            "yes",
        }
        if not enabled:
            logger.info("BumpServer is disabled (BUMP_SERVER_ENABLED not set)")
            return

        secret = os.getenv("BUMP_SERVER_SECRET", "").strip()
        if not secret:
            logger.error(
                "BUMP_SERVER_ENABLED is set but BUMP_SERVER_SECRET is missing; "
                "BumpServer will not be started"
            )
            return

        host = os.getenv("BUMP_SERVER_HOST", "127.0.0.1").strip() or "127.0.0.1"
        raw_port = os.getenv("BUMP_SERVER_PORT", "50030").strip() or "50030"
        try:
            port = int(raw_port)
            if not 1 <= port <= 65535:
                raise ValueError(f"port out of range: {port}")
        except ValueError:
            logger.error(
                f"Invalid BUMP_SERVER_PORT={raw_port!r}; "
                "BumpServer will not be started"
            )
            return

        self.bump_server = BumpServer(
            bot=self,
            enqueue_func=self.audio_engine.enqueue,
            voice_channel_ids_func=lambda g_id: self.voice_cog.connected_voice_channel_ids(g_id) if self.voice_cog else [],
            host=host,
            port=port,
            secret=secret,
        )
        try:
            started = await self.bump_server.start()
        except Exception:
            logger.exception("Failed to start BumpServer; continuing without it")
            self.bump_server = None
            return
        if not started:
            self.bump_server = None

    async def _start_internal_api_server(self, logger: logging.Logger) -> None:
        """TTS_INTERNAL_API_SECRET があるときだけ内部APIを起動する。

        NENELoBo temp-voice 連携用。バインドは既定 127.0.0.1。
        NENELoBo がコンテナで動く環境では TTS_INTERNAL_API_HOST に
        ホストの LAN IP を指定し、ufw で LAN 内のみに制限すること
        （Tunnel 等で公開しない）。起動失敗でも bot 自体は動かす。
        """
        secret = os.getenv("TTS_INTERNAL_API_SECRET", "").strip()
        if not secret:
            logger.info(
                "Internal API is disabled (TTS_INTERNAL_API_SECRET not set)"
            )
            return
        host = os.getenv("TTS_INTERNAL_API_HOST", "127.0.0.1").strip() or "127.0.0.1"
        raw_port = os.getenv("TTS_INTERNAL_API_PORT", "50036").strip() or "50036"
        try:
            port = int(raw_port)
            if not 1 <= port <= 65535:
                raise ValueError(f"port out of range: {port}")
        except ValueError:
            logger.error(
                f"Invalid TTS_INTERNAL_API_PORT={raw_port!r}; "
                "Internal API will not be started"
            )
            return
        assert self.voice_cog is not None
        self.internal_api_server = InternalApiServer(
            start_func=self.voice_cog.start_internal_session,
            stop_func=self.voice_cog.stop_internal_session,
            bots_func=self.voice_cog.bot_user_ids,
            announce_func=self.voice_cog.announce_sound,
            host=host,
            port=port,
            secret=secret,
        )
        try:
            started = await self.internal_api_server.start()
        except Exception:
            logger.exception("Failed to start Internal API; continuing without it")
            self.internal_api_server = None
            return
        if not started:
            self.internal_api_server = None

    async def on_ready(self):
        logger = self.logger.getChild("on_ready")
        await self.tree.sync()
        logger.info("Synced command tree to the guild")

        activity = discord.Activity(type=discord.ActivityType.playing, name="稼働中")
        await self.change_presence(status=discord.Status.online, activity=activity)
        logger.info(f"Logged in as {self.user}")

    async def close(self):
        logger = self.logger.getChild("on_close")
        # リソースの破棄処理。まず BumpServer の受付を止め、次に再生を止める。
        if getattr(self, "bump_server", None) is not None:
            try:
                await self.bump_server.stop()
            except Exception:
                logger.exception("Failed to stop BumpServer cleanly")
            self.bump_server = None
        if getattr(self, "internal_api_server", None) is not None:
            try:
                await self.internal_api_server.stop()
            except Exception:
                logger.exception("Failed to stop Internal API cleanly")
            self.internal_api_server = None
        if getattr(self, "voice_cog", None) is not None:
            try:
                await self.voice_cog.child_manager.shutdown()
            except Exception:
                logger.exception("Failed to stop child bots cleanly")
        if hasattr(self, "audio_engine"):
            self.audio_engine.stop()
        if hasattr(self, "config_store"):
            self.config_store.save_prefs()
        await super().close()
        logger.info("Closed")


if __name__ == "__main__":
    TOKEN = os.getenv("DISCORD_TOKEN")
    if not TOKEN:
        print("FATAL: DISCORD_TOKEN 環境変数が設定されていません。")
        sys.exit(1)

    my_bot_instance = MyBot()
    my_bot_instance.run(TOKEN)