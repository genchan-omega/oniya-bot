"""DeepSeek に渡す関数（ツール）の定義と、その実行処理。

DeepSeek は「どの関数をどの引数で呼ぶか」を返すだけで、実際の処理はこのファイルの bot 側で行う。
Web 検索・URL 読み取りは、DeepSeek の Search API / Fetch API を bot から呼ぶ。
（DeepSeek のサーバー側 Web 検索は、自作の関数と同時に使うと thinking モードが必須になるため使わない）
"""

from __future__ import annotations

import json
import logging
import re
import unicodedata
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from typing import TYPE_CHECKING, Any, Protocol

import aiohttp

import mentions
import skills
from market import ALERT_TAGS, MarketData, normalize_code
from market_calendar import month_end, month_end_schedule, rights_schedule
from quotes import Quotes
import when as when_check
from store import LoggedMessage, Rule, Store

if TYPE_CHECKING:
    from llm import DeepSeek

log = logging.getLogger("oniya-bot.tools")

SEARCH_URL = "https://api.deepseek.com/v1/tools/search"
FETCH_URL = "https://api.deepseek.com/v1/tools/fetch"
FETCH_MAX_CHARS = 12000  # 読み取ったページのうち、モデルに渡す最大文字数
RESULT_MAX_CHARS = 16000  # 関数の結果としてモデルに渡す最大文字数（会話の長さが破綻しないように）
BENEFIT_REMIND_DAYS = (14, 3)  # 優待の有効期限の何日前にリマインドするか
BENEFIT_REMIND_HOUR = 9
CROSS_REMIND_HOUR = 8  # 権利付最終日・権利落ち日のリマインドの時刻（寄り付き前）
CROSS_OVERDUE_DAYS = 60  # 権利落ち日をこの日数以内に過ぎたクロスを open で記録したら、次の朝に一度だけ現渡しを確かめる
CROSS_ASK_FROM_HOUR = 16  # 権利付最終日に「現渡しの報告がまだ」と知らせ始める時刻（現渡しを出せるのは16:00を過ぎてから）
# 「気にかけること」の声かけ（後から bot が本人に「どうだった？」と聞く）を使うか。2026-12-21 に持ち主の判断で止めた
# （リマインダーの文の「25日」を数えずに「明日の判定」と書くなど、確かめずに書く一言が誤りのもとになったため）。
# False の間は、関数の一覧から声かけの関数と follow_up を外し、自動の登録・送信・/checkin も行わない
FOLLOWUPS_ENABLED = False
FOLLOWUP_TOOL_NAMES = {"add_followup", "list_followups", "cancel_followup", "set_followups_for_me"}
FOLLOWUP_AFTER_REMINDER_MIN = 180  # リマインダーを送ってから「ちゃんとやったか」を聞くまでの分数
FOLLOWUP_AFTER_EVENT_MIN = 120  # 終了時刻のない予定で、開始から「どうだった」を聞くまでの分数
NOTE_MAX_CHARS = 400  # 人物ノートの最大文字数
TASK_MAX_REGISTRATIONS = 5  # タスクの1回の実行で登録できるリマインダー・声かけの数
# タスク（その時刻に DeepSeek が動く予定）の実行中に使える関数。確認なしにやると困るもの（取り消し、記憶や設定の
# 書き換え）と、さらにタスクを登録するもの（登録が止まらなくなるため）は渡さない
TASK_TOOL_NAMES = {
    "web_search", "read_url", "search_messages", "list_reminders", "list_events",
    "create_reminder", "add_followup",
    # 株のデータは読むだけなので、予定の実行中（ブリーフィングなど）にも使える
    "get_stock_quote", "get_market_overview",
    "get_stock_info", "get_gyakuhibu_history", "estimate_gyakuhibu", "get_rights_calendar",
    "list_disclosures", "read_disclosure", "list_watchlist", "list_benefits", "list_crosses", "query_db",
    # 報告チャンネルの見回り（cross-status）で、建てたクロスを記録し、現渡しの報告があれば閉じる。2026-12-21 に、
    # 楽天(4755)のクロスを見つけても「記録する手段がない」と記録できなかったため加えた。読み間違いは人が投稿を見て
    # 会話で直す前提なので、記録・変更したものは必ず投稿に書く（ToolContext.cross_changes と add_missing_changes）。
    # タスクの中では、頼まれていないリマインドは入れない
    "add_cross", "update_cross",
}
TASK_REGISTER_TOOLS = {"create_reminder", "add_followup"}
# 書き込む関数。成功したら ToolContext.recorded を立てる（「保存した・記録した」と書いても事実なので、約束の見落としとは扱わない）
RECORD_TOOLS = {
    "set_reply_style", "save_skill", "delete_skill", "remember", "forget", "update_person_note", "cancel_reminder",
    "delete_event", "add_benefit", "update_benefit", "add_cross", "update_cross", "watch_stock", "unwatch_stock",
    "add_followup", "cancel_followup", "set_followups_for_me", "update_reminder", "note_code_fix",
}
TASK_TOOL_NAMES |= {"list_channels", "read_channel", "find_message_link", "analyze_channel", "read_skill"}
READ_CHANNEL_MAX = 300  # read_channel で一度に読む最大の発言数
# 他のチャンネルの1発言として渡す最大文字数（画像の書き起こしを含む）。以前は read_channel で700字に切っていて、
# 注文一覧のスクショの書き起こしが途中で「…」になり、写っている注文を「写っていない」と答えた（2026-12-16）
MESSAGE_MAX_CHARS = 4000
READ_CHANNEL_TEXT_BUDGET = 14000  # read_channel で返す発言の合計の目安（RESULT_MAX_CHARS に収まるように）
READ_CHANNEL_MIN_CHARS = 700  # 発言が多くても、1発言にこれだけは渡す
CLIPPED_NOTE = "…（長いのでここから先を省いた。keyword や limit で絞って読み直せば全部読める）"
ANALYZE_DEFAULT_MESSAGES = 3000  # analyze_channel で読む発言数の既定（新しい方から）
ANALYZE_MAX_MESSAGES = 10000
READ_IMAGE_BUDGET = 60  # read_channel の1回で新しく読む画像付きの発言の数
ANALYZE_IMAGE_BUDGET = 150  # analyze_channel の1回で新しく読む画像付きの発言の数（読んだ画像は保存され、次からは読み直さない）


class ChannelSource(Protocol):
    """Discord のチャンネルを読む口（main.py が discord.py で実装する）。"""

    async def readable_channels(self, guild_id: int, user_id: int) -> list[dict[str, Any]]:
        """bot が読めて、user_id の人も読めるチャンネル。{"id", "name", "category", "type"} の一覧。"""
        ...

    async def history(
        self, channel_id: int, *, after: int | None, limit: int, image_budget: int = 0,
    ) -> tuple[list[LoggedMessage], dict[str, int]]:
        """チャンネルの発言を、新しい方から limit 件まで（after は UNIX 時間）、古い順に並べて返す。

        画像付きの発言は、書き起こしを本文に「[画像の内容]」として足す。まだ読んでいない画像は、新しい方から
        image_budget 件まで読む。2つ目の戻り値は画像の件数（画像付きの発言・読み取り済み・今回読んだ・未読）。
        """
        ...


SKILL_FORMAT_NOTE = (
    "手順に答え方の書式があれば、返事はその書式で決められた行だけにする。書式の行の中で言ったこと（⚠️ の理由など）を、"
    "書式の前後でもう一度説明しない。書式にない補足・注意・感想の段落を足さない。"
)


@dataclass
class ToolContext:
    guild_id: int
    channel_id: int
    user_id: int
    user_name: str
    # 渡した会話に出てくる人（bot を除く）の表示名と ID。「誰について」の名前を ID に直すのに使う
    participants: dict[str, int] = field(default_factory=dict)
    in_task: bool = False  # タスクの実行中か（使える関数と登録できる数を制限する）
    registered: int = 0  # この実行で登録したリマインダー・声かけの数
    # この返事で登録できた予定（リマインダー・定期投稿・タスク・予定）。返事の最後に書き添え、
    # 「あとでやる」と言いながら登録していない返事を見つけるのにも使う
    scheduled: list[str] = field(default_factory=list)
    # 何かを保存・記録・取り消しした（RECORD_TOOLS が成功した）。「これからは〜にする」「記録した」はこれで守られるので、
    # 予定の登録がなくても約束の見落としとは扱わない
    recorded: bool = False
    # read_channel / analyze_channel などで読んだ発言の書き手（本人と bot を除く）。
    # 読んだ人の分の記録で about を書き忘れると話している本人の記録になってしまうので、そのときは止める
    read_authors: set[str] = field(default_factory=set)
    # この実行で記録・変更した優待クロス。タスクの投稿に書き漏れていたら、書き足す
    cross_changes: list["CrossChange"] = field(default_factory=list)


@dataclass(frozen=True)
class CrossChange:
    user: str
    code: str
    company: str
    line: str  # 投稿に書くときの1行（「✅ 銘柄(コード) 株数・一般」）


def _fn(name: str, description: str, properties: dict[str, Any], required: list[str]) -> dict[str, Any]:
    return {
        "type": "function",
        "function": {
            "name": name,
            "description": description,
            "parameters": {"type": "object", "properties": properties, "required": required},
        },
    }


DATETIME_DESC = "日時。'YYYY-MM-DDTHH:MM' の形式（bot の設定のタイムゾーンとして扱う）"
DATE_BASIS = {
    "type": "string",
    "description": "日時の根拠になった言葉。相手が言った言葉をそのまま写す（「月曜の夜 23:45」「明日の朝8時」「23:30の15分後」「12/7(月) 9:00」）。"
    "自分で決めた日時なら、その理由を曜日つきで書く（「月曜(12/7)の米株の寄り23:30の15分後」）。bot がこの言葉から暦で日付を計算し、"
    "日時と食い違えばエラーにする",
}

