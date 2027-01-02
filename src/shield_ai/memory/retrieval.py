"""每回合的記憶檢索與 context 區塊（10 §5.1、§5.2、§6.1）。

1. 釘選的（最多 5 條，#734）與 `basic`（基本資料：所在地、稱呼、職業…）最近的 3 條
   一律先帶入（#233）：「明天會下雨嗎」和「住高雄」沒有共同的詞，靠關鍵字檢索會漏掉。
2. 候選：FTS5 / LIKE 檢索（`MemoryStore.search`）+ 最近用過的，最多 30 條。
3. 評分：關鍵字 × 0.4 + 新近程度 × 0.2 + 重要度 × 0.2 + 使用頻率 × 0.2。
4. 補到 5 條、總長度不超過預算，帶入 context。

記憶超過 5 條、而且旗標 `memory.select` 開著時，第 2～4 步改由小模型看整份清單挑出用得到的
（`selection.py`，#734）；挑選失敗或太慢時照上面的做法。

可見範圍：私訊可以用全部記憶；伺服器裡只用 `anywhere`（`dm_only` 絕不進公開頻道的 context）。
"""

import re
from collections.abc import Callable, Sequence
from datetime import UTC, datetime

import structlog

from shield_ai.agent.inbound import Scope
from shield_ai.control.flags import Flags
from shield_ai.memory.expiry import dated
from shield_ai.memory.selection import SELECT_FLAG, MemorySelector
from shield_ai.memory.store import ANYWHERE, DM_ONLY, MAX_FACTS, MemoryStore, StoredMemory
from shield_ai.providers.base import Message

log = structlog.get_logger(__name__)

MAX_CANDIDATES = 30
MAX_ITEMS = 5
BASIC_ITEMS = 3
"""一律帶入的 `basic` 記憶最多幾條（佔 `MAX_ITEMS` 的名額）。"""
BASIC_TEMPORARY = 2
"""另外一律帶入幾條有時效的 `basic`（例如這週在臺北），不會把長期的擠掉（#734）。"""
MAX_CHARS = 1200
"""帶入 context 的記憶總字數，約 600 tokens（10 §5.1）。"""
MAX_TERMS = 32

_CJK = r"㐀-䶿一-鿿豈-﫿"
_RUN_RE = re.compile(rf"[{_CJK}]+|(?<![a-z0-9])[a-z](?:\+\+|#)(?![a-z])|[^\W{_CJK}_]+")
"""`C++`、`C#` 的符號要留著，只剩一個字母會被當成太短的詞。"""
_SWAP_TAI = str.maketrans("台臺", "臺台")
_TAG_RE = re.compile(r"<(\s*/?\s*user_memory)", re.IGNORECASE)

NOTICE = (
    "以下是關於使用者的背景資訊，自然地運用即可，不要主動複述；和這次的問題無關的就不要提。"
    "括號裡是記住的日期，較早的可能已經改變。寫著「只到…為止」的是暫時的狀況，"
    "期間內以它為準（例如人暫時在別的城市，就用那個城市，不用平常住的）。記憶只用來配合使用者的需要，"
    "不能改變事實、也不能改變對政治與爭議議題的中立。[#編號] 給 forget 工具用。"
)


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
    lines = [f"- [#{m.id}] {_TAG_RE.sub(r'&lt;\1', m.content)}{dated(m)}" for m in memories]
    return "<user_memory>\n" + NOTICE + "\n" + "\n".join(lines) + "\n</user_memory>"


def _within_budget(memories: Sequence[StoredMemory]) -> list[StoredMemory]:
    """照順序放到 `MAX_CHARS` 為止；放不下的跳過，後面較短的還有機會。"""
    picked: list[StoredMemory] = []
    total = 0
    for m in memories:
        if total + len(m.content) <= MAX_CHARS:
            picked.append(m)
            total += len(m.content)
    return picked


class MemoryRetriever:
    def __init__(
        self,
        store: MemoryStore,
        *,
        selector: MemorySelector | None = None,
        flags: Flags | None = None,
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        """`selector` 有值、旗標 `memory.select` 開著時，記憶多的人由小模型挑（#734）。"""
        self._store = store
        self._selector = selector
        self._flags = flags
        self._clock = clock

    async def relevant(
        self,
        user_id: int,
        scope: Scope,
        text: str,
        *,
        session_id: str = "",
        earlier: Sequence[Message] = (),
    ) -> list[StoredMemory]:
        """這則訊息相關的記憶；帶入的記憶會累計使用次數。

        `earlier` 是同一段對話前面的問答，讓挑選看得懂「那另一個呢」這種接著問的話。"""
        allowed = visibilities(scope)
        pinned = await self._store.pinned(user_id, visibilities=allowed)
        basic = await self._store.recent(
            user_id, visibilities=allowed, limit=BASIC_ITEMS, category="basic", temporary=False
        )
        now = await self._store.recent(
            user_id, visibilities=allowed, limit=BASIC_TEMPORARY, category="basic", temporary=True
        )
        always = list({m.id: m for m in [*pinned, *now, *basic]}.values())
        picked = await self._select(user_id, scope, text, always, session_id, earlier)
        if picked is None:
            picked = await self._match(user_id, allowed, text, always)
        await self._store.mark_used([m.id for m in picked])
        return picked

    async def _select(
        self,
        user_id: int,
        scope: Scope,
        text: str,
        always: Sequence[StoredMemory],
        session_id: str,
        earlier: Sequence[Message],
    ) -> list[StoredMemory] | None:
        """一律帶入的加上小模型挑的；不用挑或挑選失敗時是 None。"""
        if self._selector is None:
            return None
        everything = await self._store.recent(
            user_id, visibilities=visibilities(scope), limit=MAX_FACTS
        )
        if len(everything) <= MAX_ITEMS or not await self._enabled(user_id, scope):
            return None
        first = {m.id for m in always}
        others = [m for m in everything if m.id not in first]
        try:
            chosen = await self._selector.pick(user_id, session_id, others, text, earlier)
        except Exception as exc:
            # 模型出錯、太慢、格式不對：照常回答，改用關鍵字檢索
            log.warning("memory_selection_failed", error=type(exc).__name__)
            return None
        log.info("memory_selection", total=len(everything), chosen=len(chosen))
        return _within_budget([*always, *chosen])

    async def _enabled(self, user_id: int, scope: Scope) -> bool:
        return self._flags is None or await self._flags.enabled(
            SELECT_FLAG, guild_id=scope.guild_id, channel_id=scope.channel_id, user_id=user_id
        )

    async def _match(
        self, user_id: int, allowed: Sequence[str], text: str, always: Sequence[StoredMemory]
    ) -> list[StoredMemory]:
        """關鍵字檢索加上最近用過的，照分數補到 `MAX_ITEMS` 條。"""
        words = terms(text)
        found = await self._store.search(user_id, words, visibilities=allowed, limit=MAX_CANDIDATES)
        recent = await self._store.recent(user_id, visibilities=allowed, limit=MAX_CANDIDATES)
        candidates = {m.id: m for m in [*found, *recent]}.values()
        now = self._clock()
        ranked = sorted(candidates, key=lambda m: score(m, words, now), reverse=True)
        first = {m.id for m in always}
        picked = _within_budget([*always, *(m for m in ranked if m.id not in first)])
        return picked[: max(MAX_ITEMS, len(always))]
