#!/usr/bin/env python3
"""公開Webアプリ向けTTS API。

TTS-Bot の音声生成（COEIROINK連携）とキャッシュ管理を切り出した、
ブラウザから直接叩ける HTTP API。Discord には依存しない。

エンドポイント:
    POST /v1/synthesize  {text, speaker_uuid?, style_id?, speed_scale?}
                         -> audio/wav（X-Cache: HIT/MISS）
    GET  /v1/speakers    利用可能な話者・スタイル一覧（許可リスト）
    GET  /healthz        APIとCOEIROINKエンジンの到達性

公開前提の守り（詳細は README.md）:
    - CORS 許可オリジン（CORS_ORIGINS、未設定なら CORS 無効）
    - IP単位レート制限（キャッシュミスは厳しく、ヒットは緩く）
    - テキスト長上限・制御文字拒否・話者/style 許可リスト
    - 合成の同時実行数制限＋同一キーの同時リクエスト集約
    - キャッシュ容量上限（既存 VoiceCacheManager.clean_cache を流用）

キャッシュキーは既存 VoiceCacheManager と同じ方式
（正規化テキスト + speaker_uuid + style_id の SHA256）で、
speed_scale=1.0 のときは bot 本体のキャッシュと完全に互換。
speed_scale が 1.0 以外のときだけキー材料に速度を追加する。
"""
from __future__ import annotations

import asyncio
import hashlib
import ipaddress
import json
import logging
import math
import os
import sys
import tempfile
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from pathlib import Path

# リポジトリルート（services/ utils/ models/ の親）を import パスへ。
# コンテナ内では /app、ローカルではリポジトリルートになる。
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from aiohttp import ClientSession, ClientTimeout, web  # noqa: E402

from models.voice_style import Models  # noqa: E402
from services.cache_manager import VoiceCacheManager  # noqa: E402
from services.json_store import save_json_atomic  # noqa: E402
from utils.normalize import normalize_for_synthesis  # noqa: E402

logger = logging.getLogger("tts_api")

SPEED_MIN = 0.5
SPEED_MAX = 2.0
# エンジン応答（WAV）の上限。200文字でも数MB程度なので十分な余裕。
MAX_WAV_BYTES = 32 * 1024 * 1024


def _env_bool(name: str, default: bool = False) -> bool:
    raw = os.getenv(name)
    if raw is None:
        return default
    return raw.strip().lower() in ("1", "true", "yes", "on")


def _env_int(name: str, default: int) -> int:
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return default
    try:
        return int(raw)
    except ValueError:
        logger.warning("%s=%r は整数として読めないため既定値 %s を使う", name, raw, default)
        return default


@dataclass(frozen=True)
class Config:
    host: str = "0.0.0.0"
    port: int = 50033
    coeiroink_base_url: str = "http://127.0.0.1:50032"
    cache_dir: str = "voice_cache"
    cache_max_mb: int = 500
    max_text_length: int = 200
    max_body_bytes: int = 16 * 1024
    cors_origins: tuple[str, ...] = ()
    trust_proxy: bool = False
    # レート制限（1分あたり。0 で無効）
    rate_limit_miss_per_minute: int = 10
    rate_limit_hit_per_minute: int = 120
    global_rate_limit_miss_per_minute: int = 60
    synthesis_concurrency: int = 1
    synthesis_queue_max: int = 8
    engine_timeout_seconds: float = 30.0
    # 設定時は正規化後テキストの全文字がこの集合に含まれる場合のみ許可
    allowed_characters: str = ""

    @classmethod
    def from_env(cls) -> "Config":
        cors = tuple(
            origin.strip()
            for origin in os.getenv("CORS_ORIGINS", "").split(",")
            if origin.strip()
        )
        return cls(
            host=os.getenv("HOST", "0.0.0.0"),
            port=_env_int("PORT", 50033),
            coeiroink_base_url=(
                os.getenv("COEIROINK_BASE_URL", "http://127.0.0.1:50032")
                .strip()
                .rstrip("/")
                or "http://127.0.0.1:50032"
            ),
            cache_dir=os.getenv("CACHE_DIR", "voice_cache"),
            cache_max_mb=max(1, _env_int("CACHE_MAX_MB", 500)),
            max_text_length=max(1, _env_int("MAX_TEXT_LENGTH", 200)),
            max_body_bytes=max(1024, _env_int("MAX_BODY_BYTES", 16 * 1024)),
            cors_origins=cors,
            trust_proxy=_env_bool("TRUST_PROXY", False),
            rate_limit_miss_per_minute=max(
                0, _env_int("RATE_LIMIT_MISS_PER_MINUTE", 10)
            ),
            rate_limit_hit_per_minute=max(
                0, _env_int("RATE_LIMIT_HIT_PER_MINUTE", 120)
            ),
            global_rate_limit_miss_per_minute=max(
                0, _env_int("GLOBAL_RATE_LIMIT_MISS_PER_MINUTE", 60)
            ),
            synthesis_concurrency=max(1, _env_int("SYNTHESIS_CONCURRENCY", 1)),
            synthesis_queue_max=max(0, _env_int("SYNTHESIS_QUEUE_MAX", 8)),
            engine_timeout_seconds=max(
                1.0, float(_env_int("ENGINE_TIMEOUT_SECONDS", 30))
            ),
            allowed_characters=os.getenv("ALLOWED_CHARACTERS", ""),
        )


