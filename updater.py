"""/update コマンドの中身: GitHub から最新のコードを取ってきて、依存関係をそろえ、再起動できる状態にする。

手順（どれも bot とは別のプロセスとして実行する）
1. git fetch で GitHub の最新を取得する
2. 手元に変更がないことを確かめてから、git merge --ff-only で最新にする（git pull と同じ）
3. uv sync --frozen で依存関係を uv.lock どおりにそろえる
4. 新しいコードが読み込めるか（import でエラーにならないか）を別のプロセスで確かめる
5. どこかで失敗したら、元のコミットに戻して uv sync し直す（bot は古いコードのまま動き続ける）

再起動はこのファイルでは行わない。成功したら main.py が bot を終了し、systemd（Restart=always）が
新しいコードで起動し直す。systemd の外で動かしている場合は、main.py が自分自身を起動し直す。
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import shutil
import time
from dataclasses import dataclass, field
from pathlib import Path

log = logging.getLogger("oniya-bot.updater")

REPO_DIR = Path(__file__).resolve().parent
# 新しいコードが読み込めるかを確かめるときに import するモジュール
CHECK_IMPORTS = "import main, llm, store, tools, market, market_calendar, investjp_parse, prompts, vision, updater, quotes, skills, web, when, mentions"
STEP_TIMEOUT = 600  # 1つの手順を待つ秒数（ラズパイの uv sync は時間がかかることがある）
OUTPUT_MAX_CHARS = 1500
RESTART_NOTE_MAX_AGE = 840  # 再起動のメモをこの秒数より古ければ捨てる（/update の interaction のトークンは15分で切れるため）


@dataclass
class UpdateResult:
    ok: bool
    changed: bool = False
    old: str = ""
    new: str = ""
    commits: list[str] = field(default_factory=list)
    message: str = ""
    output: str = ""  # 失敗した手順の出力（末尾だけ）


def uv_path() -> str | None:
    """uv の場所。systemd から起動すると PATH に ~/.local/bin が入らないことがあるので、そこも探す。"""
    return os.getenv("UV_BIN") or shutil.which("uv") or next(
        (str(p) for p in (Path.home() / ".local/bin/uv", Path("/usr/local/bin/uv")) if p.exists()), None
    )


def under_systemd() -> bool:
    return bool(os.getenv("INVOCATION_ID"))


async def _run(*cmd: str, timeout: float = STEP_TIMEOUT) -> tuple[int, str]:
    log.info("実行: %s", " ".join(cmd))
    proc = await asyncio.create_subprocess_exec(
        *cmd, cwd=REPO_DIR, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT,
        env={**os.environ, "GIT_TERMINAL_PROMPT": "0"},  # 認証を求められても止まらないようにする
    )
    try:
        out, _ = await asyncio.wait_for(proc.communicate(), timeout)
    except asyncio.TimeoutError:
        proc.kill()
        await proc.wait()
        return 124, f"{timeout:.0f} 秒たっても終わらなかったため止めました"
    return proc.returncode or 0, out.decode(errors="replace").strip()


def _tail(text: str) -> str:
    return text if len(text) <= OUTPUT_MAX_CHARS else "…" + text[-OUTPUT_MAX_CHARS:]


async def update() -> UpdateResult:
    """最新のコードにして、依存関係をそろえ、読み込めることを確かめる。"""
    if not (REPO_DIR / ".git").exists():
        return UpdateResult(False, message="git で取得したフォルダではないため更新できません（Railway では main への push で自動更新されます）")
    uv = uv_path()
    if uv is None:
        return UpdateResult(False, message="uv が見つかりません。UV_BIN に uv の場所を指定してください")

    code, branch = await _run("git", "rev-parse", "--abbrev-ref", "HEAD")
    if code != 0 or branch == "HEAD":
        return UpdateResult(False, message="今のブランチが分かりません", output=_tail(branch))
    _, old = await _run("git", "rev-parse", "--short", "HEAD")

    code, out = await _run("git", "status", "--porcelain", "--untracked-files=no")
    if code != 0 or out:
        return UpdateResult(False, old=old, message="手元で変更されたファイルがあるため、上書きしないよう止めました", output=_tail(out))

    code, out = await _run("git", "fetch", "--quiet", "origin", branch)
    if code != 0:
        return UpdateResult(False, old=old, message="GitHub から取得できませんでした", output=_tail(out))
    _, remote = await _run("git", "rev-parse", "--short", f"origin/{branch}")
    if remote == old:
        return UpdateResult(True, changed=False, old=old, new=old, message="すでに最新です")

    _, commits = await _run("git", "log", "--oneline", "--no-decorate", f"HEAD..origin/{branch}")
    code, out = await _run("git", "merge", "--ff-only", f"origin/{branch}")
    if code != 0:
        return UpdateResult(False, old=old, message="早送りで更新できませんでした（手元に GitHub にないコミットがある）", output=_tail(out))

    failed = await _sync_and_check(uv)
    if failed:
        message, output = failed
        await _run("git", "reset", "--hard", old)
        rollback = await _sync_and_check(uv)
        note = "元のコミットに戻しました" if rollback is None else "元のコミットに戻しましたが、依存関係の復元にも失敗しました"
        return UpdateResult(False, old=old, new=remote, message=f"{message}。{note}（bot は古いコードのまま動いています）", output=output)
    return UpdateResult(True, changed=True, old=old, new=remote, commits=commits.splitlines(), message="更新しました")


async def _sync_and_check(uv: str) -> tuple[str, str] | None:
    """依存関係をそろえ、新しいコードを読み込めるか確かめる。失敗したら (理由, 出力)。"""
    code, out = await _run(uv, "sync", "--frozen", "--no-dev")
    if code != 0:
        return "uv sync に失敗しました", _tail(out)
    code, out = await _run(uv, "run", "--frozen", "--no-sync", "python", "-c", CHECK_IMPORTS, timeout=120)
    if code != 0:
        return "新しいコードを読み込めませんでした", _tail(out)
    return None


def save_restart_note(path: Path, **note: object) -> None:
    """再起動の前に、/update の返事に使う情報を書き残す（起動し直したあと、本人にだけ一言送るため）。

    interaction のトークンを含むので、本人だけが読めるファイルにする（15分で無効になり、読んだら消す）。
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({**note, "at": int(time.time())}, ensure_ascii=False))
    path.chmod(0o600)


def pop_restart_note(path: Path) -> dict | None:
    """書き残したメモを読んで消す（1回だけ使う）。なければ・古ければ None。"""
    try:
        note = json.loads(path.read_text())
    except (OSError, ValueError):
        return None
    finally:
        path.unlink(missing_ok=True)
    if time.time() - int(note.get("at", 0)) > RESTART_NOTE_MAX_AGE:
        return None
    return note
