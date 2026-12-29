# NENELoBo 連携用の内部APIサーバー
#
# 一時VC（入口VC・個人部屋・増設VC）に人が入ったら、NENELoBo が
# 対応する聞き専テキストチャンネルと一緒に読み上げ開始を通知し、
# 全員抜けたら停止を通知する。セッション・テキスト監視・子Botの
# リースはすべて TTS 側（VoiceCog）が持ち、NENELoBo は入口だけ。
# announce はポモドーロのフェーズ切替通知（鳩時計音）用で、対象VCに
# セッションがあるときだけ鳴らす（自動入室はしない）。
#
# セキュリティ方針:
# - TTS_INTERNAL_API_SECRET 未設定では起動しない（既定で開かない）。
# - 認証は X-TTS-Internal-Secret ヘッダーを hmac.compare_digest で照合。
# - 既定バインドは 127.0.0.1。NENELoBo がコンテナで動く環境では
#   TTS_INTERNAL_API_HOST にホストの LAN IP を指定し、ufw で LAN 内
#   のみに制限すること。Cloudflare Tunnel 等で公開しない。
import hmac
import inspect
import logging
from collections.abc import Awaitable, Callable

from aiohttp import web

from services.announce_sound import (
    DEFAULT_VOLUME,
    SUPPORTED_SOUNDS,
    clamp_repeat,
    clamp_volume,
)

# 通知JSONは小さいので本文サイズに上限を付ける。
_MAX_BODY_BYTES = 16 * 1024

# start/stop ハンドラは (status_dict, http_status) を返す。
StartFunc = Callable[[int, int, int], Awaitable[tuple[dict, int]]]
StopFunc = Callable[[int, int], Awaitable[tuple[dict, int]]]
# announce ハンドラ: (guild_id, voice_channel_id, sound, repeat, volume)
AnnounceFunc = Callable[[int, int, str, int, float], Awaitable[tuple[dict, int]]]
# 親＋ログイン中の子BotのユーザーID一覧を返す（同期・非同期どちらも可）。
BotsFunc = Callable[[], "list[int] | Awaitable[list[int]]"]


def _parse_id(value: object) -> int | None:
    """Discord ID（int か数字文字列）を検証して int で返す。不正なら None。"""
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value if value > 0 else None
    if isinstance(value, str) and value.isdigit():
        parsed = int(value)
        return parsed if parsed > 0 else None
    return None


