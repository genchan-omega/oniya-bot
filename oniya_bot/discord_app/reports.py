"""画像の読み取りと、「報告する場」の投稿から優待・クロスを自動で記録する処理。"""

from __future__ import annotations

import asyncio
import json
import logging
from datetime import datetime

import discord

from oniya_bot.ai import signals
from oniya_bot.discord_app.text import image_list, message_text
from oniya_bot.stocks.market import normalize_code
from oniya_bot.tools.benefits import schedule_benefit_reminders
from oniya_bot.tools.context import ToolContext
from oniya_bot.tools.crosses import find_cross, same_broker

log = logging.getLogger("oniya-bot")

IMAGE_CONCURRENCY = 3  # チャンネルを読むときに、同時に読む画像の数
IMAGE_MAX_FAILURES = 6  # 画像の読み取りがこの回数続けて失敗したら、残りは読まない（Gemini の回数制限など）


class Reports:
    """OniyaBot のうち、画像と報告の読み取りの部分。"""

    async def read_images(self, message: discord.Message) -> str | None:
        """添付画像を読み取り、書き起こしを発言の記録に書き足す。読み取れなければ None。"""
        if message.id in self.image_text:
            return self.image_text[message.id]
        images = image_list(message)
        if not images:
            return None
        text = self.store.image_texts([message.id]).get(message.id)  # 前に読んだもの（チャンネルの分析などで）
        if text is None:
            if not self.vision.enabled:
                return None
            transcript = await self.vision.describe(images)
            text = transcript.text if transcript else None
            if transcript:
                self.store.save_image_text(message.id, message.channel.id, transcript.text)
        self.image_text[message.id] = text
        if len(self.image_text) > 500:
            self.image_text.pop(next(iter(self.image_text)))
        if text:
            self.store.append_message_content(message.id, "[画像の内容]\n" + text)
        return text

    async def read_image_batch(self, items: dict[int, list[tuple[str, str]]], channel_id: int) -> dict[int, str]:
        """まだ読んでいない画像をまとめて読む（同時に IMAGE_CONCURRENCY 件まで）。続けて失敗したら（回数制限など）止める。"""
        out: dict[int, str] = {}
        sem = asyncio.Semaphore(IMAGE_CONCURRENCY)
        failures = 0

        async def one(mid: int, images: list[tuple[str, str]]) -> None:
            nonlocal failures
            async with sem:
                if failures >= IMAGE_MAX_FAILURES:
                    return
                transcript = await self.vision.describe(images)
            if transcript:
                failures = 0
                self.store.save_image_text(mid, channel_id, transcript.text)
                out[mid] = transcript.text
            else:
                failures += 1

        await asyncio.gather(*(one(mid, imgs) for mid, imgs in items.items()))
        log.info("画像をまとめて読みました channel=%s 対象=%d 読めた=%d", channel_id, len(items), len(out))
        return out

    async def ingest_benefit_report(self, message: discord.Message) -> None:
        """「報告する場」の投稿から、取得した優待とクロスの出来事（建てた・予定・現渡し）を読み取って記録する。

        優待は期限前にリマインドする。クロスのリマインド（権利付最終日・権利落ち日）は、投稿の本文で頼まれたときだけ入れる。
        """
        if not message.guild or self.store.benefits_from_message(message.id):
            return
        text = message_text(message)
        images = await self.read_images(message)
        if images:
            text += "\n[画像の内容]\n" + images
        posted_at = self.store.fmt(int(message.created_at.timestamp())) or ""
        author = message.author.display_name
        got = await asyncio.gather(
            self.deepseek.extract_benefits(text, author=author, posted_at=posted_at),
            self.deepseek.extract_cross_events(text, author=author, posted_at=posted_at),
            return_exceptions=True,  # 片方が読めなくても、読めた方は記録する
        )
        failed = [e for e in got if isinstance(e, BaseException)]
        for e in failed:
            log.error("報告の読み取りに失敗しました message=%s", message.id, exc_info=e)
        items, events = ([] if isinstance(r, BaseException) else r for r in got)
        for item in items:
            try:
                code = normalize_code(item["code"]) if item.get("code") else None
            except ValueError:
                code = None
            expires = item.get("expires_on")
            try:
                expires = datetime.fromisoformat(str(expires)[:10]).date().isoformat() if expires else None
            except ValueError:
                expires = None
            bid = self.store.add_benefit(
                guild_id=message.guild.id, user_id=message.author.id, user_name=author,
                company=str(item["company"]), content=str(item["content"]), code=code,
                quantity=item.get("quantity"), expires_on=expires, note=item.get("note"),
                source_channel_id=message.channel.id, source_message_id=message.id,
            )
            whens = schedule_benefit_reminders(self.store, message.guild.id, bid, fallback_channel=None)
            log.info("優待を登録しました id=%s %s %s 期限=%s リマインダー=%s", bid, item["company"], item["content"], expires, whens)
        recorded = await self.apply_cross_events(message, events, remind=signals.asks_remind(message_text(message)))
        # 記録したこと（✅）・読み取れなかったこと（⚠️）を投稿者に知らせる（権限がなければ何もしない）
        for mark in ["✅"] * bool(items or recorded) + ["⚠️"] * bool(failed):
            try:
                await message.add_reaction(mark)
            except discord.DiscordException:
                pass

    async def apply_cross_events(self, message: discord.Message, events: list[dict], *, remind: bool = False) -> int:
        """読み取ったクロスの出来事を、add_cross / update_cross で記録する。記録した件数を返す。
        remind が False なら、権利付最終日・権利落ち日のリマインドは入れない（頼まれていないリマインドを入れないため）。"""
        assert message.guild is not None
        gid, uid, name = message.guild.id, message.author.id, message.author.display_name
        ctx = ToolContext(guild_id=gid, channel_id=self.store.home_channel(gid) or message.channel.id,
                          user_id=uid, user_name=name, participants={name: uid})
        tools = self.deepseek.tools
        done = 0
        for e in events:
            try:
                code = normalize_code(str(e.get("code") or self.store.find_code(str(e.get("company") or "")) or ""))
            except ValueError:
                log.info("クロスの報告を読み取りましたが、銘柄コードが分かりません: %s", e)
                continue
            if e["action"] == "half":
                log.info("片建ての報告（記録はしない）: %s %s %s", name, code, e.get("note"))
                continue
            day = str(e.get("date") or "")[:10] or message.created_at.date().isoformat()
            if e["action"] == "closed":
                current = [r for r in self.store.list_crosses(gid, user_id=uid, code=code) if same_broker(r["broker"], e.get("broker"))]
                if current:
                    # 建てたものを予定より先に見て、権利落ち日が現渡しの日に近い権利の分を選ぶ
                    near = min(current, key=lambda r: (r["status"] != "open", abs((
                        datetime.fromisoformat(r["ex_date"]).date() - datetime.fromisoformat(day).date()).days)))
                    group = [r for r in current if (r["status"], r["ex_date"]) == (near["status"], near["ex_date"])]
                    shares = int(e["shares"]) if str(e.get("shares") or "").isdigit() else None
                    try:
                        target = find_cross(group, e.get("broker"), shares)
                    except ValueError as err:  # 違う方を閉じるより、残しておく（権利付最終日の夜と権利落ち日に「報告がまだ」と知らせる）
                        log.warning("現渡しの報告がどのクロスか決められず、記録を変えていません: %s %s %s", name, code, err)
                        continue
                    change = {"id": target["id"], "status": "closed", "on_date": day, **({"shares": shares} if shares else {})}
                    result = await tools.run("update_cross", json.dumps(change), ctx)
                    log.info("現渡しの報告を記録しました: %s %s -> %s", name, code, result[:200])
                    done += '"ok": true' in result
                    continue
            args = {k: v for k, v in {
                "code": code, "status": e["action"], "on_date": day, "shares": e.get("shares"),
                "broker": e.get("broker") or None, "month": e.get("month"),
                "short_type": e.get("short_type") if e.get("short_type") in {"一般", "制度"} else None,
                "note": (e.get("note") or "") + "（報告する場の投稿から記録）",
            }.items() if v}
            args["remind"] = remind
            result = await tools.run("add_cross", json.dumps(args, ensure_ascii=False), ctx)
            log.info("クロスを記録しました: %s %s %s -> %s", name, code, e["action"], result[:200])
            done += '"ok": true' in result
        return done
