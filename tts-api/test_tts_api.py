#!/usr/bin/env python3
"""tts-api のテスト。COEIROINKエンジンはモックする。

実行（リポジトリルートから）:
    python -m unittest tts-api/test_tts_api.py
    # または
    cd tts-api && python -m unittest test_tts_api
"""
import asyncio
import sys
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
        config = tts_api.Config(
            cache_dir=self.tmp.name,
            global_rate_limit_miss_per_minute=0,
            **config_kwargs,  # type: ignore[arg-type]
        )
        app = tts_api.create_app(
            config,
            synthesize=self.engine.synthesize,
            engine_health=self.engine.health,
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


if __name__ == "__main__":
    unittest.main()