TOOL_DEFS: list[dict[str, Any]] = [
    _fn(
        "web_search",
        "Webを検索する。最新の情報、ニュース、価格、日付、固有名詞、数値、事実関係を確かめるときに使う。",
        {
            "query": {"type": "string", "description": "検索語（128文字以内）。site: や \"\" も使える"},
            "count": {"type": "integer", "description": "取得件数（1〜10、既定5）"},
        },
        ["query"],
    ),
    _fn(
        "read_url",
        "指定したURLのページを読み、本文をMarkdownで受け取る。",
        {"url": {"type": "string"}},
        ["url"],
    ),
    _fn(
        "create_reminder",
        "指定した日時に1回だけ、このチャンネルでリマインドを送る。",
        {
            "when": {"type": "string", "description": DATETIME_DESC},
            "date_basis": DATE_BASIS,
            "text": {"type": "string", "description": "リマインドの内容"},
            "mention_user": {"type": "boolean", "description": "依頼した人にメンションするか（既定 true）"},
            "follow_up": {
                "type": "boolean",
                "description": "リマインドの数時間後に、ちゃんとやったかを依頼した人に聞くか。"
                "やるべきこと（提出、支払い、連絡など）なら true、単なるお知らせなら false（既定 true）",
            },
        },
        ["when", "date_basis", "text"],
    ),
    _fn(
        "create_recurring_post",
        "決まった周期で、このチャンネルにメッセージを繰り返し投稿する（定期投稿・繰り返しのリマインダー）。",
        {
            "text": {"type": "string", "description": "投稿する内容"},
            "freq": {"type": "string", "enum": ["daily", "weekly", "monthly"]},
            "time": {"type": "string", "description": "投稿する時刻 'HH:MM'"},
            "weekdays": {
                "type": "array", "items": {"type": "integer"},
                "description": "freq が weekly のときの曜日。0=月曜, 1=火曜, ..., 6=日曜",
            },
            "day_of_month": {"type": "integer", "description": "freq が monthly のときの日（1〜31）"},
            "mention_user": {"type": "boolean", "description": "依頼した人にメンションするか（既定 false）"},
            "allow_duplicate": {"type": "boolean", "description": "同じ時刻に繰り返す予定がすでにあっても、別の内容として両方残すとき true（置き換えるなら先に取り消す）"},
        },
        ["text", "freq", "time"],
    ),
    _fn(
        "schedule_task",
        "指定した時刻に、あなた自身が関数（Web 検索、ページの読み取り、リマインダー・声かけの登録）を使って動く予定を登録する。"
        "「明日の朝に〇〇を調べて教えて」「毎月1日に〇〇の日程を調べて、その日にリマインドして」のように、"
        "その時刻に調べる・判断する必要がある依頼に使う。決まった文章を投稿するだけなら create_reminder か "
        "create_recurring_post を使う。1回だけなら when と date_basis を、繰り返すなら freq と time を指定する。",
        {
            "instruction": {
                "type": "string",
                "description": "その時刻に実行することの指示。後で読んで分かるよう、調べる対象、使うサイト、"
                "結果をどうするか（答えを投稿する、何日の何時にリマインダーを登録する等）を具体的に書く。"
                "登録だけの予定は、うまくいけば何も投稿されない。「登録したら報告する」とは、頼まれたときだけ書く。"
                "メンションは bot が付けるので、誰にメンションするかは書かない",
            },
            "when": {"type": "string", "description": "1回だけ実行する日時。" + DATETIME_DESC},
            "date_basis": DATE_BASIS,
            "freq": {"type": "string", "enum": ["daily", "weekly", "monthly"], "description": "繰り返すときの周期"},
            "time": {"type": "string", "description": "繰り返すときの時刻 'HH:MM'"},
            "weekdays": {
                "type": "array", "items": {"type": "integer"},
                "description": "freq が weekly のときの曜日。0=月曜, 1=火曜, ..., 6=日曜",
            },
            "day_of_month": {"type": "integer", "description": "freq が monthly のときの日（1〜31）"},
            "mention_user": {"type": "boolean", "description": "結果を投稿するとき依頼した人にメンションするか（既定 true）"},
            "allow_duplicate": {"type": "boolean", "description": "同じ時刻に繰り返す予定がすでにあっても、別の内容として両方残すとき true（置き換えるなら先に取り消す）"},
        },
        ["instruction"],
    ),
    _fn(
        "search_messages",
        "このサーバーの過去の発言を検索する。渡された会話より前の話を持ち出されたときに使う。"
        "キーワードを全て含む発言を新しい順に返す。",
        {
            "keywords": {"type": "array", "items": {"type": "string"}, "description": "検索する語（1〜5個）"},
            "days": {"type": "integer", "description": "何日前までさかのぼるか（既定 90）"},
        },
        ["keywords"],
    ),
    # ---- チャンネル ----
    _fn(
        "list_channels",
        "このサーバーで、bot と話している本人の両方が読めるチャンネルの一覧を取得する（記録している発言の数と、最後の発言の日時つき）。"
        "「○○チャンネルでは」と言われて、どのチャンネルか確かめるときに使う。",
        {},
        [],
    ),
    _fn(
        "read_channel",
        "指定したチャンネルの発言を Discord から読む（古い順）。最近のやり取りを確かめるときに使う。"
        f"一度に読めるのは {READ_CHANNEL_MAX} 件まで。それより多くを読んでまとめる・洗い出すときは analyze_channel を使う。",
        {
            "channel": {"type": "string", "description": "チャンネル名、#名前、またはチャンネルの ID。省略すると今のチャンネル"},
            "days": {"type": "integer", "description": "何日前からの発言を読むか。省略すると期間を区切らない"},
            "limit": {"type": "integer", "description": f"読む発言の数（新しい方から。既定100、最大{READ_CHANNEL_MAX}）"},
            "keyword": {"type": "string", "description": "この語を含む発言だけにする"},
            "read_images": {"type": "boolean", "description": "添付画像（スクショなど）も読むか（既定 true）。まだ読んでいない画像は1回あたり一定数まで読み、読んだ画像は保存される"},
        },
        [],
    ),
    _fn(
        "find_message_link",
        "発言のメッセージリンク（その発言へ飛べる URL）を探す。メッセージリンクを頼まれたときだけ使う。"
        "キーワードを全て含む発言を新しい順に、日時・発言者・本文の頭・リンクつきで返す（画像の書き起こしも探す）。",
        {
            "keywords": {"type": "array", "items": {"type": "string"}, "description": "発言に含まれる語（1〜5個）"},
            "channel": {"type": "string", "description": "チャンネル名、#名前、またはチャンネルの ID。省略するとサーバー全体の記録から探す"},
            "author": {"type": "string", "description": "発言者の表示名（の一部）で絞るとき"},
            "days": {"type": "integer", "description": "何日前までさかのぼるか（既定 90）"},
        },
        ["keywords"],
    ),
    _fn(
        "analyze_channel",
        "チャンネルのやり取りを大量に（既定で新しい方から3000件、最大10000件）読み、指示に合う内容を抜き出してまとめる。"
        "「このチャンネルのやり取りを全部見て〜を洗い出して」「この1年で話題になった〜をまとめて」のように、"
        "read_channel では読みきれない量を扱うときに使う。中では発言を区切って別の AI に読ませ、結果をまとめて返す（時間がかかる）。"
        "結果には誰がいつ言ったかが付く。抜き出した内容は発言者の意見であり、事実の確認は別の関数で行う。"
        f"添付画像（スクショ）も書き起こして読む。まだ読んでいない画像は1回あたり{ANALYZE_IMAGE_BUDGET}件まで読み、"
        "結果の「画像」の「未読」が0でなければ、同じ引数でもう一度呼ぶと続きの画像を読める（読んだ画像は保存されるので速くなる）。",
        {
            "channel": {"type": "string", "description": "チャンネル名、#名前、またはチャンネルの ID。省略すると今のチャンネル"},
            "instruction": {"type": "string", "description": "何を抜き出すか。具体的に書く（例: 優待クロスの話に出た銘柄を、銘柄名・コード・誰が・何と言ったか・日付つきで全て抜き出す）"},
            "days": {"type": "integer", "description": "何日前からを読むか。省略すると期間を区切らない（「全て」ならこれ）"},
            "max_messages": {"type": "integer", "description": f"読む発言の最大数（新しい方から。既定{ANALYZE_DEFAULT_MESSAGES}、最大{ANALYZE_MAX_MESSAGES}）"},
            "read_images": {"type": "boolean", "description": "添付画像（スクショなど）も読むか（既定 true）。まだ読んでいない画像は1回あたり一定数まで読み、読んだ画像は保存される"},
        },
        ["instruction"],
    ),
    # ---- スキル ----
    _fn(
        "read_skill",
        "スキル（決まった作業の手順書）の本文を読む。システムの指示の「スキル」に並んでいる作業を頼まれたら、まずこれで手順を読んでから、その手順に従う。",
        {"name": {"type": "string", "description": "スキルの名前"}},
        ["name"],
    ),
    _fn(
        "save_skill",
        "スキル（作業の手順書）を作る・書き直す。「〇〇するときはこうして」「このやり方をスキルにして」「次からは〇〇のサイトを見て」"
        "のように、作業のやり方を決められたら使う。以後、その作業を頼まれると read_skill で読んで従う。"
        "既存のスキルを直すときは read_skill で今の手順を読み、残す部分も含めた全文を渡す。",
        {
            "name": {"type": "string", "description": "英小文字・数字・ハイフンの名前（例: stock-price）。既存の名前なら上書き"},
            "description": {"type": "string", "description": "何のスキルか（1行）"},
            "when": {"type": "string", "description": "使う場面の例（「株価を聞かれたとき」など）"},
            "body": {"type": "string", "description": "手順の本文（Markdown、4000字以内）。どの関数・サイトをどの順で使い、どう答えるかを具体的に"},
            "always": {"type": "boolean", "description": "true なら毎回の指示に本文を入れる（短い決まりごとだけ。800字以内）。既定は false"},
        },
        ["name", "description", "body"],
    ),
    _fn(
        "delete_skill",
        "save_skill で作ったスキルを消す（最初から入っているスキルは消せない）。",
        {"name": {"type": "string"}},
        ["name"],
    ),
    _fn(
        "list_reminders",
        "このサーバーのリマインダー・定期投稿・タスク（schedule_task）の一覧を取得する。「あれ動いた？」「なんで来なかった？」"
        "「いつ登録した？」と聞かれたら finished_days を付けて、実行済み・取り消し済みのものと、実行した時刻・結果（last_run・last_result）を確かめる。",
        {"finished_days": {"type": "integer", "description": "この日数以内に実行済み・取り消し・登録したものも含める（省略すると有効なものだけ）"}},
        [],
    ),
    _fn(
        "cancel_reminder",
        "リマインダーまたは定期投稿を取り消す。id は list_reminders で確認する。",
        {"id": {"type": "integer"}},
        ["id"],
    ),
    _fn(
        "update_reminder",
        "登録済みのリマインダー・定期投稿・タスクの中身や設定を変える（取り消して登録し直さずに済む）。"
        "変えたい項目だけを渡す。id は list_reminders で確認する。"
        "「メンションしないで」「もっと短く」「時刻を17時に」「平日だけに」「このチャンネルに送って」のような、登録済みの予定についての指示で使う。",
        {
            "id": {"type": "integer"},
            "text": {"type": "string", "description": "新しい本文（投稿なら投稿する文、タスクなら実行する指示の全文）。変えた部分だけでなく全文を渡す"},
            "mention_user": {"type": "boolean", "description": "投稿するとき、登録した人にメンションするか"},
            "freq": {"type": "string", "enum": ["daily", "weekly", "monthly"], "description": "繰り返しの周期を変えるとき（time と一緒に渡す）"},
            "time": {"type": "string", "description": "繰り返す時刻を変えるとき 'HH:MM'"},
            "weekdays": {"type": "array", "items": {"type": "integer"}, "description": "freq が weekly のときの曜日。0=月曜〜6=日曜"},
            "day_of_month": {"type": "integer", "description": "freq が monthly のときの日（1〜31）"},
            "when": {"type": "string", "description": "1回だけの予定の日時を変えるとき。" + DATETIME_DESC},
            "date_basis": DATE_BASIS,
            "channel": {"type": "string", "description": "送り先のチャンネルを変えるとき（チャンネル名、#名前、または ID）"},
        },
        ["id"],
    ),
    _fn(
        "add_event",
        "サーバーの予定を登録する。",
        {
            "title": {"type": "string"},
            "start": {"type": "string", "description": "開始日時。" + DATETIME_DESC},
            "date_basis": DATE_BASIS,
            "end": {"type": "string", "description": "終了日時（任意）。" + DATETIME_DESC},
            "location": {"type": "string"},
            "notes": {"type": "string"},
            "notify_before_min": {
                "type": "integer",
                "description": "開始の何分前にこのチャンネルで知らせるか。知らせない場合は指定しない",
            },
            "follow_up": {
                "type": "boolean",
                "description": "予定が終わった後に、登録した人にどうだったかを聞くか（既定 true）",
            },
        },
        ["title", "start", "date_basis"],
    ),
    _fn(
        "list_events",
        "指定した期間に始まるサーバーの予定を取得する。",
        {
            "from": {"type": "string", "description": "期間の開始。" + DATETIME_DESC},
            "to": {"type": "string", "description": "期間の終了。" + DATETIME_DESC},
        },
        ["from", "to"],
    ),
    _fn("delete_event", "予定を削除する。id は list_events で確認する。", {"id": {"type": "integer"}}, ["id"]),
    _fn(
        "add_followup",
        "あとで本人に様子を聞くこと（気にかけること）を登録する。会話の中で、日時の見当がつく予定・締め切り・"
        "宣言（「金曜に面接」「明日レポート出す」「来週から筋トレする」）が出たときに使う。"
        "登録した時刻に、あなたが本人に「どうだった？」「ちゃんとやったか？」と声をかける。"
        "体調・病気・家族・恋愛・お金の悩みなど立ち入った話題や、冗談・仮定の話では登録しない。"
        "登録したことは返信に書かない。",
        {
            "topic": {"type": "string", "description": "何について聞くか。日付を入れる（例: 11/27(金)の面接、11/30締め切りのレポート提出）"},
            "when": {
                "type": "string",
                "description": "声をかける日時。その予定が終わった頃にする（例: 面接が午後なら同じ日の20:00、"
                "締め切りならその少し後）。" + DATETIME_DESC,
            },
            "about": {"type": "string", "description": "誰に聞くか（会話に出てくる表示名）。省略すると発言した本人"},
            "context": {"type": "string", "description": "きっかけになった発言の要点（1文）"},
        },
        ["topic", "when"],
    ),
    _fn("list_followups", "このサーバーで登録されている「気にかけること」の一覧を取得する。", {}, []),
    _fn(
        "cancel_followup",
        "「気にかけること」を取り消す。予定がなくなった、もう終わって報告を受けた、と分かったときに使う。"
        "id は list_followups で確認する。",
        {"id": {"type": "integer"}},
        ["id"],
    ),
    _fn(
        "set_followups_for_me",
        "発言した本人が、あなたからの声かけ（「どうだった？」など）を受けるかを設定する。"
        "「そういうのいらない」「聞かないで」と言われたら false、「また聞いて」と言われたら true にする。",
        {"enabled": {"type": "boolean"}},
        ["enabled"],
    ),
    _fn(
        "update_person_note",
        "人物ノート（1人につき1枚のメモ）を書き直す。人についての情報（呼び方、所属、好み、取り組み中のこと、"
        "最近の出来事）を覚えてと頼まれたとき、または今後も役に立つ情報が出たときに使う。"
        "今のノートの内容に新しい情報を合わせ、古くなった情報は消して、全文を渡す。"
        "会話にはっきり書かれていることだけを書き、発言から推測したことは書かない。"
        "本人が自分のノートを消してと言った場合は空文字を渡す。",
        {
            "about": {"type": "string", "description": "誰のノートか（会話に出てくる表示名）。省略すると発言した本人"},
            "note": {"type": "string", "description": f"ノートの全文（{NOTE_MAX_CHARS}字以内、箇条書き）"},
        },
        ["note"],
    ),
    _fn(
        "remember",
        "後の会話でも使う、サーバー全体に関わる情報を長期の記憶に保存する（決まったこと、内輪のルール、恒例の行事など）。"
        "特定の人についての情報は update_person_note を使う。「あなたには変えられないこと」に当たる頼みは、保存しても守れないので "
        "note_code_fix を使う。",
        {
            "content": {"type": "string", "description": "保存する内容（1〜2文）。決まりなら、どんな場面で・何を書く／書かないかが後で読んで分かるように書く"},
            "replaces": {
                "type": "array", "items": {"type": "integer"},
                "description": "この内容で置き換える、前の記憶の id（直す・言い換える・食い違う・同じ件のもの）。保存すると、それらは消える",
            },
        },
        ["content"],
    ),
    _fn(
        "forget",
        "長期の記憶から1件削除する。id はシステムの指示にある記憶の一覧で確認する。",
        {"id": {"type": "integer"}},
        ["id"],
    ),
    _fn(
        "note_code_fix",
        "頼まれたことが、あなたには変えられないこと（プログラムの修正が必要なこと）だったときに、開発する人への依頼として記録する。"
        "記録しても直るわけではない。返事には、自分では変えられず、コードの修正がいることを正直に書く。",
        {
            "request": {"type": "string", "description": "頼まれたこと。どの発言・表示を、どうしてほしいか"},
            "reason": {"type": "string", "description": "なぜ自分では変えられないか"},
        },
        ["request", "reason"],
    ),
    _fn(
        "set_reply_style",
        "このサーバーでの返信の口調・形式の指定を保存する（以後の全ての返信に適用される）。"
        "返信の仕方を変えてと頼まれたときに使う。既存の指定に追記する場合は、既存の内容も含めた全文を渡す。"
        "空文字を渡すと指定を消す。",
        {"style": {"type": "string"}},
        ["style"],
    ),
    # ---- 取得した優待 ----
    _fn(
        "add_benefit",
        "取得した株主優待（優待券・優待品・ポイントなど）を登録する。有効期限があれば、期限の14日前と3日前にリマインドする。"
        "「報告する場」チャンネルの投稿は bot が自動で登録するので、それ以外の場所で「○○の優待が届いた」と言われたときに使う。",
        {
            "company": {"type": "string", "description": "会社名"},
            "content": {"type": "string", "description": "優待の中身（例: 食事券）"},
            "code": {"type": "string", "description": "銘柄コード（4桁）。分からなければ省略する"},
            "quantity": {"type": "string", "description": "枚数や金額（例: 500円×4枚）"},
            "expires_on": {"type": "string", "description": "有効期限（YYYY-MM-DD）。分からなければ省略する"},
            "about": {"type": "string", "description": "誰の優待か（表示名）。省略すると話している本人（他のチャンネルを読んだ後は省略できない）"},
            "note": {"type": "string"},
        },
        ["company", "content"],
    ),
    _fn(
        "list_benefits",
        "登録されている取得済みの優待を、有効期限が近い順に取得する。",
        {
            "about": {"type": "string", "description": "誰の優待か（表示名）。「全員」なら all。省略すると話している本人"},
            "status": {"type": "string", "enum": ["active", "used", "cancelled", "all"], "description": "既定は active（未使用）"},
            "within_days": {"type": "integer", "description": "有効期限がこの日数以内のものだけにする"},
        },
        [],
    ),
    _fn(
        "update_benefit",
        "登録した優待を直す、または使った・取り消したことを記録する。使った・取り消した場合は期限前のリマインドも止める。"
        "id は list_benefits で確認する。",
        {
            "id": {"type": "integer"},
            "status": {"type": "string", "enum": ["active", "used", "cancelled"], "description": "used: 使い切った, cancelled: 登録の誤り"},
            "company": {"type": "string"}, "content": {"type": "string"}, "code": {"type": "string"},
            "quantity": {"type": "string"},
            "expires_on": {"type": "string", "description": "有効期限（YYYY-MM-DD）。期限なしにするなら空文字"},
            "note": {"type": "string"},
        },
        ["id"],
    ),
    # ---- 優待クロス ----
    _fn(
        "add_cross",
        "優待クロス（現物買い＋信用売り）を記録する。「○○をクロスした」「○○を200株クロスする予定」と言われたら、"
        "誰が・どの銘柄を・いつの権利で・何株・どの証券会社でかを記録する。権利付最終日と権利落ち日は自動で計算し、"
        "予定（planned）なら権利付最終日の朝に、予定・建てた（open）なら権利落ち日の朝に現渡しのリマインドを送る。"
        "1回の発言に複数の銘柄があれば、銘柄ごとに呼ぶ。同じ人・銘柄・権利日・証券会社のクロスがすでにあれば、新しく作らずに言われた内容で更新する（証券会社が違えば別の記録になる）。",
        {
            "code": {"type": "string", "description": "銘柄コード（4桁）"},
            "month": {"type": "integer", "description": "権利月（1〜12）。省略すると invest-jp.net の優待権利日から次に来る月"},
            "year": {"type": "integer", "description": "権利月の年。省略すると次に来るその月"},
            "record_date": {"type": "string", "description": "権利確定日（YYYY-MM-DD）。月末以外（20日など）のときだけ指定する"},
            "shares": {"type": "integer", "description": "株数"},
            "broker": {"type": "string", "description": "証券会社（例: SBI、楽天、松井、auカブコム、GMO）"},
            "short_type": {"type": "string", "enum": ["一般", "制度", "不明"], "description": "売りの種類"},
            "status": {"type": "string", "enum": ["planned", "open", "closed"],
                       "description": "planned: これから建てる予定 / open: もう建てた（既定） / closed: 現渡しまで済んだ（記録だけ）"},
            "on_date": {"type": "string", "description": "約定日・現渡しの日（YYYY-MM-DD）。スクショや過去の投稿から記録するときに渡すと、権利月をその日を基準に決める（open・planned はその日以降で最初の権利日、closed はその日より前の直近の権利日）"},
            "about": {"type": "string", "description": "誰のクロスか（表示名）。省略すると話している本人（他のチャンネルを読んだ後は省略できない）"},
            "note": {"type": "string", "description": "取得単価・手数料・貸株料など、ほかに言われたこと"},
            "remind": {"type": "boolean", "description": "権利付最終日・現渡しのリマインドを入れるか（既定 true）。リマインドを頼まれていないときに入れない決まりなら false"},
        },
        ["code"],
    ),
    _fn(
        "list_crosses",
        "記録されている優待クロスを、権利確定日が近い順に取得する。「誰が何をクロスしてる？」「今月のクロス」などに使う。",
        {
            "about": {"type": "string", "description": "誰のクロスか（表示名）。「全員」なら all。省略すると話している本人"},
            "code": {"type": "string", "description": "銘柄コード（4桁）"},
            "status": {"type": "string", "enum": ["current", "planned", "open", "closed", "cancelled", "all"],
                       "description": "current（既定）: 予定と建てたもの"},
            "month": {"type": "integer", "description": "権利月（1〜12）で絞る"},
            "year": {"type": "integer"},
        },
        [],
    ),
    _fn(
        "update_cross",
        "記録した優待クロスを直す、または「現渡しした」「やめた」を記録する。id は list_crosses で確認する。"
        "closed・cancelled にすると、残っているリマインドも止める。"
        "一部だけ現渡ししたときは、closed と一緒に shares にその株数を渡す（記録を現渡し済みと残りに分ける）。",
        {
            "id": {"type": "integer"},
            "status": {"type": "string", "enum": ["planned", "open", "closed", "cancelled"],
                       "description": "open: 建てた, closed: 現渡しした, cancelled: やめた・登録の誤り"},
            "shares": {"type": "integer", "description": "株数。closed と一緒に渡すと、現渡しした株数"},
            "broker": {"type": "string"},
            "on_date": {"type": "string", "description": "現渡しした日（YYYY-MM-DD）。省略すると今日"},
            "short_type": {"type": "string", "enum": ["一般", "制度", "不明"]},
            "record_date": {"type": "string", "description": "権利確定日（YYYY-MM-DD）。直すと権利付最終日なども計算し直す"},
            "note": {"type": "string"},
            "remind": {"type": "boolean", "description": "状態・権利日を変えたときにリマインドを入れ直すか（既定 true）"},
        },
        ["id"],
    ),
    # ---- 株のデータ ----
    _fn(
        "get_stock_quote",
        "銘柄の今の株価を Yahoo!ファイナンスから取得する（現在値・前日比・始値・高値・安値・出来高・売買代金・PER・PBR・"
        "配当利回り・信用買残／売残／倍率・年初来高値／安値・夜間PTS・直近10営業日の終値）。株価・値動き・相場観を話すときは、"
        "Web 検索の古い記事より先にこれで今の値を確かめる。会社名しか分からなければ name で探せる。米国株はティッカー（NVDA など）。",
        {
            "code": {"type": "string", "description": "銘柄コード（7203、285A）または米国株のティッカー"},
            "name": {"type": "string", "description": "コードが分からないときの会社名（例: キオクシア）"},
        },
        [],
    ),
    _fn(
        "get_market_overview",
        "今の市況を Yahoo!ファイナンスから取得する（日経平均・日経225先物・TOPIX連動ETF・ドル円・NYダウ・S&P500・"
        "ナスダック・SOX指数・VIX・米10年金利の現在値・前日比・5営業日前比）。相場全体の話をするときに使う。",
        {},
        [],
    ),
    _fn(
        "get_stock_info",
        "銘柄の基本情報を invest-jp.net から取得する（信用区分、売買単位、優待の中身と権利日、配当、直近の逆日歩、"
        "株式分割、直近の適時開示）。銘柄や優待について答えるときは、Web 検索より先にこれを使う。",
        {"code": {"type": "string", "description": "銘柄コード（4桁）"}},
        ["code"],
    ),
    _fn(
        "get_gyakuhibu_history",
        "銘柄の、過去の権利付最終日ごとの逆日歩・最高料率・日数・終値・権利落ちの値幅・配当を invest-jp.net から取得する。"
        "逆日歩と最高料率は1株1日あたりの円。",
        {
            "code": {"type": "string", "description": "銘柄コード（4桁）"},
            "month": {"type": "integer", "description": "権利月（1〜12）。省略すると全ての月"},
        },
        ["code"],
    ),
    _fn(
        "estimate_gyakuhibu",
        "権利付最終日に制度信用で売建（クロス取引）した場合の逆日歩の見込みを計算する。日数は暦から計算し、"
        "過去の実績（invest-jp.net）から「過去並み」と「最高料率に張り付いた場合」の金額を出す。逆日歩の見込みは自分で計算せず必ずこれを使う。",
        {
            "code": {"type": "string", "description": "銘柄コード（4桁）"},
            "shares": {"type": "integer", "description": "株数。省略すると売買単位（たいてい100株）"},
            "month": {"type": "integer", "description": "権利月（1〜12）。省略すると次に来る優待の権利月"},
            "year": {"type": "integer", "description": "年。省略すると次に来るその月の年"},
        },
        ["code"],
    ),
    _fn(
        "get_rights_calendar",
        "月末が権利確定日の場合の、権利付最終日・権利落ち日・逆日歩の日数を東証の営業日カレンダーで計算する。"
        "権利付最終日などの日付は自分で数えず必ずこれを使う。",
        {
            "year": {"type": "integer"},
            "month": {"type": "integer", "description": "1〜12。省略すると今月から3か月分"},
        },
        [],
    ),
    _fn(
        "list_disclosures",
        "TDnet の適時開示（bot が10分ごとに取り込んだもの）を新しい順に取得する。株のブリーフィングや、"
        "銘柄に最近何があったかを調べるときは Web 検索より先にこれを使う。",
        {
            "code": {"type": "string", "description": "銘柄コード（4桁）"},
            "days": {"type": "integer", "description": "何日前までさかのぼるか（既定は1）"},
            "tag": {"type": "string", "enum": ["優待", "優待廃止", "分割・併合", "配当", "業績修正", "決算", "上場廃止・TOB", "自社株買い", "権利"]},
            "keyword": {"type": "string", "description": "題名・会社名に含まれる語"},
            "limit": {"type": "integer", "description": "最大件数（既定30、最大100）"},
        },
        [],
    ),
    _fn(
        "read_disclosure",
        "適時開示の PDF の本文を読む。id は list_disclosures で確認する。",
        {"id": {"type": "string"}},
        ["id"],
    ),
    _fn(
        "watch_stock",
        "銘柄を監視リストに入れる。優待・分割・配当・業績修正・上場廃止などの適時開示が出たら、本人にメンションで知らせる。",
        {
            "code": {"type": "string", "description": "銘柄コード（4桁）"},
            "note": {"type": "string", "description": "監視する理由など（例: 12月にクロス予定）"},
            "about": {"type": "string", "description": "誰の監視リストか（表示名）。省略すると話している本人（他のチャンネルを読んだ後は省略できない）"},
        },
        ["code"],
    ),
    _fn(
        "unwatch_stock",
        "銘柄を監視リストから外す。",
        {"code": {"type": "string"}, "about": {"type": "string"}},
        ["code"],
    ),
    _fn(
        "list_watchlist",
        "監視リストを取得する。",
        {"about": {"type": "string", "description": "誰の監視リストか（表示名）。「全員」なら all。省略すると話している本人"}},
        [],
    ),
    _fn(
        "query_db",
        "bot のデータベースに読み取り専用の SQL（SQLite の SELECT 文）を実行する。専用の関数では答えられない集計や検索に使う"
        "（例: 今年いちばん逆日歩が高かった銘柄、期限切れが近い優待の会社別の件数）。結果は最大50行。読める表:\n"
        "- stocks(code, name, credit_type, market, industry, lot_size, settlement_date, benefit_rights_date, benefit_desc, fetched_at): "
        "get_stock_info などで一度取得した銘柄だけが入っている\n"
        "- rights_history(code, last_cum_date, fee, max_fee, days, close_price, gap, dividend, restriction): 同上の銘柄の逆日歩の履歴\n"
        "- disclosures(id, code, company, title, url, published_at, exchange, tags): 適時開示。published_at は UNIX 時間\n"
        "- benefits(id, user_name, code, company, content, quantity, expires_on, status, note, created_at): このサーバーの取得済みの優待\n"
        "- crosses(id, user_name, code, company, shares, broker, short_type, record_date, last_cum_date, ex_date, status, closed_on, note, created_at): "
        "このサーバーの優待クロス。status は planned / open / closed / cancelled\n"
        "- watchlist(user_name, code, note, created_at): このサーバーの監視リスト\n"
        "- reminders(id, text, due_at, rule, mode, active), events(...): このサーバーのリマインダーと予定",
        {"sql": {"type": "string"}},
        ["sql"],
    ),
]
if not FOLLOWUPS_ENABLED:
    TOOL_DEFS = [t for t in TOOL_DEFS if t["function"]["name"] not in FOLLOWUP_TOOL_NAMES]
    for _t in TOOL_DEFS:
        _t["function"]["parameters"]["properties"].pop("follow_up", None)


