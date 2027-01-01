"""ラズパイで動いている bot のクロスとリマインダーを、手元のターミナルから直す。

ダッシュボードの入口（oniya_bot/dashboard/edit.py）に、cli/peek.py とは別の専用の鍵で送る。設定は README の「手元から記録を直す」。
持ち主に頼まれたときだけ使う。リマインダーは Discord に投稿されるので、文面も頼まれたとおりにする。

使い方（リポジトリの直下で。引数は JSON で、項目は会話で bot が使う関数と同じ）:
    uv run python -m cli.edit list_crosses                                       # id つきの一覧
    uv run python -m cli.edit list_reminders
    uv run python -m cli.edit update_cross '{"id": 1, "status": "open"}'
    uv run python -m cli.edit add_cross '{"about": "たけし", "code": "3053", "shares": 100, "month": 2}'
    uv run python -m cli.edit create_reminder '{"when": "2027-01-18T16:00", "date_basis": "1/18(月)の16:00", "text": "…"}' --as たけし
    uv run python -m cli.edit cancel_reminder '{"id": 1}'
"""

from __future__ import annotations

import argparse
import json
import sys

from cli import peek


def send(base: str, client_id: str, secret: str, tool: str, args: dict, who: str | None = None) -> str:
    """1つ直し、変える前と後の内容を読みやすい JSON で返す。"""
    body = {"tool": tool, "args": args, **({"as": who} if who else {})}
    try:
        text = peek.fetch(base, "/edit", client_id, secret, json.dumps(body, ensure_ascii=False).encode())
    except peek.PeekError as e:
        if str(e).startswith("つながらない"):  # 送った後に切れたのなら、もう変わっているかもしれない
            raise peek.PeekError(f"{e}。変わったかどうか分からないので、やり直す前に一覧で確かめる") from None
        raise
    try:
        return json.dumps(json.loads(text), ensure_ascii=False, indent=2)
    except json.JSONDecodeError:  # 長すぎて途中で切れた一覧など
        return text


def main_cli() -> int:
    parser = argparse.ArgumentParser(prog="python -m cli.edit", description="bot のクロスとリマインダーを直す")
    parser.add_argument("tool", help="list_crosses / update_cross など（先頭の説明を見る）")
    parser.add_argument("args", nargs="?", default="{}", help="引数の JSON")
    parser.add_argument("--as", dest="who", help="誰の分か（表示名）。create_reminder では、この人にメンションする")
    opts = parser.parse_args()
    try:
        keys = peek.load_keys("DASHBOARD_EDIT_CLIENT_ID", "DASHBOARD_EDIT_CLIENT_SECRET")
        print(send(*keys, opts.tool, json.loads(opts.args), opts.who))
    except (peek.PeekError, json.JSONDecodeError) as e:
        print(e, file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main_cli())
