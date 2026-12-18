# 子Botクライアントの生成・ログイン・停止・復元。
#
# 親プロセス内で子クライアントを asyncio タスクとして並行ログインさせる。
# 子は VC 接続と再生のみを担うため Intents は voice_states のみ。
# トークンはログ・例外メッセージに出さない。
import asyncio
import logging
from collections.abc import Awaitable, Callable

import discord

from services.child_pool import ChildEntry, ChildPool, ChildTokenStore

# 子Bot招待時の最小権限: テキスト読み取り（チャンネル閲覧）・VC接続・発言。
CHILD_PERMISSIONS = discord.Permissions(
    view_channel=True,
    connect=True,
    speak=True,
    use_voice_activation=True,
)

_LOGIN_TIMEOUT = 30.0


def invite_url(child_id: int) -> str:
    return discord.utils.oauth_url(child_id, permissions=CHILD_PERMISSIONS)


class ChildLoginError(Exception):
    """子Botのログイン失敗。メッセージにトークンを含めないこと。"""


class ChildManager:
    def __init__(
        self,
        pool: ChildPool,
        store: ChildTokenStore,
        logger: logging.Logger,
        on_child_voice_disconnect: Callable[[int], Awaitable[None]] | None = None,
    ) -> None:
        self.pool = pool
        self.store = store
        self.logger = logger.getChild("child_manager")
        self.on_child_voice_disconnect = on_child_voice_disconnect

    # ------------------------------------------------------------------
    async def add_child(self, token: str) -> ChildEntry:
        """トークンで子を起動し、プールへ登録して返す。

        ログイン失敗時は ChildLoginError。トークンは保持しない。
        """
        token = token.strip()
        if not token:
            raise ChildLoginError("トークンが空です。")

        intents = discord.Intents.none()
        intents.voice_states = True
        intents.guilds = True
        client = discord.Client(intents=intents)
        ready = asyncio.Event()

        @client.event
        async def on_ready() -> None:
            ready.set()

        @client.event
        async def on_voice_state_update(
            member: discord.Member,
            before: discord.VoiceState,
            after: discord.VoiceState,
        ) -> None:
            # 子自身がVCから切断されたら親側のセッションを掃除する。
            if (
                client.user is not None
                and member.id == client.user.id
                and before.channel is not None
                and after.channel is None
                and self.on_child_voice_disconnect is not None
            ):
                await self.on_child_voice_disconnect(member.id)

        task = asyncio.get_running_loop().create_task(
            client.start(token), name="tts-child-login"
        )
        ready_task = asyncio.get_running_loop().create_task(ready.wait())
        try:
            done, _pending = await asyncio.wait(
                {task, ready_task},
                timeout=_LOGIN_TIMEOUT,
                return_when=asyncio.FIRST_COMPLETED,
            )
        finally:
            ready_task.cancel()
        if ready_task not in done:
            # ログイン失敗（task終了）かタイムアウト
            error = task.exception() if task.done() and not task.cancelled() else None
            task.cancel()
            await client.close()
            if isinstance(error, discord.LoginFailure):
                raise ChildLoginError(
                    "子Botのログインに失敗しました。トークンが正しいか確認してください。"
                ) from None
            if error is not None:
                self.logger.error(f"Child bot login failed: {type(error).__name__}")
                raise ChildLoginError(
                    "子Botのログインに失敗しました。ログを確認してください。"
                ) from None
            raise ChildLoginError(
                "子Botのログインがタイムアウトしました。トークンを確認してください。"
            )

        if client.user is None:  # ready 後は通常あり得ない
            task.cancel()
            await client.close()
            raise ChildLoginError("子Botのユーザー情報を取得できませんでした。")

        existing = self.pool.get(client.user.id)
        if existing is not None and not existing.is_parent:
            task.cancel()
            await client.close()
            raise ChildLoginError(
                f"{existing.public_label()} は既に登録されています。"
            )

        entry = ChildEntry(
            child_id=client.user.id,
            name=str(client.user),
            token=token,
            client=client,
            task=task,
            ready=True,
        )
        self.pool.add(entry)
        self._persist()
        self.logger.info(f"Child bot added: {entry.public_label()}")
        return entry

    async def remove_child(self, child_id: int) -> ChildEntry | None:
        """子をログアウトしてプールから外す。リース中でも強制的に外す。

        再生終了待ち（draining）の判断は呼び出し側（コマンド）が行う。
        """
        entry = self.pool.remove(child_id)
        if entry is None:
            return None
        entry.ready = False
        entry.leased_to = None
        client = entry.client
        if isinstance(client, discord.Client):
            try:
                await client.close()
            except Exception:
                self.logger.exception(
                    f"Failed to close child bot {entry.public_label()}"
                )
        task = entry.task
        if isinstance(task, asyncio.Task) and not task.done():
            task.cancel()
        entry.client = None
        entry.task = None
        entry.token = ""
        self._persist()
        self.logger.info(f"Child bot removed: {entry.public_label()}")
        return entry

    async def restore(self) -> int:
        """暗号化保存された子を復元する。復元できた数を返す。

        個別の失敗で親の起動を止めない。
        """
        restored = 0
        for _child_id, _name, token in self.store.load():
            try:
                await self.add_child(token)
                restored += 1
            except ChildLoginError:
                self.logger.warning("Stored child bot could not be restored")
        if restored:
            self.logger.info(f"Restored {restored} child bot(s) from store")
        return restored

    async def shutdown(self) -> None:
        for entry in list(self.pool.children()):
            await self.remove_child(entry.child_id)

    def _persist(self) -> None:
        try:
            self.store.save(self.pool.children())
        except Exception:
            self.logger.exception("Failed to persist child tokens")