class TokenBucketLimiter:
    """IP単位のトークンバケット。limit_per_minute=0 は無制限。"""

    def __init__(self, limit_per_minute: int) -> None:
        self.limit = limit_per_minute
        self._buckets: dict[str, tuple[float, float]] = {}

    def check(self, key: str, now: float | None = None) -> float | None:
        """許可なら None、拒否なら Retry-After 秒数を返す。"""
        if self.limit <= 0:
            return None
        now = time.monotonic() if now is None else now
        refill_per_second = self.limit / 60.0
        tokens, updated = self._buckets.get(key, (float(self.limit), now))
        tokens = min(float(self.limit), tokens + (now - updated) * refill_per_second)
        if tokens >= 1.0:
            self._buckets[key] = (tokens - 1.0, now)
            self._prune(now)
            return None
        self._buckets[key] = (tokens, now)
        return max(1.0, (1.0 - tokens) / refill_per_second)

    def _prune(self, now: float) -> None:
        # 際限なく増えないよう、たまに古いエントリを掃除する。
        if len(self._buckets) <= 10000:
            return
        stale = [k for k, (_, updated) in self._buckets.items() if now - updated > 600]
        for key in stale:
            del self._buckets[key]


@dataclass
class ApiState:
    config: Config
    cache_manager: VoiceCacheManager
    miss_limiter: TokenBucketLimiter
    hit_limiter: TokenBucketLimiter
    global_miss_limiter: TokenBucketLimiter
    synthesis_semaphore: asyncio.Semaphore
    inflight: dict[str, asyncio.Task[Path]] = field(default_factory=dict)
    pending_synthesis: int = 0
    session: ClientSession | None = None


# 合成関数: (正規化済みテキスト, speaker_uuid, style_id, speed) -> WAV bytes
SynthesizeFn = Callable[[str, str, int, float], Awaitable[bytes]]
# エンジン到達性: () -> (到達可能か, 詳細文字列)
EngineHealthFn = Callable[[], Awaitable[tuple[bool, str]]]

STATE_KEY = web.AppKey("state", ApiState)
SYNTHESIZE_KEY = web.AppKey("synthesize", SynthesizeFn)
ENGINE_HEALTH_KEY = web.AppKey("engine_health", EngineHealthFn)


class ApiError(Exception):
    def __init__(self, status: int, code: str, message: str) -> None:
        super().__init__(message)
        self.status = status
        self.code = code
        self.message = message


def _error_response(error: ApiError) -> web.Response:
    return web.json_response(
        {"error": error.code, "message": error.message}, status=error.status
    )


def _rate_limited(retry_after: float) -> web.Response:
    response = web.json_response(
        {"error": "rate_limited", "message": "リクエストが多すぎます"},
        status=429,
    )
    response.headers["Retry-After"] = str(math.ceil(retry_after))
    return response


