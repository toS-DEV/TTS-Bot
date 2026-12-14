#!/usr/bin/env python3
"""公開Webアプリ向けTTS API。

TTS-Bot の音声生成（COEIROINK連携）とキャッシュ管理を切り出した、
ブラウザから直接叩ける HTTP API。Discord には依存しない。

エンドポイント:
    POST /v1/synthesize  {text, speaker_uuid?, style_id?, speed_scale?}
                         -> audio/wav（X-Cache: HIT/MISS）
    GET  /v1/speakers    利用可能な話者・表情一覧（話者は許可リスト固定、
                         表情はエンジンから動的取得）
    POST /v1/session     Turnstile トークンを検証し短命セッションを発行
                         （TTS_API_KEYS 設定時は APIキーでも合成可）
    GET  /v1/config      公開設定（Turnstile サイトキー、サンプル文など）
    PUT  /v1/admin/config 管理者設定の更新（Cloudflare Access JWT 必須）
    GET  /healthz        API自体の死活（エンジンはオンデマンド起動のため
                         プローブしない）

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
import base64
import hashlib
import hmac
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
    # bot と共有するキャッシュの容量上限。削除は API 側だけが担当する
    # （bot 側は CACHE_CLEANUP_ENABLED=false で無効化する想定）。
    cache_max_mb: int = 1024
    # 公開を許可する話者 UUID（カンマ区切り環境変数 ALLOWED_SPEAKER_UUIDS）。
    # 空なら models/voice_style.py の話者（現在は1話者）だけを許可する。
    # エンジンに別話者を追加しても、この設定を変えない限り使えない。
    # 一方、許可話者の表情（style）はエンジンから動的取得するので、
    # 表情の追加は設定変更なしで反映される。
    allowed_speaker_uuids: tuple[str, ...] = ()
    speakers_cache_seconds: float = 60.0
    # Turnstile（悪用対策）。TURNSTILE_SECRET 設定時のみ /v1/synthesize で
    # セッショントークンを要求する。未設定時は従来通り（開発用）。
    turnstile_secret: str = ""
    turnstile_site_key: str = ""
    # セッショントークンの HMAC 秘密鍵。未設定時は TURNSTILE_SECRET から導出する。
    session_secret: str = ""
    session_ttl_seconds: int = 1800
    # APIキー（アプリ組み込み用）。TTS_API_KEYS（カンマ区切り、複数可）
    # 設定時のみ有効で、一致すれば Turnstile セッションなしで合成できる。
    # 管理者API（/v1/admin/*）には使えない。未設定なら従来通り。
    api_keys: tuple[str, ...] = ()
    # 管理者設定（Cloudflare Access）。両方設定時のみ PUT /v1/admin/config 有効。
    cf_access_team_domain: str = ""
    cf_access_aud: str = ""
    # 管理者設定の永続化先（ボリューム上の JSON）。
    site_config_path: str = "site-config.json"
    sample_text: str = "吾輩は猫である、名前はまだない"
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
    # オンデマンド起動のコールドスタート（数十秒）を見込む
    engine_timeout_seconds: float = 90.0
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
            cache_max_mb=max(1, _env_int("CACHE_MAX_MB", 1024)),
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
                1.0, float(_env_int("ENGINE_TIMEOUT_SECONDS", 90))
            ),
            allowed_characters=os.getenv("ALLOWED_CHARACTERS", ""),
            allowed_speaker_uuids=tuple(
                uuid.strip()
                for uuid in os.getenv("ALLOWED_SPEAKER_UUIDS", "").split(",")
                if uuid.strip()
            ),
            turnstile_secret=os.getenv("TURNSTILE_SECRET", "").strip(),
            turnstile_site_key=os.getenv("TURNSTILE_SITE_KEY", "").strip(),
            session_secret=os.getenv("SESSION_SECRET", "").strip(),
            session_ttl_seconds=max(60, _env_int("SESSION_TTL_SECONDS", 1800)),
            api_keys=tuple(
                key.strip()
                for key in os.getenv("TTS_API_KEYS", "").split(",")
                if key.strip()
            ),
            cf_access_team_domain=os.getenv("CF_ACCESS_TEAM_DOMAIN", "").strip(),
            cf_access_aud=os.getenv("CF_ACCESS_AUD", "").strip(),
            site_config_path=os.getenv("SITE_CONFIG_PATH", "site-config.json"),
            sample_text=os.getenv(
                "SAMPLE_TEXT", "吾輩は猫である、名前はまだない"
            ),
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
    speakers_cache: tuple[float, list[dict[str, object]]] | None = None
    jwks_cache: tuple[float, dict[str, object]] | None = None
    site_config: dict[str, str] = field(default_factory=dict)


# 合成関数: (正規化済みテキスト, speaker_uuid, style_id, speed) -> WAV bytes
SynthesizeFn = Callable[[str, str, int, float], Awaitable[bytes]]
# エンジン到達性: () -> (到達可能か, 詳細文字列)
EngineHealthFn = Callable[[], Awaitable[tuple[bool, str]]]

# エンジン話者一覧の取得: () -> エンジン応答 JSON（生データ）
SpeakersFn = Callable[[], Awaitable[object]]
# Turnstile 検証: (トークン, クライアントIP) -> 成功したか
TurnstileVerifyFn = Callable[[str, str], Awaitable[bool]]
# Cloudflare Access の JWKS 取得: () -> JWKS JSON
JwksFn = Callable[[], Awaitable[dict[str, object]]]

STATE_KEY = web.AppKey("state", ApiState)
SYNTHESIZE_KEY = web.AppKey("synthesize", SynthesizeFn)
ENGINE_HEALTH_KEY = web.AppKey("engine_health", EngineHealthFn)
SPEAKERS_KEY = web.AppKey("speakers", SpeakersFn)
TURNSTILE_VERIFY_KEY = web.AppKey("turnstile_verify", TurnstileVerifyFn)
JWKS_KEY = web.AppKey("jwks", JwksFn)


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


def allowed_speaker_uuids(config: Config) -> tuple[str, ...]:
    """公開を許可する話者 UUID。未設定時は Models の話者（現在1話者）のみ。"""
    if config.allowed_speaker_uuids:
        return config.allowed_speaker_uuids
    return tuple(model.value.uuid for model in Models)


def _static_speakers(config: Config) -> list[dict[str, object]]:
    """エンジン不達時のフォールバック（Models の固定定義）。"""
    allowed = set(allowed_speaker_uuids(config))
    return [
        {
            "name": model.name,
            "speaker_uuid": model.value.uuid,
            "styles": [
                {"style_id": style.id, "name": style.name}
                for style in model.value.styles
            ],
        }
        for model in Models
        if model.value.uuid in allowed
    ]


def _parse_engine_speakers(
    data: object, config: Config
) -> list[dict[str, object]] | None:
    """COEIROINK /v1/speakers 応答を正規化し、許可話者だけに絞る。

    エンジン側のキー名の揺れ（speakerUuid/speaker_uuid、styleId/style_id 等）
    を吸収する。解釈できなければ None（フォールバックさせる）。
    """
    if isinstance(data, dict):
        raw_list = data.get("speakers")
    else:
        raw_list = data
    if not isinstance(raw_list, list):
        return None
    allowed = set(allowed_speaker_uuids(config))
    static_names = {model.value.uuid: model.name for model in Models}
    speakers: list[dict[str, object]] = []
    for entry in raw_list:
        if not isinstance(entry, dict):
            continue
        uuid = entry.get("speakerUuid") or entry.get("speaker_uuid") or entry.get("uuid")
        if not isinstance(uuid, str) or uuid not in allowed:
            # 許可外の話者はエンジンに入っていても公開しない
            continue
        styles: list[dict[str, object]] = []
        raw_styles = entry.get("styles")
        if isinstance(raw_styles, list):
            for raw_style in raw_styles:
                if not isinstance(raw_style, dict):
                    continue
                style_id = raw_style.get("styleId", raw_style.get("style_id", raw_style.get("id")))
                if not isinstance(style_id, int) or isinstance(style_id, bool):
                    continue
                name = (
                    raw_style.get("styleName")
                    or raw_style.get("style_name")
                    or raw_style.get("name")
                    or str(style_id)
                )
                styles.append({"style_id": style_id, "name": str(name)})
        if not styles:
            continue
        name = entry.get("speakerName") or entry.get("name") or static_names.get(uuid, uuid)
        speakers.append(
            {"name": str(name), "speaker_uuid": uuid, "styles": styles}
        )
    return speakers or None


async def get_speakers(
    state: ApiState, fetch_speakers: SpeakersFn
) -> list[dict[str, object]]:
    """許可話者とその表情一覧。表情はエンジンから動的取得（短時間キャッシュ）。"""
    now = time.monotonic()
    if state.speakers_cache is not None:
        cached_at, cached = state.speakers_cache
        if now - cached_at < state.config.speakers_cache_seconds:
            return cached
    speakers: list[dict[str, object]] | None = None
    try:
        speakers = _parse_engine_speakers(await fetch_speakers(), state.config)
    except Exception as error:  # エンジン不達・不正応答はフォールバック
        logger.warning("エンジン話者一覧の取得に失敗: %s", error)
    if speakers is None:
        speakers = _static_speakers(state.config)
        # フォールバックは短めにキャッシュし、エンジン復旧を早く拾う
        state.speakers_cache = (
            now - state.config.speakers_cache_seconds + 10.0,
            speakers,
        )
    else:
        state.speakers_cache = (now, speakers)
    return speakers


async def resolve_style(
    state: ApiState,
    fetch_speakers: SpeakersFn,
    speaker_uuid: object,
    style_id: object,
) -> tuple[str, int]:
    """話者・表情を解決する。話者は許可リスト固定、表情は動的一覧で検証。"""
    if speaker_uuid is not None and not isinstance(speaker_uuid, str):
        raise ApiError(400, "invalid_speaker", "speaker_uuid は文字列で指定してください")
    if style_id is not None and (
        not isinstance(style_id, int) or isinstance(style_id, bool)
    ):
        raise ApiError(400, "invalid_style", "style_id は整数で指定してください")

    speakers = await get_speakers(state, fetch_speakers)
    if not speakers:
        raise ApiError(503, "no_speaker", "利用可能な話者がありません")

    if speaker_uuid is None and style_id is None:
        first = speakers[0]
        return str(first["speaker_uuid"]), int(first["styles"][0]["style_id"])  # type: ignore[index]

    if style_id is not None:
        for speaker in speakers:
            for style in speaker["styles"]:  # type: ignore[union-attr]
                if style["style_id"] == style_id:
                    if speaker_uuid is not None and speaker_uuid != speaker["speaker_uuid"]:
                        raise ApiError(
                            400,
                            "style_mismatch",
                            "speaker_uuid と style_id の組み合わせが不正です",
                        )
                    return str(speaker["speaker_uuid"]), style_id
        raise ApiError(400, "unknown_style", "許可されていない style_id です")

    for speaker in speakers:
        if speaker["speaker_uuid"] == speaker_uuid:
            return str(speaker_uuid), int(speaker["styles"][0]["style_id"])  # type: ignore[index]
    raise ApiError(400, "unknown_speaker", "許可されていない speaker_uuid です")


# --- セッショントークン（Turnstile 検証後に発行する短命トークン） ---


def _b64url_encode(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _b64url_decode(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def _session_key(config: Config) -> bytes:
    if config.session_secret:
        return config.session_secret.encode("utf-8")
    # SESSION_SECRET 未設定時は Turnstile シークレットから用途分離して導出
    return hashlib.sha256(
        b"tts-api-session:" + config.turnstile_secret.encode("utf-8")
    ).digest()


def issue_session_token(config: Config, now: float | None = None) -> str:
    issued = int(time.time() if now is None else now)
    payload = {"iat": issued, "exp": issued + config.session_ttl_seconds}
    payload_b64 = _b64url_encode(
        json.dumps(payload, separators=(",", ":")).encode("utf-8")
    )
    signature = hmac.new(
        _session_key(config), payload_b64.encode("ascii"), hashlib.sha256
    ).digest()
    return f"{payload_b64}.{_b64url_encode(signature)}"


def verify_session_token(
    config: Config, token: str, now: float | None = None
) -> bool:
    try:
        payload_b64, signature_b64 = token.split(".", 1)
        expected = hmac.new(
            _session_key(config), payload_b64.encode("ascii"), hashlib.sha256
        ).digest()
        if not hmac.compare_digest(expected, _b64url_decode(signature_b64)):
            return False
        payload = json.loads(_b64url_decode(payload_b64))
        exp = payload.get("exp")
        if not isinstance(exp, (int, float)):
            return False
        return float(exp) > (time.time() if now is None else now)
    except Exception:
        return False


# --- サイト設定（管理者が変更できる公開設定） ---

SITE_CONFIG_KEYS = ("turnstile_site_key", "sample_text")


def load_site_config(config: Config) -> dict[str, str]:
    """永続化された管理者設定を読む。無ければ環境変数の既定値。"""
    site_config = {
        "turnstile_site_key": config.turnstile_site_key,
        "sample_text": config.sample_text,
    }
    path = Path(config.site_config_path)
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return site_config
    if isinstance(data, dict):
        for key in SITE_CONFIG_KEYS:
            value = data.get(key)
            if isinstance(value, str) and value:
                site_config[key] = value
    return site_config


def public_config(state: ApiState) -> dict[str, object]:
    config = state.config
    return {
        "turnstile_site_key": state.site_config.get("turnstile_site_key", ""),
        "sample_text": state.site_config.get("sample_text", ""),
        "turnstile_required": bool(config.turnstile_secret),
        "admin_enabled": bool(config.cf_access_team_domain and config.cf_access_aud),
    }


# --- Cloudflare Access JWT 検証（標準ライブラリのみ、RS256） ---

# SHA-256 の DigestInfo プレフィックス（RSASSA-PKCS1-v1_5）
_SHA256_DIGEST_INFO_PREFIX = bytes.fromhex("3031300d060960864801650304020105000420")


def _access_issuer(team_domain: str) -> str:
    domain = team_domain.strip().removeprefix("https://").removeprefix("http://")
    domain = domain.rstrip("/")
    if "." not in domain:
        domain = f"{domain}.cloudflareaccess.com"
    return f"https://{domain}"


def _verify_rs256(signing_input: bytes, signature: bytes, jwk: dict[str, object]) -> bool:
    try:
        n = int.from_bytes(_b64url_decode(str(jwk["n"])), "big")
        e = int.from_bytes(_b64url_decode(str(jwk["e"])), "big")
    except Exception:
        return False
    key_size = (n.bit_length() + 7) // 8
    if len(signature) != key_size:
        return False
    encoded = pow(int.from_bytes(signature, "big"), e, n).to_bytes(key_size, "big")
    digest = hashlib.sha256(signing_input).digest()
    expected_tail = b"\x00" + _SHA256_DIGEST_INFO_PREFIX + digest
    if not encoded.startswith(b"\x00\x01") or not encoded.endswith(expected_tail):
        return False
    padding = encoded[2 : len(encoded) - len(expected_tail)]
    return len(padding) >= 8 and all(byte == 0xFF for byte in padding)


async def verify_access_jwt(
    state: ApiState, fetch_jwks: JwksFn, token: str
) -> bool:
    """Cf-Access-Jwt-Assertion をチームの JWKS で検証する。"""
    config = state.config
    try:
        header_b64, payload_b64, signature_b64 = token.split(".")
        header = json.loads(_b64url_decode(header_b64))
        payload = json.loads(_b64url_decode(payload_b64))
        signature = _b64url_decode(signature_b64)
    except Exception:
        return False
    if header.get("alg") != "RS256":
        return False
    kid = header.get("kid")

    async def find_key(force_refresh: bool) -> dict[str, object] | None:
        now = time.monotonic()
        if (
            not force_refresh
            and state.jwks_cache is not None
            and now - state.jwks_cache[0] < 3600
        ):
            jwks = state.jwks_cache[1]
        else:
            try:
                jwks = await fetch_jwks()
            except Exception as error:
                logger.warning("Access JWKS の取得に失敗: %s", error)
                return None
            state.jwks_cache = (now, jwks)
        keys = jwks.get("keys")
        if not isinstance(keys, list):
            return None
        for key in keys:
            if isinstance(key, dict) and (kid is None or key.get("kid") == kid):
                return key
        return None

    jwk = await find_key(force_refresh=False)
    if jwk is None:
        # 鍵ローテーション直後の可能性に備えて一度だけ再取得する
        jwk = await find_key(force_refresh=True)
    if jwk is None:
        return False
    signing_input = f"{header_b64}.{payload_b64}".encode("ascii")
    if not _verify_rs256(signing_input, signature, jwk):
        return False
    exp = payload.get("exp")
    if not isinstance(exp, (int, float)) or float(exp) <= time.time():
        return False
    if payload.get("iss") != _access_issuer(config.cf_access_team_domain):
        return False
    aud = payload.get("aud")
    audiences = aud if isinstance(aud, list) else [aud]
    return config.cf_access_aud in audiences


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


async def _read_response_body(content: object, max_bytes: int) -> bytes:
    """エンジン応答を全量読む（上限超過は engine_error）。

    StreamReader.read(n) は n バイト全量ではなく、届いた最初の
    チャンクだけを返すことがあるため、WAV が先頭数KBで切り捨て
    られてしまう。チャンクを順次蓄積して全量を集める。
    """
    chunks: list[bytes] = []
    total = 0
    async for chunk in content.iter_chunked(64 * 1024):  # type: ignore[attr-defined]
        total += len(chunk)
        if total > max_bytes:
            raise ApiError(
                502, "engine_error", "音声合成エンジンの応答が大きすぎます"
            )
        chunks.append(chunk)
    return b"".join(chunks)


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
            data = await _read_response_body(resp.content, MAX_WAV_BYTES)
    except ApiError:
        raise
    except Exception as error:  # 接続失敗・タイムアウト等
        logger.error("COEIROINK への接続に失敗: %s", error)
        raise ApiError(502, "engine_unavailable", "音声合成エンジンに接続できません") from error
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


async def _default_fetch_speakers(state: ApiState) -> object:
    assert state.session is not None
    url = f"{state.config.coeiroink_base_url}/v1/speakers"
    async with state.session.get(
        url, timeout=ClientTimeout(total=5, connect=2)
    ) as resp:
        if resp.status != 200:
            raise ApiError(502, "engine_error", "話者一覧を取得できません")
        return await resp.json(content_type=None)


async def _default_turnstile_verify(
    state: ApiState, token: str, ip: str
) -> bool:
    assert state.session is not None
    url = "https://challenges.cloudflare.com/turnstile/v0/siteverify"
    data = {"secret": state.config.turnstile_secret, "response": token}
    if ip and ip != "unknown":
        data["remoteip"] = ip
    try:
        async with state.session.post(
            url, data=data, timeout=ClientTimeout(total=10, connect=5)
        ) as resp:
            result = await resp.json(content_type=None)
    except Exception as error:
        logger.warning("Turnstile 検証に失敗: %s", error)
        return False
    return isinstance(result, dict) and result.get("success") is True


async def _default_fetch_jwks(state: ApiState) -> dict[str, object]:
    assert state.session is not None
    issuer = _access_issuer(state.config.cf_access_team_domain)
    url = f"{issuer}/cdn-cgi/access/certs"
    async with state.session.get(
        url, timeout=ClientTimeout(total=10, connect=5)
    ) as resp:
        if resp.status != 200:
            raise ApiError(502, "jwks_error", "Access の公開鍵を取得できません")
        data = await resp.json(content_type=None)
    if not isinstance(data, dict):
        raise ApiError(502, "jwks_error", "Access の公開鍵が不正です")
    return data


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


def api_key_authorized(config: Config, request: web.Request) -> bool:
    """APIキーが一致するか。キー値はログに出さない。

    Authorization: Bearer <キー> と X-API-Key: <キー> の両方を受け付ける。
    比較は定数時間比較で、設定済みキー全件と照合する。
    """
    if not config.api_keys:
        return False
    candidates = []
    auth = request.headers.get("Authorization", "")
    if auth.startswith("Bearer "):
        candidates.append(auth.removeprefix("Bearer ").strip())
    header_key = request.headers.get("X-API-Key", "").strip()
    if header_key:
        candidates.append(header_key)
    matched = False
    for candidate in candidates:
        if not candidate:
            continue
        for key in config.api_keys:
            if hmac.compare_digest(candidate, key):
                matched = True
    return matched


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

        # Turnstile 設定時はセッション必須（キャッシュヒットも含む。
        # ヒットだけ無認証にするとセッション発行を迂回できてしまうため）。
        # ただし APIキーが一致する場合はセッションなしで合成できる
        # （アプリ組み込み用。レート制限は従来通り適用される）。
        # キー不一致・未提示は従来通りセッション判定へフォールバックする。
        if config.turnstile_secret and not api_key_authorized(config, request):
            auth = request.headers.get("Authorization", "")
            token = (
                auth.removeprefix("Bearer ").strip()
                if auth.startswith("Bearer ")
                else request.headers.get("X-Session-Token", "").strip()
            )
            if not token or not verify_session_token(config, token):
                raise ApiError(
                    401,
                    "session_required",
                    "セッションが必要です。Turnstile 検証後に /v1/session で発行してください",
                )
        normalized_text = validate_text(payload.get("text"), config)
        speaker_uuid, style_id = await resolve_style(
            state,
            request.app[SPEAKERS_KEY],
            payload.get("speaker_uuid"),
            payload.get("style_id"),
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
    speakers = await get_speakers(state, request.app[SPEAKERS_KEY])
    default = None
    if speakers:
        default = {
            "speaker_uuid": speakers[0]["speaker_uuid"],
            "style_id": speakers[0]["styles"][0]["style_id"],  # type: ignore[index]
        }
    return web.json_response({"speakers": speakers, "default": default})


async def handle_session(request: web.Request) -> web.Response:
    """Turnstile トークンを検証して短命セッションを発行する。"""
    state: ApiState = request.app[STATE_KEY]
    config = state.config
    if not config.turnstile_secret:
        # 未設定時は従来通りセッション不要（開発用）
        return web.json_response(
            {"turnstile_required": False, "session_token": None, "expires_in": 0}
        )
    ip = client_ip(request, config.trust_proxy)
    retry = state.hit_limiter.check(ip)
    if retry is not None:
        return _rate_limited(retry)
    try:
        payload = await request.json()
    except (json.JSONDecodeError, UnicodeDecodeError):
        payload = {}
    token = ""
    if isinstance(payload, dict):
        raw = payload.get("turnstile_token") or payload.get("token")
        if isinstance(raw, str):
            token = raw
    if not token:
        return _error_response(
            ApiError(400, "turnstile_required", "turnstile_token が必要です")
        )
    verify: TurnstileVerifyFn = request.app[TURNSTILE_VERIFY_KEY]
    if not await verify(token, ip):
        return _error_response(
            ApiError(403, "turnstile_failed", "Turnstile 検証に失敗しました")
        )
    return web.json_response(
        {
            "turnstile_required": True,
            "session_token": issue_session_token(config),
            "expires_in": config.session_ttl_seconds,
        }
    )


async def handle_get_config(request: web.Request) -> web.Response:
    state: ApiState = request.app[STATE_KEY]
    return web.json_response(public_config(state))


async def handle_put_admin_config(request: web.Request) -> web.Response:
    """管理者設定の更新。Cloudflare Access の JWT が必須。

    Access アプリ側で管理者だけに許可しておく前提で、ここでは
    JWT の署名・aud・iss・exp を検証する（未設定時は無効）。
    """
    state: ApiState = request.app[STATE_KEY]
    config = state.config
    if not (config.cf_access_team_domain and config.cf_access_aud):
        return _error_response(
            ApiError(503, "admin_disabled", "管理者設定は無効です")
        )
    token = request.headers.get("Cf-Access-Jwt-Assertion", "").strip()
    if not token or not await verify_access_jwt(
        state, request.app[JWKS_KEY], token
    ):
        return _error_response(
            ApiError(401, "admin_unauthorized", "Access 認証が必要です")
        )
    try:
        payload = await request.json()
    except (json.JSONDecodeError, UnicodeDecodeError) as error:
        return _error_response(
            ApiError(400, "invalid_json", "JSONとして読めません")
        )
    if not isinstance(payload, dict) or not payload:
        return _error_response(
            ApiError(400, "invalid_config", "設定オブジェクトを送ってください")
        )
    updated = dict(state.site_config)
    for key, value in payload.items():
        if key not in SITE_CONFIG_KEYS:
            return _error_response(
                ApiError(400, "unknown_config_key", f"未知の設定キーです: {key}")
            )
        if not isinstance(value, str) or len(value) > 200:
            return _error_response(
                ApiError(400, "invalid_config", f"{key} は200文字以内の文字列です")
            )
        if any(ord(char) < 0x20 for char in value):
            return _error_response(
                ApiError(400, "invalid_config", f"{key} に制御文字は使えません")
            )
        updated[key] = value
    path = Path(config.site_config_path)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        await asyncio.to_thread(save_json_atomic, path, updated)
    except OSError as error:
        logger.error("サイト設定の保存に失敗: %s", error)
        return _error_response(
            ApiError(500, "config_save_failed", "設定を保存できませんでした")
        )
    state.site_config = updated
    return web.json_response(public_config(state))


async def handle_healthz(request: web.Request) -> web.Response:
    # エンジンはオンデマンド起動（接続で起動・無通信で停止）のため、
    # 監視プローブでエンジンへ接続すると起こし続けてしまう。
    # ここでは API 自体の死活だけを返し、エンジンはプローブしない。
    # エンジン障害は合成リクエストの失敗（502）で検知する。
    return web.json_response(
        {
            "status": "ok",
            "engine": {"reachable": None, "detail": "on-demand (not probed)"},
        },
        status=200,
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
            response.headers["Access-Control-Allow-Methods"] = "GET, POST, PUT, OPTIONS"
            response.headers["Access-Control-Allow-Headers"] = (
                "Content-Type, Authorization, X-Session-Token, X-API-Key, "
                "Cf-Access-Jwt-Assertion"
            )
            response.headers["Access-Control-Max-Age"] = "86400"
        else:
            response.headers["Access-Control-Expose-Headers"] = "X-Cache, Retry-After"
    return response


def create_app(
    config: Config | None = None,
    synthesize: SynthesizeFn | None = None,
    engine_health: EngineHealthFn | None = None,
    fetch_speakers: SpeakersFn | None = None,
    turnstile_verify: TurnstileVerifyFn | None = None,
    fetch_jwks: JwksFn | None = None,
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
        site_config=load_site_config(config),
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
    app[SPEAKERS_KEY] = fetch_speakers or (lambda: _default_fetch_speakers(state))
    app[TURNSTILE_VERIFY_KEY] = turnstile_verify or (
        lambda token, ip: _default_turnstile_verify(state, token, ip)
    )
    app[JWKS_KEY] = fetch_jwks or (lambda: _default_fetch_jwks(state))

    async def _on_startup(app_: web.Application) -> None:
        state.session = ClientSession()

    async def _on_cleanup(app_: web.Application) -> None:
        if state.session is not None:
            await state.session.close()

    app.on_startup.append(_on_startup)
    app.on_cleanup.append(_on_cleanup)

    app.router.add_post("/v1/synthesize", handle_synthesize)
    app.router.add_get("/v1/speakers", handle_speakers)
    app.router.add_post("/v1/session", handle_session)
    app.router.add_get("/v1/config", handle_get_config)
    app.router.add_put("/v1/admin/config", handle_put_admin_config)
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
    if not config.turnstile_secret:
        logger.warning("TURNSTILE_SECRET 未設定: セッションなしで合成できます（開発用）")
    if not (config.cf_access_team_domain and config.cf_access_aud):
        logger.info("CF_ACCESS_* 未設定: 管理者設定エンドポイントは無効")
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
