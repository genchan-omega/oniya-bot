"""取り返しのつかない操作の前に出す、Yes / No のボタン。"""

from __future__ import annotations

from collections.abc import Awaitable, Callable

import discord

CONFIRM_TIMEOUT = 60  # この秒数の間に押されなければ、やめたことにする


class Confirm(discord.ui.View):
    """Yes を押したときだけ on_yes を呼ぶ。No・時間切れでは何もしない。どれも1回だけ。"""

    def __init__(self, user_id: int, message: str, on_yes: Callable[[discord.Interaction], Awaitable[None]]) -> None:
        super().__init__(timeout=CONFIRM_TIMEOUT)
        self.user_id, self.message, self.on_yes = user_id, message, on_yes
        self.shown: discord.Message | None = None  # 送った確認。時間切れのときに書き換える

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        return interaction.user.id == self.user_id

    @discord.ui.button(label="Yes", style=discord.ButtonStyle.danger)
    async def yes(self, interaction: discord.Interaction, _: discord.ui.Button) -> None:
        if self.is_finished():
            return
        self.stop()
        await interaction.response.edit_message(content=self.message, view=None)
        await self.on_yes(interaction)

    @discord.ui.button(label="No", style=discord.ButtonStyle.secondary)
    async def no(self, interaction: discord.Interaction, _: discord.ui.Button) -> None:
        if self.is_finished():
            return
        self.stop()
        await interaction.response.edit_message(content="やめた。何も変えていない。", view=None)

    async def on_timeout(self) -> None:
        if self.shown is not None:
            await self.shown.edit(content="時間切れでやめた。何も変えていない。", view=None)
