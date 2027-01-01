"""スラッシュコマンドの名前と説明。Discord の入力欄に出る文字だけをここに書く（動きは commands.py）。

- 左端の "mute" などは commands.py から探すための目印なので、変えない。変えてよいのは name と description。
- name は32文字まで。英字は小文字で、空白は使えない。ほかのコマンドと同じ名前にしない。
- description は1〜100文字。
- 変えたら `uv run python -m unittest` で確かめる（決まりに合わないと bot が起動できない）。Discord には、次に起動したときに反映される。
"""

from __future__ import annotations

COMMANDS: dict[str, dict[str, str]] = {
    # 誰でも使える
    "mute": {
        "name": "mute",
        "description": "Oniyaに静かにしてもらう",
    },
    "unmute": {
        "name": "unmute",
        "description": "Oniyaにまた話してもらう",
    },
    "reminders": {
        "name": "reminders",
        "description": "Oniyaに登録されているリマインダーを教えてもらう",
    },
    # 持ち主だけが使える
    "reset": {
        "name": "reset",
        "description": "新しいOniyaと話し始める",
    },
    "update": {
        "name": "update",
        "description": "新しいコードがあれば更新してOniyaを再起動する",
    },
}