class ToolRunner:
    def __init__(self, api_key: str, store: Store) -> None:
        self.api_key = api_key
        self.store = store
        self.market = MarketData(store, store.tz)
        self.quotes = Quotes(store.tz)
        self.channels: ChannelSource | None = None  # main.py が設定する（Discord のチャンネルを読む口）
        self.llm: DeepSeek | None = None  # llm.py が設定する（analyze_channel で発言を読ませる）
        self._session: aiohttp.ClientSession | None = None

    async def session(self) -> aiohttp.ClientSession:
        if self._session is None or self._session.closed:
            self._session = aiohttp.ClientSession(
                headers={"Authorization": f"Bearer {self.api_key}"},
                timeout=aiohttp.ClientTimeout(total=60),
            )
        return self._session

    async def close(self) -> None:
        if self._session and not self._session.closed:
            await self._session.close()
        await self.market.close()

    async def run(self, name: str, arguments: str, ctx: ToolContext) -> str:
        """関数を実行し、結果を JSON 文字列で返す。失敗しても例外は投げず、エラー内容を返す。"""
        try:
            args = json.loads(arguments or "{}")
            handler = getattr(self, f"_t_{name}", None)
            if handler is None:
                raise ValueError(f"不明な関数です: {name}")
            if ctx.in_task:
                if name not in TASK_TOOL_NAMES:
                    raise ValueError(f"予定の実行中は {name} を使えません")
                if name in TASK_REGISTER_TOOLS:
                    if ctx.registered >= TASK_MAX_REGISTRATIONS:
                        raise ValueError(f"1回の実行で登録できるのは {TASK_MAX_REGISTRATIONS} 件までです")
                    ctx.registered += 1
            result = await handler(args, ctx)
            if name in RECORD_TOOLS and not (isinstance(result, dict) and result.get("ok") is False):
                ctx.recorded = True
        except Exception as e:  # モデルに失敗を伝えて、言い直しや説明をさせる
            log.warning("ツール %s の実行に失敗しました: %s", name, e)
            result = {"error": str(e)}
        log.info("tool %s(%s) -> %s", name, arguments, str(result)[:200])
        text = json.dumps(result, ensure_ascii=False)
        if len(text) > RESULT_MAX_CHARS:  # 長すぎる結果は切る（条件を絞って呼び直すよう伝える）
            text = text[:RESULT_MAX_CHARS] + "\n…（結果が長すぎるため省略。条件を絞って呼び直す）"
        return text

    # ---- Web ----
    async def _post(self, url: str, body: dict[str, Any]) -> dict[str, Any]:
        s = await self.session()
        async with s.post(url, json=body) as r:
            data = await r.json(content_type=None)
            if r.status != 200:
                raise RuntimeError(f"HTTP {r.status}: {data}")
            return data

    async def _t_web_search(self, a: dict[str, Any], ctx: ToolContext) -> Any:
        count = max(1, min(int(a.get("count") or 5), 10))
        data = await self._post(SEARCH_URL, {"query": str(a["query"])[:128], "count": count})
        today = self.store.now().date()
        out = []
        for r in data.get("results", []):
            item = {k: r.get(k) for k in ("title", "url", "date", "site_name", "snippet", "summary") if r.get(k)}
            age = result_age(r.get("date"), today, self.store.tz)
            if age:
                item["age"] = age  # 記事の新しさを、モデルが日付から数えなくても分かるように
            out.append(item)
        return out

    async def _t_read_url(self, a: dict[str, Any], ctx: ToolContext) -> Any:
        data = await self._post(FETCH_URL, {"url": str(a["url"])})
        content = data.get("content") or ""
        if len(content) > FETCH_MAX_CHARS:
            content = content[:FETCH_MAX_CHARS] + "\n…（以下省略）"
        return {"title": data.get("title"), "content": content}

    # ---- 過去の発言 ----
    async def _t_search_messages(self, a: dict[str, Any], ctx: ToolContext) -> Any:
        days = max(1, int(a.get("days") or 90))
        since = int(self.store.now().timestamp()) - days * 86400
        found = self.store.search_messages(ctx.guild_id, [str(k) for k in a.get("keywords") or []], since=since, limit=60)
        if self.channels is not None:
            # 話している本人が読めないチャンネルの発言は見せない
            readable = {c["id"] for c in await self.channels.readable_channels(ctx.guild_id, ctx.user_id)}
            found = [m for m in found if m.channel_id in readable or m.channel_id == ctx.channel_id]
        found = found[:20]
        return [
            {"when": self.store.fmt(m.created_at), "author": m.author_name, "channel_id": m.channel_id,
             "content": m.content[:500]}
            for m in found
        ]

    # ---- リマインダー・定期投稿 ----
    def _checked_time(self, a: dict[str, Any], key: str) -> int:
        """a[key] の日時を、date_basis（日時の根拠になった言葉）から暦で計算した日付と突き合わせて返す。"""
        due = self.store.parse_local(a[key])
        now = self.store.now()
        if due <= now.timestamp():
            raise ValueError(f"過去の日時は指定できません（今は {when_check.describe(now, now)}）")
        problem = when_check.check(str(a.get("date_basis") or ""), datetime.fromtimestamp(due, self.store.tz), now)
        if problem:
            log.warning("日時の確認で差し戻しました: %s %s → %s", a.get("date_basis"), a[key], problem)
            raise ValueError(f"{problem}（今は {when_check.describe(now, now)}）")
        return due

    def _same_time_repeats(self, ctx: ToolContext, rule: Rule) -> list[dict[str, Any]]:
        """このチャンネルで、同じ時刻に繰り返す有効な予定（二重に登録すると同じ投稿が2回届く）。"""
        rows = self.store.db.execute(
            "SELECT * FROM reminders WHERE guild_id = ? AND channel_id = ? AND active = 1 AND rule IS NOT NULL",
            (ctx.guild_id, ctx.channel_id),
        ).fetchall()
        same = []
        for r in rows:
            other = Rule.from_json(r["rule"])
            if (other.hour, other.minute) == (rule.hour, rule.minute):
                same.append({"id": r["id"], "repeat": other.describe(), "text": r["text"][:80]})
        return same

    def _check_duplicate(self, a: dict[str, Any], ctx: ToolContext, rule: Rule) -> None:
        same = self._same_time_repeats(ctx, rule)
        if same and not a.get("allow_duplicate"):
            raise ValueError(
                f"このチャンネルには同じ時刻（{rule.hour:02d}:{rule.minute:02d}）に繰り返す予定がすでにあります: "
                + json.dumps(same, ensure_ascii=False)
                + "。置き換えるなら update_reminder でその予定を直す。別の内容で両方残すなら allow_duplicate: true を付ける"
            )

    def _when_text(self, due: int) -> str:
        now = self.store.now()
        return when_check.describe(datetime.fromtimestamp(due, self.store.tz), now)

    async def _t_create_reminder(self, a: dict[str, Any], ctx: ToolContext) -> Any:
        due = self._checked_time(a, "when")
        rid = self.store.add_reminder(
            guild_id=ctx.guild_id, channel_id=ctx.channel_id, user_id=ctx.user_id, text=mentions.unquote(a["text"]),
            due_at=due, mention_user=bool(a.get("mention_user", True)), depth=int(ctx.in_task),
        )
        out: dict[str, Any] = {"ok": True, "id": rid, "when": self._when_text(due)}
        ctx.scheduled.append(f"リマインダー {self.store.fmt(due)}（#{rid}）")
        if FOLLOWUPS_ENABLED and a.get("follow_up", True):
            self.store.add_followup(
                guild_id=ctx.guild_id, channel_id=ctx.channel_id, user_id=ctx.user_id, user_name=ctx.user_name,
                topic=a["text"], check_at=due + FOLLOWUP_AFTER_REMINDER_MIN * 60,
                context=f"{self.store.fmt(due)} にリマインドした内容", source=f"reminder:{rid}", created_by=ctx.user_id,
            )
        return out

    async def _t_create_recurring_post(self, a: dict[str, Any], ctx: ToolContext) -> Any:
        hour, minute = (int(x) for x in str(a["time"]).split(":"))
        rule = Rule(
            freq=a["freq"], hour=hour, minute=minute,
            weekdays=a.get("weekdays") if a["freq"] == "weekly" else None,
            day_of_month=a.get("day_of_month") if a["freq"] == "monthly" else None,
        )
        rule.validate()
        self._check_duplicate(a, ctx, rule)
        first = rule.next_after(self.store.now())
        rid = self.store.add_reminder(
            guild_id=ctx.guild_id, channel_id=ctx.channel_id, user_id=ctx.user_id, text=mentions.unquote(a["text"]),
            due_at=int(first.timestamp()), rule=rule, mention_user=bool(a.get("mention_user", False)),
        )
        ctx.scheduled.append(f"定期投稿 {rule.describe()}、初回 {self.store.fmt(int(first.timestamp()))}（#{rid}）")
        return {"ok": True, "id": rid, "repeat": rule.describe(), "first": self.store.fmt(int(first.timestamp()))}

    async def _t_schedule_task(self, a: dict[str, Any], ctx: ToolContext) -> Any:
        instruction = str(a.get("instruction") or "").strip()
        if not instruction:
            raise ValueError("指示が空です")
        mention = bool(a.get("mention_user", True))
        if a.get("freq"):
            if not a.get("time"):
                raise ValueError("繰り返す場合は time を指定してください")
            hour, minute = (int(x) for x in str(a["time"]).split(":"))
            rule = Rule(
                freq=a["freq"], hour=hour, minute=minute,
                weekdays=a.get("weekdays") if a["freq"] == "weekly" else None,
                day_of_month=a.get("day_of_month") if a["freq"] == "monthly" else None,
            )
            rule.validate()
            self._check_duplicate(a, ctx, rule)
            due = int(rule.next_after(self.store.now()).timestamp())
        elif a.get("when"):
            rule = None
            due = self._checked_time(a, "when")
        else:
            raise ValueError("when（1回だけ）か freq と time（繰り返し）を指定してください")
        rid = self.store.add_reminder(
            guild_id=ctx.guild_id, channel_id=ctx.channel_id, user_id=ctx.user_id, text=instruction,
            due_at=due, rule=rule, mention_user=mention, mode="task",
        )
        ctx.scheduled.append(
            f"タスク {self.store.fmt(due)} に実行" + (f"、{rule.describe()}" if rule else "") + f"（#{rid}）"
        )
        return {
            "ok": True, "id": rid, "first": self._when_text(due),
            "repeat": rule.describe() if rule else "なし（1回だけ）",
        }

    async def _t_list_reminders(self, a: dict[str, Any], ctx: ToolContext) -> Any:
        days = max(0, min(int(a.get("finished_days") or 0), 60))
        return self.store.list_reminders(ctx.guild_id, days)

    async def _t_update_reminder(self, a: dict[str, Any], ctx: ToolContext) -> Any:
        rid = int(a["id"])
        row = self.store.get_reminder(ctx.guild_id, rid)
        if row is None:
            raise ValueError("その id の有効な予定はありません。list_reminders で確かめる")
        fields: dict[str, Any] = {}
        if a.get("text") is not None:
            text = mentions.unquote(str(a["text"]).strip())
            if not text:
                raise ValueError("text が空です")
            fields["text"] = text
        if a.get("mention_user") is not None:
            fields["mention_user"] = int(bool(a["mention_user"]))
        if a.get("channel"):
            fields["channel_id"] = int((await self._resolve_channel(a["channel"], ctx))["id"])
        if a.get("freq") or a.get("time"):
            old = Rule.from_json(row["rule"]) if row["rule"] else None
            freq = a.get("freq") or (old.freq if old else None)
            clock = a.get("time") or (f"{old.hour:02d}:{old.minute:02d}" if old else None)
            if not freq or not clock:
                raise ValueError("繰り返しにするなら freq と time の両方を渡す")
            hour, minute = (int(x) for x in str(clock).split(":"))
            rule = Rule(
                freq=freq, hour=hour, minute=minute,
                weekdays=(a.get("weekdays") or (old.weekdays if old else None)) if freq == "weekly" else None,
                day_of_month=(a.get("day_of_month") or (old.day_of_month if old else None)) if freq == "monthly" else None,
            )
            rule.validate()
            same = [s for s in self._same_time_repeats(ctx, rule) if s["id"] != rid]
            if same and not a.get("allow_duplicate"):
                raise ValueError("同じチャンネルの同じ時刻に繰り返す予定がほかにあります: " + json.dumps(same, ensure_ascii=False))
            fields["rule"] = rule.to_json()
            fields["due_at"] = int(rule.next_after(self.store.now()).timestamp())
        elif a.get("when"):
            fields["rule"] = None
            fields["due_at"] = self._checked_time(a, "when")
        if not fields:
            raise ValueError("変える項目がありません")
        self.store.update_reminder(ctx.guild_id, rid, **fields)
        new = self.store.get_reminder(ctx.guild_id, rid)
        assert new is not None
        view = self.store._reminder_view(new)
        ctx.scheduled.append(f"予定 #{rid} を変更（{', '.join(sorted(fields))}）、次は {view['next']}")
        return {"ok": True, "changed": sorted(fields), "reminder": view}

    async def _t_cancel_reminder(self, a: dict[str, Any], ctx: ToolContext) -> Any:
        ok = self.store.cancel_reminder(ctx.guild_id, int(a["id"]))
        if ok:
            self.store.cancel_followups_from(f"reminder:{int(a['id'])}")
        return {"ok": ok}

    # ---- 予定 ----
    async def _t_add_event(self, a: dict[str, Any], ctx: ToolContext) -> Any:
        start = self._checked_time(a, "start")
        end = self.store.parse_local(a["end"]) if a.get("end") else None
        if end is not None and end < start:
            raise ValueError("終了日時が開始日時より前です")
        notify = a.get("notify_before_min")
        eid = self.store.add_event(
            guild_id=ctx.guild_id, channel_id=ctx.channel_id, user_id=ctx.user_id, title=a["title"],
            start_at=start, end_at=end, location=a.get("location"), notes=a.get("notes"),
            notify_before_min=int(notify) if notify is not None else None,
        )
        if FOLLOWUPS_ENABLED and a.get("follow_up", True):
            self.store.add_followup(
                guild_id=ctx.guild_id, channel_id=ctx.channel_id, user_id=ctx.user_id, user_name=ctx.user_name,
                topic=a["title"], check_at=end if end else start + FOLLOWUP_AFTER_EVENT_MIN * 60,
                context=f"{self.store.fmt(start)} からの予定" + (f"（場所: {a['location']}）" if a.get("location") else ""),
                source=f"event:{eid}", created_by=ctx.user_id,
            )
        ctx.scheduled.append(f"予定「{a['title']}」{self.store.fmt(start)}（#{eid}）")
        return {"ok": True, "id": eid, "start": self._when_text(start)}

    async def _t_list_events(self, a: dict[str, Any], ctx: ToolContext) -> Any:
        start = self.store.parse_local(a["from"])
        end = self.store.parse_local(a["to"])
        if end <= start:
            end = start + int(timedelta(days=1).total_seconds())
        return self.store.list_events(ctx.guild_id, start, end)

    async def _t_delete_event(self, a: dict[str, Any], ctx: ToolContext) -> Any:
        ok = self.store.delete_event(ctx.guild_id, int(a["id"]))
        if ok:
            self.store.cancel_followups_from(f"event:{int(a['id'])}")
        return {"ok": ok}

    # ---- 人 ----
    def _resolve(self, about: Any, ctx: ToolContext) -> tuple[int, str]:
        """「誰について」の表示名を (ID, 表示名) にする。省略されたら発言した本人。"""
        name = str(about or "").strip().lstrip("@")
        if not name or name == ctx.user_name:
            return ctx.user_id, ctx.user_name
        for n, uid in ctx.participants.items():
            if n.lower() == name.lower():
                return uid, n
        partial = [(n, uid) for n, uid in ctx.participants.items() if name.lower() in n.lower()]
        if len(partial) == 1:
            return partial[0][1], partial[0][0]
        row = self.store.find_person(ctx.guild_id, name)
        if row:
            return row["user_id"], row["name"]
        known = "、".join(ctx.participants) or "なし"
        raise ValueError(f"「{name}」が誰か分かりません。会話に出てくる人: {known}")

    def _resolve_owner(self, about: Any, ctx: ToolContext) -> tuple[int, str]:
        """記録する持ち主（優待・クロス・監視リスト）を決める。
        他のチャンネルを読んだ後は、about の省略を許さない（読んだ人の分が話している本人の記録になるのを防ぐ）。"""
        if not str(about or "").strip() and ctx.read_authors:
            others = "、".join(sorted(ctx.read_authors)[:10])
            raise ValueError(
                f"about を省略すると、話している {ctx.user_name} の記録になる。読んだチャンネルの人（{others}）の分なら "
                f"about にその人の表示名を入れて呼び直す。{ctx.user_name} 本人の分なら about: {ctx.user_name} と書く"
            )
        return self._resolve(about, ctx)

    # ---- 気にかけること ----
    async def _t_add_followup(self, a: dict[str, Any], ctx: ToolContext) -> Any:
        when = self.store.parse_local(a["when"])
        if when <= self.store.now().timestamp():
            raise ValueError("過去の日時は指定できません")
        uid, name = self._resolve(a.get("about"), ctx)
        if not self.store.wants_followups(ctx.guild_id, uid):
            return {"ok": False, "reason": f"{name} は声かけを受けない設定にしています"}
        fid = self.store.add_followup(
            guild_id=ctx.guild_id, channel_id=ctx.channel_id, user_id=uid, user_name=name,
            topic=str(a["topic"]), check_at=when, context=a.get("context"), created_by=ctx.user_id,
        )
        return {"ok": True, "id": fid, "who": name, "when": self.store.fmt(when)}

    async def _t_list_followups(self, a: dict[str, Any], ctx: ToolContext) -> Any:
        return self.store.list_followups(ctx.guild_id)

    async def _t_cancel_followup(self, a: dict[str, Any], ctx: ToolContext) -> Any:
        return {"ok": self.store.cancel_followup(ctx.guild_id, int(a["id"]))}

    async def _t_set_followups_for_me(self, a: dict[str, Any], ctx: ToolContext) -> Any:
        enabled = bool(a.get("enabled"))
        cancelled = self.store.set_no_followups(ctx.guild_id, ctx.user_id, ctx.user_name, not enabled)
        return {"ok": True, "enabled": enabled, "cancelled": cancelled}

    async def _t_update_person_note(self, a: dict[str, Any], ctx: ToolContext) -> Any:
        uid, name = self._resolve(a.get("about"), ctx)
        note = str(a.get("note") or "").strip()
        if len(note) > NOTE_MAX_CHARS:  # 黙って切ると行の途中で終わる（「12/16、ペッ」）ので、書き直させる
            raise ValueError(f"ノートが{len(note)}字あり、長すぎる。古い・細かい行を削って{NOTE_MAX_CHARS}字以内に書き直し、呼び直す")
        self.store.set_note(ctx.guild_id, uid, name, note or None)
        return {"ok": True, "who": name, "cleared": not note}

    # ---- 記憶・返信スタイル ----
    async def _t_remember(self, a: dict[str, Any], ctx: ToolContext) -> Any:
        content = str(a["content"]).strip()
        if not content:
            raise ValueError("内容が空です")
        old = [int(i) for i in a.get("replaces") or []]
        for i in old:  # 先に確かめてから保存する（存在しない id で、内容だけ増えないように）
            row = self.store.get_memory(ctx.guild_id, i)
            if row is None or row["kind"] != "fact":
                raise ValueError(f"id {i} の記憶はありません。システムの指示の「覚えていること」で id を確かめる")
        mid = self.store.add_memory(ctx.guild_id, "fact", content, ctx.user_id)
        for i in old:
            self.store.delete_memory(ctx.guild_id, i)
        return {"ok": True, "id": mid, "replaced": old}

    async def _t_forget(self, a: dict[str, Any], ctx: ToolContext) -> Any:
        return {"ok": self.store.delete_memory(ctx.guild_id, int(a["id"]))}

    async def _t_note_code_fix(self, a: dict[str, Any], ctx: ToolContext) -> Any:
        # ダッシュボードのログ（警告）で「コードの修正が必要な頼み」を探せば、開発する人が拾える
        log.warning("コードの修正が必要な頼み: %s（理由: %s / 頼んだ人: %s）", a["request"], a["reason"], ctx.user_name)
        return {"ok": True, "直ったか": "まだ直っていない。自分では変えられず、コードの修正がいると返事に書く"}

    async def _t_set_reply_style(self, a: dict[str, Any], ctx: ToolContext) -> Any:
        style = str(a.get("style") or "").strip()
        self.store.set_style(ctx.guild_id, style or None)
        return {"ok": True, "style": style or None}

    # ---- 取得した優待 ----
    def _benefit_view(self, r: Any) -> dict[str, Any]:
        out = {k: r[k] for k in ("id", "user_name", "code", "company", "content", "quantity", "expires_on", "status", "note") if r[k]}
        if r["expires_on"] and r["status"] == "active":
            left = (date.fromisoformat(r["expires_on"]) - self.store.now().date()).days
            out["days_left"] = left
        return out

    async def _t_add_benefit(self, a: dict[str, Any], ctx: ToolContext) -> Any:
        uid, name = self._resolve_owner(a.get("about"), ctx)
        code = normalize_code(a["code"]) if a.get("code") else None
        expires = _date_or_none(a.get("expires_on"))
        bid = self.store.add_benefit(
            guild_id=ctx.guild_id, user_id=uid, user_name=name, company=str(a["company"]), content=str(a["content"]),
            code=code, quantity=a.get("quantity"), expires_on=expires, note=a.get("note"),
            source_channel_id=ctx.channel_id,
        )
        reminders = schedule_benefit_reminders(self.store, ctx.guild_id, bid, fallback_channel=ctx.channel_id)
        return {"ok": True, "id": bid, "who": name, "expires_on": expires, "reminders": reminders}

    async def _t_list_benefits(self, a: dict[str, Any], ctx: ToolContext) -> Any:
        about = a.get("about")
        uid = None if str(about or "").lower() in {"all", "全員"} else self._resolve(about, ctx)[0]
        status = a.get("status") or "active"
        before = None
        if a.get("within_days"):
            before = (self.store.now().date() + timedelta(days=int(a["within_days"]))).isoformat()
        rows = self.store.list_benefits(ctx.guild_id, user_id=uid, status=None if status == "all" else status,
                                        expires_before=before)
        return [self._benefit_view(r) for r in rows]

    async def _t_update_benefit(self, a: dict[str, Any], ctx: ToolContext) -> Any:
        bid = int(a["id"])
        row = self.store.get_benefit(ctx.guild_id, bid)
        if row is None:
            raise ValueError(f"id {bid} の優待はありません")
        fields: dict[str, Any] = {k: a[k] for k in ("status", "company", "content", "quantity", "note") if k in a}
        if "code" in a:
            fields["code"] = normalize_code(a["code"]) if a["code"] else None
        if "expires_on" in a:
            fields["expires_on"] = _date_or_none(a["expires_on"])
        self.store.update_benefit(ctx.guild_id, bid, **fields)
        reminders: list[str] = []
        if "status" in fields or "expires_on" in fields:
            cancel_benefit_reminders(self.store, ctx.guild_id, bid)
            reminders = schedule_benefit_reminders(self.store, ctx.guild_id, bid, fallback_channel=ctx.channel_id)
        return {"ok": True, "benefit": self._benefit_view(self.store.get_benefit(ctx.guild_id, bid)), "reminders": reminders}

    # ---- チャンネル ----
    async def _resolve_channel(self, ref: Any, ctx: ToolContext) -> dict[str, Any]:
        """チャンネルの指定（名前・#名前・<#ID>・ID・省略）を、本人も読めるチャンネルにする。"""
        if self.channels is None:
            raise ValueError("この環境ではチャンネルを読めません")
        chans = await self.channels.readable_channels(ctx.guild_id, ctx.user_id)
        text = str(ref or "").strip()
        if not text or text in {"this", "ここ", "このチャンネル", "今のチャンネル"}:
            cid = ctx.channel_id
        else:
            m = re.fullmatch(r"<#(\d+)>|(\d{15,})", text)
            cid = int(m.group(1) or m.group(2)) if m else None
        if cid is not None:
            found = next((c for c in chans if c["id"] == cid), None)
            if found:
                return found
            raise ValueError("そのチャンネルは、bot か話している本人が読めません")
        name = text.lstrip("#").lower()
        exact = [c for c in chans if c["name"].lower() == name]
        partial = exact or [c for c in chans if name in c["name"].lower()]
        if len(partial) == 1:
            return partial[0]
        names = "、".join(c["name"] for c in (partial or chans)[:30])
        raise ValueError(("候補が複数あります: " if partial else "そのチャンネルは見つかりません。読めるチャンネル: ") + names)

    async def _t_list_channels(self, a: dict[str, Any], ctx: ToolContext) -> Any:
        if self.channels is None:
            raise ValueError("この環境ではチャンネルを読めません")
        stats = self.store.channel_stats(ctx.guild_id)
        out = []
        for c in await self.channels.readable_channels(ctx.guild_id, ctx.user_id):
            n, last = stats.get(c["id"], (0, None))
            out.append({**c, "記録している発言": n, "最後の発言": self.store.fmt(last) if last else None,
                        "今のチャンネル": c["id"] == ctx.channel_id or None})
        return [{k: v for k, v in c.items() if v is not None} for c in out]

    async def _history(
        self, channel: dict[str, Any], days: Any, limit: int, image_budget: int, ctx: ToolContext,
    ) -> tuple[list[LoggedMessage], dict[str, int]]:
        assert self.channels is not None
        after = int(self.store.now().timestamp()) - int(days) * 86400 if days else None
        msgs, images = await self.channels.history(channel["id"], after=after, limit=limit, image_budget=image_budget)
        # 記録している発言の本文のほうが長ければ（画像の書き起こしを書き足したものなど）、そちらを使う
        stored = self.store.message_contents([m.id for m in msgs])
        for m in msgs:
            if m.id in stored and len(stored[m.id]) > len(m.content):
                m.content = stored[m.id]
            if not m.is_bot:
                # 読んだチャンネルに出てくる人も「誰について」で名前から分かるようにする（add_cross の about など）
                ctx.participants.setdefault(m.author_name, m.author_id)
                if m.author_id != ctx.user_id:
                    ctx.read_authors.add(m.author_name)
        return [m for m in msgs if m.content.strip()], images

    @staticmethod
    def _image_note(images: dict[str, int]) -> dict[str, Any]:
        if not images.get("画像付きの発言"):
            return {}
        out: dict[str, Any] = {"画像": images}
        if images.get("未読"):
            out["画像についての注意"] = (
                f"まだ読んでいない画像付きの発言が {images['未読']} 件ある（古い方から残っている）。"
                "画像の中身が答えに関わるなら、同じ引数でもう一度呼ぶと続きを読める。"
                + ("" if images.get("今回読んだ") else "今回1件も読めなかった場合は、画像の読み取りが止まっている（回数制限など）。")
            )
        return out

    @staticmethod
    def _flat(m: LoggedMessage) -> str:
        return " / ".join(line for line in m.content.splitlines() if line.strip())

    def _line(self, m: LoggedMessage, max_chars: int = MESSAGE_MAX_CHARS) -> str:
        text = self._flat(m)
        if len(text) > max_chars:
            text = text[:max_chars] + CLIPPED_NOTE  # 省いたことを書く（書き起こしが途中までしかない、と取り違えないように）
        who = f"{m.author_name}（bot）" if m.is_bot else m.author_name
        return f"[{datetime.fromtimestamp(m.created_at, self.store.tz):%Y-%m-%d %H:%M}] {who}: {text}"

    async def _t_read_channel(self, a: dict[str, Any], ctx: ToolContext) -> Any:
        channel = await self._resolve_channel(a.get("channel"), ctx)
        limit = max(1, min(int(a.get("limit") or 100), READ_CHANNEL_MAX))
        keyword = str(a.get("keyword") or "").strip()
        budget = READ_IMAGE_BUDGET if a.get("read_images", True) else 0
        msgs, images = await self._history(channel, a.get("days"), READ_CHANNEL_MAX if keyword else limit, budget, ctx)
        if keyword:
            msgs = [m for m in msgs if keyword.lower() in m.content.lower()][-limit:]
        cap = fit_chars([len(self._flat(m)) for m in msgs], READ_CHANNEL_TEXT_BUDGET, READ_CHANNEL_MIN_CHARS, MESSAGE_MAX_CHARS)
        return {"channel": channel["name"], "件数": len(msgs), "発言": [self._line(m, cap) for m in msgs],
                **self._image_note(images)}

    async def _t_find_message_link(self, a: dict[str, Any], ctx: ToolContext) -> Any:
        words = [str(k).lower() for k in a.get("keywords") or [] if str(k).strip()][:5]
        if not words:
            raise ValueError("keywords を1つ以上指定する")
        days = max(1, int(a.get("days") or 90))
        if a.get("channel"):
            channel = await self._resolve_channel(a.get("channel"), ctx)
            msgs, _ = await self._history(channel, days, READ_CHANNEL_MAX, 0, ctx)
            msgs = [m for m in reversed(msgs) if all(w in m.content.lower() for w in words)]
        else:
            since = int(self.store.now().timestamp()) - days * 86400
            msgs = self.store.search_messages(ctx.guild_id, words, since=since, limit=60)
            if self.channels is not None:
                readable = {c["id"] for c in await self.channels.readable_channels(ctx.guild_id, ctx.user_id)}
                msgs = [m for m in msgs if m.channel_id in readable or m.channel_id == ctx.channel_id]
        author = str(a.get("author") or "").strip().lower()
        if author:
            msgs = [m for m in msgs if author in m.author_name.lower()]
        return [
            {"when": self.store.fmt(m.created_at), "author": m.author_name,
             "content": " / ".join(x for x in m.content.splitlines() if x.strip())[:200],
             "link": f"https://discord.com/channels/{ctx.guild_id if ctx.guild_id > 0 else '@me'}/{m.channel_id}/{m.id}"}
            for m in msgs[:10]
        ]

    async def _t_analyze_channel(self, a: dict[str, Any], ctx: ToolContext) -> Any:
        if self.llm is None:
            raise ValueError("この環境では使えません")
        channel = await self._resolve_channel(a.get("channel"), ctx)
        limit = max(1, min(int(a.get("max_messages") or ANALYZE_DEFAULT_MESSAGES), ANALYZE_MAX_MESSAGES))
        budget = ANALYZE_IMAGE_BUDGET if a.get("read_images", True) else 0
        msgs, images = await self._history(channel, a.get("days"), limit, budget, ctx)
        if not msgs:
            return {"channel": channel["name"], "読んだ発言": 0, "抜き出した内容": "（発言がありません）"}
        lines = [self._line(m) for m in msgs]
        result = await self.llm.analyze_lines(lines, str(a["instruction"]), channel_name=channel["name"])
        out = {
            "channel": channel["name"],
            "読んだ期間": f"{self.store.fmt(msgs[0].created_at)} 〜 {self.store.fmt(msgs[-1].created_at)}",
            "読んだ発言": len(msgs),
            **result,
            **self._image_note(images),
        }
        if len(msgs) >= limit:
            out["注意"] = f"発言が多いため、新しい方から {limit} 件だけを読みました。それより前は読んでいません"
        return out

    # ---- スキル ----
    async def _t_read_skill(self, a: dict[str, Any], ctx: ToolContext) -> Any:
        skill = skills.get(str(a["name"]))
        if skill is None:
            raise ValueError("そのスキルはありません。使えるスキル: " + "、".join(s.name for s in skills.load_all()))
        # 書式の決まりはシステムの指示（スキルの一覧）にもあるが、手順を読んだ直後に見える所にも置く（書式の外に補足を足しやすいため）
        return {"name": skill.name, "手順": skill.body, "答えるときの注意": SKILL_FORMAT_NOTE}

    async def _t_save_skill(self, a: dict[str, Any], ctx: ToolContext) -> Any:
        existed = skills.get(str(a["name"])) is not None
        skill = skills.save(
            str(a["name"]), str(a.get("description") or ""), str(a.get("when") or ""), str(a["body"]),
            always=bool(a.get("always")),
        )
        log.info("スキル %s を%sしました（%s）", skill.name, "更新" if existed else "作成", ctx.user_name)
        return {"ok": True, "name": skill.name, "updated": existed}

    async def _t_delete_skill(self, a: dict[str, Any], ctx: ToolContext) -> Any:
        return {"ok": True, "result": skills.delete(str(a["name"]))}

    # ---- 優待クロス ----
    def _note_cross(self, ctx: ToolContext, cid: int, extra: str = "") -> None:
        """記録・変更したクロスを ctx.cross_changes に残す（タスクの投稿に書き漏れていないかを確かめるため）。"""
        r = self.store.get_cross(ctx.guild_id, cid)
        if r is None:
            return
        name = f"{r['company']}({r['code']})" if r["company"] else r["code"]
        shares = f" {r['shares']}株" if r["shares"] else ""
        body = f"{name}{shares}・{r['short_type'] or '不明'}"
        line = f"✅ {body}" if r["status"] == "open" else f"{body} → {CROSS_STATUS_NAMES.get(r['status'], r['status'])}{extra}"
        ctx.cross_changes.append(CrossChange(r["user_name"], r["code"], r["company"] or "", line))

    def _cross_view(self, r: Any) -> dict[str, Any]:
        keys = ("id", "user_name", "code", "company", "shares", "broker", "short_type", "record_date",
                "last_cum_date", "ex_date", "status", "closed_on", "note")
        out = {k: r[k] for k in keys if r[k] is not None}
        if r["status"] in ("planned", "open"):
            out["days_to_last_cum"] = (date.fromisoformat(r["last_cum_date"]) - self.store.now().date()).days
        return out

    async def _t_add_cross(self, a: dict[str, Any], ctx: ToolContext) -> Any:
        uid, name = self._resolve_owner(a.get("about"), ctx)
        code = normalize_code(a["code"])
        today = self.store.now().date()
        company, warning = None, None
        data: dict[str, Any] = {}
        try:
            data = await self.market.stock(code)
            company = data.get("name")
        except Exception as e:  # 銘柄データが取れなくても、言われた内容だけで記録する
            warning = f"invest-jp.net から銘柄データを取れませんでした: {e}"
        status = a.get("status") or "open"
        base = date.fromisoformat(str(a["on_date"])[:10]) if a.get("on_date") else today
        if a.get("record_date"):
            record = date.fromisoformat(str(a["record_date"])[:10])
        else:
            months = [int(a["month"])] if a.get("month") else _rights_months(data.get("benefit_rights_date") or "")
            if not months:
                raise ValueError("権利月が分かりません。month を指定するか、本人に聞く")
            record = _pick_record_date(months, base, past=status == "closed", year=int(a["year"]) if a.get("year") else None)
        sched = rights_schedule(record)
        shares = int(a["shares"]) if a.get("shares") else None
        # タスクの中では、リマインドを入れない（人が見ていないところで頼まれていないリマインドを増やさない）
        remind = a.get("remind", True) is not False and not ctx.in_task
        # 同じ人・銘柄・権利日・証券会社のクロスがあれば、新しく作らず、言われた内容で更新する
        # （会話の履歴にある同じ話を何度も登録しないように）
        rows = [r for r in self.store.list_crosses(ctx.guild_id, user_id=uid, code=code, statuses=None)
                if r["record_date"] == record.isoformat()]
        done = find_cross([r for r in rows if r["status"] == "closed"], a.get("broker"), shares, strict=False)
        same = find_cross([r for r in rows if r["status"] in ("planned", "open")], a.get("broker"), shares)
        if same is not None:
            fields = {k: v for k, v in {"shares": shares, "broker": a.get("broker"), "short_type": a.get("short_type"),
                                         "note": a.get("note")}.items() if v}
            if done is not None and status != "closed":
                fields.pop("shares", None)  # 一部を現渡しした後に、建てたときの投稿を読み直しても、残りの株数を戻さない
            # 前に進むだけ（予定 → 建てた → 現渡し済み）。古い投稿を読み直して戻さない。戻すのは update_cross
            if CROSS_ORDER[status] > CROSS_ORDER[same["status"]] and a.get("status"):
                fields["status"] = status
            return {**self._change_cross(ctx, same, fields, remind=remind, on_date=a.get("on_date")), "already_recorded": True}
        # 終わった記録があるのに、同じクロスをもう一度作らない（現渡しの後に建てたときの投稿を読み直すと、クロス中として復活していた）
        reading = ctx.in_task or bool(ctx.read_authors)  # 過去の投稿を読んで記録しているか
        if done is None and reading:
            done = find_cross([r for r in rows if r["status"] == "cancelled"], a.get("broker"), shares, strict=False)
        if done is not None:
            return {"ok": True, "already_recorded": True, "updated": [], "cross": self._cross_view(done), "reminders": [],
                    "note": f"{CROSS_STATUS_NAMES[done['status']]}として記録済みなので、何も変えていない。"
                            "本人がもう一度建てた・まだ現渡ししていないと言っているときだけ、update_cross で status を open に戻す"}
        cid = self.store.add_cross(
            guild_id=ctx.guild_id, user_id=uid, user_name=name, code=code, company=company,
            shares=shares, broker=a.get("broker"), short_type=a.get("short_type"), record_date=record.isoformat(),
            last_cum_date=str(sched["権利付最終日"]), ex_date=str(sched["権利落ち日"]), status=status,
            note=a.get("note"), source_channel_id=ctx.channel_id,
        )
        if status == "closed":
            self.store.update_cross(ctx.guild_id, cid, closed_on=base.isoformat())
        self._note_cross(ctx, cid)
        reminders = (schedule_cross_reminders(self.store, ctx.guild_id, cid, fallback_channel=ctx.channel_id)
                     if remind else [])
        out = {"ok": True, "cross": self._cross_view(self.store.get_cross(ctx.guild_id, cid)), "reminders": reminders}
        if warning:
            out["note"] = warning
        return out

    async def _t_list_crosses(self, a: dict[str, Any], ctx: ToolContext) -> Any:
        about = a.get("about")
        uid = None if str(about or "").lower() in {"all", "全員"} else self._resolve(about, ctx)[0]
        status = a.get("status") or "current"
        statuses = {"current": ("planned", "open"), "all": None}.get(status, (status,))
        record_from = record_to = None
        if a.get("month"):
            today = self.store.now().date()
            month = int(a["month"])
            year = int(a.get("year") or (today.year if month >= today.month else today.year + 1))
            record_from, record_to = date(year, month, 1).isoformat(), month_end(year, month).isoformat()
        code = normalize_code(a["code"]) if a.get("code") else None
        rows = self.store.list_crosses(ctx.guild_id, user_id=uid, statuses=statuses, code=code,
                                       record_from=record_from, record_to=record_to)
        return [self._cross_view(r) for r in rows]

    async def _t_update_cross(self, a: dict[str, Any], ctx: ToolContext) -> Any:
        cid = int(a["id"])
        row = self.store.get_cross(ctx.guild_id, cid)
        if row is None:
            raise ValueError(f"id {cid} のクロスはありません")
        fields: dict[str, Any] = {k: a[k] for k in ("status", "broker", "short_type", "note") if k in a}
        if a.get("shares"):
            fields["shares"] = int(a["shares"])
        if a.get("record_date"):
            sched = rights_schedule(date.fromisoformat(str(a["record_date"])[:10]))
            fields.update(record_date=sched["権利確定日"], last_cum_date=sched["権利付最終日"], ex_date=sched["権利落ち日"])
        remind = a.get("remind", True) is not False and not ctx.in_task
        return self._change_cross(ctx, row, fields, remind=remind, on_date=a.get("on_date"))

    def _change_cross(self, ctx: ToolContext, row: Any, fields: dict[str, Any], *, remind: bool, on_date: Any) -> dict[str, Any]:
        """記録したクロスを書き換える。一部の株数だけの現渡しなら、現渡し済みの分を別の記録に分ける。"""
        gid, cid = ctx.guild_id, row["id"]
        fields = {k: v for k, v in fields.items() if v != row[k]}  # 同じ内容なら、変えたことにしない
        closing = fields.get("status") == "closed"
        day = str(on_date)[:10] if on_date else self.store.now().date().isoformat()
        part = fields.get("shares") if closing else None
        if part and row["shares"] and part < row["shares"]:
            return self._close_part(ctx, row, part, date.fromisoformat(day).isoformat())
        if closing:
            fields["closed_on"] = date.fromisoformat(day).isoformat()
        elif "status" in fields:
            fields["closed_on"] = None
        self.store.update_cross(gid, cid, **fields)
        if fields:
            self._note_cross(ctx, cid)
        reminders: list[str] = []
        if "status" in fields or "record_date" in fields:
            cancel_cross_reminders(self.store, gid, cid)
            if remind:
                reminders = schedule_cross_reminders(self.store, gid, cid, fallback_channel=ctx.channel_id)
        return {"ok": True, "updated": sorted(fields), "cross": self._cross_view(self.store.get_cross(gid, cid)), "reminders": reminders}

    def _close_part(self, ctx: ToolContext, row: Any, part: int, day: str) -> dict[str, Any]:
        """row のうち part 株だけを現渡し済みにする。残りは元の記録に残す。"""
        gid, cid = ctx.guild_id, row["id"]
        if ctx.in_task or ctx.read_authors:
            # 過去の投稿を読んでいるときは、報告されたときに記録した分をもう一度引かない
            for r in self.store.list_crosses(gid, user_id=row["user_id"], code=row["code"], statuses=("closed",)):
                if (r["record_date"], r["closed_on"], r["shares"]) == (row["record_date"], day, part) and same_broker(r["broker"], row["broker"]):
                    return {"ok": True, "already_recorded": True, "updated": [], "cross": self._cross_view(r), "reminders": [],
                            "note": "この現渡しは記録済みなので、何も変えていない"}
        rest = row["shares"] - part
        closed = self.store.add_cross(
            guild_id=gid, status="closed", shares=part, source_channel_id=ctx.channel_id,
            **{k: row[k] for k in ("user_id", "user_name", "code", "company", "broker", "short_type", "record_date",
                                   "last_cum_date", "ex_date", "note")},
        )
        self.store.update_cross(gid, closed, closed_on=day)
        self.store.update_cross(gid, cid, shares=rest)
        self._note_cross(ctx, closed, f"（残り{rest}株）")
        reminders: list[str] = []
        if row["reminder_ids"]:  # リマインドの文に株数が入っているので、残りの株数で入れ直す
            cancel_cross_reminders(self.store, gid, cid)
            reminders = schedule_cross_reminders(self.store, gid, cid, fallback_channel=ctx.channel_id)
        return {"ok": True, "updated": ["shares", "status"], "cross": self._cross_view(self.store.get_cross(gid, closed)),
                "remaining": self._cross_view(self.store.get_cross(gid, cid)), "reminders": reminders}

    # ---- 株のデータ ----
    async def _t_get_stock_quote(self, a: dict[str, Any], ctx: ToolContext) -> Any:
        code = str(a.get("code") or "").strip()
        if not code:
            name = str(a.get("name") or "").strip()
            if not name:
                raise ValueError("code か name を指定する")
            found = await self.quotes.search(name)
            if not found:
                raise ValueError(f"「{name}」の銘柄が見つかりません。正式な会社名かコードで呼び直す")
            code = found[0]
            result = await self.quotes.quote(code)
            return {**result, "ほかの候補": found[1:]} if len(found) > 1 else result
        return await self.quotes.quote(code)

    async def _t_get_market_overview(self, a: dict[str, Any], ctx: ToolContext) -> Any:
        return {"取得時刻": self.store.now().strftime("%Y-%m-%d %H:%M"), "市況": await self.quotes.overview()}

    async def _t_get_stock_info(self, a: dict[str, Any], ctx: ToolContext) -> Any:
        return self.market.stock_summary(await self.market.stock(a["code"]))

    async def _t_get_gyakuhibu_history(self, a: dict[str, Any], ctx: ToolContext) -> Any:
        data = await self.market.stock(a["code"])
        month = int(a["month"]) if a.get("month") else None
        return {"銘柄": f"{data.get('code')} {data.get('name')}", "信用区分": data.get("credit_type"),
                "単位": "逆日歩・最高料率は1株1日あたりの円", "履歴": self.market.rights_history(data, month)}

    async def _t_estimate_gyakuhibu(self, a: dict[str, Any], ctx: ToolContext) -> Any:
        data = await self.market.stock(a["code"])
        today = self.store.now().date()
        month = int(a["month"]) if a.get("month") else _next_rights_month(data.get("benefit_rights_date") or "", today)
        if not month:
            raise ValueError("権利月が分かりません。month を指定する")
        year = int(a["year"]) if a.get("year") else (today.year if month >= today.month else today.year + 1)
        shares = int(a.get("shares") or data.get("lot_size") or 100)
        return self.market.estimate_gyakuhibu(data, shares=shares, year=year, month=month)

    async def _t_get_rights_calendar(self, a: dict[str, Any], ctx: ToolContext) -> Any:
        today = self.store.now().date()
        if a.get("month"):
            year = int(a.get("year") or (today.year if int(a["month"]) >= today.month else today.year + 1))
            return [month_end_schedule(year, int(a["month"]))]
        out = []
        y, m = today.year, today.month
        for _ in range(3):
            out.append(month_end_schedule(y, m))
            y, m = (y + 1, 1) if m == 12 else (y, m + 1)
        return out

    async def _t_list_disclosures(self, a: dict[str, Any], ctx: ToolContext) -> Any:
        days = max(1, min(int(a.get("days") or 1), 31))
        since = int(self.store.now().timestamp()) - days * 86400
        code = normalize_code(a["code"]) if a.get("code") else None
        limit = max(1, min(int(a.get("limit") or 30), 100))
        rows = self.store.list_disclosures(since=since, code=code, tag=a.get("tag"), keyword=a.get("keyword"), limit=limit)
        latest = self.store.latest_disclosure_time()
        return {
            "取り込んだ最新の開示": self.store.fmt(latest) if latest else "まだ取り込んでいない",
            "開示": [
                {"id": r["id"], "時刻": self.store.fmt(r["published_at"]), "銘柄": f"{r['code']} {r['company']}",
                 "題名": r["title"], "タグ": r["tags"] or None, "url": r["url"]}
                for r in rows
            ],
        }

    async def _t_read_disclosure(self, a: dict[str, Any], ctx: ToolContext) -> Any:
        row = self.store.get_disclosure(str(a["id"]))
        if row is None:
            raise ValueError("その id の開示はありません。list_disclosures で確認する")
        text = await self.market.read_pdf(row["url"], FETCH_MAX_CHARS)
        return {"銘柄": f"{row['code']} {row['company']}", "題名": row["title"], "url": row["url"], "本文": text}

    async def _t_watch_stock(self, a: dict[str, Any], ctx: ToolContext) -> Any:
        uid, name = self._resolve_owner(a.get("about"), ctx)
        code = normalize_code(a["code"])
        self.store.watch(ctx.guild_id, uid, code, a.get("note"))
        return {"ok": True, "who": name, "code": code, "知らせる開示": sorted(ALERT_TAGS)}

    async def _t_unwatch_stock(self, a: dict[str, Any], ctx: ToolContext) -> Any:
        uid, name = self._resolve(a.get("about"), ctx)
        return {"ok": self.store.unwatch(ctx.guild_id, uid, normalize_code(a["code"])), "who": name}

    async def _t_list_watchlist(self, a: dict[str, Any], ctx: ToolContext) -> Any:
        about = a.get("about")
        uid = None if str(about or "").lower() in {"all", "全員"} else self._resolve(about, ctx)[0]
        rows = self.store.list_watchlist(ctx.guild_id, uid)
        names = {p["user_id"]: p["name"] for p in self.store.get_people(ctx.guild_id, [r["user_id"] for r in rows])}
        return [
            {"who": names.get(r["user_id"], str(r["user_id"])), "code": r["code"], "note": r["note"]}
            for r in rows
        ]

    async def _t_query_db(self, a: dict[str, Any], ctx: ToolContext) -> Any:
        return self.store.query_readonly(ctx.guild_id, str(a["sql"]))


