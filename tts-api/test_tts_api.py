#!/usr/bin/env python3
"""tts-api のテスト。COEIROINKエンジンはモックする。

実行（リポジトリルートから）:
    python -m unittest tts-api/test_tts_api.py
    # または
    cd tts-api && python -m unittest test_tts_api
"""
import asyncio
import base64
import json
import sys
import time
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from aiohttp.test_utils import TestClient, TestServer  # noqa: E402

import app as tts_api  # noqa: E402
from models.voice_style import Models  # noqa: E402
from services.cache_manager import VoiceCacheManager  # noqa: E402
from utils.normalize import normalize_for_synthesis  # noqa: E402

FAKE_WAV = b"RIFF" + b"\x00" * 100


class FakeEngine:
    def __init__(self, delay: float = 0.0) -> None:
        self.calls: list[tuple[str, str, int, float]] = []
        self.delay = delay

    async def synthesize(
        self, text: str, speaker_uuid: str, style_id: int, speed: float
    ) -> bytes:
        self.calls.append((text, speaker_uuid, style_id, speed))
        if self.delay:
            await asyncio.sleep(self.delay)
        return FAKE_WAV

    async def health(self) -> tuple[bool, str]:
        return True, "HTTP 200"


class TtsApiTestCase(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.engine = FakeEngine()
        self.client: TestClient | None = None

    async def asyncTearDown(self) -> None:
        if self.client is not None:
            await self.client.close()
        self.tmp.cleanup()

    async def make_client(self, **config_kwargs: object) -> TestClient:
        fetch_speakers = config_kwargs.pop("fetch_speakers", None)
        turnstile_verify = config_kwargs.pop("turnstile_verify", None)
        fetch_jwks = config_kwargs.pop("fetch_jwks", None)
        config_kwargs.setdefault(
            "site_config_path", str(Path(self.tmp.name) / "site-config.json")
        )
        config = tts_api.Config(
            cache_dir=self.tmp.name,
            global_rate_limit_miss_per_minute=0,
            **config_kwargs,  # type: ignore[arg-type]
        )
        app = tts_api.create_app(
            config,
            synthesize=self.engine.synthesize,
            engine_health=self.engine.health,
            fetch_speakers=fetch_speakers,  # type: ignore[arg-type]
            turnstile_verify=turnstile_verify,  # type: ignore[arg-type]
            fetch_jwks=fetch_jwks,  # type: ignore[arg-type]
        )
        self.client = TestClient(TestServer(app))
        await self.client.start_server()
        return self.client

    async def test_synthesize_miss_then_hit(self) -> None:
        client = await self.make_client()
        resp = await client.post("/v1/synthesize", json={"text": "こんにちは"})
        self.assertEqual(resp.status, 200)
        self.assertEqual(resp.headers["X-Cache"], "MISS")
        self.assertEqual(resp.headers["Content-Type"], "audio/wav")
        self.assertEqual(await resp.read(), FAKE_WAV)

        resp = await client.post("/v1/synthesize", json={"text": "こんにちは"})
        self.assertEqual(resp.status, 200)
        self.assertEqual(resp.headers["X-Cache"], "HIT")
        # エンジンは1回だけ呼ばれる
        self.assertEqual(len(self.engine.calls), 1)

    async def test_cache_key_compatible_with_bot(self) -> None:
        # speed=1.0 のキャッシュパスが bot 本体の VoiceCacheManager と一致する
        manager = VoiceCacheManager(cache_dir=self.tmp.name)
        uuid, style_id = Models.get_default_style()
        bot_path = manager.get_cache_path("テスト", uuid, style_id)
        api_path = tts_api.cache_path_for(
            Path(self.tmp.name),
            normalize_for_synthesis("テスト"),
            uuid,
            style_id,
            1.0,
        )
        self.assertEqual(bot_path, api_path)

    async def test_speed_scale_uses_separate_cache(self) -> None:
        client = await self.make_client()
        await client.post("/v1/synthesize", json={"text": "あ"})
        resp = await client.post(
            "/v1/synthesize", json={"text": "あ", "speed_scale": 1.5}
        )
        self.assertEqual(resp.headers["X-Cache"], "MISS")
        resp = await client.post(
            "/v1/synthesize", json={"text": "あ", "speed_scale": 1.5}
        )
        self.assertEqual(resp.headers["X-Cache"], "HIT")
        self.assertEqual(len(self.engine.calls), 2)
        resp = await client.post(
            "/v1/synthesize", json={"text": "あ", "speed_scale": 3.0}
        )
        self.assertEqual(resp.status, 400)

    async def test_rate_limit_miss_but_hit_is_loose(self) -> None:
        client = await self.make_client(
            rate_limit_miss_per_minute=2, rate_limit_hit_per_minute=100
        )
        for text in ("あ", "い"):
            resp = await client.post("/v1/synthesize", json={"text": text})
            self.assertEqual(resp.status, 200)
        # 3回目の新規合成は制限される
        resp = await client.post("/v1/synthesize", json={"text": "う"})
        self.assertEqual(resp.status, 429)
        self.assertIn("Retry-After", resp.headers)
        # キャッシュヒットは制限に当たらない
        resp = await client.post("/v1/synthesize", json={"text": "あ"})
        self.assertEqual(resp.status, 200)
        self.assertEqual(resp.headers["X-Cache"], "HIT")

    async def test_text_validation(self) -> None:
        client = await self.make_client(max_text_length=5)
        resp = await client.post("/v1/synthesize", json={"text": "あいうえおか"})
        self.assertEqual(resp.status, 400)
        resp = await client.post("/v1/synthesize", json={"text": "   "})
        self.assertEqual(resp.status, 400)
        resp = await client.post("/v1/synthesize", json={"text": "あ\x01い"})
        self.assertEqual(resp.status, 400)
        resp = await client.post("/v1/synthesize", json={})
        self.assertEqual(resp.status, 400)

    async def test_speaker_allowlist(self) -> None:
        client = await self.make_client()
        resp = await client.post(
            "/v1/synthesize",
            json={"text": "あ", "speaker_uuid": "00000000-0000-0000-0000-000000000000"},
        )
        self.assertEqual(resp.status, 400)
        resp = await client.post(
            "/v1/synthesize", json={"text": "あ", "style_id": 999999}
        )
        self.assertEqual(resp.status, 400)
        # style_id のみ指定は許可リスト内で解決される
        _uuid, style_id = Models.get_default_style()
        resp = await client.post(
            "/v1/synthesize", json={"text": "あ", "style_id": style_id}
        )
        self.assertEqual(resp.status, 200)

    async def test_cors(self) -> None:
        client = await self.make_client(
            cors_origins=("https://example.com",)
        )
        resp = await client.post(
            "/v1/synthesize",
            json={"text": "あ"},
            headers={"Origin": "https://example.com"},
        )
        self.assertEqual(
            resp.headers.get("Access-Control-Allow-Origin"), "https://example.com"
        )
        resp = await client.post(
            "/v1/synthesize",
            json={"text": "あ"},
            headers={"Origin": "https://evil.example"},
        )
        self.assertNotIn("Access-Control-Allow-Origin", resp.headers)
        # プリフライト
        resp = await client.options(
            "/v1/synthesize",
            headers={
                "Origin": "https://example.com",
                "Access-Control-Request-Method": "POST",
            },
        )
        self.assertEqual(resp.status, 204)
        self.assertEqual(
            resp.headers.get("Access-Control-Allow-Origin"), "https://example.com"
        )

    async def test_cors_disabled_by_default(self) -> None:
        client = await self.make_client()
        resp = await client.post(
            "/v1/synthesize",
            json={"text": "あ"},
            headers={"Origin": "https://example.com"},
        )
        self.assertNotIn("Access-Control-Allow-Origin", resp.headers)

    async def test_body_size_limit(self) -> None:
        client = await self.make_client(
            max_body_bytes=64, cors_origins=("https://example.com",)
        )
        resp = await client.post(
            "/v1/synthesize",
            json={"text": "あ" * 100},
            headers={"Origin": "https://example.com"},
        )
        self.assertEqual(resp.status, 413)
        self.assertEqual(
            resp.headers.get("Access-Control-Allow-Origin"), "https://example.com"
        )

    async def test_speakers_and_healthz(self) -> None:
        client = await self.make_client()
        resp = await client.get("/v1/speakers")
        self.assertEqual(resp.status, 200)
        data = await resp.json()
        self.assertTrue(data["speakers"])
        self.assertIn("default", data)

        resp = await client.get("/healthz")
        self.assertEqual(resp.status, 200)
        data = await resp.json()
        self.assertEqual(data["status"], "ok")
        self.assertTrue(data["engine"]["reachable"])

    async def test_concurrent_same_text_coalesced(self) -> None:
        self.engine = FakeEngine(delay=0.2)
        client = await self.make_client()
        responses = await asyncio.gather(
            *(
                client.post("/v1/synthesize", json={"text": "おなじ"})
                for _ in range(5)
            )
        )
        for resp in responses:
            self.assertEqual(resp.status, 200)
            await resp.read()
        # 合成は1回に集約される
        self.assertEqual(len(self.engine.calls), 1)

    async def test_trust_proxy_client_ip(self) -> None:
        client = await self.make_client(
            rate_limit_miss_per_minute=1, trust_proxy=True
        )
        resp = await client.post(
            "/v1/synthesize",
            json={"text": "あ"},
            headers={"CF-Connecting-IP": "203.0.113.1"},
        )
        self.assertEqual(resp.status, 200)
        # 別IP扱いなので制限に当たらない
        resp = await client.post(
            "/v1/synthesize",
            json={"text": "い"},
            headers={"CF-Connecting-IP": "203.0.113.2"},
        )
        self.assertEqual(resp.status, 200)
        # 同じIPの2回目の新規合成は制限される
        resp = await client.post(
            "/v1/synthesize",
            json={"text": "う"},
            headers={"CF-Connecting-IP": "203.0.113.1"},
        )
        self.assertEqual(resp.status, 429)

    async def test_dynamic_styles_and_speaker_allowlist(self) -> None:
        # エンジンには許可話者（表情が1つ増えている）と別話者がいる想定。
        # 別話者は公開されず、増えた表情は自動で使える。
        allowed_uuid, _style_id = Models.get_default_style()

        async def fetch_speakers() -> object:
            return [
                {
                    "speakerName": "Wamom",
                    "speakerUuid": allowed_uuid,
                    "styles": [
                        {"styleName": "V5", "styleId": 129974237},
                        {"styleName": "あたらしい表情", "styleId": 424242},
                    ],
                },
                {
                    "speakerName": "Other",
                    "speakerUuid": "11111111-1111-1111-1111-111111111111",
                    "styles": [{"styleName": "x", "styleId": 777}],
                },
            ]

        client = await self.make_client(fetch_speakers=fetch_speakers)
        resp = await client.get("/v1/speakers")
        data = await resp.json()
        self.assertEqual(len(data["speakers"]), 1)
        self.assertEqual(data["speakers"][0]["speaker_uuid"], allowed_uuid)
        style_ids = [st["style_id"] for st in data["speakers"][0]["styles"]]
        self.assertIn(424242, style_ids)

        # 増えた表情で合成できる
        resp = await client.post(
            "/v1/synthesize", json={"text": "あ", "style_id": 424242}
        )
        self.assertEqual(resp.status, 200)
        # 別話者は使えない
        resp = await client.post(
            "/v1/synthesize",
            json={
                "text": "あ",
                "speaker_uuid": "11111111-1111-1111-1111-111111111111",
            },
        )
        self.assertEqual(resp.status, 400)
        resp = await client.post(
            "/v1/synthesize", json={"text": "あ", "style_id": 777}
        )
        self.assertEqual(resp.status, 400)

    async def test_turnstile_session_required(self) -> None:
        async def verify(token: str, ip: str) -> bool:
            return token == "good-token"

        client = await self.make_client(
            turnstile_secret="test-secret",
            session_secret="session-secret",
            turnstile_verify=verify,
        )
        # セッションなしでは合成できない
        resp = await client.post("/v1/synthesize", json={"text": "あ"})
        self.assertEqual(resp.status, 401)
        # 不正な Turnstile トークンでは発行されない
        resp = await client.post(
            "/v1/session", json={"turnstile_token": "bad-token"}
        )
        self.assertEqual(resp.status, 403)
        # 正しいトークンでセッション発行→合成できる
        resp = await client.post(
            "/v1/session", json={"turnstile_token": "good-token"}
        )
        self.assertEqual(resp.status, 200)
        session_token = (await resp.json())["session_token"]
        resp = await client.post(
            "/v1/synthesize",
            json={"text": "あ"},
            headers={"Authorization": f"Bearer {session_token}"},
        )
        self.assertEqual(resp.status, 200)
        # 改竄トークンは拒否
        resp = await client.post(
            "/v1/synthesize",
            json={"text": "い"},
            headers={"Authorization": f"Bearer {session_token}x"},
        )
        self.assertEqual(resp.status, 401)

    async def test_api_key_allows_synthesize_without_session(self) -> None:
        client = await self.make_client(
            turnstile_secret="secret",
            api_keys=("key-one", "key-two"),
        )
        # Bearer の APIキーで合成できる（複数キーの2件目）
        resp = await client.post(
            "/v1/synthesize",
            json={"text": "あ"},
            headers={"Authorization": "Bearer key-two"},
        )
        self.assertEqual(resp.status, 200)
        # X-API-Key ヘッダーでも合成できる
        resp = await client.post(
            "/v1/synthesize",
            json={"text": "い"},
            headers={"X-API-Key": "key-one"},
        )
        self.assertEqual(resp.status, 200)
        # 不一致キーはセッション判定へ落ちて 401
        resp = await client.post(
            "/v1/synthesize",
            json={"text": "う"},
            headers={"Authorization": "Bearer wrong-key"},
        )
        self.assertEqual(resp.status, 401)
        resp = await client.post(
            "/v1/synthesize",
            json={"text": "う"},
            headers={"X-API-Key": "wrong-key"},
        )
        self.assertEqual(resp.status, 401)
        # キー未提示も従来通り 401
        resp = await client.post("/v1/synthesize", json={"text": "う"})
        self.assertEqual(resp.status, 401)
        # APIキーは管理者APIには使えない（Access 未設定時は 503 のまま）
        resp = await client.put(
            "/v1/admin/config",
            json={"sample_text": "x"},
            headers={"X-API-Key": "key-one"},
        )
        self.assertEqual(resp.status, 503)

    async def test_api_key_disabled_when_unset(self) -> None:
        # TTS_API_KEYS 未設定時は APIキー認証が無効で従来動作
        client = await self.make_client(turnstile_secret="secret")
        resp = await client.post(
            "/v1/synthesize",
            json={"text": "あ"},
            headers={"Authorization": "Bearer key-one"},
        )
        self.assertEqual(resp.status, 401)
        resp = await client.post(
            "/v1/synthesize",
            json={"text": "あ"},
            headers={"X-API-Key": "key-one"},
        )
        self.assertEqual(resp.status, 401)

    async def test_session_not_required_when_turnstile_unset(self) -> None:
        client = await self.make_client()
        resp = await client.post("/v1/session", json={})
        self.assertEqual(resp.status, 200)
        self.assertFalse((await resp.json())["turnstile_required"])
        resp = await client.post("/v1/synthesize", json={"text": "あ"})
        self.assertEqual(resp.status, 200)

    async def test_public_config_and_admin_disabled(self) -> None:
        client = await self.make_client(
            turnstile_site_key="site-key-1",
        )
        resp = await client.get("/v1/config")
        self.assertEqual(resp.status, 200)
        data = await resp.json()
        self.assertEqual(data["turnstile_site_key"], "site-key-1")
        self.assertEqual(data["sample_text"], "吾輩は猫である、名前はまだない")
        self.assertFalse(data["admin_enabled"])
        # Access 未設定時は管理エンドポイント無効
        resp = await client.put(
            "/v1/admin/config", json={"sample_text": "x"}
        )
        self.assertEqual(resp.status, 503)

    async def test_admin_config_with_access_jwt(self) -> None:
        try:
            from cryptography.hazmat.primitives import hashes, serialization
            from cryptography.hazmat.primitives.asymmetric import padding, rsa
        except ImportError:
            self.skipTest("cryptography が無い環境では JWT テストを省略")

        private_key = rsa.generate_private_key(
            public_exponent=65537, key_size=2048
        )
        numbers = private_key.public_key().public_numbers()

        def b64url(data: bytes) -> str:
            return base64.urlsafe_b64encode(data).rstrip(b"=").decode()

        def int_b64url(value: int) -> str:
            return b64url(value.to_bytes((value.bit_length() + 7) // 8, "big"))

        jwks = {
            "keys": [
                {
                    "kid": "test-key",
                    "kty": "RSA",
                    "n": int_b64url(numbers.n),
                    "e": int_b64url(numbers.e),
                }
            ]
        }

        async def fetch_jwks() -> dict:
            return jwks

        def make_jwt(aud: str = "test-aud", exp_offset: int = 600) -> str:
            header = {"alg": "RS256", "kid": "test-key", "typ": "JWT"}
            payload = {
                "iss": "https://testteam.cloudflareaccess.com",
                "aud": [aud],
                "exp": int(time.time()) + exp_offset,
                "email": "admin@example.com",
            }
            signing_input = (
                b64url(json.dumps(header).encode())
                + "."
                + b64url(json.dumps(payload).encode())
            )
            signature = private_key.sign(
                signing_input.encode(),
                padding.PKCS1v15(),
                hashes.SHA256(),
            )
            return signing_input + "." + b64url(signature)

        client = await self.make_client(
            cf_access_team_domain="testteam",
            cf_access_aud="test-aud",
            fetch_jwks=fetch_jwks,
        )
        # JWT なし・不正 aud・期限切れは拒否
        resp = await client.put(
            "/v1/admin/config", json={"sample_text": "x"}
        )
        self.assertEqual(resp.status, 401)
        resp = await client.put(
            "/v1/admin/config",
            json={"sample_text": "x"},
            headers={"Cf-Access-Jwt-Assertion": make_jwt(aud="wrong")},
        )
        self.assertEqual(resp.status, 401)
        resp = await client.put(
            "/v1/admin/config",
            json={"sample_text": "x"},
            headers={
                "Cf-Access-Jwt-Assertion": make_jwt(exp_offset=-10)
            },
        )
        self.assertEqual(resp.status, 401)
        # 正しい JWT で更新でき、公開設定に反映・永続化される
        resp = await client.put(
            "/v1/admin/config",
            json={
                "sample_text": "新しいサンプル",
                "turnstile_site_key": "new-site-key",
            },
            headers={"Cf-Access-Jwt-Assertion": make_jwt()},
        )
        self.assertEqual(resp.status, 200)
        resp = await client.get("/v1/config")
        data = await resp.json()
        self.assertEqual(data["sample_text"], "新しいサンプル")
        self.assertEqual(data["turnstile_site_key"], "new-site-key")
        saved = json.loads(
            (Path(self.tmp.name) / "site-config.json").read_text(
                encoding="utf-8"
            )
        )
        self.assertEqual(saved["sample_text"], "新しいサンプル")
        # 未知キーは拒否
        resp = await client.put(
            "/v1/admin/config",
            json={"unknown": "x"},
            headers={"Cf-Access-Jwt-Assertion": make_jwt()},
        )
        self.assertEqual(resp.status, 400)

    async def test_read_response_body_collects_all_chunks(self) -> None:
        # StreamReader.read(n) は最初のチャンクだけ返すことがあり、
        # WAV が先頭数KBで切り捨てられた。小さいチャンクに分割された
        # 応答でも全量が返ることを確認する。
        class FakeContent:
            def __init__(self, chunks: list[bytes]) -> None:
                self.chunks = chunks

            async def _iter(self):  # type: ignore[no-untyped-def]
                for chunk in self.chunks:
                    yield chunk

            def iter_chunked(self, _size: int):  # type: ignore[no-untyped-def]
                return self._iter()

        wav = b"RIFF" + b"\x01" * 100_000
        chunks = [wav[i : i + 997] for i in range(0, len(wav), 997)]
        data = await tts_api._read_response_body(
            FakeContent(chunks), tts_api.MAX_WAV_BYTES
        )
        self.assertEqual(data, wav)

        # 上限を超えたら engine_error で打ち切る
        with self.assertRaises(tts_api.ApiError) as ctx:
            await tts_api._read_response_body(FakeContent(chunks), 1024)
        self.assertEqual(ctx.exception.status, 502)
        self.assertEqual(ctx.exception.code, "engine_error")

    def test_cache_cleanup_can_be_disabled(self) -> None:
        cache_dir = Path(self.tmp.name)
        wav = cache_dir / "dummy.wav"
        wav.write_bytes(b"x" * 2048)
        # 無効時は上限超過でも削除しない（削除担当は API 側）
        manager = VoiceCacheManager(
            cache_dir=cache_dir, max_size_mb=0, cleanup_enabled=False
        )
        manager.clean_cache()
        self.assertTrue(wav.exists())
        # 有効時は従来通り削除する
        manager = VoiceCacheManager(
            cache_dir=cache_dir, max_size_mb=0, cleanup_enabled=True
        )
        manager.clean_cache()
        self.assertFalse(wav.exists())


if __name__ == "__main__":
    unittest.main()
