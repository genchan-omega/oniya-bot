"""DeepSeek に渡す関数（ツール）の一覧と説明。動きは、このフォルダの機能ごとのファイルにある。"""

from __future__ import annotations

from typing import Any

from oniya_bot.tools.channels import (
    ANALYZE_DEFAULT_MESSAGES,
    ANALYZE_IMAGE_BUDGET,
    ANALYZE_MAX_MESSAGES,
    READ_CHANNEL_MAX,
)

# 「気にかけること」の声かけ（後から bot が本人に「どうだった？」と聞く）を使うか。2026-12-21 に持ち主の判断で止めた
# （リマインダーの文の「25日」を数えずに「明日の判定」と書くなど、確かめずに書く一言が誤りのもとになったため）。
# False の間は、関数の一覧から声かけの関数と follow_up を外し、自動の登録・送信も行わない
FOLLOWUPS_ENABLED = False
FOLLOWUP_TOOL_NAMES = {"add_followup", "list_followups", "cancel_followup", "set_followups_for_me"}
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
