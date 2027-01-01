"""スキル（決まった作業の手順書）を skills/ から読み込む。

1つのスキルは skills/<名前>.md の1ファイル。先頭の --- で囲んだ部分に name / description / when を書き、
その後に手順を書く。システムの指示には名前・説明・使う場面だけを並べ、手順の本文は DeepSeek が
read_skill で読む（使わないスキルの本文で、毎回のプロンプトを長くしないため）。
always: true と書いたスキルは「基礎知識」として、本文をいつもシステムの指示に入れる（短く保つ）。
ファイルは呼ぶたびに読み直すので、手順を書き換えると次の返事から反映される。

会話で頼まれて bot が作ったスキル（save_skill）は、Git の管理外の <DATA_DIR>/skills/ に置く
（リポジトリのファイルを書き換えると /update で更新できなくなるため）。同じ名前なら、こちらが優先される。
ただし、リポジトリのスキルに updated（その版を書いた日時）があり、会話で作ったスキルの保存より新しければ、
リポジトリのほうを使う（会話で作ったスキルを整理してリポジトリに取り込んだとき、/update だけで反映させるため）。
retired: true のスキルは、updated より前に会話で作った同じ名前のスキルごと、一覧から外す（やめたスキル）。
"""

from __future__ import annotations

import os
import re
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from oniya_bot.ai.prompts import render
from oniya_bot.paths import ROOT

SKILLS_DIR = ROOT / "skills"
NAME_RE = re.compile(r"^[a-z0-9][a-z0-9\-]{1,40}$")
BODY_MAX_CHARS = 4000


def user_dir() -> Path:
    """会話で作ったスキルの置き場所（DATA_DIR は .env を読んだ後に決まるので、呼ぶたびに見る）。"""
    return Path(os.getenv("DATA_DIR", "data")) / "skills"


_FRONT = re.compile(r"\A---\s*\n(.*?)\n---\s*\n", re.DOTALL)


@dataclass
class Skill:
    name: str
    description: str
    when: str
    body: str
    path: Path
    always: bool = False  # True なら本文をいつもシステムの指示に入れる（基礎知識）
    updated: float | None = None  # リポジトリのスキルを書いた日時（UNIX 時刻）。会話で作ったものより新しければ優先する
    retired: bool = False  # やめたスキル（一覧に出さない）

    @property
    def user_made(self) -> bool:
        return self.path.parent != SKILLS_DIR


def parse(path: Path) -> Skill:
    text = path.read_text(encoding="utf-8")
    meta: dict[str, str] = {}
    m = _FRONT.match(text)
    if m:
        for line in m.group(1).splitlines():
            key, sep, value = line.partition(":")
            if sep:
                meta[key.strip()] = value.strip()
        text = text[m.end():]
    return Skill(
        name=meta.get("name") or path.stem,
        description=meta.get("description", ""),
        when=meta.get("when", ""),
        body=render(text),
        path=path,
        always=meta.get("always", "").lower() in {"true", "yes", "1"},
        updated=_timestamp(meta.get("updated", "")),
        retired=meta.get("retired", "").lower() in {"true", "yes", "1"},
    )


def _timestamp(text: str) -> float | None:
    """「2026-12-08 21:00」（日本時間）を UNIX 時刻にする。書いていなければ None。"""
    if not text:
        return None
    return datetime.fromisoformat(text).replace(tzinfo=ZoneInfo("Asia/Tokyo")).timestamp()


def load_all() -> list[Skill]:
    """リポジトリのスキルと会話で作ったスキル。同じ名前なら会話で作った方を使う。"""
    found: dict[str, Skill] = {}
    if SKILLS_DIR.is_dir():
        for p in sorted(SKILLS_DIR.glob("*.md")):
            skill = parse(p)
            found[skill.name.lower()] = skill
    folder = user_dir()
    if folder.is_dir():
        for p in sorted(folder.glob("*.md")):
            skill = parse(p)
            base = found.get(skill.name.lower())
            if base and base.updated and base.updated >= p.stat().st_mtime:
                continue  # リポジトリの版のほうが新しい
            found[skill.name.lower()] = skill
    return sorted((s for s in found.values() if not s.retired), key=lambda s: s.name)


def save(name: str, description: str, when: str, body: str, *, always: bool = False) -> Skill:
    """会話で頼まれたスキルを作る・書き直す（<DATA_DIR>/skills/<name>.md）。"""
    name = name.strip().lower()
    if not NAME_RE.match(name):
        raise ValueError("スキルの名前は英小文字・数字・ハイフンで2〜41字にする（例: stock-price）")
    body = body.strip()
    if not body:
        raise ValueError("手順（body）が空です")
    if len(body) > BODY_MAX_CHARS:
        raise ValueError(f"手順が長すぎます（{len(body)}字）。{BODY_MAX_CHARS}字以内に要点を絞る")
    if always and len(body) > 800:
        raise ValueError("always のスキルは毎回の指示に入るので、800字以内にする")
    one_line = lambda t: " ".join(str(t).split())  # noqa: E731（frontmatter を壊さないよう1行にする）
    folder = user_dir()
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / f"{name}.md"
    meta = [f"name: {name}", f"description: {one_line(description)}"]
    if when:
        meta.append(f"when: {one_line(when)}")
    if always:
        meta.append("always: true")
    path.write_text("---\n" + "\n".join(meta) + "\n---\n" + body + "\n", encoding="utf-8")
    return parse(path)


def delete(name: str) -> str:
    """会話で作ったスキルを消す。リポジトリのスキルは消せない（同じ名前で作った上書きだけ消える）。"""
    path = user_dir() / f"{name.strip().lower()}.md"
    builtin = SKILLS_DIR / f"{name.strip().lower()}.md"
    if not path.exists() or get(name) is None or not get(name).user_made:
        if builtin.exists() and not parse(builtin).retired:
            raise ValueError("これは最初から入っているスキルなので消せません。中身を変えたいなら save_skill で同じ名前のスキルを作る")
        raise ValueError("そのスキルはありません")
    path.unlink()
    return "最初から入っている同じ名前のスキルに戻りました" if builtin.exists() and not parse(builtin).retired else "消しました"


def get(name: str) -> Skill | None:
    key = name.strip().lower()
    return next((s for s in load_all() if s.name.lower() == key), None)


def prompt_section() -> str:
    """システムの指示に入れる、スキルの一覧。"""
    items = load_all()
    if not items:
        return ""
    parts = [f"# 基礎知識: {s.description}\n\n{s.body}" for s in items if s.always]
    items = [s for s in items if not s.always]
    if not items:
        return "\n\n".join(parts)
    lines = [
        "# スキル（決まった作業の手順書）",
        "次の作業を頼まれたら、まず read_skill で手順を読み、その手順に従って関数を使う。手順にない部分は自分で判断してよい。"
        "手順に答え方の書式が決めてあれば、その書式で決められた行だけを書く。書式の前後に、書式の中で言ったことの言い直し・補足・注意・感想の文を足さない。",
    ]
    for s in items:
        lines.append(f"- {s.name}: {s.description}" + (f"（使う場面: {s.when}）" if s.when else ""))
    return "\n\n".join([*parts, "\n".join(lines)])
