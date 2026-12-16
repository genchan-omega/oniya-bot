"""画像の書き起こし: 出力の上限で途中で切れたら、次のモデルで読み直し、だめなら切れたことを書き添える。"""

import asyncio
import unittest
from types import SimpleNamespace

from tests.support import TMP  # noqa: F401（DATA_DIR を一時フォルダに向けるため、先に読み込む）

import vision


def reply(text, finish="stop"):
    return SimpleNamespace(
        choices=[SimpleNamespace(message=SimpleNamespace(content=text), finish_reason=finish)],
        usage=SimpleNamespace(prompt_tokens=10, completion_tokens=len(text)),
    )


class FakeClient:
    """モデルごとに、決めた返事を順に返す Gemini の代わり。呼ばれた中身も残す。"""

    def __init__(self, answers):
        self.answers = {m: list(a) for m, a in answers.items()}
        self.asked = []
        self.chat = SimpleNamespace(completions=SimpleNamespace(create=self.create))

    async def create(self, *, model, messages, max_tokens):
        self.asked.append((model, [m["role"] for m in messages], max_tokens))
        answer = self.answers[model].pop(0)
        if isinstance(answer, Exception):
            raise answer
        return answer


def run(answers):
    v = vision.Vision(None, models=list(answers))
    v.client = FakeClient(answers)
    result = asyncio.run(v.transcribe([{"type": "text", "text": vision.PROMPT}]))
    return result, v.client.asked


class Transcribe(unittest.TestCase):
    def test_complete_in_one_part(self):
        result, asked = run({"a": [reply("注文6件")], "b": [reply("使わない")]})
        self.assertEqual((result.text, result.complete), ("注文6件", True))
        self.assertEqual(asked, [("a", ["user"], vision.MAX_OUTPUT_TOKENS)])

    def test_cut_output_is_continued_in_parts(self):
        result, asked = run({"a": [reply("注文0676 信用新規", "length"), reply("売建 100株\n注文0677 現物買付")]})
        self.assertEqual((result.text, result.complete), ("注文0676 信用新規売建 100株\n注文0677 現物買付", True))
        # 2回目は、1回目の書き起こしを渡して続きを頼む
        self.assertEqual([roles for _, roles, _ in asked], [["user"], ["user", "assistant", "user"]])

    def test_repeated_overlap_is_removed(self):
        self.assertEqual(vision.join_parts("注文0676 信用新規売建", "信用新規売建 100株"), "注文0676 信用新規売建 100株")
        self.assertEqual(vision.join_parts("あいう", "えお"), "あいうえお")  # 短い一致は重なりとみなさない

    def test_gives_up_after_max_parts_with_note(self):
        result, asked = run({"a": [reply(f"{n}件目まで", "length") for n in range(vision.MAX_PARTS)]})
        self.assertEqual(len(asked), vision.MAX_PARTS)
        self.assertFalse(result.complete)
        self.assertTrue(result.text.endswith(vision.TRUNCATED_NOTE))

    def test_failed_continuation_keeps_what_was_read(self):
        err = vision.APIConnectionError(request=None)  # type: ignore[arg-type]
        result, _ = run({"a": [reply("注文0676まで", "length"), err]})
        self.assertFalse(result.complete)
        self.assertTrue(result.text.startswith("注文0676まで"))

    def test_first_failure_falls_back_to_next_model(self):
        err = vision.APIConnectionError(request=None)  # type: ignore[arg-type]
        result, asked = run({"a": [err], "b": [reply("読めた")]})
        self.assertEqual(result.text, "読めた")
        self.assertEqual([m for m, _, _ in asked], ["a", "b"])


if __name__ == "__main__":
    unittest.main()