def client_ip(request: web.Request, trust_proxy: bool) -> str:
    """レート制限のキーにするクライアントIP。

    TRUST_PROXY 有効時のみ CF-Connecting-IP / X-Forwarded-For を信用する。
    無効時にこれらを信用すると、ヘッダー詐称で制限を回避できてしまう。
    """
    if trust_proxy:
        candidates = []
        cf_ip = request.headers.get("CF-Connecting-IP")
        if cf_ip:
            candidates.append(cf_ip.strip())
        forwarded = request.headers.get("X-Forwarded-For")
        if forwarded:
            candidates.append(forwarded.split(",")[0].strip())
        for candidate in candidates:
            try:
                return str(ipaddress.ip_address(candidate))
            except ValueError:
                continue
    return request.remote or "unknown"


def resolve_style(
    speaker_uuid: object, style_id: object
) -> tuple[str, int]:
    """話者・style を Models の許可リストで解決する。許可外は ApiError。"""
    if speaker_uuid is not None and not isinstance(speaker_uuid, str):
        raise ApiError(400, "invalid_speaker", "speaker_uuid は文字列で指定してください")
    if style_id is not None and (
        not isinstance(style_id, int) or isinstance(style_id, bool)
    ):
        raise ApiError(400, "invalid_style", "style_id は整数で指定してください")

    if speaker_uuid is None and style_id is None:
        return Models.get_default_style()

    if style_id is not None:
        found = Models.get_style_by_id(style_id)
        if found is None:
            raise ApiError(400, "unknown_style", "許可されていない style_id です")
        uuid, _style, _name = found
        if speaker_uuid is not None and speaker_uuid != uuid:
            raise ApiError(
                400, "style_mismatch", "speaker_uuid と style_id の組み合わせが不正です"
            )
        return uuid, style_id

    # speaker_uuid のみ: その話者の最初のスタイル
    for model in Models:
        if model.value.uuid == speaker_uuid:
            return speaker_uuid, model.value.styles[0].id
    raise ApiError(400, "unknown_speaker", "許可されていない speaker_uuid です")


def validate_text(raw: object, config: Config) -> str:
    """入力テキストを検証し、正規化済みテキストを返す。"""
    if not isinstance(raw, str):
        raise ApiError(400, "invalid_text", "text は文字列で指定してください")
    if len(raw) > config.max_text_length:
        raise ApiError(
            400,
            "text_too_long",
            f"text は {config.max_text_length} 文字以内にしてください",
        )
    for char in raw:
        code = ord(char)
        if (code < 0x20 and char not in "\t\n\r") or code == 0x7F:
            raise ApiError(400, "invalid_text", "制御文字は使えません")
    normalized = normalize_for_synthesis(raw)
    if not normalized:
        raise ApiError(400, "empty_text", "text が空です")
    if config.allowed_characters:
        allowed = set(normalize_for_synthesis(config.allowed_characters))
        if any(char not in allowed for char in normalized):
            raise ApiError(400, "disallowed_character", "許可されていない文字が含まれています")
    return normalized


def validate_speed(raw: object) -> float:
    if raw is None:
        return 1.0
    if not isinstance(raw, (int, float)) or isinstance(raw, bool):
        raise ApiError(400, "invalid_speed", "speed_scale は数値で指定してください")
    speed = round(float(raw), 2)
    if not (SPEED_MIN <= speed <= SPEED_MAX):
        raise ApiError(
            400,
            "invalid_speed",
            f"speed_scale は {SPEED_MIN}〜{SPEED_MAX} の範囲で指定してください",
        )
    return speed


def cache_path_for(
    cache_dir: Path,
    normalized_text: str,
    speaker_uuid: str,
    style_id: int,
    speed_scale: float,
) -> Path:
    """キャッシュパスを決める。

    speed_scale=1.0 のときは VoiceCacheManager.get_cache_path と
    完全に同じキー（bot 本体のキャッシュと互換）。それ以外は
    キー材料に速度を追加し、別キャッシュにする。
    """
    key_material = f"{normalized_text}\0{speaker_uuid}\0{style_id}"
    if speed_scale != 1.0:
        key_material += f"\0{speed_scale:.2f}"
    hash_str = hashlib.sha256(key_material.encode("utf-8")).hexdigest()
    return cache_dir / f"{hash_str}.wav"


