# 音声生成(COEIROINK)・再生キュー・FFmpeg再生管理
#
# 構成:
#   enqueue -> 生成キュー (asyncio.Queue)
#     -> ディスパッチャタスクが await で受け取り、ワーカータスクを起動
#        （合成API自体はセマフォで直列化。キャッシュ命中やSEは並行可）
#     -> ギルドごとの再生セッションのグループ順序バッファへ投入
#     -> ギルドごとに独立した再生タスクが、グループ順・セグメント順に再生
#
# ポーリングはしない。欠番セグメントの待ち合わせ中だけ、VC切断を
# 検知するために短い間隔で起きる（_VC_CHECK_INTERVAL）。
import asyncio
import json
import logging
import os
import tempfile
from collections import OrderedDict
from collections.abc import Callable
from contextlib import suppress
from dataclasses import dataclass, field
from pathlib import Path
from typing import TypedDict

import discord
import requests

import utils.text_processor as logic
from services.cache_manager import VoiceCacheManager
from utils.normalize import normalize_for_synthesis


class TTSQueueItem(TypedDict, total=False):
    guild_id: int
    group_id: str
    author_id: int
    content: str
    style_uuid: str
    style_id: int
    file_path: str | None
    sequence_number: int
    total_segments: int
    effects: dict[str, bool] | None


# 再生セッションのキー。現在は guild_id そのもの。
# 将来 (guild_id, voice_channel_id) のタプルに拡張する場合は、この型と
# _session_key() の生成箇所を変更し、is_reading（guild_id キーの公開
# インターフェース）と get_voice_client_fn への引数の変換を合わせること。
SessionKey = int

# 同時に走らせる生成ワーカー数の上限。合成APIは api_semaphore で
# 直列化されるため、これはキャッシュ命中・SE通過の並行度を決める。
_GENERATION_WORKERS = 4
# 欠番セグメントをスキップするまでの待ち時間（従来の30秒相当）。
_SEGMENT_SKIP_TIMEOUT = 30.0
# 欠番待ちの間にVC切断を確認する間隔。
_VC_CHECK_INTERVAL = 1.0


@dataclass
class _GroupBuffer:
    """1発話（グループ）分のセグメント順序バッファ。"""

    group_id: str
    total: int
    # グループは1人の発話なので、author_id を持たないセグメント
    # （SE・キャッシュ済みの直接投入）もグループの作者で判定できる。
    author_id: int | None = None
    items: dict[int, TTSQueueItem] = field(default_factory=dict)
    # skip/clear で除去されたセグメント番号。欠番タイムアウトを
    # 待たずに次へ進むための墓標。
    skipped: set[int] = field(default_factory=set)
    next_index: int = 0


@dataclass
class _PlaybackSession:
    """ギルド（セッションキー）ごとの再生状態。"""

    key: SessionKey
    # enqueue された順序を保持する。先頭グループから順に再生する。
    groups: OrderedDict[str, _GroupBuffer] = field(default_factory=OrderedDict)
    wakeup: asyncio.Event = field(default_factory=asyncio.Event)
    task: asyncio.Task[None] | None = None


