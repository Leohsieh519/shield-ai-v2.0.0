"""`recall`：搜尋使用者的長期記憶、回顧記憶與以前的對話（10 §5.3）。共用的規則見 `memory.py`。

回顧是模型寫的任務摘要，可能轉述了當時讀過的網頁或附件（#281）：包成不可信內容，
並把這回合標成讀過外部內容，`remember` / `forget` 這回合不寫入（記憶投毒防護）。
以前的對話（#734）也一樣，所以只在模型說要查、或記憶與回顧都找不到時才查：
每次都查的話，「忘掉我喜歡貓」這種先 `recall` 再 `forget` 的要求會常常不能寫入。
"""

from collections.abc import Sequence
from datetime import timedelta, timezone
from typing import TYPE_CHECKING

from pydantic import BaseModel, Field

from shield_ai.memory.chats import ChatSearch, chats_block
from shield_ai.memory.episodes import EpisodeStore, StoredEpisode
from shield_ai.memory.incognito import Incognito
from shield_ai.memory.profile import ProfileStore, reads_memory
from shield_ai.memory.retrieval import MAX_ITEMS, context_block, terms, visibilities
from shield_ai.memory.store import MemoryStore
from shield_ai.memory.writes import TurnWrites
from shield_ai.tools.base import Risk, ToolContext, ToolResult, ToolSpec, wrap_untrusted
from shield_ai.tools.builtin.memory import INCOGNITO, MEMORY_OFF, profile_of

if TYPE_CHECKING:
    from shield_ai.tools.registry import ToolDeps


TAIPEI = timezone(timedelta(hours=8))
MAX_EPISODES = 3


def episodes_block(episodes: Sequence[StoredEpisode]) -> str:
    """過去任務的回顧：哪天、做了什麼、產出了什麼（10 §5.3）。"""
    lines = []
    for e in episodes:
        files = f"\n  產出：{'、'.join(e.artifacts)}" if e.artifacts else ""
        day = e.created_at.astimezone(TAIPEI).strftime("%Y-%m-%d")
        lines.append(f"- {day}「{e.title}」：{e.summary}{files}")
    return "過去的任務（回顧記憶）：\n" + wrap_untrusted("\n".join(lines), source="回顧記憶")


class RecallArgs(BaseModel):
    query: str = Field(min_length=1, max_length=100, description="Keywords, separated by spaces")
    chats: bool = Field(
        default=False,
        description="Also search past conversations. True when the user refers to something you "
        "two talked about before; use topic words in `query`, not words like 上次",
    )


def make_recall(
    store: MemoryStore,
    incognito: Incognito,
    writes: TurnWrites,
    profiles: ProfileStore | None = None,
    episodes: EpisodeStore | None = None,
    chats: ChatSearch | None = None,
) -> ToolSpec:
    """`profiles` 有值時遵守 `/設定` 的記憶開關（10 §3）。`episodes` 有值時也查回顧（#281），
    `chats` 有值時也查以前的對話（#734）。"""

    async def recall(args: RecallArgs, ctx: ToolContext) -> ToolResult:
        if ctx.user.id in incognito:
            return ToolResult(INCOGNITO)
        if not reads_memory(await profile_of(profiles, ctx.user.id), bot_dm=ctx.scope.bot_dm):
            return ToolResult(MEMORY_OFF)
        words, allowed = terms(args.query), visibilities(ctx.scope)
        found = await store.search(ctx.user.id, words, visibilities=allowed, limit=MAX_ITEMS * 2)
        past = (
            await episodes.search(ctx.user.id, words, visibilities=allowed, limit=MAX_EPISODES)
            if episodes is not None
            else []
        )
        talked = (
            await chats.search(ctx.user.id, ctx.scope, words)
            if chats is not None and (args.chats or not (found or past))
            else []
        )
        if not found and not past and not talked:
            return ToolResult("沒有找到相關的記憶。")
        parts = [context_block(found)] if found else []
        if past:
            writes.mark_external(ctx.session_id)
            parts.append(episodes_block(past))
        if talked:
            writes.mark_external(ctx.session_id)
            parts.append(chats_block(talked, words))
        return ToolResult("\n\n".join(parts))

    return ToolSpec(
        name="recall",
        description="Search the user's long-term memory, summaries of past tasks and "
        "past conversations.",
        when_to_use=(
            "the user asks what you remember, or mentions something from before that is not in "
            '<user_memory> (including a past task or file, e.g. "that report last time").'
        ),
        when_not_to_use=(
            "basic facts: they are always in <user_memory>; if absent, they are unknown."
        ),
        args_model=RecallArgs,
        func=recall,
        risk=Risk.NONE,
        flag="tools.recall",
        timeout_s=5,
        parallel_safe=True,
    )


def build(deps: "ToolDeps") -> ToolSpec:
    return make_recall(
        deps.memory, deps.incognito, deps.writes, deps.profiles, deps.episodes, deps.chats
    )
