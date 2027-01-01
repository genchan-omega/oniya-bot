"""関数を呼ぶときに渡す情報（どのサーバーで、誰が話しているか）と、チャンネルを読む口の形。"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Protocol

from oniya_bot.storage.models import LoggedMessage


class ChannelSource(Protocol):
    """Discord のチャンネルを読む口（discord_app/channels.py が実装する）。"""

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
