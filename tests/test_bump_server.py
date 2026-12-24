import sys
import unittest
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from services.bump_server import BumpServer


class FakeRequest:
    def __init__(self, body, secret="s3cret"):
        self._body = body
        self.headers = {"X-Bump-Secret": secret}

    async def json(self):
        return self._body


def make_server(channel_ids, enqueued):
    guild = SimpleNamespace(me=SimpleNamespace(id=999))
    bot = SimpleNamespace(get_guild=lambda guild_id: guild)

    async def enqueue(item):
        enqueued.append(item)

    return BumpServer(
        bot=bot,
        enqueue_func=enqueue,
        voice_channel_ids_func=lambda guild_id: channel_ids,
        secret="s3cret",
    )


class BumpServerTest(unittest.IsolatedAsyncioTestCase):
    async def test_bump_sound_goes_to_every_connected_vc(self):
        enqueued = []
        server = make_server([10, 20], enqueued)
        response = await server.handle_bump_notification(
            FakeRequest({"guild_id": 1, "message": "Bumpできます！"})
        )
        self.assertEqual(response.status, 200)
        # 入ってるVC全部へ、再生先セッションを引ける voice_channel_id 付きで
        self.assertEqual(
            [item["voice_channel_id"] for item in enqueued], [10, 20]
        )
        self.assertTrue(all(item["guild_id"] == 1 for item in enqueued))

    async def test_no_vc_connection_accepts_without_enqueue(self):
        enqueued = []
        server = make_server([], enqueued)
        response = await server.handle_bump_notification(
            FakeRequest({"guild_id": 1, "message": "Bumpされました！"})
        )
        self.assertEqual(response.status, 202)
        self.assertEqual(enqueued, [])

    async def test_unauthorized_is_rejected(self):
        enqueued = []
        server = make_server([10], enqueued)
        response = await server.handle_bump_notification(
            FakeRequest({"guild_id": 1, "message": "Bumpできます！"}, secret="wrong")
        )
        self.assertEqual(response.status, 401)
        self.assertEqual(enqueued, [])


if __name__ == "__main__":
    unittest.main()
