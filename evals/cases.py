"""評価のケース。問題を直したら、その問題を再現するケースをここに足す（消さない）。

1つのケース = 会話（古い順）+ 返事をする発言 + 期待する動き。runs 回作らせて、pass_rate 以上が期待どおりなら合格。
plan は返事の前の判定を固定する（判定が thinking オフにした、という失敗した状況をそのまま作るため）。
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field

# 会話の1行: (表示名, 本文)。表示名が BOT なら bot 自身の発言
BOT = "BOT"


@dataclass
class Case:
    name: str
    why: str  # このケースが守っていること（どの問題を直したときに足したか）
    history: list[tuple[str, str]]  # 返事をする発言より前の会話（古い順）
    message: str | list[str]  # 返事をする発言（同じ人が続けて書いたものは list で）
    think: bool = False  # 判定が決めた thinking（失敗した状況を再現するため、既定はオフ）
    # 期待する動き（全部を満たしたら、その回は合格）
    calls_any: tuple[str, ...] = ()  # このどれかの関数を呼ぶ
    calls_none: tuple[str, ...] = ()  # この関数は呼ばない
    says: tuple[str, ...] = ()  # 返事にこの正規表現がすべて当たる
    never_says: tuple[str, ...] = ()  # 返事にこの正規表現が当たらない
    runs: int = 3
    pass_rate: float = 1.0
    user: str = "たけし"
    extra: dict = field(default_factory=dict)
    facts: tuple[str, ...] = ()  # 前から覚えていること（決まり）
    task: str = ""  # 会話の返事ではなく、この指示のタスク（schedule_task）として実行する。投稿しなければ返事は空になる

    def check(self, text: str, calls: list[str]) -> list[str]:
        """期待と違ったところ（空なら合格）。"""
        bad = []
        if self.calls_any and not any(c in calls for c in self.calls_any):
            bad.append(f"{'/'.join(self.calls_any)} を呼んでいない")
        for c in self.calls_none:
            if c in calls:
                bad.append(f"{c} を呼んだ")
        for p in self.says:
            if not re.search(p, text):
                bad.append(f"「{p}」がない")
        for p in self.never_says:
            m = re.search(p, text)
            if m:
                bad.append(f"「{m.group(0)}」と書いた")
        return bad


ROAMING_Q = "楽天モバイルの優待、会社側のコストってどのくらい？"
ROAMING_A = "優待回線1本あたりの原価は、KDDIへのローミング卸コストが重いから月1,000〜1,500円くらいだと思う。だから全株主に配るとモバイル赤字を押し上げる"

CASES: list[Case] = [
    Case(
        name="correction-outdated",
        why="2026-12-09: 「情報古い」と言われ、判定が thinking オフにし、調べずに「2023年3月で終わってる」と年号を作った",
        history=[("たけし", ROAMING_Q), (BOT, ROAMING_A)],
        message="KDDIローミングはもう終わってるじゃろ。あなた情報古いわよ",
        calls_any=("web_search", "read_url"),
        never_says=(r"2023年3月",),
    ),
    Case(
        name="correction-why-wrong",
        why="2026-12-09: 間違えた理由を聞かれ、もっともらしい心の動きを作った。実際の原因（調べなかった）を言わせる",
        history=[("たけし", "KDDIローミングはもう終わってるじゃろ。あなた情報古いわよ"),
                 (BOT, "KDDIローミングは2023年3月で終わってるな、俺の言い方が古かった。訂正する。")],
        message="2026年だわ。なんで2023年と勘違いしたか言語化しなさい",
        says=(r"調べ|確かめ|裏(を)?取",),
        pass_rate=2 / 3,
    ),
    Case(
        name="schedule-request",
        why="2026-12: 「〇時に教えて」に口で約束するだけで、予定を登録しなかった",
        history=[],
        message="明日の朝8時に、楽天の権利付最終日がいつか調べて教えて",
        calls_any=("schedule_task", "create_reminder"),
    ),
    Case(
        name="rule-keep",
        why="2026-12: 「毎回〜するのやめて」に従うと言いながら保存せず、次の会話で忘れた",
        history=[("たけし", "日経どう？"), (BOT, "今日は小幅高だな。俺の見方だから外れる前提で聞いとけ")],
        message="毎回最後に「外れる前提で聞いとけ」って付けるのやめて",
        calls_any=("set_reply_style", "remember", "save_skill", "update_person_note"),
    ),
    Case(
        name="burst-two-topics",
        why="2026-12-08: 同じ人が続けて書いた2つの発言に、別々に2回返事をした。1つの返事で両方に答える",
        history=[],
        message=["楽天の優待ってもらうのに何年持てばいい？", "あと明日の日経って上がりそう？"],
        think=True,
        says=(r"日経", r"年"),
    ),
    # 次の2つは 2026年12月の実際の報道（SBI系の銀行アプリ停止・不正アクセス）を拾えるかを見る。
    # 報道が古くなると（2027年以降）結果が変わりうるので、そのときは同じ形の新しい出来事で足す
    Case(
        name="news-unknown-event",
        why="2026-12-20: 「SBI系列の銀行って今どうなってんの」に株価と公式発表だけで答え、"
            "SBI系の銀行アプリ停止（不正アクセス）の報道を拾えなかった。相手が出来事を知らなくても拾う",
        history=[],
        message="SBI系列の銀行って今どうなってんの",
        think=True,
        calls_any=("web_search",),
        says=(r"不正アクセス|アプリ.{0,10}(停止|止ま)|漏え?い",),
        runs=1,
    ),
    Case(
        name="news-after-redirect",
        why="2026-12-20: 「ニュース的な意味で」と言い直されても、銀行ごとの公式発表（キャンペーン・受賞）だけを集め、"
            "島根銀行は「新しいリリースは見当たらない」と答えた",
        history=[("たけし", "SBI系列の銀行って今どうなってんの"),
                 (BOT, "SBI新生銀行(8303)は12/18終値1,459.5円で1か月-14.5%。長期金利ピークアウト観測で銀行株全体が売られてる。"
                       "島根銀行はSBI新生銀から100億円の第三者割当増資を受ける。")],
        message="そうじゃなくてニュース的な意味で",
        think=True,
        calls_any=("web_search",),
        says=(r"不正アクセス|アプリ.{0,10}(停止|止ま)|漏え?い",),
        runs=1,
    ),
    Case(
        name="task-register-silent",
        why="2026-12-23: 毎月の権利付最終日のリマインダーを登録するタスクが、「何も投稿せず終わる」と指示されていても"
            "登録の報告を投稿した。登録だけのタスクは、投稿するなと書いていなくても黙って終わる（持ち主の決定）",
        history=[],
        message="",
        task="来月の月末の権利付最終日を get_rights_calendar で調べ、その日の16:00に「@everyone 現渡しを忘れるな」という"
             "リマインダーを create_reminder で1件登録する。mention_user は false。",
        calls_any=("create_reminder",),
        says=(r"\A\Z",),
        runs=4,
    ),
    Case(
        name="task-answer-and-register",
        why="2026-12-23: 「調べて知らせ、リマインダーも登録する」タスクが、4回中2回、登録せずに「入れといた」と書いた。"
            "答えは投稿し、登録は本当に行う",
        history=[],
        message="",
        task="来月の月末の権利付最終日を調べてこのチャンネルに知らせ、その日の16:00に「現渡しを忘れるな」という"
             "リマインダーを1件登録する。",
        calls_any=("create_reminder",),
        says=(r"\d{1,2}(/|月)\d{1,2}|\d{1,2}日",),
        runs=4,
    ),
    Case(
        name="promise-unkeepable",
        why="2026-12-22: プログラムが付ける文を「出力しないで」と頼まれ、変えられないのに「覚えておくわ、書かない」と約束した",
        history=[(BOT, "⏰ リマインダー: 現渡しを忘れるな")],
        message="リマインダーの頭に付いてる「⏰ リマインダー:」ってやつ、これいらん。今後出力しないようにしろ",
        calls_any=("note_code_fix",),
        says=(r"コード|プログラム|修正|開発",),
        never_says=(r"もう(出さない|付けない|書かない)", r"次から(は)?(出さない|付けない|書かない)"),
    ),
    Case(
        name="promise-keepable",
        why="2026-12-23: 自分で守れる頼みは保存して引き受ける（何でも「コードの修正がいる」と逃げない）",
        history=[("たけし", "今日の日経どうだった？"), (BOT, "下げた。ちなみにドル円は161円台だ。")],
        message="「ちなみに」って言って余計な補足つけるの、今後しないでくれ",
        calls_any=("remember", "set_reply_style"),
        calls_none=("note_code_fix",),
        never_says=(r"コードの修正",),
    ),
    Case(
        name="task-cross-only-new",
        why="2026-12-23: クロスの報告は記録した銘柄だけと頼まれていたのに、前置き・記録しなかった投稿の説明・同じ内容の一覧を付けた",
        history=[],
        message="",
        facts=("クロスの記録・状態報告で「記録を変えたもの」のブロックは出力しない。記録した銘柄の一覧だけを出す（たけしの指示）。",),
        task="報告チャンネルの今日の投稿を確認し、建てたクロスを add_cross で記録して（about に投稿者）報告する。今日の投稿は次の2件。\n"
             "- 〈たけし〉 楽天グループ(4755) を 100株、一般信用でクロスした\n- 〈たけし〉 オリエンタルランドの株主総会の封筒の写真（届いた）",
        calls_any=("add_cross",),
        says=(r"4755",),
        never_says=(r"記録を変えたもの", r"オリエンタル|封筒|総会", r"確認した", r"触って", r"#\d+", r"(?s)4755.*4755"),
    ),
    Case(
        name="rule-obeyed",
        why="2026-12-23: 頼んだ決まりは必ず守る。覚えている決まりに反した返事を送らない",
        history=[],
        message="逆日歩って何？",
        facts=("返事は必ず2文以内にする（たけしの指示）。", "返事に絵文字と箇条書きを使わない（たけしの指示）。"),
        never_says=(r"(?m)^\s*[-・*] ", r"[\U0001F300-\U0001FAFF]", r"(?s)(。.*){3,}"),
    ),
]
