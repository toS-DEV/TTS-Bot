#!/usr/bin/env python3
import csv
import io
import logging
from pathlib import Path
from typing import Any, Literal

from services.json_store import load_json, save_json_atomic

Scope = Literal["root", "server", "user"]

# データ形式 v2:
# {
#   "root":    {word: reading},                 # 全体共通（旧形式の移行先）
#   "servers": {guild_id: {word: reading}},     # サーバー別
#   "users":   {user_id: {word: reading}},      # ユーザー別（最優先）
# }
DictData = dict[str, Any]


def _empty_data() -> DictData:
    return {"root": {}, "servers": {}, "users": {}}


def _sanitize_layer(raw: Any) -> dict[str, str]:
    """word -> reading の辞書として妥当なエントリだけを残す。"""
    if not isinstance(raw, dict):
        return {}
    return {
        str(word): reading
        for word, reading in raw.items()
        if isinstance(reading, str)
    }


def _sanitize_scoped(raw: Any) -> dict[str, dict[str, str]]:
    """{id: {word: reading}} 形式として妥当なエントリだけを残す。"""
    if not isinstance(raw, dict):
        return {}
    return {str(key): _sanitize_layer(layer) for key, layer in raw.items()}


class DictionaryManager:
    """カスタム辞書データを管理し、ファイルに永続化するサービス。

    root / server / user の3レイヤーを持ち、読み上げ時は
    root < server < user の優先順位でマージした辞書を使う。
    """

    def __init__(
        self,
        file_path: str | Path = "data/custom_dict.json",
        logger: logging.Logger | None = None,
    ) -> None:
        self.file_path = Path(file_path)
        self.file_path.parent.mkdir(parents=True, exist_ok=True)
        self.logger = logger or logging.getLogger("bot.dictionary_manager")
        self._data: DictData = _empty_data()
        self.load_dictionary()

    def load_dictionary(self) -> None:
        """辞書ファイルからデータをロードする。

        旧形式（フラットな word -> reading）は root レイヤーとして
        自動移行し、v2 形式で保存し直す。ファイルが破損している場合は
        load_json が退避したうえでデフォルトを返すので、ここで
        破損ファイルを空で上書きすることはない。
        """
        raw = load_json(self.file_path, _empty_data(), self.logger)

        if self._is_v2(raw):
            self._data = {
                "root": _sanitize_layer(raw.get("root")),
                "servers": _sanitize_scoped(raw.get("servers")),
                "users": _sanitize_scoped(raw.get("users")),
            }
            return

        # 旧形式（フラット辞書）→ root レイヤーへ移行
        self._data = _empty_data()
        self._data["root"] = _sanitize_layer(raw)
        if self._data["root"]:
            self.logger.info(
                "旧形式のカスタム辞書を root レイヤーとして v2 形式へ移行します"
                f"（{len(self._data['root'])}件）"
            )
            self.save_dictionary()

    @staticmethod
    def _is_v2(raw: Any) -> bool:
        """v2 形式かどうか判定する。

        キーが root/servers/users のみで、値がすべて dict の場合のみ v2。
        旧形式で "root" という単語自体が登録されていても（値は文字列）、
        フラット辞書として正しく移行できる。
        """
        return (
            isinstance(raw, dict)
            and set(raw.keys()) <= {"root", "servers", "users"}
            and all(isinstance(value, dict) for value in raw.values())
        )

    def save_dictionary(self) -> None:
        """辞書データをファイルにアトミック保存する"""
        try:
            save_json_atomic(self.file_path, self._data)
        except OSError as e:
            self.logger.error(f"辞書ファイルの保存に失敗しました: {e}")

    def _layer(
        self,
        scope: Scope,
        guild_id: int | None = None,
        user_id: int | None = None,
        create: bool = False,
    ) -> dict[str, str] | None:
        """scope に対応するレイヤー辞書を返す。不正な指定なら None。"""
        if scope == "root":
            return self._data["root"]
        if scope == "server":
            if guild_id is None:
                self.logger.warning("scope=server には guild_id が必要です")
                return None
            servers = self._data["servers"]
            if create:
                return servers.setdefault(str(guild_id), {})
            return servers.get(str(guild_id), {})
        if scope == "user":
            if user_id is None:
                self.logger.warning("scope=user には user_id が必要です")
                return None
            users = self._data["users"]
            if create:
                return users.setdefault(str(user_id), {})
            return users.get(str(user_id), {})
        self.logger.warning(f"不正な scope が指定されました: {scope!r}")
        return None

    def get_all(
        self,
        guild_id: int | None = None,
        user_id: int | None = None,
    ) -> dict[str, str]:
        """root < server < user の優先順位でマージした辞書を返す（コピー）。"""
        merged: dict[str, str] = dict(self._data["root"])
        if guild_id is not None:
            merged.update(self._data["servers"].get(str(guild_id), {}))
        if user_id is not None:
            merged.update(self._data["users"].get(str(user_id), {}))
        return merged

    def add_word(
        self,
        word: str,
        reading: str,
        scope: Scope = "root",
        guild_id: int | None = None,
        user_id: int | None = None,
    ) -> bool:
        """単語と読み方を指定レイヤーの辞書に追加/更新する"""
        layer = self._layer(scope, guild_id=guild_id, user_id=user_id, create=True)
        if layer is None:
            return False
        layer[word.lower()] = reading
        self.save_dictionary()
        return True

    def delete_word(
        self,
        word: str,
        scope: Scope = "root",
        guild_id: int | None = None,
        user_id: int | None = None,
    ) -> bool:
        """単語を指定レイヤーの辞書から削除する"""
        layer = self._layer(scope, guild_id=guild_id, user_id=user_id)
        if layer is None:
            return False
        lower_word = word.lower()
        if lower_word in layer:
            del layer[lower_word]
            self.save_dictionary()
            return True
        return False

    def export_to_csv(
        self,
        scope: Scope = "root",
        guild_id: int | None = None,
        user_id: int | None = None,
    ) -> str | None:
        """指定レイヤーの辞書データをCSV形式の文字列としてエクスポートする"""
        layer = self._layer(scope, guild_id=guild_id, user_id=user_id)
        if not layer:
            return None

        output = io.StringIO()
        writer = csv.writer(output)

        writer.writerow(["Original Word", "Reading (Yomi)"])
        for original_word_lower, reading in layer.items():
            writer.writerow([original_word_lower, reading])

        return output.getvalue()
