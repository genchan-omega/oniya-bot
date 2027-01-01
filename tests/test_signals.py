"""ai/signals.py の手がかりが、書いてある例どおりに当たる・当たらないか。"""

import unittest

from oniya_bot.ai import signals


class SignalExamples(unittest.TestCase):
    def test_hits_and_misses(self):
        for s in signals.SIGNALS:
            for text in s.hits:
                with self.subTest(signal=s.name, hit=text):
                    self.assertIsNotNone(s.search(text), f"{s.name} が「{text}」を拾わない")
            for text in s.misses:
                with self.subTest(signal=s.name, miss=text):
                    m = s.search(text)
                    self.assertIsNone(m, f"{s.name} が「{text}」の「{m.group(0) if m else ''}」を拾ってしまう")

    def test_situations(self):
        for fn, text, expected in signals.SITUATIONS:
            with self.subTest(fn=fn.__name__, text=text):
                self.assertEqual(fn(text), expected)

    def test_every_signal_has_purpose_and_examples(self):
        for s in signals.SIGNALS:
            with self.subTest(signal=s.name):
                self.assertTrue(s.purpose)
                self.assertTrue(s.hits, "当たるべき例が1つもない")
                self.assertTrue(s.misses, "当たってはいけない例が1つもない")

    def test_image_text_is_ignored(self):
        self.assertFalse(signals.asks_remind("建てた\n[画像の内容] リマインドして と書いてある画面"))


if __name__ == "__main__":
    unittest.main()
