"""発言・返事の「状況」を言葉の手がかりで見分ける決まりを、ここ1か所にまとめる。

bot は、判定（JUDGE.md / PLAN.md）のモデルが見落としても困らないように、いくつかの状況を言葉の手がかりでも拾う
（予定の依頼なのに登録していない、前の答えへの指摘なのに調べていない、など）。
以前はこの手がかりが llm.py と main.py に散らばっていて、問題が起きるたびに別々の場所へ語を足していた。

決まり:
- 手がかりは SIGNALS に、目的（purpose）と、当たるべき例（hits）・当たってはいけない例（misses）と一緒に書く。
- 手がかりを組み合わせた判断（asks_schedule など）は、この下の関数に書き、例は SITUATIONS に書く。
- 誤って拾った・拾い損ねた発言が見つかったら、まずその発言を hits / misses / SITUATIONS に足し、
  テスト（python -m unittest）が失敗するのを確かめてから、手がかりを直す。例は消さない（直したことが壊れないように）。
- 例はテスト（tests/test_signals.py）がすべて確かめる。
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Callable, Sequence

IMAGE_MARK = "[画像の内容]"  # 画像の読み取り結果の区切り。これより後ろは発言者の言葉ではない


@dataclass(frozen=True)
class Signal:
    name: str
    purpose: str
    pattern: re.Pattern[str]
    hits: tuple[str, ...] = ()
    misses: tuple[str, ...] = ()

    def search(self, text: str) -> re.Match[str] | None:
        return self.pattern.search(text)


def body_of(text: str) -> str:
    """発言者が書いた部分（画像の読み取り結果を除く）。"""
    return text.split(IMAGE_MARK)[0]


# ---- 返事の前の準備（thinking・市況） ----
THINK = Signal(
    "think",
    "調べもの・計算・判断が要りそうな発言。判定に失敗したときと、短い雑談を判定なしで返してよいかの見分けに使う",
    re.compile(
        r"調べ|教えて|計算|まとめ|比較|分析|洗い出|見込み|予想|理由|なぜ|何で|なんで|どうして|どうやって|どうすれば|方法|違い|"
        r"おすすめ|判断|確認して|検索|逆日歩|権利|クロス|優待|配当|銘柄|株価|開示|決算|現渡|一般信用|制度信用|"
        r"リマインド|予定|登録|記録|取り消|削除|消して|全部|すべて|チャンネル|スキル|ブリーフィング|https?://"
    ),
    hits=("逆日歩いくらだった？", "なんで下がったの", "明日リマインドして", "https://example.com 読んで"),
    misses=("おはよう", "草", "了解です"),
)
MARKET = Signal(
    "market",
    "相場の話らしい語。今の値動きが関わるので、判定を省かない・判定に失敗したら市況を添える",
    re.compile(
        r"株|相場|市況|日経|TOPIX|ドル円|円安|円高|為替|金利|ダウ|ナスダック|S&P|SOX|指数|先物|寄り|引け|ストップ|"
        r"暴落|急落|急騰|爆上|爆下|上げ|下げ|反発|反落|含み|損切|利確|決算|IPO|PTS|チャート|地合",
        re.IGNORECASE,
    ),
    hits=("今日の日経やばい", "ドル円どう？", "ナスダック落ちてる"),
    misses=("おはよう", "ありがとう"),
)
STOCK_CODE = Signal(
    "stock_code",
    "4桁の銘柄コードらしい数字",
    re.compile(r"(?<!\d)\d{4}(?!\d)"),
    hits=("7203 どう？", "3053の現渡"),
    misses=("12345", "100株"),
)

# ---- 予定・約束（登録し忘れの確かめ直し） ----
SCHEDULE_ASK = Signal(
    "schedule_ask",
    "あとで何かをしてほしいときの動詞（「教えて」「知らせて」など）。SCHEDULE_CUE と一緒に出たら予定の依頼",
    re.compile(r"リマインド|教えて|知らせて|報告して|送って|投稿して|まとめて|まとめと|連絡して|調べて|声かけて|通知して"),
    hits=("9時に教えて", "出たら知らせて", "毎朝送って"),
    misses=("ありがとう",),
)
SCHEDULE_CUE = Signal(
    "schedule_cue",
    "「いつ」を表す言い方。SCHEDULE_ASK と一緒に出たら予定の依頼",
    re.compile(
        r"(出|なっ|来|決まっ|発表され|終わっ|寄っ|始まっ|引け|閉まっ|開い)たら|\d{1,2}[:：]\d{2}に|\d{1,2}時(半)?に|\d{1,2}時(半)?ごろ|"
        r"明日|明朝|今夜|今晩|毎日|毎朝|毎晩|毎週|毎月|平日|[月火水木金土日]曜|来週|あとで|後で|定期的|これから毎|次から"
    ),
    hits=("9時に教えて", "決算出たら", "毎朝", "23:45に"),
    misses=("今の日経教えて",),
)
RULE_ASK = Signal(
    "rule_ask",
    "やめてほしい・しないでほしいという言い方。RULE_CUE と一緒に出たら、ずっと守ってほしい指示",
    re.compile(
        r"やめて|やめろ|するな|言うな|付けるな|つけるな|書くな|使うな|しないで|言わないで|付けないで|つけないで|書かないで|"
        r"使わないで|控えて|出すな|しないように|出さないで|"
        # 「今後は短くして」のような、やり方を決める言い方（いつから・毎回 が一緒にあるものだけ）
        r"(今後は?|これからは|次からは?|次回から|毎回|二度と)[^。\n]{0,40}(し(て|ろ)(?![るたい])|頼む|お願い|書け|くれ|ように)"
    ),
    hits=("メンションやめて", "絵文字使うな", "今後出力しないようにしろ", "次からは3行でまとめてお願い", "今後は短くして"),
    misses=("もっと教えて", "毎回何で確認してるの？", "これから寝るわ"),
)
RULE_CUE = Signal(
    "rule_cue",
    "これからずっと、という言い方。RULE_ASK と一緒に出たら、ずっと守ってほしい指示",
    re.compile(r"毎回|いつも|次から|今後|これから|二度と|もう|ずっと|言っただろ|言ったよね|言ったはず|前にも"),
    hits=("毎回付けるのやめて", "前にも言ったよね"),
    misses=("今回だけ",),
)
PROMISE_WHEN = Signal(
    "promise_when",
    "bot の返事の中の「いつ」。同じ文に「やる」があれば、あとでやるという約束",
    re.compile(
        r"\d{1,2}[:：]\d{2}|\d{1,2}時|明日|明朝|明後日|今夜|今晩|あとで|後で|後ほど|起きたら|出たら|なったら|"
        r"来週|毎日|毎朝|毎晩|毎週|毎月|平日|次から|次回|今後|これから|以降|以後|時間後|分後|[月火水木金土日]曜|[（(][月火水木金土日][）)]|"
        r"\d{1,2}/\d{1,2}|その時刻|その時|その日|朝|昼|夕方|夜"
    ),
    hits=("23:45に報告する", "明日の朝送る", "12/10(水)に"),
    misses=("了解した",),
)
PROMISE_DO = Signal(
    "promise_do",
    "bot の返事の中の「やる」（送る・報告する・仕込む など）",
    re.compile(
        r"仕込|登録し|入れと|入れてお|入れた|セットし|予約し|送る|送っと|送ります|教える|教えと|知らせる|"
        r"報告す|報告しと|まとめと|まとめて置|まとめておく|置いと|置いておく|投稿す|投稿しと|取りに行|見に行|"
        r"リマインドす|リマインドしと|声かけ|まとめる|変える|変えと|直す|直しと|形にする|形で送"
    ),
    hits=("報告する", "仕込んどく", "送っとく"),
    misses=("分かった",),
)
PROMISE_END = Signal(
    "promise_end",
    "文の終わりが「〜するわ」「〜で返すぞ」のような、これからのやり方を引き受ける言い方",
    re.compile(
        r"(する|やる|返す|送る|出す|まとめる|入れる|変える|直す|しとく|やっとく|しておく|そうする|やめる|答える|書く|"
        r"付けない|つけない|言わない|書かない|使わない)(わ|ね|ぞ|よ|な|から)?\s*$"
    ),
    hits=("次からそうするわ", "もう付けない"),
    misses=("そうだね、高い",),
)
CLAIM_DONE = Signal(
    "claim_done",
    "「入れといた」「保存した」「今、記録に入れる」のように、登録・保存した（今する）と言っている文"
    "（関数を呼んでいなければ事実ではない。12/16 に「今、物語(3097)を記録に入れる」と書いて記録しなかった）",
    re.compile(
        r"入れといた|入れておいた|入れた|入れとく|入れておく|保存し(た|と)|登録し(た|と)|仕込|セットし(た|と)|スキルにし|"
        r"記録に入れ|記録し(た|と|て(お|ある))|記録(を|も)?(足|追加|更新)し(た|と)|(記録|登録|保存)(する|します)(わ|ぞ|ね|よ)?\s*$"
    ),
    hits=("リマインド入れといた", "スキルにしといた", "今、物語コーポレーション(3097)を記録に入れる", "記録を更新しといた", "今から登録するわ"),
    misses=("入れ替えた方がいい", "記録はまだない", "登録するなら番号を教えて"),
)
CONDITIONAL_OFFER = Signal(
    "conditional_offer",
    "相手が何かしたらやる、という申し出（約束には数えない）",
    re.compile(r"くれれば|くれたら|言ってくれ|教えてくれ|なら[、,]|ば[、,]"),
    hits=("建てたら教えてくれれば、入れとくわ", "要るなら、送る"),
    misses=("23:45に報告する",),
)

# ---- 指摘・訂正（調べ直させる） ----
CORRECTION = Signal(
    "correction",
    "bot の前の答えへの指摘・訂正らしい言い方。判定が見落として thinking オフ・調べずに返すと、"
    "相手に合わせて記憶から年月や数字を作ってしまう（12/9 の「KDDIローミングは2023年3月で終わってる」）",
    re.compile(
        r"古い|古くな|違う|違く|違わ|ちがう|ちゃう|間違|誤り|嘘|うそ|ウソ|でたらめ|デタラメ|適当(?:な|に|すぎ)|捏造|勘違い|"
        r"訂正|正しくは|もう終わ|終わってる|とっくに|そんなことない|そうじゃな|じゃなくて|ではなく|ちゃんと調べ|調べ直|"
        r"本当[?？に]|ほんと[?？にう]|マジで[?？]|ソースは|根拠は"
    ),
    hits=(
        "KDDIローミングはもう終わってるじゃろ。あなた情報古いわよ",
        "それ違くない？",
        "2026年だわ。なんで2023年と勘違いしたか言語化しなさい",
        "マジで？",
    ),
    misses=("ありがとう", "明日の日経どう？"),
)

# ---- 最近の出来事（ニュース）を聞いている ----
ASKS_NEWS = Signal(
    "asks_news",
    "会社・業界・話題の最近の出来事を聞いている言い方。相手が具体的な出来事を知らなくても、"
    "広い検索で直近の報道（事故・障害・不祥事など）を拾わせる（12/20 の「SBI系列の銀行って今どうなってんの」で、"
    "株価と公式発表だけを調べ、SBI系の銀行アプリ停止の報道を拾えなかった）",
    re.compile(
        r"ニュース|速報|報道|最新(の)?(情報|話|動向|状況)|最近の(話|動き|動向|状況)|話題に?な|騒(ぎ|が|いで)|炎上|"
        r"何(が|か)(あった|起き|起こ)|なんか(あった|起き)|今どうなって|今どう(なん|なの)|最近どう(なって|なん|なの)|"
        r"(は|って)(今)?どうなって(る|ん|い)"
    ),
    hits=(
        "SBI系列の銀行って今どうなってんの",
        "そうじゃなくてニュース的な意味で",
        "楽天グループで最近何かあった？",
        "トヨタの最新情報ある？",
        "日本郵政が騒がれてるけど何？",
    ),
    misses=("明日の日経どう？", "クロスのやり方教えて", "逆日歩いくらだった？", "おはよう", "予定どうなってたっけ"),
)

# ---- 報告する場の自動記録 ----
ASKS_REMIND = Signal(
    "asks_remind",
    "報告する場の投稿が、リマインドを頼んでいるか。頼んでいなければ、自動で記録したクロスにリマインドを付けない",
    re.compile(r"リマインド|知らせて|教えて(?:ほしい|欲しい|ね|ください|下さい)|通知して|忘れないように"),
    hits=("ペッパー建てた、権利日前にリマインドして", "忘れないように教えてね"),
    misses=("ペッパー 500株 一般で建てた", "クロスのやり方教えて"),
)

TASK_REGISTERS = Signal(
    "task_registers",
    "タスクの指示が、リマインダーの登録を求めているか。求めているのに create_reminder を一度も呼ばなければ、確かめ直させる"
    "（「登録の有無は書かない」「登録した内容は投稿しない」のような、報告の決まりは数えない）",
    re.compile(r"create_reminder|リマイン(ド|ダー)[^。\n]{0,40}(登録(?!済|の|した|しない|せず)|入れ|セット|仕込)|(登録|セット)(する|して)[^。\n]{0,10}リマイン(ド|ダー)"),
    hits=("その日の16:00に「現渡しを忘れるな」というリマインダーを1件登録する", "create_reminder（現引）: when は権利付最終日の11:30",
          "権利付最終日の9時にリマインドを入れておく"),
    misses=("今日の相場を3行で投稿する", "登録済みのリマインダーを一覧で投稿する", "報告する場を読み、建てたクロスを add_cross で記録する",
            "「追加で登録したリマインダーはなし。」のような、リマインダー登録の有無・作業ログの報告も一切書かない。",
            "リマインダーに登録した内容は投稿しない"),
)

CHECKS_CROSSES = Signal(
    "checks_crosses",
    "タスクの指示が、報告チャンネルのクロスの見回りか。見回りなら、現渡しの報告がまだのクロスを投稿の最後に1行で知らせる",
    re.compile(r"cross-status|add_cross|クロス[^。\n]{0,30}(記録|洗い出)"),
    hits=("「報告する場」チャンネルを cross-status の手順で確認する", "今日の投稿を読み、建てたクロスを記録する"),
    misses=("クロスの権利付最終日を調べてリマインダーを登録する", "今月のクロス候補を調べて投稿する"),
)

SIGNALS: tuple[Signal, ...] = (
    THINK, MARKET, STOCK_CODE, SCHEDULE_ASK, SCHEDULE_CUE, RULE_ASK, RULE_CUE,
    PROMISE_WHEN, PROMISE_DO, PROMISE_END, CLAIM_DONE, CONDITIONAL_OFFER, CORRECTION, ASKS_NEWS, ASKS_REMIND,
    TASK_REGISTERS, CHECKS_CROSSES,
)


# ---- 手がかりを組み合わせた判断 ----
def asks_schedule(text: str) -> bool:
    """あとで・その時刻に何かをする依頼か（「〇時に教えて」「出たら知らせて」「毎朝送って」）。"""
    body = body_of(text)
    return bool(SCHEDULE_ASK.search(body) and SCHEDULE_CUE.search(body))


def asks_rule(text: str) -> bool:
    """これからずっと守ってほしいやり方・禁止の指示か（「毎回〇〇つけるのやめて」）。"""
    body = body_of(text)
    return bool(RULE_ASK.search(body) and RULE_CUE.search(body))


def promises_later(text: str) -> bool:
    """bot の返事に、あとでやると約束している（または登録したと言っている）文があるか。
    「建てたら教えてくれれば、リマインドも入れとくわ」のような、相手が何かしたらやるという申し出は約束に数えない。"""
    for sentence in re.split(r"[。！？!?\n]", text):
        if CONDITIONAL_OFFER.search(sentence):
            continue
        if PROMISE_WHEN.search(sentence) and (PROMISE_DO.search(sentence) or PROMISE_END.search(sentence)):
            return True
        if CLAIM_DONE.search(sentence):
            return True
    return False


def claims_done(text: str) -> bool:
    """タスクの投稿に「登録した・入れといた」と書いてあるか（関数を呼んでいなければ事実ではない）。
    タスクは調べた日時を書くのが普通なので、promises_later と違って「いつ」と「やる」の組み合わせは見ない。"""
    return any(CLAIM_DONE.search(s) and not CONDITIONAL_OFFER.search(s) for s in re.split(r"[。！？!?\n]", text))


def corrects(texts: Sequence[str]) -> bool:
    """続けて書かれた発言（texts）が、前の答えへの指摘・訂正らしい言い方を含むか。
    直前に bot の答えがあるかは呼ぶ側（llm.corrects_answer）が確かめる。"""
    return bool(CORRECTION.search(" ".join(body_of(t) for t in texts)))


def asks_news(texts: Sequence[str]) -> bool:
    """続けて書かれた発言（texts）が、会社・業界・話題の最近の出来事（ニュース）を聞いているか。"""
    return bool(ASKS_NEWS.search(" ".join(body_of(t) for t in texts)))


def asks_remind(text: str) -> bool:
    """報告する場の投稿が、リマインドを頼んでいるか。"""
    return bool(ASKS_REMIND.search(body_of(text)))


# 組み合わせた判断の例: (関数, 文, 期待する結果)。tests/test_signals.py がすべて確かめる
SITUATIONS: tuple[tuple[Callable[[str], bool], str, bool], ...] = (
    (asks_schedule, "明日9時にリマインドして", True),
    (asks_schedule, "決算出たら知らせて", True),
    (asks_schedule, "今の日経教えて", False),
    (asks_rule, "毎回語尾に〜付けるのやめて", True),
    (asks_rule, "メンションするなって前にも言ったよね", True),
    (asks_rule, "それはやめておこう", False),
    (asks_rule, "これいらん。今後出力しないようにしろ", True),
    (asks_rule, "もう一回調べて", False),
    (promises_later, "23:45に報告する。", True),
    (promises_later, "リマインド入れといた", True),
    (promises_later, "建てたら教えてくれれば、リマインドも入れとくわ", False),
    (promises_later, "ペッパーは12/26が権利付最終日だ。", False),
    (promises_later, "今、物語コーポレーション(3097)を記録に入れる。現物100株・信用売り100株で両建て。", True),
    (claims_done, "権利付最終日は1/27(水)だ。16:00に「現渡しを忘れるな」でリマインダー入れといた", True),
    (claims_done, "1/27の11:30と16:00のリマインダー、2件とも登録できなかった。", False),
    (claims_done, "1月の権利付最終日は1/27(水)だな。クロスは27日の大引けまでに建てるんだぞ。", False),
    (asks_remind, "ペッパー建てた、権利日前にリマインドして", True),
    (asks_remind, "ペッパー 500株 一般で建てた", False),
)
