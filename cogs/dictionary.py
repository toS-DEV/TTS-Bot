# 辞書登録・削除・エクスポートコマンド（root / server / user の3レイヤー対応）
import io
import logging
import os
import unicodedata

import discord
from discord import app_commands
from discord.ext import commands

from services.dictionary_manager import DictionaryManager, Scope

SCOPE_CHOICES = [
    app_commands.Choice(name="user（自分専用）", value="user"),
    app_commands.Choice(name="server（このサーバー）", value="server"),
    app_commands.Choice(name="root（全体共通）", value="root"),
]

SCOPE_LABELS: dict[str, str] = {
    "root": "root（全体共通）",
    "server": "server（このサーバー）",
    "user": "user（自分専用）",
}


def _root_user_ids() -> set[int]:
    """root レイヤーを編集できるユーザーID集合（呼び出し時に環境変数を読む）。

    ROOT_USER_IDS（カンマ区切り）と OWNER_ID の両方を受け付ける。
    """
    ids: set[int] = set()
    for raw in os.getenv("ROOT_USER_IDS", "").split(","):
        raw = raw.strip()
        if raw.isdigit():
            ids.add(int(raw))
    owner_id = os.getenv("OWNER_ID", "").strip()
    if owner_id.isdigit():
        ids.add(int(owner_id))
    return ids


