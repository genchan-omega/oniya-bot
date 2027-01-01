"""手元からダッシュボードを読むコマンド（cli/peek.py）。本物のダッシュボードを手元で動かして読む。外にはつながない。"""

import asyncio
import types
import unittest
from unittest import mock

from aiohttp import web as aioweb

from cli import peek
from oniya_bot.dashboard.server import Dashboard
from tests.support import new_store


class PeekTest(unittest.IsolatedAsyncioTestCase):
    async def serve(self, app):
        runner = aioweb.AppRunner(app)
        await runner.setup()
        self.addAsyncCleanup(runner.cleanup)
        site = aioweb.TCPSite(runner, "127.0.0.1", 0)
        await site.start()
        return f"http://127.0.0.1:{site._server.sockets[0].getsockname()[1]}"

    async def dashboard(self):
        self.store = new_store(f"peek-{self._testMethodName}.db")
        bot = types.SimpleNamespace(user=None, latency=float("nan"), deepseek=types.SimpleNamespace(name="おにや"), store=self.store)
        with mock.patch.dict("os.environ", {"DASHBOARD_INSECURE": "true"}):
            board = Dashboard(bot)
        board.avatar_checked = float("inf")  # Discord にアイコンを聞きに行かない
        return await self.serve(board.app)

    async def read(self, base, path):
        return peek.to_text(await asyncio.to_thread(peek.fetch, base, path, "id", "himitsu"))

    async def test_reads_logs_and_goes_back(self):
        base = await self.dashboard()
        self.store.add_logs([(1_800_000_000 + i, "WARNING" if i % 2 else "INFO", "oniya-bot", f"記録{i}") for i in range(450)])
        text, older = await self.read(base, "/logs")
        rows = [line for line in text.splitlines() if "| INFO |" in line or "| WARNING |" in line]
        self.assertEqual(len(rows), 200)
        self.assertTrue(rows[0].endswith("| WARNING | oniya-bot | 記録449"))
        text, _ = await self.read(base, older)
        self.assertIn("記録249", text)
        text, _ = await self.read(base, "/logs?level=WARNING")
        self.assertNotIn("| INFO |", text)

    async def test_does_not_carry_the_key_to_another_place(self):
        seen = []

        async def login(request):
            seen.append(request.path)
            raise aioweb.HTTPFound("/login")

        app = aioweb.Application()
        app.add_routes([aioweb.get("/{x:.*}", login)])
        base = await self.serve(app)
        with self.assertRaises(peek.PeekError) as caught:
            await self.read(base, "/logs")
        self.assertEqual(seen, ["/logs"])  # ログイン画面へは進まない
        self.assertNotIn("himitsu", str(caught.exception))
        for bad_base, path in ((base, "https://example.com/logs"), ("http://example.com", "/logs")):
            with self.assertRaises(peek.PeekError):
                await self.read(bad_base, path)

    async def test_tells_why_it_was_refused(self):
        async def refuse(request):
            _, code, kind = request.path.split("/")
            return aioweb.Response(status=int(code), text="だめ", content_type=f"text/{kind}")

        app = aioweb.Application()
        app.add_routes([aioweb.get("/{x:.*}", refuse)])
        base = await self.serve(app)
        for path, reason in (("/401/html", "期限が切れている"), ("/403/html", "鍵は正しい"), ("/403/plain", "bot が断った")):
            with self.subTest(path), self.assertRaisesRegex(peek.PeekError, reason):
                await self.read(base, path)


if __name__ == "__main__":
    unittest.main()
