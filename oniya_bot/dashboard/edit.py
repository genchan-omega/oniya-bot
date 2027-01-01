"""手元から記録を直す入口（/edit）。送る側は cli/edit.py。"""

from __future__ import annotations

import json
import logging
from typing import Any

from aiohttp import web

from oniya_bot.tools.context import ToolContext
from oniya_bot.tools.definitions import TOOL_DEFS

log = logging.getLogger("oniya-bot.web")

# 手元から直せるもの（クロスとリマインダーだけ）。中身は会話で bot が使う関数と同じなので、日付の確認や権利日の計算も同じように効く
EDIT_TOOLS = ("list_crosses", "add_cross", "update_cross", "list_reminders", "create_reminder", "update_reminder", "cancel_reminder")
_JSON_TYPES = {"string": str, "integer": int, "boolean": bool, "array": list}


def check_edit(tool: Any, args: Any) -> dict[str, Any]:
    """/edit で頼まれた関数と引数を、関数の定義と突き合わせる。書き間違いを黙って通さない。問題があれば ValueError。"""
    if tool not in EDIT_TOOLS:
        raise ValueError(f"使えるのは {'、'.join(EDIT_TOOLS)} だけ")
    if not isinstance(args, dict):
        raise ValueError("args は {} の形で渡す")
    spec = next(t["function"]["parameters"] for t in TOOL_DEFS if t["function"]["name"] == tool)
    missing = [k for k in spec["required"] if k not in args]
    if missing:
        raise ValueError(f"{tool} に {'、'.join(missing)} がない")
    for key, value in args.items():
        prop = spec["properties"].get(key)
        if prop is None:
            raise ValueError(f"{tool} に {key} という項目はない（使えるのは {'、'.join(spec['properties'])}）")
        if type(value) is not _JSON_TYPES[prop["type"]]:  # True を整数として通さないよう、isinstance は使わない
            raise ValueError(f"{key} は {prop['type']} で渡す")
        if "enum" in prop and value not in prop["enum"]:
            raise ValueError(f"{key} は {'、'.join(prop['enum'])} のどれか")
    return dict(args)


class RemoteEdit:
    """Dashboard（server.py） に組み込む部分。"""

    # ---- 手元からの変更 ----
    async def edit(self, request: web.Request) -> web.Response:
        """クロス・リマインダーを1つ直す。本文は {"tool": 関数名, "args": 引数, "as": 誰の分か（省略すると持ち主）}。"""
        allowed = self.cfg.edit_client_id
        if not allowed or request.get("service_token") != allowed:
            log.warning("手元からの変更を断りました（専用の鍵ではない）")
            return web.Response(status=403, text="この鍵では記録を変えられない（DASHBOARD_EDIT_CLIENT_ID が未設定か、違う鍵）")
        try:
            body = await request.json()
            if not isinstance(body, dict):
                raise ValueError("本文は {} の形で渡す")
            tool = body.get("tool")
            args = check_edit(tool, body.get("args") or {})
            ctx = await self.edit_context(body.get("as"))
            before = self.fill_edit(tool, args, ctx, named=bool(body.get("as")))
        except ValueError as e:  # JSON の書き間違いも含む
            return web.Response(status=400, text=str(e))
        if not tool.startswith("list_"):  # 間違えたときに戻せるよう、変える前の内容も残す
            log.info("手元からの変更: %s %s 変更前=%s", tool, json.dumps(args, ensure_ascii=False), json.dumps(before, ensure_ascii=False))
        text = await self.bot.deepseek.tools.run(tool, json.dumps(args, ensure_ascii=False), ctx)
        if text.startswith('{"error"'):
            return web.Response(status=400, text=json.loads(text)["error"])
        if before is not None:
            text = f'{{"before": {json.dumps(before, ensure_ascii=False)}, "result": {text}}}'
        return web.Response(text=text, content_type="application/json")

    async def edit_context(self, name: Any) -> ToolContext:
        """誰の分として、どのサーバーの記録を直すか。DM の記録は対象にしない。"""
        guilds = self.bot.guilds
        if len(guilds) != 1:
            raise ValueError(f"bot の入っているサーバーが {len(guilds)} 個なので、どこの記録か決められない")
        gid = guilds[0].id
        channel = self.store.home_channel(gid)
        if channel is None:
            raise ValueError("知らせの送り先のチャンネルが決まっていない")
        if name:
            person = self.store.find_person(gid, str(name))
            if person is None:
                raise ValueError(f"「{name}」という人は記録にない")
            uid, who = person["user_id"], person["name"]
        else:
            app = await self.bot.application_info()
            owner = app.team.owner if app.team and app.team.owner else app.owner
            uid, who = owner.id, owner.display_name
        return ToolContext(guild_id=gid, channel_id=channel, user_id=uid, user_name=who, participants={who: uid})

    def fill_edit(self, tool: str, args: dict[str, Any], ctx: ToolContext, *, named: bool) -> dict[str, Any] | None:
        """省略された項目を、頼まれていない通知が増えない方に決める。変える相手がある関数なら、今の内容を返す。"""
        before = None
        if tool in {"update_reminder", "cancel_reminder"}:
            before = self.store.get_reminder(ctx.guild_id, args["id"])
        elif tool == "update_cross":
            before = self.store.get_cross(ctx.guild_id, args["id"])
        if "id" in args and before is None:
            raise ValueError(f"id {args['id']} の有効な記録はない")
        if tool == "update_cross":
            args.setdefault("remind", bool(before["reminder_ids"]))  # もともと入っていたときだけ入れ直す
        elif tool == "add_cross":
            args.setdefault("remind", False)
            if not args.get("about") and not named:
                raise ValueError("誰のクロスか（about）がない")
        elif tool == "create_reminder":
            args.setdefault("mention_user", named)
        elif tool == "list_crosses":
            args.setdefault("about", ctx.user_name if named else "all")
        return dict(before) if before is not None else None