class DictionaryCog(commands.Cog):
    def __init__(self, bot: commands.Bot, dict_manager: DictionaryManager | None = None):
        self.bot = bot
        self.logger = logging.getLogger("bot.dictionary")
        # DictionaryManagerが渡されなければ新規作成、渡されればそれを使用するよ
        self.dict_manager = dict_manager or DictionaryManager()

    async def _resolve_scope(
        self,
        interaction: discord.Interaction,
        scope: app_commands.Choice[str] | None,
    ) -> tuple[Scope, int | None, int | None] | None:
        """scope の権限チェックを行い、(scope, guild_id, user_id) を返す。

        権限不足・条件不足の場合は ephemeral で拒否メッセージを送り None を返す。
        scope 省略時は最小権限の user（自分専用）をデフォルトとする。
        """
        scope_value: Scope = scope.value if scope is not None else "user"  # type: ignore[assignment]
        guild_id = interaction.guild.id if interaction.guild else None
        user_id = interaction.user.id

        if scope_value == "root":
            if user_id not in _root_user_ids():
                await interaction.response.send_message(
                    "❌ root（全体共通）辞書を編集できるのは管理者（ROOT_USER_IDS / OWNER_ID）だけだよ。",
                    ephemeral=True,
                )
                return None
            return scope_value, guild_id, user_id

        # server / user はサーバー内でのみ使える
        if guild_id is None:
            await interaction.response.send_message(
                "❌ この scope はサーバー内でのみ使用できます。",
                ephemeral=True,
            )
            return None

        if scope_value == "server":
            member = interaction.user
            if not (
                isinstance(member, discord.Member)
                and member.guild_permissions.manage_guild
            ):
                await interaction.response.send_message(
                    "❌ server（このサーバー）辞書を編集するには「サーバー管理」権限が必要だよ。",
                    ephemeral=True,
                )
                return None

        return scope_value, guild_id, user_id

    def _clear_cache_containing(self, processed_word: str) -> int:
        """該当単語を含む古い音声キャッシュを削除し、件数を返す。"""
        cache_manager = getattr(self.bot, "cache_manager", None)
        if cache_manager and hasattr(cache_manager, "clear_cache_containing"):
            return cache_manager.clear_cache_containing(processed_word)
        return 0

    @app_commands.command(
        name="add_word", description="カスタム辞書に単語の読み方を追加/更新します。"
    )
    @app_commands.describe(
        word="元の単語 (例: Wamom)",
        reading="読み方 (例: わもむ)",
        scope="登録先（省略時は自分専用）",
    )
    @app_commands.choices(scope=SCOPE_CHOICES)
    async def add_word(
        self,
        interaction: discord.Interaction,
        word: str,
        reading: str,
        scope: app_commands.Choice[str] | None = None,
    ):
        resolved = await self._resolve_scope(interaction, scope)
        if resolved is None:
            return
        scope_value, guild_id, user_id = resolved

        processed_word = unicodedata.normalize("NFKC", word).lower()

        self.dict_manager.add_word(
            processed_word,
            reading,
            scope=scope_value,
            guild_id=guild_id,
            user_id=user_id,
        )
        deleted_count = self._clear_cache_containing(processed_word)

        msg = (
            f"✅ {SCOPE_LABELS[scope_value]}辞書に単語 **`{processed_word}`** を"
            f"読み方 **`{reading}`** で登録しました。\n"
            f"（元の入力: `{word}` を自動変換しました）"
        )
        if deleted_count > 0:
            msg += f"\n🗑️ 該当する単語が含まれていた古いキャッシュを **{deleted_count}件** 削除したよ！"

        await interaction.response.send_message(msg)

    @app_commands.command(
        name="del_word", description="カスタム辞書から単語を削除します。"
    )
    @app_commands.describe(
        word="削除したい元の単語",
        scope="削除元（省略時は自分専用）",
    )
    @app_commands.choices(scope=SCOPE_CHOICES)
    async def del_word(
        self,
        interaction: discord.Interaction,
        word: str,
        scope: app_commands.Choice[str] | None = None,
    ):
        resolved = await self._resolve_scope(interaction, scope)
        if resolved is None:
            return
        scope_value, guild_id, user_id = resolved

        processed_word = unicodedata.normalize("NFKC", word).lower()

        if self.dict_manager.delete_word(
            processed_word,
            scope=scope_value,
            guild_id=guild_id,
            user_id=user_id,
        ):
            deleted_count = self._clear_cache_containing(processed_word)

            msg = (
                f"✅ {SCOPE_LABELS[scope_value]}辞書から単語 "
                f"**`{processed_word}`** を削除しました。"
            )
            if deleted_count > 0:
                msg += f"\n🗑️ 関連する古いキャッシュを **{deleted_count}件** 削除したよ！"

            await interaction.response.send_message(msg)
        else:
            await interaction.response.send_message(
                f"❌ 単語 **`{processed_word}`** は{SCOPE_LABELS[scope_value]}辞書に"
                "見つかりませんでした。",
                ephemeral=True,
            )

    @app_commands.command(
        name="export_dict",
        description="カスタム辞書をCSVファイルとしてダウンロードします。",
    )
    @app_commands.describe(scope="エクスポート元（省略時は自分専用）")
    @app_commands.choices(scope=SCOPE_CHOICES)
    async def export_dict(
        self,
        interaction: discord.Interaction,
        scope: app_commands.Choice[str] | None = None,
    ):
        resolved = await self._resolve_scope(interaction, scope)
        if resolved is None:
            return
        scope_value, guild_id, user_id = resolved

        csv_content = self.dict_manager.export_to_csv(
            scope=scope_value,
            guild_id=guild_id,
            user_id=user_id,
        )

        if csv_content is None:
            await interaction.response.send_message(
                f"{SCOPE_LABELS[scope_value]}辞書が空です。", ephemeral=True
            )
            return

        csv_file = discord.File(
            fp=io.BytesIO(csv_content.encode("utf-8")),
            filename=f"custom_dict_{scope_value}.csv",
            description="TTS Custom Dictionary",
        )

        await interaction.response.send_message(
            f"✅ {SCOPE_LABELS[scope_value]}辞書をCSVとしてエクスポートします。",
            file=csv_file,
        )


async def setup(bot: commands.Bot):
    # botにすでにdict_managerが保持されていればそれを渡す設計にしておくよ
    dict_manager = getattr(bot, "dict_manager", None)
    await bot.add_cog(DictionaryCog(bot, dict_manager=dict_manager))
