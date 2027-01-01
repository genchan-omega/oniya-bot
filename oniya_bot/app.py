"""部品（データベース・DeepSeek・画像の読み取り・Discord）を組み立てて、bot を起動する。"""

from __future__ import annotations

import logging
import os
import sys

from oniya_bot import updater
from oniya_bot.ai.llm import DeepSeek, LLMConfig
from oniya_bot.ai.prompts import load_profile
from oniya_bot.ai.vision import Vision
from oniya_bot.config import DATA_DIR, PROFILE, TZ
from oniya_bot.dashboard import applog
from oniya_bot.discord_app.client import OniyaBot
from oniya_bot.discord_app.commands import register_commands
from oniya_bot.discord_app.events import register_events
from oniya_bot.storage.store import Store

log = logging.getLogger("oniya-bot")


def _require_env(name: str) -> str:
    value = os.getenv(name, "").strip()
    if not value:
        sys.exit(f"環境変数 {name} が設定されていません。.env に値を入れてください（書き方は .env.example を参照）。")
    return value


def _bool_env(name: str, default: bool) -> bool:
    return os.getenv(name, str(default)).strip().lower() in {"1", "true", "yes", "on"}


def load_llm_config() -> LLMConfig:
    return LLMConfig(
        model=os.getenv("DEEPSEEK_MODEL", "deepseek-flash"),
        max_tokens=int(os.getenv("MAX_TOKENS", "16384")),
        max_continuations=int(os.getenv("MAX_CONTINUATIONS", "3")),
        reply_max_chars=int(os.getenv("REPLY_MAX_CHARS", "1800")),
        thinking={"true": "on", "1": "on", "yes": "on", "false": "off", "0": "off", "no": "off"}.get(
            os.getenv("THINKING", "auto").strip().lower(), os.getenv("THINKING", "auto").strip().lower()),
        web_search=_bool_env("WEB_SEARCH", True),
    )


def create_bot(deepseek: DeepSeek, store: Store, vision: Vision) -> OniyaBot:
    bot = OniyaBot(deepseek, store, vision)
    register_events(bot)
    register_commands(bot)
    return bot


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    logging.getLogger().addHandler(applog.handler)  # ダッシュボードで見るために DB にも残す
    token = _require_env("DISCORD_TOKEN")
    api_key = _require_env("DEEPSEEK_API_KEY")
    store = Store(DATA_DIR / "oniya.db", TZ)
    log.info("データの保存先: %s", (DATA_DIR / "oniya.db").resolve())
    # 再デプロイ後もこの件数が0に戻らなければ、ボリュームにデータが残っている
    log.info("保存されている件数: %s", ", ".join(f"{k} {v}" for k, v in store.counts().items()))
    deepseek = DeepSeek(api_key, store, load_llm_config(), load_profile(PROFILE))
    models = [m.strip() for m in os.getenv("GEMINI_MODELS", "").split(",") if m.strip()]
    vision = Vision(
        os.getenv("GEMINI_API_KEY") or None, models or None,
        on_usage=lambda provider, model, i, o: store.add_usage(provider, "vision", model, i, 0, o),
        deepseek_key=api_key, deepseek_model=deepseek.cfg.model,  # Gemini で読めなかったときだけ使う
    )
    log.info("画像の読み取り: %s", f"オン（{vision.model}）" if vision.enabled else "オフ")
    bot = create_bot(deepseek, store, vision)
    bot.run(token, log_handler=None)
    if bot.restart_requested:
        if updater.under_systemd():
            # systemd（Restart=always）が新しいコードで起動し直す
            log.info("/update のため終了します。systemd が起動し直します")
            return
        # systemd の外（手元で uv run しているなど）では、自分自身を起動し直す
        log.info("/update のため起動し直します")
        store.db.close()
        os.execv(sys.executable, [sys.executable, *sys.argv])
