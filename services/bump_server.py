# aiohttp による Bump 通知受信サーバー
#
# セキュリティ方針:
# - デフォルトでは起動しない（有効化は bot.py 側の環境変数で判断）。
# - ルートは汎用パス /bump。認証はパス文字列の秘匿ではなく、
#   X-Bump-Secret ヘッダーを hmac.compare_digest で照合する。
# - シークレット未設定では start() しても待ち受けを開始しない。
import hmac
import logging
import os
import random
import re
from collections.abc import Awaitable, Callable
from typing import TypedDict, cast

import discord
from aiohttp import web

from services.audio_engine import TTSQueueItem

# Bump通知のJSONは小さいので、本文サイズに上限を付ける。
_MAX_BODY_BYTES = 64 * 1024


class BumpNotificationData(TypedDict, total=False):
    guild_id: int | str | None
    message: str | None


class BumpServer:
    def __init__(
        self,
        bot: discord.Client,
        enqueue_func: Callable[[TTSQueueItem], Awaitable[None]],
        voice_channel_ids_func: Callable[[int], list[int]],
        host: str = "127.0.0.1",
        port: int = 50030,
        secret: str | None = None,
        logger: logging.Logger | None = None,
    ):
        self.bot = bot
        self.enqueue_func = enqueue_func
        self.voice_channel_ids_func = voice_channel_ids_func
        self.host = host
        self.port = port
        self._secret = secret or ""
        self.logger = logger or logging.getLogger("bot.bump_server")
        self.app = web.Application(client_max_size=_MAX_BODY_BYTES)
        self.runner: web.AppRunner | None = None

        self.app.router.add_post("/bump", self.handle_bump_notification)

    def _is_authorized(self, request: web.Request) -> bool:
        """X-Bump-Secret ヘッダーを定数時間比較で照合する。"""
        if not self._secret:
            return False
        provided = request.headers.get("X-Bump-Secret", "")
        # compare_digest は非ASCII文字列で例外になるため bytes で比べる。
        return hmac.compare_digest(
            provided.encode("utf-8"), self._secret.encode("utf-8")
        )

    @staticmethod
    def _pick_random_file(base_path: str) -> str | None:
        if not os.path.exists(base_path):
            return None

        if os.path.isfile(base_path):
            return base_path

        try:
            items = os.listdir(base_path)
        except OSError:
            return None
        if not items:
            return None

        candidates: list[str] = []
        weights: list[int] = []

        for item in items:
            full_path = os.path.join(base_path, item)
            match = re.search(r"(\d+)", item)
            weight = int(match.group(1)) if match else 10

            candidates.append(full_path)
            weights.append(weight)

        chosen = random.choices(candidates, weights=weights, k=1)[0]

        if os.path.isdir(chosen):
            return BumpServer._pick_random_file(chosen)

        return chosen

    async def handle_bump_notification(self, request: web.Request) -> web.Response:
        # 認証を本文の解析より先に行う。
        if not self._is_authorized(request):
            self.logger.warning("Bump notification rejected: unauthorized")
            return web.Response(text="Unauthorized", status=401)

        try:
            body = await request.json()
        except ValueError:
            return web.Response(text="Invalid JSON", status=400)

        if not isinstance(body, dict):
            return web.Response(text="Invalid JSON", status=400)

        data = cast(BumpNotificationData, body)
        raw_guild_id = data.get("guild_id")
        original_message = data.get("message") or ""

        if raw_guild_id is None:
            self.logger.warning("guild_id is missing in request")
            return web.Response(text="Missing guild_id", status=400)
        if not isinstance(original_message, str):
            return web.Response(text="Invalid message", status=400)

        try:
            guild_id = int(raw_guild_id)
        except (TypeError, ValueError):
            return web.Response(text="Invalid guild_id", status=400)

        try:
            guild = self.bot.get_guild(guild_id)
            if guild is None:
                self.logger.warning(f"Guild {guild_id} not found.")
                return web.Response(text="Guild not found", status=404)

            # 読み上げセッションのあるVC全部で鳴らす。再生アイテムには
            # voice_channel_id が必須で、無いと再生先セッションを引けず
            # 捨てられる（EXボイスで起きたのと同じ不具合）。
            voice_channel_ids = self.voice_channel_ids_func(guild_id)
            if not voice_channel_ids:
                return web.Response(text="Accepted but no VC connection", status=202)

            audio_file = None
            log_msg = "Bump notification queued"
            if "Bumpされました！" in original_message:
                audio_file = self._pick_random_file("Extra/SuccessBump")
                log_msg = f"Success Bump sound selected: {audio_file}"
            elif "Bumpできます！" in original_message:
                audio_file = self._pick_random_file("Extra/PleaseBump")
                log_msg = f"Please Bump sound selected: {audio_file}"

            bot_member = guild.me
            for voice_channel_id in voice_channel_ids:
                queue_item: TTSQueueItem = {
                    "guild_id": guild_id,
                    "voice_channel_id": voice_channel_id,
                    "author_id": bot_member.id,
                    "content": original_message,
                    "file_path": audio_file,
                    "sequence_number": 0,
                    "total_segments": 1,
                }
                await self.enqueue_func(queue_item)
            self.logger.info(
                f"✅ {log_msg} ({len(voice_channel_ids)} VC: {voice_channel_ids})"
            )
            return web.Response(text="Success", status=200)

        except Exception:
            # 例外の詳細はレスポンスに含めず、ログにだけ残す。
            self.logger.exception("❌ Error processing Bump notification")
            return web.Response(text="Internal Server Error", status=500)

    async def start(self) -> bool:
        """待ち受けを開始する。開始できたら True。

        シークレット未設定の場合はエラーログを出して開始しない
        （呼び出し側の bot 自体は落とさない想定）。
        """
        if self.runner is not None:
            return True
        if not self._secret:
            self.logger.error(
                "BumpServer: シークレット未設定のため起動しません"
                "（BUMP_SERVER_SECRET を設定してください）"
            )
            return False

        self.runner = web.AppRunner(self.app)
        try:
            await self.runner.setup()
            site = web.TCPSite(self.runner, self.host, self.port)
            await site.start()
        except Exception:
            await self.runner.cleanup()
            self.runner = None
            raise
        self.logger.info(
            f"Bump notification HTTP server running on {self.host}:{self.port}"
        )
        return True

    async def stop(self) -> None:
        if self.runner is not None:
            await self.runner.cleanup()
            self.runner = None
            self.logger.info("Bump notification HTTP server stopped")