def _date_or_none(value: Any) -> str | None:
    text = str(value or "").strip()
    if not text:
        return None
    return date.fromisoformat(text[:10]).isoformat()


def _rights_months(rights_text: str) -> list[int]:
    """「2月末日 / 8月末日」のような優待権利日から、権利月の一覧。"""
    return sorted({int(m) for m in re.findall(r"(\d{1,2})月", rights_text) if 1 <= int(m) <= 12})


def _pick_record_date(months: list[int], base: date, *, past: bool, year: int | None = None) -> date:
    """権利月の候補から権利確定日（月末）を選ぶ。

    past=False（建てた・予定）: base 以後で、権利付最終日が base 以降の最初の権利日
    past=True（現渡し済み）: 権利落ち日が base 以前の、直近の権利日
    year を指定したら、その年の最初の候補月を使う。
    """
    if year:
        return month_end(year, months[0])
    candidates = [month_end(y, m) for y in (base.year - 1, base.year, base.year + 1) for m in months]
    if past:
        done = [d for d in candidates if date.fromisoformat(str(rights_schedule(d)["権利落ち日"])) <= base]
        return max(done) if done else min(candidates)
    upcoming = [d for d in candidates if date.fromisoformat(str(rights_schedule(d)["権利付最終日"])) >= base]
    return min(upcoming) if upcoming else max(candidates)


