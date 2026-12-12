#!/usr/bin/env python3
"""音声キャッシュファイルの作成・取得・自動削除を管理するサービス。

キャッシュキーは「正規化済みテキスト + speaker_uuid + style_id」。
同じテキストでも話者・スタイルが違えば別キャッシュになる。
合成側（audio_engine）も同じ正規化済みテキストを COEIROINK に送る
ため、キーと実音声の内容が一致する。
"""
import hashlib
import json
import logging
from contextlib import suppress
from pathlib import Path

from services.json_store import save_json_atomic
from utils.normalize import normalize_for_synthesis


class VoiceCacheManager:
    """音声キャッシュファイルの作成・取得・自動削除を管理するサービス"""

    def __init__(
        self,
        cache_dir: str | Path = "voice_cache",
        max_size_mb: int = 500,
        logger: logging.Logger | None = None,
        cleanup_enabled: bool = True,
    ) -> None:
        self.cache_dir = Path(cache_dir)
        self.max_size_bytes = max_size_mb * 1024 * 1024
        # 容量上限による古い順削除をこのプロセスが担当するか。
        # tts-api とキャッシュを共有する場合は、削除担当を API 側に
        # 一本化するため bot 側では False にする（環境変数
        # CACHE_CLEANUP_ENABLED=false）。二重に削除すると競合する。
        self.cleanup_enabled = cleanup_enabled
        self.logger = logger or logging.getLogger("bot.cache_manager")
        # キャッシュディレクトリが存在しなければ作成
        self.cache_dir.mkdir(parents=True, exist_ok=True)

    def get_cache_path(self, text: str, speaker_uuid: str, style_id: int) -> Path:
        """正規化済みテキスト・話者・スタイルのハッシュからキャッシュパスを生成"""
        normalized_text = normalize_for_synthesis(text)
        # 区切りに NUL を使い、フィールド境界の曖昧さでキーが衝突しないようにする
        key_material = f"{normalized_text}\0{speaker_uuid}\0{style_id}"
        hash_str = hashlib.sha256(key_material.encode("utf-8")).hexdigest()

        # メタデータ(JSON)も保存しておく（単語検索でのキャッシュ削除用）。
        # 書き込みはアトミックに行い、途中終了で壊れたJSONを残さない。
        meta_path = self.cache_dir / f"{hash_str}.json"
        if not meta_path.exists():
            try:
                save_json_atomic(
                    meta_path,
                    {
                        "text": normalized_text,
                        "speaker_uuid": speaker_uuid,
                        "style_id": style_id,
                    },
                )
            except OSError as e:
                self.logger.error(f"メタデータの保存に失敗: {e}")

        return self.cache_dir / f"{hash_str}.wav"

    def clean_cache(self) -> None:
        """キャッシュ全体の容量が上限を超えている場合、古い順に削除"""
        if not self.cleanup_enabled:
            return
        # .wav ファイルを対象にする。走査中に消えたファイルは無視する。
        entries: list[tuple[Path, int, float]] = []
        for path in self.cache_dir.glob("*.wav"):
            with suppress(OSError):
                if path.is_file():
                    stat = path.stat()
                    entries.append((path, stat.st_size, stat.st_atime))

        total_size = sum(size for _, size, _ in entries)
        if total_size <= self.max_size_bytes:
            return

        # 最終アクセス日時（atime）が古い順にソート
        entries.sort(key=lambda entry: entry[2])

        while total_size > self.max_size_bytes and entries:
            file_to_remove, file_size, _ = entries.pop(0)
            meta_file = file_to_remove.with_suffix(".json")
            try:
                # .wav と対になる .json も削除
                file_to_remove.unlink()
                with suppress(FileNotFoundError):
                    meta_file.unlink()
            except FileNotFoundError:
                continue
            except OSError as e:
                self.logger.error(f"キャッシュ削除失敗 ({file_to_remove.name}): {e}")
                continue

            total_size -= file_size
            self.logger.info(
                f"Cache cleared: {file_to_remove.name} ({file_size} bytes)"
            )

    def clear_cache_containing(self, word: str) -> int:
        """指定された単語を含むテキストの音声キャッシュを検索して削除する"""
        if not word:
            return 0

        # メタデータ側は正規化済みテキストなので、検索語も同じ正規化を通す。
        # 旧形式メタデータ（未正規化）にも当たるよう、読んだ側も正規化する。
        target_word = normalize_for_synthesis(word)
        if not target_word:
            return 0
        deleted_count = 0

        # メタデータファイル(.json)を検索
        for meta_file in list(self.cache_dir.glob("*.json")):
            if not meta_file.is_file():
                continue

            try:
                # 1. まずファイルを開いて中身を読む（withブロックを出て確実にファイルを閉じる）
                with meta_file.open("r", encoding="utf-8") as f:
                    data = json.load(f)

                cached_text = normalize_for_synthesis(str(data.get("text", "")))

                # 2. 登録単語が含まれているか判定
                if target_word in cached_text:
                    wav_file = meta_file.with_suffix(".wav")

                    # 3. wavファイルがあれば削除（失敗してもjsonの削除へ進めるように分離）
                    if wav_file.exists():
                        try:
                            wav_file.unlink()
                        except OSError as e:
                            self.logger.error(f"WAVファイル削除失敗 ({wav_file.name}): {e}")

                    # 4. jsonファイル（メタデータ）を削除
                    try:
                        meta_file.unlink()
                    except OSError as e:
                        self.logger.error(f"JSONファイル削除失敗 ({meta_file.name}): {e}")

                    deleted_count += 1

            except (json.JSONDecodeError, OSError) as e:
                self.logger.error(f"キャッシュ検索中のエラー ({meta_file.name}): {e}")

        return deleted_count
