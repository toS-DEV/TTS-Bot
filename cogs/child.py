import asyncio
import logging

import discord
from discord import app_commands
from discord.ext import commands

from services.child_manager import ChildLoginError, invite_url
from services.child_pool import is_owner


class ChildTokenModal(discord.ui.Modal, title="子Botを追加"):
    token = discord.ui.TextInput(
        label="子Botのトークン",
        placeholder="Discord Developer Portal で発行したBotトークン",
        required=True,
        max_length=200,
    )

    def __init__(self, cog: "ChildCog") -> None:
        super().__init__()
        self.cog = cog

    async def on_submit(self, interaction: discord.Interaction) -> None:
        # トークンは応答・ログに出さない。応答は ephemeral 固定。
        await interaction.response.defer(ephemeral=True, thinking=True)
        voice_cog = self.cog.voice_cog()
        if voice_cog is None:
            await interaction.followup.send(
                "VoiceCog が読み込まれていません。", ephemeral=True
            )
            return
        try:
            entry = await voice_cog.child_manager.add_child(str(self.token.value))
        except ChildLoginError as e:
            await interaction.followup.send(str(e), ephemeral=True)
            return
        store_note = (
            "トークンは暗号化して保存しました。親の再起動時にも自動復元されます。"
            if voice_cog.child_manager.store.enabled
            else "CHILD_TOKEN_ENCRYPTION_KEY 未設定のため保存していません。"
            "親を再起動したら再登録が必要です。"
        )
        await interaction.followup.send(
            f"子Bot {entry.public_label()} を起動しました。\n"
            f"{store_note}\n"
            f"まだサーバーに参加していない場合は招待してください: {invite_url(entry.child_id)}",
            ephemeral=True,
        )


class ChildCog(commands.Cog):
    """子Botの動的追加・削除・一覧（所有者のみ）。"""

    child = app_commands.Group(
        name="child", description="子Botの管理（所有者のみ）"
    )

    def __init__(self, bot: commands.Bot, logger: logging.Logger) -> None:
        self.bot = bot
        self.logger = logger.getChild("child")

    def voice_cog(self):
        return getattr(self.bot, "voice_cog", None)

    async def _require_owner(self, interaction: discord.Interaction) -> bool:
        if is_owner(interaction.user.id):
            return True
        await interaction.response.send_message(
            "子Botの管理は所有者（ROOT_USER_IDS / OWNER_ID）だけが実行できます。",
            ephemeral=True,
        )
        return False

    @child.command(name="add", description="トークンを入力して子Botを起動します（所有者のみ）。")
    async def child_add(self, interaction: discord.Interaction) -> None:
        if not await self._require_owner(interaction):
            return
        await interaction.response.send_modal(ChildTokenModal(self))

    @child.command(name="list", description="子Botの一覧と状態を表示します（所有者のみ）。")
    async def child_list(self, interaction: discord.Interaction) -> None:
        if not await self._require_owner(interaction):
            return
        voice_cog = self.voice_cog()
        if voice_cog is None:
            await interaction.response.send_message(
                "VoiceCog が読み込まれていません。", ephemeral=True
            )
            return
        lines = []
        for entry in voice_cog.child_pool.children():
            if entry.leased_to is not None:
                state = f"使用中（VC ID: {entry.leased_to[1]}）"
            elif entry.draining:
                state = "削除待ち"
            elif entry.ready:
                state = "待機中"
            else:
                state = "停止中"
            lines.append(f"・{entry.public_label()} — {state}")
        if not lines:
            lines.append(
                "子Botは未登録です。親Bot自身が1VCだけ担当する従来動作で動いています。"
            )
        await interaction.response.send_message("\n".join(lines), ephemeral=True)

    @child.command(
        name="remove",
        description="子Botを停止して削除します（所有者のみ）。",
    )
    @app_commands.describe(
        child_id="削除する子BotのユーザーID（/child list で確認）",
        force="True なら再生中でも即切断。False なら再生終了を待つ",
    )
    async def child_remove(
        self,
        interaction: discord.Interaction,
        child_id: str,
        force: bool = False,
    ) -> None:
        if not await self._require_owner(interaction):
            return
        voice_cog = self.voice_cog()
        if voice_cog is None:
            await interaction.response.send_message(
                "VoiceCog が読み込まれていません。", ephemeral=True
            )
            return
        if not child_id.strip().isdigit():
            await interaction.response.send_message(
                "child_id は数値で指定してください。", ephemeral=True
            )
            return
        target_id = int(child_id.strip())
        entry = voice_cog.child_pool.get(target_id)
        if entry is None or entry.is_parent:
            await interaction.response.send_message(
                "そのIDの子Botは登録されていません。", ephemeral=True
            )
            return

        await interaction.response.defer(ephemeral=True, thinking=True)
        label = entry.public_label()
        session_key = entry.leased_to
        if session_key is not None and not force:
            # 再生終了待ち: 新規リースを止め、セッションが空くまで待つ
            entry.draining = True
            await interaction.followup.send(
                f"{label} は使用中です。再生終了を待ってから削除します。",
                ephemeral=True,
            )
            for _ in range(120):  # 最大約60秒
                if entry.leased_to is None:
                    break
                vc = voice_cog.voice_clients.get(session_key)
                reading = voice_cog.audio_engine.is_reading.get(session_key, False)
                if vc is None or (not vc.is_playing() and not reading):
                    if vc is not None and vc.is_connected():
                        await vc.disconnect()
                    voice_cog._cleanup_session(session_key)
                    break
                await asyncio.sleep(0.5)
            else:
                entry.draining = False
                await interaction.followup.send(
                    f"{label} の再生が終わらないため削除を中止しました。"
                    "force=True で即切断できます。",
                    ephemeral=True,
                )
                return
        elif session_key is not None and force:
            vc = voice_cog.voice_clients.get(session_key)
            if vc is not None and vc.is_connected():
                await vc.disconnect()
            voice_cog._cleanup_session(session_key)

        await voice_cog.child_manager.remove_child(target_id)
        await interaction.followup.send(f"{label} を削除しました。", ephemeral=True)