def _next_rights_month(rights_text: str, today: date) -> int | None:
    """「2月末日 / 8月末日」のような優待権利日から、次に来る権利月を出す。"""
    months = sorted({int(m) for m in re.findall(r"(\d{1,2})月", rights_text) if 1 <= int(m) <= 12})
    if not months:
        return None
    for m in months:
        if m >= today.month:
            return m
    return months[0]


def fit_note(note: str, limit: int = NOTE_MAX_CHARS) -> str:
    """人物ノートを limit 字以内にする。行の途中では切らず、1行目（呼ばれ方）と新しい行（後ろの行）を残す。"""
    note = note.strip()
    if len(note) <= limit:
        return note
    lines = [line for line in note.splitlines() if line.strip()]
    head, rest = lines[0], lines[1:]
    if len(head) > limit:
        return head[: limit - 1] + "…"
    kept: list[str] = []
    size = len(head)
    for line in reversed(rest):
        if size + 1 + len(line) > limit:
            break
        kept.insert(0, line)
        size += 1 + len(line)
    return "\n".join([head, *kept])


CROSS_STATUS_NAMES = {"planned": "予定", "open": "建てた", "closed": "現渡し済み", "cancelled": "取りやめ"}
CROSS_ORDER = {"planned": 0, "open": 1, "closed": 2}
BROKER_ALIASES = {"gmoクリック": "gmo", "auカブコム": "カブコム", "三菱ufjeスマート": "カブコム", "smbc日興": "日興"}