class AudioEngine:
    """音声合成リクエストの生成キュー・再生キュー・FFmpeg再生制御を担うエンジンクラス"""

    def __init__(
        self,
        bot: discord.Client,
        cache_manager: VoiceCacheManager,
        get_style_fn: Callable[[int, int | None], tuple[str, int]],
        get_voice_client_fn: Callable[[int], discord.VoiceClient | None],
        logger: logging.Logger,
    ):
        self.bot = bot
        self.cache_manager = cache_manager
        self.get_style_fn = get_style_fn
        self.get_voice_client_fn = get_voice_client_fn
        self.logger = logger.getChild("audio_engine")

        self.coeiroink_base_url = (
            os.getenv("COEIROINK_BASE_URL", "http://127.0.0.1:50032")
            .strip()
            .rstrip("/")
            or "http://127.0.0.1:50032"
        )

        self.queue: asyncio.Queue[TTSQueueItem] = asyncio.Queue()
        self.api_semaphore = asyncio.Semaphore(1)
        self.play_skip_timeout = _SEGMENT_SKIP_TIMEOUT

        self.is_reading: dict[int, bool] = {}
        self._sessions: dict[SessionKey, _PlaybackSession] = {}
        self.play_group_counters: dict[int, int] = {}

        self._running = False
        self._dispatcher_task: asyncio.Task[None] | None = None
        # 実行中の生成ワーカー -> 処理中アイテム（clear/filter で
        # 該当ワーカーをキャンセルするために保持する）。
        self._generation_workers: dict[asyncio.Task[None], TTSQueueItem] = {}

    # ------------------------------------------------------------------
    # 起動・停止
    # ------------------------------------------------------------------
    def start(self) -> None:
        """生成ディスパッチャとギルド別再生タスクを開始する（冪等）。"""
        loop = asyncio.get_running_loop()
        self._running = True

        if self._dispatcher_task is None or self._dispatcher_task.done():
            # ワーカー枠セマフォは起動ごとに作り直す。前回停止時に
            # キャンセルされたワーカーが古い枠を返しても影響しない。
            worker_slots = asyncio.Semaphore(_GENERATION_WORKERS)
            self._dispatcher_task = loop.create_task(
                self._generation_dispatcher(worker_slots),
                name="tts-generation-dispatcher",
            )

        for session in self._sessions.values():
            self._ensure_playback_task(session)

    def stop(self) -> None:
        """生成・再生タスクを停止する。キューとグループは保持され、
        再度 start() すれば続きから処理される（生成途中でキャンセル
        されたセグメントは欠番としてタイムアウトでスキップされる）。"""
        self._running = False

        if self._dispatcher_task is not None:
            self._dispatcher_task.cancel()
            self._dispatcher_task = None

        for task in list(self._generation_workers):
            task.cancel()

        for session in self._sessions.values():
            if session.task is not None:
                session.task.cancel()
                session.task = None

        for guild_id in self.is_reading:
            self.is_reading[guild_id] = False

    # ------------------------------------------------------------------
    # 公開インターフェース: 投入
    # ------------------------------------------------------------------
    async def enqueue(self, item: TTSQueueItem) -> None:
        """音声生成キューにアイテムを追加する。

        この時点でグループを再生順序に登録する。生成完了順ではなく
        投入順でグループが再生されることを保証するため。
        """
        self._register_group(item)
        await self.queue.put(item)

    async def enqueue_play_waiting(self, item: TTSQueueItem) -> None:
        """生成済み（SEやキャッシュ済み）音声ファイルを再生待ちに直接追加する。"""
        self._register_group(item)
        self._deliver_play_item(item)

    def generate_group_id(self, guild_id: int) -> str:
        """ギルドごとの再生グループIDを生成"""
        cnt = self.play_group_counters.get(guild_id, 0)
        group_id = f"legacy-{guild_id}-{cnt}"
        self.play_group_counters[guild_id] = cnt + 1
        return group_id

    def is_empty(self) -> bool:
        """未処理の読み上げが無いかどうか。

        生成キューだけでなく、生成中ワーカーと再生待ちグループも
        含める（leave 時の「読み終わるまで待つ」判定に使うため）。
        """
        if not self.queue.empty() or self._generation_workers:
            return False
        return all(not session.groups for session in self._sessions.values())

    # ------------------------------------------------------------------
    # 公開インターフェース: 破棄・フィルタ
    # ------------------------------------------------------------------
    def clear_guild_data(self, guild_id: int) -> None:
        """ギルドの再生状態、再生待ちグループ、キュー内のデータを全て破棄する"""
        session = self._sessions.pop(self._session_key(guild_id), None)
        if session is not None and session.task is not None:
            # 再生中なら _play_audio_and_wait 側でVC再生も止める。
            if session.task is not _current_task_or_none():
                session.task.cancel()
            session.task = None

        self.is_reading[guild_id] = False
        self.play_group_counters.pop(guild_id, None)

        self._extract_from_generation_queue(
            lambda item: item.get("guild_id") == guild_id
        )
        self._cancel_generation_workers(
            lambda item: item.get("guild_id") == guild_id
        )

    def filter_user_queue(
        self, guild_id: int, author_id: int, is_admin: bool = False
    ) -> None:
        """特定のユーザー（または管理者権限での全ユーザー）の未再生キューを破棄する。

        生成キュー・生成中ワーカー・再生待ちグループの全てから除去し、
        除去したセグメントには墓標を立てて欠番タイムアウトを待たせない。
        再生中のセグメント自体は止めない（管理者skip時の停止は呼び出し側）。
        """
        session = self._sessions.get(self._session_key(guild_id))

        if is_admin and session is not None:
            # 再生タスクが保持中のグループ参照は、同一性チェックで
            # 「もう現行グループではない」と判定されて自然に次へ進む。
            session.groups.clear()

        def _matches(item: TTSQueueItem) -> bool:
            if item.get("guild_id") != guild_id:
                return False
            return is_admin or item.get("author_id") == author_id

        for removed in self._extract_from_generation_queue(_matches):
            self._mark_segment_skipped(removed)
        for removed in self._cancel_generation_workers(_matches):
            self._mark_segment_skipped(removed)

        if session is not None and not is_admin:
            for group in session.groups.values():
                for seq, item in list(group.items.items()):
                    item_author = item.get("author_id", group.author_id)
                    if item_author == author_id:
                        del group.items[seq]
                        group.skipped.add(seq)
            session.wakeup.set()
        elif session is not None:
            session.wakeup.set()

    # ------------------------------------------------------------------
    # 音声合成
    # ------------------------------------------------------------------
    async def prepare_audio(
        self,
        text: str,
        author_id: int,
        guild_id: int | None = None,
        style_uuid: str | None = None,
        style_id: int | None = None,
    ) -> str | None:
        """音声合成APIを呼び出し、ローカルキャッシュに保存してパスを返す。

        style_uuid / style_id が渡されたらそれを優先し、不足分だけ
        get_style_fn(author_id, guild_id) で解決する。テキストは
        正規化してから合成に送り、キャッシュキーと一致させる。
        """
        normalized_text = normalize_for_synthesis(text)
        if not normalized_text:
            return None

        try:
            if style_uuid is None or style_id is None:
                resolved_uuid, resolved_id = self.get_style_fn(author_id, guild_id)
                if style_uuid is None:
                    style_uuid = resolved_uuid
                if style_id is None:
                    style_id = resolved_id

            cache_path = self.cache_manager.get_cache_path(
                normalized_text, style_uuid, style_id
            )
            if cache_path.exists():
                return str(cache_path)

            request_body = {
                "text": normalized_text,
                "styleId": style_id,
                "volumeScale": 1.0,
                "speedScale": 1.0,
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
                "speakerUuid": style_uuid,
            }
            url = f"{self.coeiroink_base_url}/v1/synthesis"

            def call_api() -> requests.Response:
                return requests.post(
                    url=url,
                    data=json.dumps(request_body),
                    headers={
                        "Content-Type": "application/json",
                        "Accept": "audio/wav",
                    },
                    # オンデマンド起動のコールドスタートを見込む
                    timeout=60,
                )

            try:
                async with self.api_semaphore:
                    response = await asyncio.wait_for(
                        asyncio.to_thread(call_api), timeout=90.0
                    )
            except asyncio.TimeoutError:
                self.logger.error("Prepare audio timeout")
                return None

            if response.status_code != 200:
                self.logger.error(
                    "Prepare audio failed: COEIROINK returned %s",
                    response.status_code,
                )
                return None

            # 途中終了で壊れたWAVをキャッシュに残さないよう原子的に書く。
            await asyncio.to_thread(
                _write_bytes_atomic, cache_path, response.content
            )
            await asyncio.to_thread(self.cache_manager.clean_cache)
            return str(cache_path)
        except (requests.RequestException, OSError, ValueError) as e:
            self.logger.error(f"Prepare audio error: {e}")
            return None

    # ------------------------------------------------------------------
    # 生成: ディスパッチャ + ワーカー
    # ------------------------------------------------------------------
    async def _generation_dispatcher(
        self, worker_slots: asyncio.Semaphore
    ) -> None:
        """生成キューを await し、空き枠の範囲でワーカーを起動する。"""
        while True:
            await worker_slots.acquire()
            try:
                item = await self.queue.get()
            except asyncio.CancelledError:
                worker_slots.release()
                raise
            except BaseException:
                worker_slots.release()
                raise

            task = asyncio.get_running_loop().create_task(
                self._generation_worker(item, worker_slots),
                name="tts-generation-worker",
            )
            self._generation_workers[task] = item
            task.add_done_callback(self._on_generation_worker_done)

    def _on_generation_worker_done(self, task: asyncio.Task[None]) -> None:
        self._generation_workers.pop(task, None)
        if task.cancelled():
            return
        error = task.exception()
        if error is not None:
            self.logger.error(f"Generation worker crashed: {error!r}")

    async def _generation_worker(
        self, item: TTSQueueItem, worker_slots: asyncio.Semaphore
    ) -> None:
        guild_id = item.get("guild_id")
        author_id = item.get("author_id", 0)
        content = item.get("content")
        custom_file = item.get("file_path")
        seq = item.get("sequence_number", 0)
        total = item.get("total_segments", 1)

        try:
            if guild_id is None:
                self.logger.warning("Generation item without guild_id dropped")
                return

            audio_path: str | None = None
            try:
                if custom_file and os.path.exists(custom_file):
                    audio_path = custom_file
                elif content:
                    try:
                        audio_path = await asyncio.wait_for(
                            self.prepare_audio(
                                content,
                                author_id,
                                guild_id=guild_id,
                                style_uuid=item.get("style_uuid"),
                                style_id=item.get("style_id"),
                            ),
                            # コールドスタート＋合成待ち行列を見込む
                            timeout=120.0,
                        )
                    except asyncio.TimeoutError:
                        self.logger.error(
                            f"Generation timeout for guild {guild_id} seq={seq}"
                        )
                        audio_path = None
            except Exception as e:  # noqa: BLE001
                # 合成に失敗しても、順序バッファが欠番で詰まらないよう
                # file_path=None のセグメントとして必ず届ける。
                self.logger.error(f"Generation worker error: {e}")
                audio_path = None

            self._deliver_play_item(
                {
                    "guild_id": guild_id,
                    "group_id": item.get("group_id"),
                    "author_id": author_id,
                    "content": content,
                    "style_uuid": item.get("style_uuid"),
                    "style_id": item.get("style_id"),
                    "file_path": audio_path,
                    "sequence_number": seq,
                    "total_segments": total,
                    "effects": item.get("effects"),
                }
            )
        finally:
            worker_slots.release()
            self.queue.task_done()

    # ------------------------------------------------------------------
    # 再生: セッション・グループ順序バッファ
    # ------------------------------------------------------------------
    @staticmethod
    def _session_key(guild_id: int) -> SessionKey:
        # 将来 (guild_id, voice_channel_id) に拡張する場合はここで組む。
        return guild_id

    def _register_group(self, item: TTSQueueItem) -> None:
        """アイテムのグループを再生順序に登録する（投入順を保証）。"""
        guild_id = item.get("guild_id")
        if guild_id is None:
            return

        group_id = item.get("group_id")
        if group_id is None:
            group_id = self.generate_group_id(guild_id)
            item["group_id"] = group_id

        session = self._sessions.get(self._session_key(guild_id))
        if session is None:
            session = _PlaybackSession(key=self._session_key(guild_id))
            self._sessions[session.key] = session

        seq = item.get("sequence_number", 0)
        total = item.get("total_segments") or 1
        # total が seq と矛盾していても、そのセグメント自体は再生対象にする。
        total = max(total, seq + 1)

        group = session.groups.get(group_id)
        if group is None:
            group = _GroupBuffer(group_id=group_id, total=total)
            session.groups[group_id] = group
        elif total > group.total:
            group.total = total
        if group.author_id is None and item.get("author_id") is not None:
            group.author_id = item["author_id"]

        self._ensure_playback_task(session)

    def _deliver_play_item(self, item: TTSQueueItem) -> None:
        """生成済みセグメントをグループ順序バッファへ届ける。

        グループが存在しない場合（clear/filter で破棄済み）は
        復活させずに捨てる。
        """
        guild_id = item.get("guild_id")
        group_id = item.get("group_id")
        if guild_id is None or group_id is None:
            self.logger.debug("Play item without guild/group dropped")
            return

        session = self._sessions.get(self._session_key(guild_id))
        group = session.groups.get(group_id) if session is not None else None
        if session is None or group is None:
            self.logger.debug(
                f"Play item for discarded group {group_id} guild {guild_id} dropped"
            )
            return

        seq = item.get("sequence_number", 0)
        group.items[seq] = item
        if group.author_id is None and item.get("author_id") is not None:
            group.author_id = item["author_id"]
        total = item.get("total_segments") or 1
        group.total = max(group.total, total, seq + 1)
        session.wakeup.set()

    def _ensure_playback_task(self, session: _PlaybackSession) -> None:
        if not self._running:
            return
        if session.task is None or session.task.done():
            session.task = asyncio.get_running_loop().create_task(
                self._playback_loop(session),
                name=f"tts-playback-{session.key}",
            )

    async def _playback_loop(self, session: _PlaybackSession) -> None:
        """ギルド専用の再生タスク。先頭グループを順に再生する。"""
        guild_id = session.key
        while True:
            if not session.groups:
                # 状態確認と clear の間に await を挟まないので、
                # 投入側の wakeup.set() を取りこぼさない。
                session.wakeup.clear()
                await session.wakeup.wait()
                continue

            group = next(iter(session.groups.values()))
            try:
                await self._play_group(session, group)
            except asyncio.CancelledError:
                self.is_reading[guild_id] = False
                raise
            except Exception as e:  # noqa: BLE001
                # 1グループの異常でギルドの再生全体を止めない。
                self.logger.error(
                    f"Playback error in guild {guild_id}, group {group.group_id}: {e}"
                )
                if session.groups.get(group.group_id) is group:
                    del session.groups[group.group_id]
            finally:
                if not session.groups:
                    self.is_reading[guild_id] = False

    async def _play_group(
        self, session: _PlaybackSession, group: _GroupBuffer
    ) -> None:
        """1グループをセグメント順に再生し切る（または破棄する）。"""
        guild_id = session.key

        while True:
            if session.groups.get(group.group_id) is not group:
                return  # clear / 管理者filter で破棄済み
            if group.next_index >= group.total:
                del session.groups[group.group_id]
                return

            seq = group.next_index

            if seq in group.skipped:
                group.skipped.discard(seq)
                group.items.pop(seq, None)
                group.next_index = seq + 1
                continue

            item = group.items.get(seq)
            if item is None:
                if not await self._wait_for_segment(session, group, seq):
                    return  # グループ破棄（VC切断など）
                continue

            vc = self.get_voice_client_fn(guild_id)
            if not (vc and vc.is_connected()):
                # VCが切れているギルドのグループは詰まらせず破棄する。
                self.logger.info(
                    f"Discarding group {group.group_id} guild {guild_id}: VC disconnected"
                )
                if session.groups.get(group.group_id) is group:
                    del session.groups[group.group_id]
                self.is_reading[guild_id] = False
                return

            audio_path = item.get("file_path")
            if audio_path is not None and os.path.exists(audio_path):
                next_item = group.items.get(seq + 1)
                next_path = next_item.get("file_path") if next_item else None
                self.is_reading[guild_id] = True
                try:
                    await self._play_audio_and_wait(
                        vc,
                        audio_path,
                        next_audio_path=next_path,
                        effects=item.get("effects"),
                    )
                finally:
                    self.is_reading[guild_id] = False
            # file_path が None（合成失敗）や欠けたファイルは読み飛ばす。

            group.items.pop(seq, None)
            if group.next_index == seq:
                group.next_index = seq + 1

    async def _wait_for_segment(
        self, session: _PlaybackSession, group: _GroupBuffer, seq: int
    ) -> bool:
        """欠番セグメントの到着を待つ。

        戻り値 True: 状態が変わったので再評価せよ。
        戻り値 False: グループを破棄したので再生を終えよ。
        タイムアウト（従来30秒相当）で欠番をスキップする。
        """
        guild_id = session.key
        loop = asyncio.get_running_loop()
        deadline = loop.time() + self.play_skip_timeout

        while True:
            if session.groups.get(group.group_id) is not group:
                return False
            if seq in group.skipped or seq in group.items:
                return True
            if group.next_index != seq:
                return True

            vc = self.get_voice_client_fn(guild_id)
            if not (vc and vc.is_connected()):
                self.logger.info(
                    f"Discarding group {group.group_id} guild {guild_id}: "
                    "VC disconnected while waiting for segment"
                )
                if session.groups.get(group.group_id) is group:
                    del session.groups[group.group_id]
                self.is_reading[guild_id] = False
                return False

            remaining = deadline - loop.time()
            if remaining <= 0:
                self.logger.warning(
                    f"Skipping missing idx {seq} in group {group.group_id} "
                    f"guild {guild_id} (Timeout)"
                )
                group.next_index = seq + 1
                return True

            # 状態確認と clear の間に await を挟まない（取りこぼし防止）。
            # VC切断検知のためだけに短い間隔で起きる。
            session.wakeup.clear()
            with suppress(asyncio.TimeoutError):
                await asyncio.wait_for(
                    session.wakeup.wait(),
                    timeout=min(remaining, _VC_CHECK_INTERVAL),
                )

    async def _play_audio_and_wait(
        self,
        vc: discord.VoiceClient,
        audio_path: str,
        next_audio_path: str | None = None,
        playback_timeout: float = 30.0,
        effects: dict[str, bool] | None = None,
    ) -> None:
        """音声ファイルを再生し、終了まで待機する。

        next_audio_path は将来の先読み用に受け取るだけで現状未使用。
        """
        _ = next_audio_path
        if not vc or not vc.is_connected():
            return
        if not audio_path or not os.path.exists(audio_path):
            self.logger.warning(f"Audio path is invalid or missing: {audio_path}")
            return

        loop = asyncio.get_running_loop()
        local_event = asyncio.Event()
        playback_errors: list[Exception | None] = []

        def _after(error: Exception | None) -> None:
            playback_errors.append(error)
            loop.call_soon_threadsafe(local_event.set)

        ffmpeg_filters = logic.build_ffmpeg_options(effects)
        ffmpeg_options = "-loglevel panic"
        if ffmpeg_filters:
            ffmpeg_options += f" {ffmpeg_filters}"

        try:
            current_source = discord.FFmpegPCMAudio(
                audio_path,
                before_options="-channel_layout mono",
                options=ffmpeg_options,
            )
            vc.play(current_source, after=_after)
        except (discord.ClientException, OSError) as e:
            self.logger.error(f"Failed to start playback for {audio_path}: {e}")
            return

        try:
            await asyncio.wait_for(local_event.wait(), timeout=playback_timeout)
        except asyncio.TimeoutError:
            self.logger.warning(f"Playback timeout for {audio_path}. Stopping.")
            self._stop_voice_client(vc)
        except asyncio.CancelledError:
            # clear/stop で再生タスクがキャンセルされたら、VC側の
            # 再生も止めてから伝播させる（音だけ残さない）。
            self._stop_voice_client(vc)
            raise
        except Exception as e:  # noqa: BLE001
            self.logger.error(f"Unexpected error during playback wait: {e}")

        if playback_errors and playback_errors[0] is not None:
            self.logger.error(f"Playback error for {audio_path}: {playback_errors[0]}")

        await asyncio.sleep(0.01)

    def _stop_voice_client(self, vc: discord.VoiceClient) -> None:
        if vc.is_playing():
            try:
                vc.stop()
            except (discord.ClientException, OSError) as e:
                self.logger.debug(f"Failed to stop VC smoothly: {e}")

    # ------------------------------------------------------------------
    # キュー・ワーカーの破棄ヘルパー
    # ------------------------------------------------------------------
    def _extract_from_generation_queue(
        self, should_remove: Callable[[TTSQueueItem], bool]
    ) -> list[TTSQueueItem]:
        """生成キューから条件に合うアイテムを取り除いて返す。

        同期処理なのでディスパッチャと競合しない。取り出した全件に
        task_done() を呼び、残す分は再投入する（再投入で unfinished が
        増える分と相殺され、queue.join() の整合が保たれる）。
        """
        removed: list[TTSQueueItem] = []
        kept: list[TTSQueueItem] = []
        while True:
            try:
                item = self.queue.get_nowait()
            except asyncio.QueueEmpty:
                break
            self.queue.task_done()
            if should_remove(item):
                removed.append(item)
            else:
                kept.append(item)
        for item in kept:
            self.queue.put_nowait(item)
        return removed

    def _cancel_generation_workers(
        self, should_cancel: Callable[[TTSQueueItem], bool]
    ) -> list[TTSQueueItem]:
        """条件に合う生成中ワーカーをキャンセルし、そのアイテムを返す。"""
        cancelled: list[TTSQueueItem] = []
        current = _current_task_or_none()
        for task, item in list(self._generation_workers.items()):
            if task is current or task.done():
                continue
            if should_cancel(item):
                task.cancel()
                cancelled.append(item)
        return cancelled

    def _mark_segment_skipped(self, item: TTSQueueItem) -> None:
        """除去したセグメントに墓標を立て、欠番待ちを発生させない。"""
        guild_id = item.get("guild_id")
        group_id = item.get("group_id")
        if guild_id is None or group_id is None:
            return
        session = self._sessions.get(self._session_key(guild_id))
        if session is None:
            return
        group = session.groups.get(group_id)
        if group is None:
            return
        group.skipped.add(item.get("sequence_number", 0))
        session.wakeup.set()


def _current_task_or_none() -> asyncio.Task[None] | None:
    """実行中ループが無い文脈から呼ばれても例外にしない current_task。"""
    try:
        return asyncio.current_task()
    except RuntimeError:
        return None


def _write_bytes_atomic(path: Path, data: bytes) -> None:
    """同一ディレクトリの一時ファイル経由で原子的に書き込む。"""
    fd, tmp_name = tempfile.mkstemp(
        dir=path.parent, prefix=f".{path.name}.", suffix=".tmp"
    )
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp_path, path)
    except BaseException:
        with suppress(OSError):
            tmp_path.unlink(missing_ok=True)
        raise
