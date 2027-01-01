"""bot の入口（`uv run python main.py`）。コードは oniya_bot/ にある。"""

import sys

from oniya_bot.app import main

if __name__ == "__main__":
    main()
else:
    # 2027-01-01 の整理より前のコードで動いている bot が /update したときに、前のファイル名で読み込みを確かめるため。
    # ラズパイが整理後のコードで動き始めたら、この else は消してよい
    for _old in ("llm", "store", "tools", "market", "market_calendar", "investjp_parse", "vision", "updater", "quotes", "web", "when", "mentions"):
        sys.modules.setdefault(_old, sys.modules["oniya_bot"])