def _write_meta(
    wav_path: Path,
    normalized_text: str,
    speaker_uuid: str,
    style_id: int,
    speed_scale: float,
) -> None:
    meta_path = wav_path.with_suffix(".json")
    if meta_path.exists():
        return
    meta: dict[str, object] = {
        "text": normalized_text,
        "speaker_uuid": speaker_uuid,
        "style_id": style_id,
    }
    if speed_scale != 1.0:
        meta["speed_scale"] = speed_scale
    try:
        save_json_atomic(meta_path, meta)
    except OSError as error:
        logger.error("メタデータの保存に失敗: %s", error)


def _write_bytes_atomic(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(dir=path.parent, prefix=".tmp-", suffix=".wav")
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "wb") as file:
            file.write(data)
            file.flush()
            os.fsync(file.fileno())
        os.replace(tmp_path, path)
    except BaseException:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise


async def _default_synthesize(
    state: ApiState,
    normalized_text: str,
    speaker_uuid: str,
    style_id: int,
    speed_scale: float,
) -> bytes:
    """COEIROINK /v1/synthesis を叩く（audio_engine.prepare_audio と同じ本文）。"""
    assert state.session is not None
    request_body = {
        "text": normalized_text,
        "styleId": style_id,
        "volumeScale": 1.0,
        "speedScale": speed_scale,
        "pitchScale": 0.0,
        "intonationScale": 1.0,
        "prePhonemeLength": 0.0,
        "postPhonemeLength": 0.0,
        "outputSamplingRate": 48000,
        "outputStereo": False,
        "sampledIntervalValue": 0,
        "adjustedF0": [],
        "processingAlgorithm": "coeiroink",
        "startTrimBuffer": 0,
        "endTrimBuffer": 0,
        "prosodyDetail": [],
        "speakerUuid": speaker_uuid,
    }
    url = f"{state.config.coeiroink_base_url}/v1/synthesis"
    timeout = ClientTimeout(total=state.config.engine_timeout_seconds, connect=5)
    try:
        async with state.session.post(url, json=request_body, timeout=timeout) as resp:
            if resp.status != 200:
                body = (await resp.text())[:200]
                logger.error("COEIROINK returned %s: %s", resp.status, body)
                raise ApiError(502, "engine_error", "音声合成エンジンがエラーを返しました")
            data = await resp.content.read(MAX_WAV_BYTES + 1)
    except ApiError:
        raise
    except Exception as error:  # 接続失敗・タイムアウト等
        logger.error("COEIROINK への接続に失敗: %s", error)
        raise ApiError(502, "engine_unavailable", "音声合成エンジンに接続できません") from error
    if len(data) > MAX_WAV_BYTES:
        raise ApiError(502, "engine_error", "音声合成エンジンの応答が大きすぎます")
    if len(data) < 44 or not data.startswith(b"RIFF"):
        logger.error("COEIROINK の応答が WAV ではない (%d bytes)", len(data))
        raise ApiError(502, "engine_error", "音声合成エンジンが不正な応答を返しました")
    return data


async def _default_engine_health(state: ApiState) -> tuple[bool, str]:
    assert state.session is not None
    url = f"{state.config.coeiroink_base_url}/v1/speakers"
    try:
        async with state.session.get(
            url, timeout=ClientTimeout(total=3, connect=2)
        ) as resp:
            await resp.read()
            # 5xx でなければエンジン自体は応答しているとみなす
            return resp.status < 500, f"HTTP {resp.status}"
    except Exception as error:
        # 詳細（内部アドレス等）は公開レスポンスに出さずログのみに残す
        logger.warning("エンジン到達性チェック失敗: %s", error)
        return False, "unreachable"


async def _synthesize_and_store(
    state: ApiState,
    synthesize: SynthesizeFn,
    normalized_text: str,
    speaker_uuid: str,
    style_id: int,
    speed_scale: float,
    wav_path: Path,
) -> Path:
    async with state.synthesis_semaphore:
        # 待っている間に別経路でキャッシュができていたら再利用する
        if wav_path.exists() and wav_path.stat().st_size > 0:
            return wav_path
        data = await synthesize(normalized_text, speaker_uuid, style_id, speed_scale)
        await asyncio.to_thread(_write_bytes_atomic, wav_path, data)
        await asyncio.to_thread(
            _write_meta, wav_path, normalized_text, speaker_uuid, style_id, speed_scale
        )
        await asyncio.to_thread(state.cache_manager.clean_cache)
        return wav_path


