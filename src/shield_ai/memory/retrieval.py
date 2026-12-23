"""每回合的記憶檢索與 context 區塊（10 §5.1、§5.2、§6.1）。

1. `basic`（基本資料：所在地、稱呼、職業…）最近的 3 條一律先帶入（#233）：
   「明天會下雨嗎」和「住高雄」沒有共同的詞，靠關鍵字檢索會漏掉。
2. 候選：FTS5 / LIKE 檢索（`MemoryStore.search`）+ 最近用過的，最多 30 條。
3. 評分：關鍵字 × 0.4 + 新近程度 × 0.2 + 重要度 × 0.2 + 使用頻率 × 0.2。
4. 補到 5 條、總長度不超過預算，帶入 context。重排（Jev / 小模型）是 P4。

可見範圍：私訊可以用全部記憶；伺服器裡只用 `anywhere`（`dm_only` 絕不進公開頻道的 context）。
"""

import re
from collections.abc import Callable, Sequence
from datetime import UTC, datetime

from shield_ai.agent.inbound import Scope
from shield_ai.memory.store import ANYWHERE, DM_ONLY, MemoryStore, StoredMemory

MAX_CANDIDATES = 30
MAX_ITEMS = 5
BASIC_ITEMS = 3
"""一律帶入的 `basic` 記憶最多幾條（佔 `MAX_ITEMS` 的名額）。"""
MAX_CHARS = 1200
"""帶入 context 的記憶總字數，約 600 tokens（10 §5.1）。"""
MAX_TERMS = 32

_CJK = r"㐀-䶿一-鿿豈-﫿"
_RUN_RE = re.compile(rf"[{_CJK}]+|(?<![a-z0-9])[a-z](?:\+\+|#)(?![a-z])|[^\W{_CJK}_]+")
"""`C++`、`C#` 的符號要留著，只剩一個字母會被當成太短的詞。"""
_SWAP_TAI = str.maketrans("台臺", "臺台")
_TAG_RE = re.compile(r"<(\s*/?\s*user_memory)", re.IGNORECASE)

NOTICE = "以下是關於使用者的背景資訊，自然地運用即可，不要主動複述；[#編號] 給 forget 工具用。"


def visibilities(scope: Scope) -> tuple[str, ...]:
    # 只看 bot_dm，不看 guild_id：群組私訊沒有 guild，但頻道裡有其他人
    return (ANYWHERE, DM_ONLY) if scope.bot_dm else (ANYWHERE,)


def terms(text: str) -> list[str]:
    """把訊息切成檢索用的詞。

    英數字以連續的一段為一個詞；中文沒有空白，兩、三個字的一段直接當一個詞，
    更長的切成兩字一組（「明天台中天氣」→「明天」「天台」「台中」…），
    否則句子裡的「台中」對不到記憶裡的「住台中」。一個字的詞不用（太常見）。
    「台」與「臺」混用：有這個字的詞，兩種寫法都查（#490）。
    詞太多時留前半與後半：貼了長文章、或回覆較舊的卡片時（前面會加上那張卡片的問答），
    使用者自己的問題在最後面（#545）。
    """
    found: list[str] = []
    for run in _RUN_RE.findall(text.casefold()):
        if len(run) < 2:
            continue
        if re.match(rf"[{_CJK}]", run) and len(run) > 3:
            found.extend(run[i : i + 2] for i in range(len(run) - 1))
        else:
            found.append(run)
    words = list(dict.fromkeys(found))
    if len(words) > MAX_TERMS:
        half = MAX_TERMS // 2
        last = list(dict.fromkeys(reversed(found)))[:half]
        words = [w for w in words if w not in last][:half] + last[::-1]
    others = [w.translate(_SWAP_TAI) for w in words if "台" in w or "臺" in w]
    return list(dict.fromkeys([*words, *others]))


def score(memory: StoredMemory, words: Sequence[str], now: datetime) -> float:
    content = memory.content.casefold().replace("臺", "台")
    wanted = {w.replace("臺", "台") for w in words}  # 同一個詞的兩種寫法只算一個
    keyword = sum(w in content for w in wanted) / len(wanted) if wanted else 0.0
    last = memory.last_used_at or memory.created_at
    recency = 1 / (1 + max((now - last).total_seconds(), 0) / 86400 / 30)
    frequency = min(memory.use_count, 10) / 10
    return keyword * 0.4 + recency * 0.2 + memory.importance * 0.2 + frequency * 0.2


def context_block(memories: Sequence[StoredMemory]) -> str:
    """包在 `<user_memory>` 裡（10 §5.1）。內容裡的假標記會被跳脫，不能提早結束區塊。"""
    lines = [f"- [#{m.id}] " + _TAG_RE.sub(r"&lt;\1", m.content) for m in memories]
    return "<user_memory>\n" + NOTICE + "\n" + "\n".join(lines) + "\n</user_memory>"


class MemoryRetriever:
    def __init__(
        self, store: MemoryStore, *, clock: Callable[[], datetime] = lambda: datetime.now(UTC)
    ) -> None:
        self._store = store
        self._clock = clock

    async def relevant(self, user_id: int, scope: Scope, text: str) -> list[StoredMemory]:
        """這則訊息相關的記憶，最多 `MAX_ITEMS` 條；帶入的記憶會累計使用次數。"""
        allowed = visibilities(scope)
        words = terms(text)
        basic = await self._store.recent(
            user_id, visibilities=allowed, limit=BASIC_ITEMS, category="basic"
        )
        found = await self._store.search(user_id, words, visibilities=allowed, limit=MAX_CANDIDATES)
        recent = await self._store.recent(user_id, visibilities=allowed, limit=MAX_CANDIDATES)
        candidates = {m.id: m for m in [*found, *recent]}.values()
        now = self._clock()
        picked: list[StoredMemory] = []
        total = 0
        ranked = sorted(candidates, key=lambda m: score(m, words, now), reverse=True)
        first = {m.id for m in basic}
        for m in [*basic, *(m for m in ranked if m.id not in first)]:
            if len(picked) == MAX_ITEMS:
                break
            if total + len(m.content) > MAX_CHARS:
                continue
            picked.append(m)
            total += len(m.content)
        await self._store.mark_used([m.id for m in picked])
        return picked
