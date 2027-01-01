"""スラッシュコマンドの動き。名前と説明の文字は command_texts.py にある。"""

from __future__ import annotations

import logging

import discord

from oniya_bot import updater
from oniya_bot.config import RESTART_NOTE
from oniya_bot.discord_app import mentions
from oniya_bot.discord_app.client import OniyaBot
from oniya_bot.discord_app.command_texts import COMMANDS
from oniya_bot.discord_app.confirm import Confirm
from oniya_bot.discord_app.mentions import NO_MENTIONS
from oniya_bot.discord_app.text import format_reminder_list, space_of, split_message
from oniya_bot.tools.context import ToolContext

log = logging.getLogger("oniya-bot")


def register_commands(bot: OniyaBot) -> None:
    """スラッシュコマンドを bot に付ける。コマンドを足す・変えるのはこの関数の中だけ。"""
    store = bot.store
    mute, unmute = f"/{COMMANDS['mute']['name']}", f"/{COMMANDS['unmute']['name']}"

    def command(key: str):
        return bot.tree.command(name=COMMANDS[key]["name"], description=COMMANDS[key]["description"])

    # /mute・/unmute・/reminders は誰でも使える（/mute は、うるさいときにすぐ止めるため）。それ以外は bot の持ち主（ADMIN_USER_IDS）だけ。
    # 返事の一言は人格の口調で書かせる（bot.say）。一覧などのデータはそのまま付ける。
    def command_ctx(interaction: discord.Interaction) -> ToolContext:
        name = getattr(interaction.user, "display_name", interaction.user.name)
        return ToolContext(guild_id=space_of(interaction), channel_id=interaction.channel_id or 0,
                           user_id=interaction.user.id, user_name=name, participants={name: interaction.user.id})

    async def say(interaction: discord.Interaction, what: str, *, keep: tuple[str, ...] = ()) -> str:
        return mentions.quote(await bot.deepseek.say(command_ctx(interaction), what, keep=keep))

    def here(interaction: discord.Interaction) -> str:
        return "このサーバー" if interaction.guild_id else "この DM"

    async def owner_only(interaction: discord.Interaction) -> bool:
        """持ち主でなければ、本人にだけ見える返事で断って False を返す。"""
        if await bot.is_admin(interaction.user):
            return True
        await interaction.response.defer(ephemeral=True)
        await interaction.followup.send(
            await say(interaction, f"このコマンドは bot の持ち主しか使えない。黙らせたいときは {mute} なら誰でも使える。",
                      keep=(mute,)),
            ephemeral=True,
        )
        return False

    async def send_chunks(interaction: discord.Interaction, text: str, *, ephemeral: bool = True) -> None:
        for chunk in split_message(mentions.quote(text)):
            await interaction.followup.send(chunk, ephemeral=ephemeral, allowed_mentions=NO_MENTIONS)

    @command("mute")
    async def mute_command(interaction: discord.Interaction) -> None:
        gid = space_of(interaction)
        was = store.is_muted(gid)
        store.set_muted(gid, True)  # 返事の一言を作るより先に止める
        await interaction.response.defer()  # 返事はみんなに見える形で送る
        for state in bot.channels.values():  # 会話中の扱いも終える（再開したときに、前の流れへ急に返事をしないように）
            if state.guild_id == gid:
                state.active_until = 0
        log.info("/mute by %s", interaction.user)
        who = getattr(interaction.user, "display_name", interaction.user.name)
        what = "もう黙っている。" if was else f"{who} に言われたので、{here(interaction)}での返事をやめて黙る。"
        await interaction.followup.send(await say(
            interaction, what + f"{unmute} されるまでずっと黙る（頼まれていたリマインダー・タスクの投稿は送る）。", keep=(unmute,),
        ), allowed_mentions=NO_MENTIONS)

    @command("unmute")
    async def unmute_command(interaction: discord.Interaction) -> None:
        gid = space_of(interaction)
        was = store.is_muted(gid)
        store.set_muted(gid, False)
        await interaction.response.defer()
        log.info("/unmute by %s", interaction.user)
        await interaction.followup.send(await say(
            interaction, "黙るのをやめて、また普通に話す。" if was else "今は黙っていない（いつもどおり話している）。",
        ), allowed_mentions=NO_MENTIONS)

    @command("reminders")
    async def reminders_command(interaction: discord.Interaction) -> None:
        await interaction.response.defer(ephemeral=True)
        rows = store.upcoming_reminders(space_of(interaction))
        if not rows:
            await interaction.followup.send(await say(interaction, "登録されているリマインドは今はない。"), ephemeral=True, allowed_mentions=NO_MENTIONS)
            return
        lines = [
            await say(interaction, f"登録されているリマインドを、近い順に見せる（{len(rows)}件）。", keep=(f"{len(rows)}件",)),
            "",
            *format_reminder_list(rows, store),
            "",
            "変えたい・取り消したいものは「#番号 を消して」「#番号 を9時にして」と言ってくれ。",
        ]
        await send_chunks(interaction, "\n".join(lines))

    @command("reset")
    async def reset_command(interaction: discord.Interaction) -> None:
        if not await owner_only(interaction):
            return
        await interaction.response.defer(ephemeral=True)
        cid = interaction.channel_id or 0
        state = bot.state(cid, space_of(interaction))

        async def forget(pressed: discord.Interaction) -> None:
            await bot.forget_conversation(state, cid, pressed.id)
            log.info("/reset by %s: チャンネルの会話を忘れました channel=%s", pressed.user, cid)
            await pressed.edit_original_response(content="忘れた。")
            await pressed.followup.send(  # 話が通じなくなる理由が分かるように、みんなに見える形で知らせる
                await say(pressed, "このチャンネルでのこれまでの会話を忘れた。ここから最初から始める。"), allowed_mentions=NO_MENTIONS)

        view = Confirm(interaction.user.id, "忘れている…（作っている途中の返事があれば、終わるまで待つ）", forget)
        view.shown = await interaction.followup.send(
            "**このチャンネルでのこれまでの会話を忘れて、最初から始める。元には戻せない。いい？**\n"
            "覚えていること・人物ノート・リマインダー・クロスなどの記録と、ほかのチャンネルの会話は残る。",
            view=view, ephemeral=True, wait=True)

    @command("update")
    async def update_command(interaction: discord.Interaction) -> None:
        if not await owner_only(interaction):
            return
        await interaction.response.defer(ephemeral=True)
        if bot.update_lock.locked():
            await interaction.followup.send(await say(interaction, "いま更新している最中なので、終わるまで待ってほしい。"), ephemeral=True, allowed_mentions=NO_MENTIONS)
            return
        async with bot.update_lock:
            result = await updater.update()
            what = result.message + ("。これから再起動して、戻ったらここで知らせる。" if result.ok else "。")
            lines = [await say(interaction, what), ""]
            if result.changed:
                lines.append(f"`{result.old}` → `{result.new}`")
                lines += [f"- {c}" for c in result.commits[:15]]
                if len(result.commits) > 15:
                    lines.append(f"…ほか {len(result.commits) - 15} 件")
            if result.output:
                lines.append(f"```\n{result.output}\n```")
            log.info("/update by %s: %s %s→%s", interaction.user, result.message, result.old, result.new)
            await send_chunks(interaction, "\n".join(lines).strip())
            if result.ok:  # 最新でも再起動する（.env の変更を反映するためにも使う）。失敗したときは、動いているまま残す
                # 戻ってきたら本人にだけ知らせるため、interaction のトークン（15分有効）を残す
                updater.save_restart_note(RESTART_NOTE, application_id=interaction.application_id,
                                          token=interaction.token, old=result.old, new=result.new)
                bot.restart_requested = True
                await bot.close()