def _wav_response(path: Path, cache_status: str) -> web.FileResponse:
    # atime を更新して clean_cache の古い順削除が LRU として働くようにする
    try:
        os.utime(path, None)
    except OSError:
        pass
    response = web.FileResponse(path)
    response.headers["Content-Type"] = "audio/wav"
    response.headers["X-Cache"] = cache_status
    response.headers["Content-Disposition"] = 'inline; filename="tts.wav"'
    return response


async def handle_synthesize(request: web.Request) -> web.StreamResponse:
    state: ApiState = request.app[STATE_KEY]
    config = state.config
    try:
        try:
            payload = await request.json()
        except (json.JSONDecodeError, UnicodeDecodeError) as error:
            raise ApiError(400, "invalid_json", "JSONとして読めません") from error
        if not isinstance(payload, dict):
            raise ApiError(400, "invalid_json", "JSONオブジェクトを送ってください")

        normalized_text = validate_text(payload.get("text"), config)
        speaker_uuid, style_id = resolve_style(
            payload.get("speaker_uuid"), payload.get("style_id")
        )
        speed_scale = validate_speed(payload.get("speed_scale"))
    except ApiError as error:
        return _error_response(error)

    cache_dir = Path(config.cache_dir)
    wav_path = cache_path_for(
        cache_dir, normalized_text, speaker_uuid, style_id, speed_scale
    )
    ip = client_ip(request, config.trust_proxy)

    # キャッシュヒット（合成しないので緩い制限）
    if wav_path.exists() and wav_path.stat().st_size > 0:
        retry = state.hit_limiter.check(ip)
        if retry is not None:
            return _rate_limited(retry)
        return _wav_response(wav_path, "HIT")

    # 同一キーの合成が進行中なら集約して待つ（スタンピード防止）
    inflight_key = wav_path.name
    task = state.inflight.get(inflight_key)
    if task is not None:
        retry = state.hit_limiter.check(ip)
        if retry is not None:
            return _rate_limited(retry)
        try:
            path = await asyncio.shield(task)
        except ApiError as error:
            return _error_response(error)
        return _wav_response(path, "HIT")

    # ここから新規合成（厳しい制限＋全体上限＋キュー上限）
    retry = state.miss_limiter.check(ip)
    if retry is not None:
        return _rate_limited(retry)
    retry = state.global_miss_limiter.check("global")
    if retry is not None:
        return _rate_limited(retry)
    if state.pending_synthesis >= (
        config.synthesis_concurrency + config.synthesis_queue_max
    ):
        response = web.json_response(
            {"error": "busy", "message": "合成が混み合っています"}, status=503
        )
        response.headers["Retry-After"] = "5"
        return response

    synthesize: SynthesizeFn = request.app[SYNTHESIZE_KEY]
    task = asyncio.create_task(
        _synthesize_and_store(
            state,
            synthesize,
            normalized_text,
            speaker_uuid,
            style_id,
            speed_scale,
            wav_path,
        )
    )
    state.inflight[inflight_key] = task
    state.pending_synthesis += 1

    def _cleanup(done: asyncio.Task[Path]) -> None:
        state.inflight.pop(inflight_key, None)
        state.pending_synthesis -= 1
        if not done.cancelled() and done.exception() is not None:
            logger.error("合成タスクが失敗: %s", done.exception())

    task.add_done_callback(_cleanup)
    try:
        path = await asyncio.shield(task)
    except ApiError as error:
        return _error_response(error)
    return _wav_response(path, "MISS")


async def handle_speakers(request: web.Request) -> web.Response:
    state: ApiState = request.app[STATE_KEY]
    ip = client_ip(request, state.config.trust_proxy)
    retry = state.hit_limiter.check(ip)
    if retry is not None:
        return _rate_limited(retry)
    speakers = [
        {
            "name": model.name,
            "speaker_uuid": model.value.uuid,
            "styles": [
                {"style_id": style.id, "name": style.name}
                for style in model.value.styles
            ],
        }
        for model in Models
    ]
    default_uuid, default_style = Models.get_default_style()
    return web.json_response(
        {
            "speakers": speakers,
            "default": {"speaker_uuid": default_uuid, "style_id": default_style},
        }
    )