def broker_key(name: Any) -> str:
    """証券会社の名前の揺れ（「SBI」「SBI証券」）をそろえる。書かれていなければ空。"""
    key = re.sub(r"\s|証券|株式会社", "", unicodedata.normalize("NFKC", str(name or "")).lower())
    return BROKER_ALIASES.get(key, key)


def same_broker(a: Any, b: Any) -> bool:
    """同じ証券会社とみなせるか。どちらかが分からなければ、違うとは言えないので True。"""
    x, y = broker_key(a), broker_key(b)
    return not x or not y or x == y


def find_cross(rows: list[Any], broker: Any, shares: int | None, *, strict: bool = True) -> Any | None:
    """rows（同じ人・銘柄・権利日のクロス）から、言われた証券会社・株数に当たる1件を選ぶ。なければ None。
    証券会社が分からず、どれのことか決められないときは ValueError（strict=False なら先頭を返す）。"""
    exact = [r for r in rows if broker_key(broker) and broker_key(r["broker"]) == broker_key(broker)]
    pool = exact or [r for r in rows if same_broker(r["broker"], broker)]
    hit = [r for r in pool if shares and r["shares"] == shares]
    if strict and len(hit) != 1 and len({broker_key(r["broker"]) for r in pool}) > 1:
        raise ValueError("同じ銘柄を複数の証券会社で建てている（" + "、".join(f"id {r['id']}: {r['broker'] or '不明'} {r['shares'] or '?'}株" for r in pool)
                         + "）。どれのことか本人に確かめ、broker を指定する")
    return next(iter(hit or pool), None)


