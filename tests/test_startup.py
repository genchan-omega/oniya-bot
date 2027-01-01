"""起動の確かめ。Discord にはつながず、最初の準備（ダッシュボード・定期処理・コマンドの登録）までを動かす。"""

from __future__ import annotations

import asyncio
import socket
import unittest
from unittest import mock

import aiohttp

from oniya_bot.ai.llm import DeepSeek, LLMConfig
from oniya_bot.ai.prompts import load_profile
from oniya_bot.ai.vision import Vision
from oniya_bot.app import create_bot
from oniya_bot.discord_app.command_texts import COMMANDS
from oniya_bot.paths import ROOT
from tests.support import new_store

PAGES = ("/", "/overview", "/usage", "/logs", "/data", "/skills", "/prompts", "/prompts?file=prompts/TOOLS.md", "/tools")


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class Startup(unittest.IsolatedAsyncioTestCase):
    async def test_setup_starts_everything(self):
        store = new_store("startup.db")
        ds = DeepSeek("dummy", store, LLMConfig(), load_profile("oniya"))
        ds.balance = mock.AsyncMock(return_value=None)
        bot = create_bot(ds, store, mock.Mock(spec=Vision, enabled=False))
        port = free_port()
        env = {"DASHBOARD_PORT": str(port), "DASHBOARD_HOST": "127.0.0.1", "DASHBOARD_INSECURE": "true"}
        never = mock.AsyncMock(side_effect=asyncio.Event().wait)  # 定期処理は、接続を待つところで止めておく
        with mock.patch.dict("os.environ", env), mock.patch.object(bot, "wait_until_ready", never), \
                mock.patch.object(type(bot.tree), "sync", mock.AsyncMock(return_value=[])):
            await bot.setup_hook()
            await asyncio.sleep(0)
            try:
                self.assertTrue(bot.scheduler.is_running())
                self.assertLessEqual({COMMANDS[k]["name"] for k in ("mute", "unmute", "reminders", "update")},
                                     {c.name for c in bot.tree.get_commands()})
                async with aiohttp.ClientSession() as session:
                    for page in PAGES:
                        async with session.get(f"http://127.0.0.1:{port}{page}") as response:
                            self.assertEqual(response.status, 200, page)
            finally:
                for loop in (bot.scheduler, bot.tdnet_poller, bot.pruner, bot.balance_status_loop):
                    loop.cancel()
                await bot.close()

    def test_command_texts_follow_discord_rules(self):
        names = [c["name"] for c in COMMANDS.values()]
        self.assertEqual(len(names), len(set(names)), "同じ名前のコマンドがある")
        for key, c in COMMANDS.items():
            with self.subTest(key):
                self.assertRegex(c["name"], r"^[-_\w]{1,32}$")
                self.assertEqual(c["name"], c["name"].lower())
                self.assertTrue(1 <= len(c["description"]) <= 100, f"{len(c['description'])}文字")

    def test_code_stays_in_folders(self):
        self.assertEqual([p.name for p in ROOT.glob("*.py")], ["main.py"])  # 直下に置かず、役割のフォルダに入れる


if __name__ == "__main__":
    unittest.main()
