"""remember / recall / forget：用跑過 migration 的暫存 SQLite（FTS5）。"""

from typing import Any

import pytest
from pydantic import ValidationError

from shield_ai.agent.inbound import Scope, UserRef
from shield_ai.memory.incognito import Incognito
from shield_ai.memory.store import MemoryStore
from shield_ai.tools.base import Risk, ToolContext, ToolResult, ToolSpec
from shield_ai.tools.builtin.memory import (
    INCOGNITO,
    ForgetArgs,
    RecallArgs,
    RememberArgs,
    make_memory_tools,
)

DM = Scope(channel_id=5, bot_dm=True)
GUILD = Scope(channel_id=6, guild_id=7)


def ctx(scope: Scope, user: int = 1) -> ToolContext:
    return ToolContext(session_id="s", user=UserRef(user, "u"), scope=scope)


def tools(store: MemoryStore, incognito: Incognito | None = None) -> dict[str, ToolSpec]:
    return {t.name: t for t in make_memory_tools(store, incognito or Incognito())}


async def call(spec: ToolSpec, args: Any, context: ToolContext) -> ToolResult:
    return await spec.func(args, context)


def remember(content: str, *, sensitive: bool = False, replaces: int | None = None) -> RememberArgs:
    return RememberArgs(content=content, category="fact", sensitive=sensitive, replaces=replaces)


async def test_specs(memory_store: MemoryStore) -> None:
    specs = tools(memory_store)
    assert list(specs) == ["remember", "recall", "forget"]
    assert specs["remember"].risk is Risk.WRITE and specs["forget"].risk is Risk.WRITE
    assert specs["recall"].risk is Risk.NONE
    with pytest.raises(ValidationError):
        RememberArgs(content="x" * 201, category="fact", sensitive=False)


async def test_sensitive_is_dm_only(memory_store: MemoryStore) -> None:
    specs = tools(memory_store)
    stored = await call(specs["remember"], remember("有憂鬱症", sensitive=True), ctx(DM))
    assert "只在私訊中使用" in stored.content
    await call(specs["remember"], remember("不吃辣"), ctx(DM))

    in_guild = await call(specs["recall"], RecallArgs(query="憂鬱 吃辣"), ctx(GUILD))
    assert "不吃辣" in in_guild.content and "憂鬱" not in in_guild.content
    in_dm = await call(specs["recall"], RecallArgs(query="憂鬱症"), ctx(DM))
    assert in_dm.content.startswith("<user_memory>") and "有憂鬱症" in in_dm.content
    other = await call(specs["recall"], RecallArgs(query="不吃辣"), ctx(DM, user=2))
    assert other.content == "沒有找到相關的記憶。"


async def test_forget_only_visible_own_memory(memory_store: MemoryStore) -> None:
    specs = tools(memory_store)
    await call(specs["remember"], remember("有憂鬱症", sensitive=True), ctx(DM))
    [secret] = await memory_store.search(1, ["憂鬱"], visibilities=("dm_only",), limit=1)

    assert (await call(specs["forget"], ForgetArgs(id=secret.id), ctx(GUILD))).is_error
    assert (await call(specs["forget"], ForgetArgs(id=secret.id), ctx(DM, user=2))).is_error
    done = await call(specs["forget"], ForgetArgs(id=secret.id), ctx(DM))
    assert not done.is_error
    assert await memory_store.search(1, ["憂鬱"], visibilities=("dm_only",), limit=1) == []


async def test_full_is_reported(memory_store: MemoryStore, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(memory_store, "_max_facts", 1)
    specs = tools(memory_store)
    await call(specs["remember"], remember("一"), ctx(DM))
    full = await call(specs["remember"], remember("二"), ctx(DM))
    assert full.is_error and "上限" in full.content


async def test_incognito_does_not_touch_memory(memory_store: MemoryStore) -> None:
    incognito = Incognito()
    specs = tools(memory_store, incognito)
    await call(specs["remember"], remember("不吃辣"), ctx(DM))
    assert incognito.toggle(1)

    assert (await call(specs["remember"], remember("養貓"), ctx(DM))).content == INCOGNITO
    assert (await call(specs["recall"], RecallArgs(query="不吃辣"), ctx(DM))).content == INCOGNITO
    [kept] = await memory_store.recent(1, visibilities=("anywhere",), limit=5)
    assert (await call(specs["forget"], ForgetArgs(id=kept.id), ctx(DM))).content == INCOGNITO
    assert [
        m.content for m in await memory_store.recent(1, visibilities=("anywhere",), limit=5)
    ] == ["不吃辣"]
