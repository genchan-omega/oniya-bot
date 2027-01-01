"""oniya-bot のコード。入口は app.py（main.py から呼ぶ）。

- config.py       .env の設定値
- discord_app/    Discord とのやり取り（発言の受け口、会話、スラッシュコマンド、定期処理）
- ai/             DeepSeek・Gemini の呼び出しと、プロンプト・スキル・言葉の手がかり
- tools/          DeepSeek が呼ぶ関数（一覧は definitions.py、動きは機能ごとのファイル）
- storage/        SQLite への保存（表は schema.py、読み書きは機能ごとのファイル）
- stocks/         株のデータの取得と、権利日・逆日歩の計算
- dashboard/      ダッシュボードと、手元から記録を直す入口
- updater.py      /update の中身
"""
