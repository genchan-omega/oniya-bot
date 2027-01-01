"""API を呼ばない単体テスト。リポジトリの直下で `python -m unittest` で全部回る（数秒）。

DeepSeek を実際に呼ぶ動作確認は evals/ にある（`python -m evals`）。
"""

import os
import tempfile
from pathlib import Path

TMP = Path(tempfile.mkdtemp(prefix="oniya-test-"))
os.environ["DATA_DIR"] = str(TMP)  # 本物の data/ を触らないように、bot のモジュールより先に決める
