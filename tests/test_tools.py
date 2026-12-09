"""関数（tools.py）の守り: 他のチャンネルを読んだ後に about を省いた記録は止める。"""

import unittest

from tests.support import new_store

import tools


class OwnerGuard(unittest.TestCase):
    def setUp(self):
        self.runner = tools.ToolRunner("", new_store("tools.db"))

    def ctx(self, read=()):
        return tools.ToolContext(guild_id=1, channel_id=1, user_id=7, user_name="たけし", read_authors=set(read))

    def test_about_can_be_omitted_in_plain_chat(self):
        self.assertEqual(self.runner._resolve_owner("", self.ctx()), (7, "たけし"))

    def test_about_required_after_reading_others(self):
        with self.assertRaises(ValueError):
            self.runner._resolve_owner("", self.ctx(read={"譲"}))

    def test_explicit_self_is_fine_after_reading(self):
        self.assertEqual(self.runner._resolve_owner("たけし", self.ctx(read={"譲"})), (7, "たけし"))


if __name__ == "__main__":
    unittest.main()
