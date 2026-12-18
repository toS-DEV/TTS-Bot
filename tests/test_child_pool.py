import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from services.child_pool import (
    ChildEntry,
    ChildPool,
    ChildTokenStore,
    is_owner,
    owner_ids_from_env,
)


def make_child(child_id=111, ready=True):
    return ChildEntry(child_id=child_id, name=f"child{child_id}", token="secret-token", ready=ready)


class LeaseTest(unittest.TestCase):
    def test_parent_fallback_when_no_children(self):
        pool = ChildPool()
        entry = pool.acquire((1, 10))
        self.assertIsNotNone(entry)
        self.assertTrue(entry.is_parent)

    def test_second_session_gets_child_not_parent(self):
        pool = ChildPool()
        pool.add(make_child(111))
        first = pool.acquire((1, 10))
        second = pool.acquire((1, 20))
        self.assertEqual(first.child_id, 111)
        self.assertTrue(second.is_parent)

    def test_exhausted_returns_none(self):
        pool = ChildPool()
        pool.add(make_child(111))
        pool.acquire((1, 10))
        pool.acquire((1, 20))
        self.assertIsNone(pool.acquire((1, 30)))

    def test_acquire_idempotent_and_release(self):
        pool = ChildPool()
        pool.add(make_child(111))
        a = pool.acquire((1, 10))
        b = pool.acquire((1, 10))
        self.assertIs(a, b)
        pool.release((1, 10))
        c = pool.acquire((1, 20))
        self.assertEqual(c.child_id, 111)

    def test_draining_and_not_ready_skipped(self):
        pool = ChildPool()
        draining = make_child(111)
        draining.draining = True
        pool.add(draining)
        pool.add(make_child(222, ready=False))
        entry = pool.acquire((1, 10))
        self.assertTrue(entry.is_parent)

    def test_session_separation_same_guild(self):
        pool = ChildPool()
        pool.add(make_child(111))
        pool.add(make_child(222))
        a = pool.acquire((1, 10))
        b = pool.acquire((1, 20))
        self.assertNotEqual(a.child_id, b.child_id)
        self.assertIs(pool.lease_for((1, 10)), a)
        self.assertIs(pool.lease_for((1, 20)), b)


class OwnerTest(unittest.TestCase):
    def test_owner_ids_from_env(self):
        with mock.patch.dict(
            os.environ, {"ROOT_USER_IDS": "10, 20", "OWNER_ID": "30"}, clear=False
        ):
            self.assertEqual(owner_ids_from_env(), {10, 20, 30})
            self.assertTrue(is_owner(20))
            self.assertFalse(is_owner(99))


class TokenStoreTest(unittest.TestCase):
    def test_roundtrip_and_no_plaintext(self):
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "child_tokens.json"
            store = ChildTokenStore(path=path, passphrase="test-passphrase")
            entry = make_child(111)
            self.assertTrue(store.save([entry]))
            raw = path.read_text(encoding="utf-8")
            self.assertNotIn("secret-token", raw)
            loaded = store.load()
            self.assertEqual(loaded, [(111, "child111", "secret-token")])
            self.assertEqual(oct(path.stat().st_mode & 0o777), "0o600")

    def test_wrong_passphrase_returns_empty(self):
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "child_tokens.json"
            ChildTokenStore(path=path, passphrase="right").save([make_child(111)])
            self.assertEqual(
                ChildTokenStore(path=path, passphrase="wrong").load(), []
            )

    def test_disabled_without_key(self):
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "child_tokens.json"
            store = ChildTokenStore(path=path, passphrase="")
            self.assertFalse(store.enabled)
            self.assertFalse(store.save([make_child(111)]))
            self.assertFalse(path.exists())
            self.assertEqual(store.load(), [])

    def test_token_not_in_repr_or_label(self):
        entry = make_child(111)
        self.assertNotIn("secret-token", repr(entry))
        self.assertNotIn("secret-token", entry.public_label())


if __name__ == "__main__":
    unittest.main()


class AudioEngineSessionTest(unittest.IsolatedAsyncioTestCase):
    """同一ギルドの2セッションが混ざらず、それぞれのVCへ再生されること。"""

    async def test_two_sessions_play_to_own_vc(self):
        import logging

        from services.audio_engine import AudioEngine

        played = {}

        class FakeVC:
            def __init__(self, name):
                self.name = name

            def is_connected(self):
                return True

            def is_playing(self):
                return False

        vcs = {(1, 10): FakeVC("vc10"), (1, 20): FakeVC("vc20")}

        class FakeCache:
            pass

        engine = AudioEngine(
            bot=None,
            cache_manager=FakeCache(),
            get_style_fn=lambda uid, gid=None: ("uuid", 0),
            get_voice_client_fn=lambda key: vcs.get(key),
            logger=logging.getLogger("test"),
        )

        async def fake_play(vc, path, **kwargs):
            played.setdefault(vc.name, []).append(path)

        engine._play_audio_and_wait = fake_play
        engine.start()
        try:
            with tempfile.TemporaryDirectory() as d:
                f1 = Path(d) / "a.wav"
                f2 = Path(d) / "b.wav"
                f1.write_bytes(b"RIFF")
                f2.write_bytes(b"RIFF")
                await engine.enqueue_play_waiting(
                    {
                        "guild_id": 1,
                        "voice_channel_id": 10,
                        "group_id": "g1",
                        "file_path": str(f1),
                        "sequence_number": 0,
                        "total_segments": 1,
                    }
                )
                await engine.enqueue_play_waiting(
                    {
                        "guild_id": 1,
                        "voice_channel_id": 20,
                        "group_id": "g2",
                        "file_path": str(f2),
                        "sequence_number": 0,
                        "total_segments": 1,
                    }
                )
                for _ in range(50):
                    if len(played) == 2:
                        break
                    await __import__("asyncio").sleep(0.05)
            self.assertEqual(set(played), {"vc10", "vc20"})
            self.assertTrue(played["vc10"][0].endswith("a.wav"))
            self.assertTrue(played["vc20"][0].endswith("b.wav"))
        finally:
            engine.stop()
