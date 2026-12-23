"""プロンプト・人格・スキルの機械的な点検（整理するときの目安）。

- 置き換えの変数（{{name}} など）が、bot が渡すものだけか
- スキルの見出し（name / description / when、やめたスキルは updated）がそろっているか
- 同じ決まりが2か所に書かれていないか（共通の決まりは RULES.md / TOOLS.md に1回だけ書く）
- 毎回送るシステムの指示が、決めた大きさを超えていないか（超えたら、足す前に整理する）
"""

import re
import unittest
from pathlib import Path

from tests.support import TMP  # noqa: F401（DATA_DIR を一時フォルダに向けるため、先に読み込む）

import skills
from prompts import PROFILES_DIR, PROMPTS_DIR, render

ROOT = PROMPTS_DIR.parent
VARIABLES = {"name", "model", "max_chars", "channel", "instruction", "part", "limit"}  # llm.py が渡す変数
# 毎回のシステムの指示に入るもの（llm.DeepSeek.system_prompt）。いつも入れるスキル（always）の本文も足す
SYSTEM_FILES = [PROMPTS_DIR / "RULES.md", PROMPTS_DIR / "TOOLS.md", PROMPTS_DIR / "LIMITS.md", *sorted(PROFILES_DIR.glob("*/SOUL.md")),
                *sorted(PROFILES_DIR.glob("*/examples/*.md"))]
SYSTEM_BUDGET_CHARS = 11000  # 2026-12-09 時点で約1万字。超えたら、足す前に重複・古い決まりを整理する
RULE_FILES = [*SYSTEM_FILES, *sorted(skills.SKILLS_DIR.glob("*.md"))]
_VAR = re.compile(r"\{\{\s*(\w+)\s*\}\}")
_BULLET = re.compile(r"^\s*[-*]\s+(.+)$")
_NOISE = re.compile(r"[\s、。，．,.・「」『』（）()【】:：!！?？*`]")


def rule_lines(path: Path) -> list[str]:
    """ファイルの箇条書きの行（コメントを除き、記号と空白を取ったもの）。短すぎる行は比べない。"""
    out = []
    for line in render(path.read_text(encoding="utf-8")).splitlines():
        m = _BULLET.match(line)
        if m:
            key = _NOISE.sub("", m.group(1))
            if len(key) >= 24:  # 「instruction: 次の文をそのまま使う」のような書式の行は比べない
                out.append(key)
    return out


class Prompts(unittest.TestCase):
    def test_only_known_variables(self):
        for p in [*PROMPTS_DIR.glob("*.md"), *PROFILES_DIR.glob("*/*.md"), *PROFILES_DIR.glob("*/examples/*.md")]:
            with self.subTest(file=str(p.relative_to(ROOT))):
                unknown = set(_VAR.findall(render(p.read_text(encoding="utf-8")))) - VARIABLES
                self.assertFalse(unknown, f"bot が置き換えない変数: {unknown}")

    def test_skills_have_no_variables(self):  # スキルは変数を置き換えずに読む
        for p in skills.SKILLS_DIR.glob("*.md"):
            with self.subTest(file=p.name):
                self.assertNotRegex(skills.parse(p).body, _VAR)

    def test_skill_headers(self):
        for p in skills.SKILLS_DIR.glob("*.md"):
            s = skills.parse(p)
            with self.subTest(skill=p.name):
                self.assertEqual(s.name, p.stem, "name とファイル名が違う")
                self.assertTrue(s.description, "description がない")
                if s.retired:
                    self.assertIsNotNone(s.updated, "やめたスキルには updated がいる（それより古い会話の版を隠すため）")
                else:
                    if not s.always:  # いつも入れるスキルは「いつ使うか」を書かなくてよい
                        self.assertTrue(s.when, "when（どんなときに使うか）がない")
                    self.assertLessEqual(len(s.body), skills.BODY_MAX_CHARS)

    def test_no_duplicate_rules(self):
        seen: dict[str, str] = {}
        dups = []
        for p in RULE_FILES:
            for key in rule_lines(p):
                where = str(p.relative_to(ROOT))
                if key in seen:
                    dups.append(f"{seen[key]} と {where}: {key[:40]}")
                else:
                    seen[key] = where
        self.assertFalse(dups, "同じ決まりが2か所にある（片方に寄せる）:\n" + "\n".join(dups))

    def test_system_prompt_budget(self):
        size = sum(len(render(p.read_text(encoding="utf-8"))) for p in SYSTEM_FILES)
        size += sum(len(s.body) for s in skills.load_all() if s.always and not s.user_made)
        self.assertLessEqual(size, SYSTEM_BUDGET_CHARS,
                             f"毎回送るシステムの指示が {size} 字。足す前に、重複・古い決まりを整理する")


if __name__ == "__main__":
    unittest.main()