class InternalApiServer:
    def __init__(
        self,
        start_func: StartFunc,
        stop_func: StopFunc,
        bots_func: BotsFunc | None = None,
        announce_func: AnnounceFunc | None = None,
        host: str = "127.0.0.1",
        port: int = 50036,
        secret: str | None = None,
        logger: logging.Logger | None = None,
    ):
        self.start_func = start_func
        self.stop_func = stop_func
        self.bots_func = bots_func
        self.announce_func = announce_func
        self.host = host
        self.port = port
        self._secret = secret or ""
        self.logger = logger or logging.getLogger("bot.internal_api")
        self.app = web.Application(client_max_size=_MAX_BODY_BYTES)
        self.runner: web.AppRunner | None = None

        self.app.router.add_post("/internal/tts/start", self.handle_start)
        self.app.router.add_post("/internal/tts/stop", self.handle_stop)
        self.app.router.add_get("/internal/healthz", self.handle_healthz)
        self.app.router.add_get("/internal/tts/bots", self.handle_bots)
        self.app.router.add_post("/internal/tts/announce", self.handle_announce)

    def _is_authorized(self, request: web.Request) -> bool:
        if not self._secret:
            return False
        provided = request.headers.get("X-TTS-Internal-Secret", "")
        # compare_digest は非ASCII文字列で例外になるため bytes で比べる。
        return hmac.compare_digest(
            provided.encode("utf-8"), self._secret.encode("utf-8")
        )

    async def _read_body(
        self, request: web.Request
    ) -> dict | web.Response:
        try:
            body = await request.json()
        except ValueError:
            return web.json_response({"status": "invalid_json"}, status=400)
        if not isinstance(body, dict):
            return web.json_response({"status": "invalid_json"}, status=400)
        return body

    async def _read_ids(
        self, request: web.Request, fields: tuple[str, ...]
    ) -> dict[str, int] | web.Response:
        body = await self._read_body(request)
        if isinstance(body, web.Response):
            return body
        ids: dict[str, int] = {}
        for field in fields:
            parsed = _parse_id(body.get(field))
            if parsed is None:
                return web.json_response(
                    {"status": "invalid_id", "field": field}, status=400
                )
            ids[field] = parsed
        return ids

    async def handle_start(self, request: web.Request) -> web.Response:
        if not self._is_authorized(request):
            self.logger.warning("Internal API start rejected: unauthorized")
            return web.json_response({"status": "unauthorized"}, status=401)
        ids = await self._read_ids(
            request, ("guild_id", "voice_channel_id", "text_channel_id")
        )
        if isinstance(ids, web.Response):
            return ids
        try:
            result, http_status = await self.start_func(
                ids["guild_id"], ids["voice_channel_id"], ids["text_channel_id"]
            )
        except Exception:
            self.logger.exception("Internal API start failed")
            return web.json_response({"status": "internal_error"}, status=500)
        return web.json_response(result, status=http_status)

    async def handle_stop(self, request: web.Request) -> web.Response:
        if not self._is_authorized(request):
            self.logger.warning("Internal API stop rejected: unauthorized")
            return web.json_response({"status": "unauthorized"}, status=401)
        ids = await self._read_ids(request, ("guild_id", "voice_channel_id"))
        if isinstance(ids, web.Response):
            return ids
        try:
            result, http_status = await self.stop_func(
                ids["guild_id"], ids["voice_channel_id"]
            )
        except Exception:
            self.logger.exception("Internal API stop failed")
            return web.json_response({"status": "internal_error"}, status=500)
        return web.json_response(result, status=http_status)

    async def handle_announce(self, request: web.Request) -> web.Response:
        """通知音（鳩時計）の再生依頼。NENELoBo ポモドーロ用。

        body: {guild_id, voice_channel_id, sound, repeat, volume}
        sound はホワイトリスト（現状 "cuckoo" のみ。任意パス不可）。
        repeat は 1..4、volume は 0.05..0.30 へ TTS 側でもクランプ
        する（省略時は repeat=1 / volume=0.15）。対象VCにセッションが
        無ければ announce_func が 409 no_session を返す。
        """
        if not self._is_authorized(request):
            self.logger.warning("Internal API announce rejected: unauthorized")
            return web.json_response({"status": "unauthorized"}, status=401)
        if self.announce_func is None:
            return web.json_response({"status": "not_available"}, status=501)
        body = await self._read_body(request)
        if isinstance(body, web.Response):
            return body
        guild_id = _parse_id(body.get("guild_id"))
        if guild_id is None:
            return web.json_response(
                {"status": "invalid_id", "field": "guild_id"}, status=400
            )
        voice_channel_id = _parse_id(body.get("voice_channel_id"))
        if voice_channel_id is None:
            return web.json_response(
                {"status": "invalid_id", "field": "voice_channel_id"},
                status=400,
            )
        sound = body.get("sound")
        if not isinstance(sound, str) or sound not in SUPPORTED_SOUNDS:
            return web.json_response(
                {"status": "unsupported_sound"}, status=400
            )
        repeat = clamp_repeat(body.get("repeat", 1))
        if repeat is None:
            return web.json_response(
                {"status": "invalid_repeat"}, status=400
            )
        volume = clamp_volume(body.get("volume", DEFAULT_VOLUME))
        if volume is None:
            return web.json_response(
                {"status": "invalid_volume"}, status=400
            )
        try:
            result, http_status = await self.announce_func(
                guild_id, voice_channel_id, sound, repeat, volume
            )
        except Exception:
            self.logger.exception("Internal API announce failed")
            return web.json_response({"status": "internal_error"}, status=500)
        return web.json_response(result, status=http_status)

    async def handle_bots(self, request: web.Request) -> web.Response:
        """親＋ログイン中の子BotのID一覧。NENELoBo が権限上書き用に引く。

        /child add・remove のたびに変わるので、呼ぶたびに現在の
        プールから作る（キャッシュしない）。IDはJS側の精度落ちを
        避けるため文字列で返す。
        """
        if not self._is_authorized(request):
            return web.json_response({"status": "unauthorized"}, status=401)
        if self.bots_func is None:
            return web.json_response({"status": "not_available"}, status=501)
        try:
            result = self.bots_func()
            if inspect.isawaitable(result):
                result = await result
            ids = [str(int(bot_id)) for bot_id in result if int(bot_id) > 0]
        except Exception:
            self.logger.exception("Internal API bots failed")
            return web.json_response({"status": "internal_error"}, status=500)
        return web.json_response({"status": "ok", "bot_user_ids": ids})

    async def handle_healthz(self, request: web.Request) -> web.Response:
        if not self._is_authorized(request):
            return web.json_response({"status": "unauthorized"}, status=401)
        return web.json_response({"status": "ok"})

    async def start(self) -> bool:
        """待ち受けを開始する。シークレット未設定なら開始しない。"""
        if self.runner is not None:
            return True
        if not self._secret:
            self.logger.error(
                "InternalApiServer: シークレット未設定のため起動しません"
                "（TTS_INTERNAL_API_SECRET を設定してください）"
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
            f"TTS internal API server running on {self.host}:{self.port}"
        )
        return True

    async def stop(self) -> None:
        if self.runner is not None:
            await self.runner.cleanup()
            self.runner = None
            self.logger.info("TTS internal API server stopped")
