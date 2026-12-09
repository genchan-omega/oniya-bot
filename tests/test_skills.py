"""スキルの読み込み: リポジトリの版が新しければ会話で作った版より優先し、やめたスキルは出さない。"""

import os
import time
import unittest

from tests.support import TMP  # noqa: F401（DATA_DIR を一時フォルダに向けるため、先に読み込む）

import skills


class Precedence(unittest.TestCase):
    def setUp(self):
        self.folder = skills.user_dir()
        self.folder.mkdir(parents=True, exist_ok=True)
        for p in self.folder.glob("*.md"):
            p.unlink()

    def write_user(self, name, body, mtime):
        p = self.folder / f"{name}.md"
        p.write_text(f"---\nname: {name}\ndescription: 会話で作った版\n---\n{body}\n", encoding="utf-8")
        os.utime(p, (mtime, mtime))

    def test_newer_repo_version_wins(self):
        repo = skills.get("cross-status")
        self.write_user("cross-status", "古い手順", repo.updated - 3600)
        self.assertNotEqual(skills.get("cross-status").body, "古い手順")

    def test_newer_user_version_wins(self):
        self.write_user("cross-status", "新しい手順", time.time())
        self.assertEqual(skills.get("cross-status").body, "新しい手順")

    def test_retired_skill_hides_older_user_copy(self):
        retired = skills.parse(skills.SKILLS_DIR / "time-report-reliability.md")
        self.write_user("time-report-reliability", "古い", retired.updated - 3600)
        self.assertNotIn("time-report-reliability", [s.name for s in skills.load_all()])


if __name__ == "__main__":
    unittest.main()
