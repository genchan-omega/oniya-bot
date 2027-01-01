"""関数: スキル（決まった作業の手順書）を読む・作る・消す。読み込みの仕組みは oniya_bot/ai/skills.py。"""

from __future__ import annotations

import logging
from typing import Any

from oniya_bot.ai import skills
from oniya_bot.tools.context import ToolContext

log = logging.getLogger("oniya-bot.tools")

SKILL_FORMAT_NOTE = (
    "手順に答え方の書式があれば、返事はその書式で決められた行だけにする。書式の行の中で言ったこと（⚠️ の理由など）を、"
    "書式の前後でもう一度説明しない。書式にない補足・注意・感想の段落を足さない。"
)


class SkillTools:
    """ToolRunner（runner.py） に組み込む部分。"""

    # ---- スキル ----
    async def _t_read_skill(self, a: dict[str, Any], ctx: ToolContext) -> Any:
        skill = skills.get(str(a["name"]))
        if skill is None:
            raise ValueError("そのスキルはありません。使えるスキル: " + "、".join(s.name for s in skills.load_all()))
        # 書式の決まりはシステムの指示（スキルの一覧）にもあるが、手順を読んだ直後に見える所にも置く（書式の外に補足を足しやすいため）
        return {"name": skill.name, "手順": skill.body, "答えるときの注意": SKILL_FORMAT_NOTE}

    async def _t_save_skill(self, a: dict[str, Any], ctx: ToolContext) -> Any:
        existed = skills.get(str(a["name"])) is not None
        skill = skills.save(
            str(a["name"]), str(a.get("description") or ""), str(a.get("when") or ""), str(a["body"]),
            always=bool(a.get("always")),
        )
        log.info("スキル %s を%sしました（%s）", skill.name, "更新" if existed else "作成", ctx.user_name)
        return {"ok": True, "name": skill.name, "updated": existed}

    async def _t_delete_skill(self, a: dict[str, Any], ctx: ToolContext) -> Any:
        return {"ok": True, "result": skills.delete(str(a["name"]))}