def overdue_line(store: Store, guild_id: int) -> str:
    """現渡しの報告がないクロスを、1行で知らせる文。なければ空。
    知らせるのは権利付最終日の夜と翌営業日（権利落ち日）の2回だけ（持ち主の決定、2027-01-01）。
    その後も open のままなのは、通年で持つなど、わざとのことがある。同じ日に2回は知らせない。"""
    now = store.now()
    today = now.date().isoformat()
    people: dict[str, list[str]] = {}
    for r in store.list_crosses(guild_id, statuses=("open",)):
        evening = today == r["last_cum_date"] and now.hour >= CROSS_ASK_FROM_HOUR
        if not (evening or today == r["ex_date"]) or r["asked_on"] == today:
            continue
        name = f"{r['company']}({r['code']})" if r["company"] else r["code"]
        people.setdefault(r["user_name"], []).append(name + (f" {r['shares']}株" if r["shares"] else ""))
        store.update_cross(guild_id, r["id"], asked_on=today)
    if not people:
        return ""
    return "⚠️ 現渡しの報告がまだ: " + " / ".join(f"〈{user}〉{'、'.join(names)}" for user, names in people.items())


def add_missing_changes(text: str, changes: list[CrossChange]) -> str:
    """記録・変更したクロスのうち、投稿の本文に出ていないものだけを書き足す。

    読み間違いを人が見つけられるよう、記録を黙って変えない。以前は本文にあっても「記録を変えたもの」の一覧を必ず付けていて、
    同じ内容が2回並び、会話で「出力するな」と言われても止まらなかった（2026-12-23）。"""
    missing: dict[str, dict[str, str]] = {}
    for c in changes:
        if c.user in text and (c.code in text or (c.company and c.company in text)):
            continue
        missing.setdefault(c.user, {})[c.code] = f"- {c.line}"  # 同じ銘柄を続けて変えたら、最後の状態だけ
    blocks = [f"〈{user}〉\n" + "\n".join(lines.values()) for user, lines in missing.items()]
    return "\n\n".join(filter(None, [text, *blocks]))


