"""DeepSeek を実際に呼んで、bot の返事の動きを確かめる評価。

単体テスト（tests/）では確かめられない、モデルの振る舞い（調べてから答えるか、予定を登録するか、など）を見る。
Discord には何も送らない。会話は一時フォルダのデータベースに作り、返事と呼んだ関数だけを見る。

使い方（リポジトリの直下で。.env の DEEPSEEK_API_KEY を使う。1件3回で数円〜十数円かかる）:
    uv run python -m evals              # 全部
    uv run python -m evals correction   # 名前にこの文字を含むものだけ
    uv run python -m evals -n 5         # 1件あたりの回数を変える

結果は data/evals/ に日時つきで保存し、前回の結果と比べて表示する。
ケースは evals/cases.py にある。問題を直したら、その問題を再現するケースを足す（消さない）。
"""
