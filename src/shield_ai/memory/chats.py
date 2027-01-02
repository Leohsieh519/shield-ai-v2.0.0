"""從保存的對話原文找出以前聊過的內容（10 §5.3、#734），給 `recall` 用。

- **不另外存摘要或索引**：查的就是對話紀錄，過期、刪除之後就查不到；無痕與「不保存」本來就沒有資料。
- 和 bot 的私訊裡查本人全部的對話；其他地方只查同一個頻道或討論串，
  私人頻道、私訊裡說過的話不會在別的地方被說出來。
- 原文是壓縮過的，不能用 SQL 找，所以讀出最近的幾百輪在程式裡比對。
- 舊的回答可能轉述網頁或附件：給模型時當成不可信內容。
"""

import math
from collections.abc import Sequence
from datetime import timedelta, timezone

from shield_ai.agent.inbound import Scope
from shield_ai.control.flags import Flags
from shield_ai.memory.session import place_id
from shield_ai.storage.conversations import ConversationRepo, StoredTurn
from shield_ai.tools.base import wrap_untrusted

CHATS_FLAG = "memory.chats"
TAIPEI = timezone(timedelta(hours=8))
SCAN_TURNS = 500
"""最多往回查幾輪問答。"""
MAX_FOUND = 3
QUESTION_CHARS = 300
ANSWER_CHARS = 900


def _plain(text: str) -> str:
    return text.casefold().replace("臺", "台")


def rank(turns: Sequence[StoredTurn], words: Sequence[str]) -> list[StoredTurn]:
    """最相關的幾輪，`turns` 由新到舊。越少見的詞分數越高，所以「上次」「推薦」這種到處都有的詞
    不會蓋過真正的主題；分數不到最高分一半的不要。"""
    wanted = {_plain(w) for w in words}
    hits = []
    for turn in turns:
        text = _plain(f"{turn.question}\n{turn.answer}")
        hits.append({w for w in wanted if w in text})
    weight = {w: math.log(1 + len(turns) / n) for w in wanted if (n := sum(w in h for h in hits))}
    scored = [(sum(weight[w] for w in h), t) for h, t in zip(hits, turns, strict=True) if h]
    best = max((s for s, _ in scored), default=0)
    close = [(s, t) for s, t in scored if s >= best / 2]
    return [t for _, t in sorted(close, key=lambda pair: pair[0], reverse=True)[:MAX_FOUND]]


def _excerpt(text: str, words: Sequence[str], limit: int) -> str:
    """太長時只留提到關鍵字的那一段。"""
    if len(text) <= limit:
        return text
    plain = _plain(text)
    found = [i for w in words if (i := plain.find(_plain(w))) >= 0]
    start = min(max(min(found, default=0) - limit // 4, 0), len(text) - limit)
    end = start + limit
    return f"{'…' if start else ''}{text[start:end]}{'…' if end < len(text) else ''}"


def chats_block(turns: Sequence[StoredTurn], words: Sequence[str]) -> str:
    parts = [
        f"[{t.at.astimezone(TAIPEI):%Y-%m-%d}]\n"
        f"使用者：{_excerpt(t.question, words, QUESTION_CHARS)}\n"
        f"助理：{_excerpt(t.answer, words, ANSWER_CHARS)}"
        for t in turns
    ]
    return "以前的對話（原文節錄）：\n" + wrap_untrusted("\n\n".join(parts), source="以前的對話")


class ChatSearch:
    def __init__(self, repo: ConversationRepo, flags: Flags) -> None:
        self._repo = repo
        self._flags = flags

    async def search(self, user_id: int, scope: Scope, words: Sequence[str]) -> list[StoredTurn]:
        if not words or not await self._flags.enabled(
            CHATS_FLAG, guild_id=scope.guild_id, channel_id=scope.channel_id, user_id=user_id
        ):
            return []
        place = None if scope.bot_dm else place_id(scope)
        return rank(await self._repo.turns(user_id, place, SCAN_TURNS), words)