def result_age(stamp: Any, today: date, tz: Any) -> str:
    """検索結果の日付（ISO 形式）が今日から何日前か（「今日」「3日前」）。読めなければ空。"""
    try:
        day = datetime.fromisoformat(str(stamp)).astimezone(tz).date()
    except (TypeError, ValueError):
        return ""
    days = (today - day).days
    if days < 0:
        return ""
    return "今日" if days == 0 else f"{days}日前"


def fit_chars(lengths: list[int], budget: int, floor: int, ceiling: int) -> int:
    """発言ごとの文字数の上限を決める。短い発言は全部渡し、長い発言だけを切って、合計が budget に収まるようにする
    （ただし floor より短くはしない）。発言が少なければ ceiling まで渡す。"""
    cap = ceiling
    while cap > floor and sum(min(n, cap) for n in lengths) > budget:
        cap = max(floor, int(cap * 0.8))
    return cap


def benefit_reminder_text(r: Any, days_before: int) -> str:
    qty = f"（{r['quantity']}）" if r["quantity"] else ""
    return (
        f"【優待の期限】{r['company']}の{r['content']}{qty}は、有効期限が {r['expires_on']} です（あと{days_before}日）。"
        "使い終わっていたら「使った」と教えてくれれば、記録を更新します。"
    )


def schedule_benefit_reminders(store: Store, guild_id: int, benefit_id: int, *, fallback_channel: int | None) -> list[str]:
    """有効期限の前のリマインダーを作る。送り先はサーバーの知らせの送り先（なければ fallback_channel）。"""
    r = store.get_benefit(guild_id, benefit_id)
    if r is None or r["status"] != "active" or not r["expires_on"]:
        return []
    channel = store.home_channel(guild_id) or fallback_channel
    if channel is None:
        return []
    expires = date.fromisoformat(r["expires_on"])
    now = store.now()
    ids, whens = [], []
    for days in BENEFIT_REMIND_DAYS:
        day = expires - timedelta(days=days)
        due = int(datetime(day.year, day.month, day.day, BENEFIT_REMIND_HOUR, tzinfo=store.tz).timestamp())
        if due <= now.timestamp():
            continue
        rid = store.add_reminder(guild_id=guild_id, channel_id=channel, user_id=r["user_id"],
                                 text=benefit_reminder_text(r, days), due_at=due, mention_user=True)
        ids.append(rid)
        whens.append(store.fmt(due))
    store.update_benefit(guild_id, benefit_id, reminder_ids=json.dumps(ids) if ids else None)
    return whens


def cancel_benefit_reminders(store: Store, guild_id: int, benefit_id: int) -> None:
    r = store.get_benefit(guild_id, benefit_id)
    if r is None or not r["reminder_ids"]:
        return
    for rid in json.loads(r["reminder_ids"]):
        store.cancel_reminder(guild_id, int(rid))
    store.update_benefit(guild_id, benefit_id, reminder_ids=None)


def _cross_label(r: Any) -> str:
    shares = f" {r['shares']}株" if r["shares"] else ""
    broker = f"（{r['broker']}）" if r["broker"] else ""
    return f"{r['code']} {r['company'] or ''}{shares}{broker}".replace("  ", " ")


def schedule_cross_reminders(store: Store, guild_id: int, cross_id: int, *, fallback_channel: int | None) -> list[str]:
    """クロスのリマインダーを作る。予定なら権利付最終日の朝、予定・建てたものは権利落ち日の朝（現渡し）。"""
    r = store.get_cross(guild_id, cross_id)
    if r is None or r["status"] not in ("planned", "open"):
        return []
    channel = store.home_channel(guild_id) or fallback_channel
    if channel is None:
        return []
    plan: list[tuple[str, str]] = []
    if r["status"] == "planned":
        plan.append((r["last_cum_date"], f"【クロス】今日は {_cross_label(r)} の権利付最終日です（権利確定日 {r['record_date']}）。"
                     "建てたら「建てた」と教えてくれれば記録を更新します。"))
    plan.append((r["ex_date"], f"【クロス】今日は {_cross_label(r)} の権利落ち日です。現渡しを忘れずに。"
                 "済んだら「現渡しした」と教えてくれれば記録を更新します。"))
    now = store.now().timestamp()
    today = store.now().date()
    ex = date.fromisoformat(r["ex_date"])
    if r["status"] == "open" and ex < today and (today - ex).days <= CROSS_OVERDUE_DAYS:
        # 権利落ち日を過ぎても現渡しの報告がない（昔の投稿から記録した場合など）: 次の朝に一度だけ確かめる
        nxt = today + timedelta(days=1) if store.now().hour >= CROSS_REMIND_HOUR else today
        plan = [(nxt.isoformat(), f"【クロス】{_cross_label(r)} は権利落ち日（{r['ex_date']}）を過ぎていますが、現渡しの記録がありません。"
                 "現渡しが済んでいたら「現渡しした」と教えてください。まだなら返済期限と貸株料に注意。")]
    ids, whens = [], []
    for day_text, text in plan:
        day = date.fromisoformat(day_text)
        due = int(datetime(day.year, day.month, day.day, CROSS_REMIND_HOUR, tzinfo=store.tz).timestamp())
        if due <= now:
            continue
        ids.append(store.add_reminder(guild_id=guild_id, channel_id=channel, user_id=r["user_id"],
                                      text=text, due_at=due, mention_user=True))
        whens.append(store.fmt(due))
    store.update_cross(guild_id, cross_id, reminder_ids=json.dumps(ids) if ids else None)
    return whens


def cancel_cross_reminders(store: Store, guild_id: int, cross_id: int) -> None:
    r = store.get_cross(guild_id, cross_id)
    if r is None or not r["reminder_ids"]:
        return
    for rid in json.loads(r["reminder_ids"]):
        store.cancel_reminder(guild_id, int(rid))
    store.update_cross(guild_id, cross_id, reminder_ids=None)
