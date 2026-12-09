"""会話の組み立て: 続けて書いた発言のまとめ方、前の答えへの指摘の見分け方。"""

import unittest

from tests.support import msg, new_store

import llm


class TrailingBurst(unittest.TestCase):
    def test_groups_same_author_within_gap(self):
        conv = [msg("質問", at=0), msg("答え", bot=True, at=10), msg("1つ目", at=100), msg("2つ目", at=104)]
        self.assertEqual([m.content for m in llm.trailing_burst(conv)], ["1つ目", "2つ目"])

    def test_stops_at_other_author_and_gap(self):
        conv = [msg("Aの発言", author=2, at=0), msg("B1", at=5), msg("B2", at=5 + llm.BURST_GAP + 1)]
        self.assertEqual([m.content for m in llm.trailing_burst(conv)], ["B2"])

    def test_max(self):
        conv = [msg(str(i), at=i) for i in range(llm.BURST_MAX + 3)]
        self.assertEqual(len(llm.trailing_burst(conv)), llm.BURST_MAX)

    def test_burst_note_only_for_two_or_more(self):
        store = new_store("conv.db")
        one = llm.build_conversation([msg("答え", bot=True), msg("1つだけ", at=5)], store, "おにや")
        two = llm.build_conversation([msg("答え", bot=True), msg("1つ目", at=5), msg("2つ目", at=6)], store, "おにや")
        self.assertNotIn(llm.BURST_NOTE, one)
        self.assertIn(llm.BURST_NOTE, two)


class CorrectsAnswer(unittest.TestCase):
    def test_correction_after_bot_answer(self):
        conv = [msg("ローミング卸コストが重い", bot=True, at=0), msg("KDDIローミングはもう終わってるじゃろ。あなた情報古いわよ", at=60)]
        self.assertTrue(llm.corrects_answer(conv))

    def test_needs_a_bot_answer_before(self):
        self.assertFalse(llm.corrects_answer([msg("それ違くない？")]))

    def test_bot_answer_too_far_back(self):
        conv = [msg("答え", bot=True, at=0)] + [msg(f"雑談{i}", author=2, at=i + 1) for i in range(llm.CORRECTION_LOOKBACK)]
        conv.append(msg("それ違くない？", at=100))
        self.assertFalse(llm.corrects_answer(conv))

    def test_plain_thanks_is_not_correction(self):
        self.assertFalse(llm.corrects_answer([msg("答え", bot=True), msg("ありがとう", at=5)]))


class QuickPlan(unittest.TestCase):
    def test_short_chat_skips_planning(self):
        self.assertIsNotNone(llm.quick_plan("おはよう"))

    def test_stock_talk_goes_to_planning(self):
        self.assertIsNone(llm.quick_plan("7203どう？"))


if __name__ == "__main__":
    unittest.main()
