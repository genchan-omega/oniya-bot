"""bot のログを DB にも残す（ダッシュボードで見るため）。

ログは色々なところ（別のスレッドを含む）から出るので、ここではためておくだけにして、
定期処理（discord_app/schedule.py）とダッシュボードの表示の前に、まとめて DB に書き込む。
"""

from __future__ import annotations

import logging
import queue

from oniya_bot.storage.store import Store

MAX_MESSAGE_CHARS = 4000  # 1件のログの最大文字数（例外の内容を含む）
MAX_QUEUE = 20000  # DB に書き込む前にためておく最大件数（あふれた分は捨てる）


class DBLogHandler(logging.Handler):
    def __init__(self, level: int = logging.INFO) -> None:
        super().__init__(level)
        self.pending: queue.Queue[tuple[float, str, str, str]] = queue.Queue(MAX_QUEUE)
        self.setFormatter(logging.Formatter("%(message)s"))

    def emit(self, record: logging.LogRecord) -> None:
        try:
            text = self.format(record)
            if len(text) > MAX_MESSAGE_CHARS:
                text = text[:MAX_MESSAGE_CHARS] + "…"
            self.pending.put_nowait((record.created, record.levelname, record.name, text))
        except queue.Full:
            pass
        except Exception:  # ログの処理で bot を止めない
            self.handleError(record)

    def flush_to(self, store: Store) -> int:
        """ためたログを DB に書き込み、書いた件数を返す。"""
        batch = []
        while True:
            try:
                batch.append(self.pending.get_nowait())
            except queue.Empty:
                break
        store.add_logs(batch)
        return len(batch)


handler = DBLogHandler()
