# services/config_store.py
import logging
from collections.abc import Callable
from pathlib import Path
from typing import Any, TypedDict, cast

from services.json_store import load_json, save_json_atomic


class AutoJoinConfig(TypedDict):
    voice_channel_id: int
    text_channel_id: int


class ConfigStore:
    """ユーザー設定（prefs.json）と自動参加設定の永続化を担う。

    ギルド単位の設定は prefs.json 内に "guild:<guild_id>" キーで
    ユーザー設定と同居させる（ユーザーIDは数字のみなので衝突しない）。
    """

    def __init__(
        self,
        prefs_path: str | Path = "data/prefs.json",
        auto_join_path: str | Path = "data/auto_join_config.json",
        logger: logging.Logger | None = None,
    ):
        self.prefs_path = Path(prefs_path)
        self.auto_join_path = Path(auto_join_path)
        self.prefs_path.parent.mkdir(parents=True, exist_ok=True)
        self.auto_join_path.parent.mkdir(parents=True, exist_ok=True)
        self.logger = logger or logging.getLogger("bot.config_store")

        self.prefs: dict[str, dict[str, Any]] = self.load_prefs()
        self.auto_join_configs: dict[str, AutoJoinConfig] = self.load_auto_join_configs()

    # --- Prefs (ユーザー設定) 関連 ---

    def load_prefs(self) -> dict[str, dict[str, Any]]:
        """prefs.json をファイルから読み込む（破損時は load_json が退避する）"""
        raw = load_json(self.prefs_path, {}, self.logger)
        if not isinstance(raw, dict):
            self.logger.error(
                f"{self.prefs_path} の形式が不正なため空として扱います: "
                f"{type(raw).__name__}"
            )
            return {}
        return cast(dict[str, dict[str, Any]], raw)

    def save_prefs(self) -> None:
        """prefs.json に現在の設定をアトミック書き込みする"""
        try:
            save_json_atomic(self.prefs_path, self.prefs)
            self.logger.info(f"Saved preferences to {self.prefs_path}")
        except OSError:
            self.logger.exception(f"Failed to save {self.prefs_path}")

    def get_pref(
        self,
        user_id: int,
        key: str,
        def_val: object,
        cond: Callable[[object], bool],
    ) -> object:
        """ユーザー設定を取得し、存在しない場合やバリデーション失敗時はデフォルト値を補完・設定する"""
        user_id_str = str(user_id)

        if user_id_str not in self.prefs or not isinstance(self.prefs[user_id_str], dict):
            self.prefs[user_id_str] = {}
        user_prefs = self.prefs[user_id_str]

        if key in user_prefs:
            value = user_prefs[key]
            if cond(value):
                return value

        if isinstance(def_val, (float, int, str, dict)):
            user_prefs[key] = cast(float | int | str | dict[str, object], def_val)
        else:
            user_prefs[key] = str(def_val)

        return def_val

    def has_pref(self, user_id: int, key: str) -> bool:
        """ユーザーがその設定を明示的に持っているか（デフォルト補完はしない）。

        get_pref は未設定時にデフォルトを書き込んでしまうため、
        「ユーザー設定 > ギルド設定 > デフォルト」のような優先順位判定には
        こちらを使うこと。
        """
        user_prefs = self.prefs.get(str(user_id))
        return isinstance(user_prefs, dict) and key in user_prefs

    def get_user_pref(self, user_id: int, key: str, default: Any = None) -> Any:
        """ユーザー設定を副作用なしで取得する（未設定なら default）。"""
        user_prefs = self.prefs.get(str(user_id))
        if isinstance(user_prefs, dict):
            return user_prefs.get(key, default)
        return default

    def set_pref(self, user_id: int, key: str, value: Any) -> None:
        """ユーザー設定を更新する（永続化は save_prefs を別途呼ぶこと）"""
        user_id_str = str(user_id)
        if user_id_str not in self.prefs or not isinstance(self.prefs[user_id_str], dict):
            self.prefs[user_id_str] = {}
        self.prefs[user_id_str][key] = value

    # --- ギルド設定関連（prefs.json 内の "guild:<id>" キー） ---

    @staticmethod
    def _guild_key(guild_id: int) -> str:
        return f"guild:{guild_id}"

    def get_guild_pref(self, guild_id: int, key: str, default: Any = None) -> Any:
        """ギルド設定を取得する（未設定なら default）。"""
        guild_prefs = self.prefs.get(self._guild_key(guild_id))
        if isinstance(guild_prefs, dict):
            return guild_prefs.get(key, default)
        return default

    def set_guild_pref(self, guild_id: int, key: str, value: Any) -> None:
        """ギルド設定を更新して即座に永続化する。"""
        guild_key = self._guild_key(guild_id)
        if guild_key not in self.prefs or not isinstance(self.prefs[guild_key], dict):
            self.prefs[guild_key] = {}
        self.prefs[guild_key][key] = value
        self.save_prefs()

    # --- AutoJoin 関連 ---

    def load_auto_join_configs(self) -> dict[str, AutoJoinConfig]:
        """auto_join_config.json をファイルから読み込む（破損時は load_json が退避する）"""
        raw = load_json(self.auto_join_path, {}, self.logger)
        if not isinstance(raw, dict):
            self.logger.error(
                f"{self.auto_join_path} の形式が不正なため空として扱います: "
                f"{type(raw).__name__}"
            )
            return {}
        return cast(dict[str, AutoJoinConfig], raw)

    def save_auto_join_configs(self) -> None:
        """auto_join_config.json に現在の設定をアトミック書き込みする"""
        try:
            save_json_atomic(self.auto_join_path, self.auto_join_configs)
            self.logger.info(f"Saved auto-join configs to {self.auto_join_path}")
        except OSError:
            self.logger.exception(f"Failed to save {self.auto_join_path}")

    def set_auto_join_config(
        self, guild_id: int, voice_channel_id: int, text_channel_id: int
    ) -> None:
        """ギルドの自動参加設定を登録・保存する"""
        guild_key = str(guild_id)
        self.auto_join_configs[guild_key] = {
            "voice_channel_id": voice_channel_id,
            "text_channel_id": text_channel_id,
        }
        self.save_auto_join_configs()

    def get_auto_join_config(self, guild_id: int) -> AutoJoinConfig | None:
        """ギルドの自動参加設定を取得する"""
        return self.auto_join_configs.get(str(guild_id))
