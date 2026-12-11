import logging
from typing import Any

import discord
from discord import app_commands
from discord.ext import commands

from models.voice_style import Models
from services.config_store import ConfigStore

# Models の定義は静的なので、選択肢は import 時に組み立ててよい。
# value には style_id を入れ、uuid は選択時に Models から引く。
STYLE_CHOICES = [
    app_commands.Choice(name=name, value=style_id)
    for _uuid, style_id, name in Models.get_style_data()
]


def _parse_style_pref(value: Any) -> tuple[str, int] | None:
    """保存済みスタイル設定 {"uuid": ..., "style_id": ...} を検証して返す。"""
    if not isinstance(value, dict):
        return None
    uuid = value.get("uuid")
    style_id = value.get("style_id")
    if not isinstance(uuid, str) or not uuid:
        return None
    try:
        return uuid, int(style_id)
    except (TypeError, ValueError):
        return None


def _style_display_name(style_id: int) -> str:
    """style_id に対応する表示名（キャラクター名 / スタイル名）を返す。"""
    found = Models.get_style_by_id(style_id)
    if found is None:
        return f"不明なスタイル (ID: {style_id})"
    _uuid, style, char_name = found
    return f"{char_name} / {style.name}"


class ConfigCog(commands.Cog):
    """設定関係のコマンドと永続化処理を管理する Cog"""

    def __init__(
        self,
        bot: commands.Bot,
        logger: logging.Logger,
        config_store: ConfigStore | None = None,
    ):
        self.bot = bot
        self.logger = logger.getChild("config")
        self.config_store = config_store or ConfigStore(logger=self.logger)

    @app_commands.command(
        name="auto_join",
        description="自動参加設定の構成（サーバー管理権限が必要です）",
    )
    @app_commands.describe(
        voice_channel="ボイスチャンネル", text_channel="テキストチャンネル"
    )
    @app_commands.checks.has_permissions(manage_guild=True)
    async def auto_join(
        self,
        interaction: discord.Interaction,
        voice_channel: discord.VoiceChannel,
        text_channel: discord.TextChannel,
    ):
        """自動参加設定を保存します。"""
        guild = interaction.guild
        if guild is None:
            await interaction.response.send_message(
                "このコマンドはサーバー内でのみ使用できます。", ephemeral=True
            )
            return

        self.config_store.set_auto_join_config(
            guild.id, voice_channel.id, text_channel.id
        )

        await interaction.response.send_message(
            f"自動参加設定を保存しました。ボイス: {voice_channel.name}, テキスト: {text_channel.name}"
        )

    def _effective_style(
        self, user_id: int, guild_id: int | None
    ) -> tuple[str, int, str]:
        """実際に使われるスタイルを (uuid, style_id, 由来ラベル) で返す。

        優先順位は VoiceCog.get_style と同じ:
        ユーザー設定 > ギルド設定 > Models のデフォルト。
        """
        if self.config_store.has_pref(user_id, "style"):
            parsed = _parse_style_pref(
                self.config_store.get_user_pref(user_id, "style")
            )
            if parsed is not None:
                return parsed[0], parsed[1], "あなたの設定"
        if guild_id is not None:
            parsed = _parse_style_pref(
                self.config_store.get_guild_pref(guild_id, "style")
            )
            if parsed is not None:
                return parsed[0], parsed[1], "サーバーのデフォルト"
        uuid, style_id = Models.get_default_style()
        return uuid, style_id, "デフォルト"

    @app_commands.command(
        name="style",
        description="自分の読み上げスタイルを選択します（引数なしで現在の設定を表示）。",
    )
    @app_commands.describe(style="使いたいスタイル")
    @app_commands.choices(style=STYLE_CHOICES)
    async def style(
        self,
        interaction: discord.Interaction,
        style: app_commands.Choice[int] | None = None,
    ):
        guild_id = interaction.guild.id if interaction.guild else None

        if style is None:
            _uuid, style_id, source = self._effective_style(
                interaction.user.id, guild_id
            )
            await interaction.response.send_message(
                f"🎙️ 現在の読み上げスタイルは **{_style_display_name(style_id)}**"
                f"（{source}）だよ。",
                ephemeral=True,
            )
            return

        found = Models.get_style_by_id(style.value)
        if found is None:
            await interaction.response.send_message(
                "❌ そのスタイルは見つからなかったよ。", ephemeral=True
            )
            return
        uuid, style_obj, _char_name = found

        self.config_store.set_pref(
            interaction.user.id,
            "style",
            {"uuid": uuid, "style_id": style_obj.id},
        )
        self.config_store.save_prefs()

        await interaction.response.send_message(
            f"✅ 読み上げスタイルを **{_style_display_name(style_obj.id)}** に設定したよ。",
            ephemeral=True,
        )

    @app_commands.command(
        name="server_style",
        description="サーバーのデフォルト読み上げスタイルを設定します（サーバー管理権限が必要です）。",
    )
    @app_commands.describe(style="サーバーデフォルトにしたいスタイル")
    @app_commands.choices(style=STYLE_CHOICES)
    async def server_style(
        self,
        interaction: discord.Interaction,
        style: app_commands.Choice[int] | None = None,
    ):
        guild = interaction.guild
        if guild is None:
            await interaction.response.send_message(
                "このコマンドはサーバー内でのみ使用できます。", ephemeral=True
            )
            return

        member = interaction.user
        if not (
            isinstance(member, discord.Member)
            and member.guild_permissions.manage_guild
        ):
            await interaction.response.send_message(
                "❌ サーバーデフォルトを変更するには「サーバー管理」権限が必要だよ。",
                ephemeral=True,
            )
            return

        if style is None:
            parsed = _parse_style_pref(
                self.config_store.get_guild_pref(guild.id, "style")
            )
            if parsed is None:
                _uuid, default_style_id = Models.get_default_style()
                msg = (
                    "🎙️ このサーバーのデフォルトスタイルは未設定だよ"
                    f"（全体デフォルト: **{_style_display_name(default_style_id)}**）。"
                )
            else:
                msg = (
                    "🎙️ このサーバーのデフォルトスタイルは "
                    f"**{_style_display_name(parsed[1])}** だよ。"
                )
            await interaction.response.send_message(msg, ephemeral=True)
            return

        found = Models.get_style_by_id(style.value)
        if found is None:
            await interaction.response.send_message(
                "❌ そのスタイルは見つからなかったよ。", ephemeral=True
            )
            return
        uuid, style_obj, _char_name = found

        # set_guild_pref は保存まで行う
        self.config_store.set_guild_pref(
            guild.id,
            "style",
            {"uuid": uuid, "style_id": style_obj.id},
        )

        await interaction.response.send_message(
            f"✅ サーバーのデフォルトスタイルを "
            f"**{_style_display_name(style_obj.id)}** に設定したよ。"
        )


async def setup(bot: commands.Bot):
    logger: logging.Logger = getattr(bot, "logger", logging.getLogger("bot"))
    # VoiceCog と同じ ConfigStore インスタンスを共有しないと、
    # /style で保存した設定が読み上げ側のメモリに反映されない。
    config_store = getattr(bot, "config_store", None)
    await bot.add_cog(ConfigCog(bot, logger, config_store=config_store))
