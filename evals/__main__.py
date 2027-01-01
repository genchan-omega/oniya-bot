"""評価を回す（使い方は evals/__init__.py）。"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import os
import sys
import tempfile
import time
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
RESULTS_DIR = ROOT / "data" / "evals"  # data/ は Git に入れない。ラズパイでもここに残る
os.chdir(ROOT)
sys.path.insert(0, str(ROOT))
os.environ["DATA_DIR"] = tempfile.mkdtemp(prefix="oniya-eval-")  # 本物のデータベースを触らない

from dotenv import load_dotenv  # noqa: E402

load_dotenv(ROOT / ".env")

from evals.cases import BOT, CASES, Case  # noqa: E402
from oniya_bot.ai.llm import DeepSeek  # noqa: E402
from oniya_bot.ai.planning import Plan  # noqa: E402
from oniya_bot.ai.prompts import load_profile  # noqa: E402
from oniya_bot.app import load_llm_config  # noqa: E402
from oniya_bot.config import TZ  # noqa: E402
from oniya_bot.storage.models import LoggedMessage  # noqa: E402
from oniya_bot.storage.store import Store  # noqa: E402
from oniya_bot.tools.context import ToolContext  # noqa: E402

GUILD, USER, BOT_ID = 1, 301, 999


class Runner:
    def __init__(self) -> None:
        self.store = Store(Path(os.environ["DATA_DIR"]) / "eval.db", TZ)
        self.ds = DeepSeek(os.environ["DEEPSEEK_API_KEY"], self.store, load_llm_config(), load_profile("oniya"))
        self.calls: list[str] = []
        run = self.ds.tools.run

        async def recording(name: str, arguments: str, ctx: ToolContext) -> str:
            self.calls.append(name)
            return await run(name, arguments, ctx)

        self.ds.tools.run = recording  # type: ignore[method-assign]
        self.next_id = 10_000
        self.channel = 100

    def log(self, author: str, text: str, at: int) -> None:
        self.next_id += 1
        bot = author == BOT
        self.store.log_message(LoggedMessage(
            self.next_id, GUILD, self.channel, BOT_ID if bot else USER, "おにや" if bot else author, bot, bot,
            text, None, None, at,
        ))

    async def once(self, case: Case) -> tuple[str, list[str]]:
        self.channel += 1  # 1回ごとに別のチャンネルにして、前の回の会話が混ざらないようにする
        now = int(time.time())
        lines = [*case.history, *[(case.user, m) for m in ([case.message] if isinstance(case.message, str) else case.message)]]
        for i, (who, text) in enumerate(lines):
            self.log(who, text, now - (len(lines) - i) * 20)
        conversation = self.store.recent_messages(self.channel, 50)
        ctx = ToolContext(guild_id=GUILD, channel_id=self.channel, user_id=USER, user_name=case.user,
                                participants={case.user: USER})
        self.calls = []
        for table in ("memories", "crosses"):  # 前の回・前のケースで覚えたことを残さない
            self.store.db.execute(f"DELETE FROM {table}")
        for fact in case.facts:
            self.store.add_memory(GUILD, "fact", fact, USER, created_at=now - 3600)
        if case.task:
            ctx.in_task = True
            self.store.db.execute("DELETE FROM reminders")  # 前の回で登録した分が残ると、二重登録を避けて何もしない
            text = await self.ds.run_task(ctx, instruction=case.task, owner=case.user, registered_at=now - 86400, repeat="毎月1日 09:00")
            return text or "", list(self.calls)
        text = await self.ds.answer(conversation, ctx, plan=Plan(case.think, why="評価"))
        return text, list(self.calls)


def previous_result() -> dict | None:
    files = sorted(RESULTS_DIR.glob("*.json"))
    return json.loads(files[-1].read_text(encoding="utf-8")) if files else None


async def run(selected: list[Case], runs: int | None) -> int:
    runner = Runner()
    before = {c["name"]: c for c in (previous_result() or {}).get("cases", [])}
    report = {"at": datetime.now(TZ).isoformat(timespec="seconds"), "model": runner.ds.cfg.model, "cases": []}
    failed = 0
    try:
        for case in selected:
            n = runs or case.runs
            tries = []
            for _ in range(n):
                try:
                    text, calls = await runner.once(case)
                    bad = case.check(text, calls)
                except Exception as e:  # API の失敗も、その回の失敗として残す
                    text, calls, bad = "", [], [f"エラー: {e}"]
                tries.append({"ok": not bad, "problems": bad, "calls": calls, "reply": text})
            passed = sum(t["ok"] for t in tries)
            ok = passed >= case.pass_rate * n - 1e-9
            failed += not ok
            prev = before.get(case.name)
            trend = f"（前回 {prev['passed']}/{prev['runs']}）" if prev else ""
            print(f"{'OK  ' if ok else 'FAIL'} {case.name}: {passed}/{n}{trend}")
            for t in tries:
                if not t["ok"]:
                    print(f"     - {'、'.join(t['problems'])} / 呼んだ関数: {t['calls'] or 'なし'}")
                    print(f"       {' '.join(t['reply'].split())[:160]}")
            report["cases"].append({"name": case.name, "why": case.why, "ok": ok, "passed": passed, "runs": n, "tries": tries})
    finally:
        await runner.ds.tools.close()
    RESULTS_DIR.mkdir(parents=True, exist_ok=True)
    out = RESULTS_DIR / f"{datetime.now(TZ):%Y%m%d-%H%M%S}.json"
    out.write_text(json.dumps(report, ensure_ascii=False, indent=1), encoding="utf-8")
    print(f"\n{len(selected) - failed}/{len(selected)} 件合格。結果: {out.relative_to(ROOT)}")
    return 1 if failed else 0


def main_cli() -> int:
    parser = argparse.ArgumentParser(prog="python -m evals", description="DeepSeek を呼んで bot の動きを確かめる")
    parser.add_argument("names", nargs="*", help="名前にこの文字を含むケースだけ回す")
    parser.add_argument("-n", "--runs", type=int, help="1件あたりの回数（既定はケースごと、たいてい3回）")
    parser.add_argument("-l", "--list", action="store_true", help="ケースの一覧を出すだけ")
    args = parser.parse_args()
    selected = [c for c in CASES if not args.names or any(n in c.name for n in args.names)]
    if args.list:
        for c in selected:
            print(f"{c.name}: {c.why}")
        return 0
    logging.basicConfig(level=logging.ERROR)
    return asyncio.run(run(selected, args.runs))


if __name__ == "__main__":
    sys.exit(main_cli())