async def handle_healthz(request: web.Request) -> web.Response:
    engine_health: EngineHealthFn = request.app[ENGINE_HEALTH_KEY]
    reachable, detail = await engine_health()
    return web.json_response(
        {
            "status": "ok" if reachable else "degraded",
            "engine": {"reachable": reachable, "detail": detail},
        },
        status=200 if reachable else 503,
    )


@web.middleware
async def cors_middleware(
    request: web.Request, handler: Callable[[web.Request], Awaitable[web.StreamResponse]]
) -> web.StreamResponse:
    """CORS_ORIGINS に一致する Origin にだけ CORS ヘッダーを付ける。

    CORS は認証ではない（ブラウザ以外からは普通に叩ける）。
    濫用対策はレート制限等が担う。
    """
    state: ApiState = request.app[STATE_KEY]
    origin = request.headers.get("Origin")
    allowed_origin: str | None = None
    if origin and state.config.cors_origins:
        if "*" in state.config.cors_origins:
            allowed_origin = "*"
        elif origin in state.config.cors_origins:
            allowed_origin = origin

    if request.method == "OPTIONS" and origin:
        response: web.StreamResponse = web.Response(status=204)
    else:
        try:
            response = await handler(request)
        except web.HTTPException as error:
            # 413（ボディ上限）や 404 等にも CORS ヘッダーを付ける
            response = error

    response.headers.setdefault("X-Content-Type-Options", "nosniff")
    if allowed_origin:
        response.headers["Access-Control-Allow-Origin"] = allowed_origin
        response.headers["Vary"] = "Origin"
        if request.method == "OPTIONS":
            response.headers["Access-Control-Allow-Methods"] = "GET, POST, OPTIONS"
            response.headers["Access-Control-Allow-Headers"] = "Content-Type"
            response.headers["Access-Control-Max-Age"] = "86400"
        else:
            response.headers["Access-Control-Expose-Headers"] = "X-Cache, Retry-After"
    return response


def create_app(
    config: Config | None = None,
    synthesize: SynthesizeFn | None = None,
    engine_health: EngineHealthFn | None = None,
) -> web.Application:
    config = config or Config.from_env()
    cache_manager = VoiceCacheManager(
        cache_dir=config.cache_dir,
        max_size_mb=config.cache_max_mb,
        logger=logging.getLogger("tts_api.cache"),
    )
    state = ApiState(
        config=config,
        cache_manager=cache_manager,
        miss_limiter=TokenBucketLimiter(config.rate_limit_miss_per_minute),
        hit_limiter=TokenBucketLimiter(config.rate_limit_hit_per_minute),
        global_miss_limiter=TokenBucketLimiter(
            config.global_rate_limit_miss_per_minute
        ),
        synthesis_semaphore=asyncio.Semaphore(config.synthesis_concurrency),
    )

    app = web.Application(
        middlewares=[cors_middleware], client_max_size=config.max_body_bytes
    )
    app[STATE_KEY] = state
    app[SYNTHESIZE_KEY] = synthesize or (
        lambda text, uuid, style, speed: _default_synthesize(
            state, text, uuid, style, speed
        )
    )
    app[ENGINE_HEALTH_KEY] = engine_health or (lambda: _default_engine_health(state))

    async def _on_startup(app_: web.Application) -> None:
        state.session = ClientSession()

    async def _on_cleanup(app_: web.Application) -> None:
        if state.session is not None:
            await state.session.close()

    app.on_startup.append(_on_startup)
    app.on_cleanup.append(_on_cleanup)

    app.router.add_post("/v1/synthesize", handle_synthesize)
    app.router.add_get("/v1/speakers", handle_speakers)
    app.router.add_get("/healthz", handle_healthz)
    return app


def main() -> None:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    config = Config.from_env()
    if "*" in config.cors_origins:
        logger.warning("CORS_ORIGINS=* : 全オリジンからブラウザ経由で叩けます")
    if not config.cors_origins:
        logger.info("CORS_ORIGINS 未設定: CORS 無効（同一オリジンのみ）")
    logger.info(
        "tts-api listening on %s:%s (engine=%s, cache=%s)",
        config.host,
        config.port,
        config.coeiroink_base_url,
        config.cache_dir,
    )
    web.run_app(create_app(config), host=config.host, port=config.port)


if __name__ == "__main__":
    main()
