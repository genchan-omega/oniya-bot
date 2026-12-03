"""スキル（決まった作業の手順書）を skills/ から読み込む。

1つのスキルは skills/<名前>.md の1ファイル。先頭の --- で囲んだ部分に name / description / when を書き、
その後に手順を書く。システムの指示には名前・説明・使う場面だけを並べ、手順の本文は DeepSeek が
read_skill で読む（使わないスキルの本文で、毎回のプロンプトを長くしないため）。
always: true と書いたスキルは「基礎知識」として、本文をいつもシステムの指示に入れる（短く保つ）。
ファイルは呼ぶたびに読み直すので、手順を書き換えると次の返事から反映される。
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path

from prompts import render

SKILLS_DIR = Path(__file__).resolve().parent / "skills"
_FRONT = re.compile(r"\A---\s*\n(.*?)\n---\s*\n", re.DOTALL)


@dataclass
class Skill:
    name: str
    description: str
    when: str
    body: str
    path: Path
    always: bool = False  # True なら本文をいつもシステムの指示に入れる（基礎知識）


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
    )


def load_all() -> list[Skill]:
    if not SKILLS_DIR.is_dir():
        return []
    return [parse(p) for p in sorted(SKILLS_DIR.glob("*.md"))]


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
        "次の作業を頼まれたら、まず read_skill で手順を読み、その手順に従って関数を使う。手順にない部分は自分で判断してよい。",
    ]
    for s in items:
        lines.append(f"- {s.name}: {s.description}" + (f"（使う場面: {s.when}）" if s.when else ""))
    return "\n\n".join([*parts, "\n".join(lines)])
