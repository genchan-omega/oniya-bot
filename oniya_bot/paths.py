"""リポジトリの場所。プロンプト・スキル・人格のファイルや .env を探すときの起点。"""

from __future__ import annotations

from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
