"""哪些工具呼叫要核准（#279）：只能更嚴、不能更鬆。用真的 SQLite，不打外部 API。"""

from dataclasses import dataclass
from datetime import UTC, datetime

import pytest
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from shield_ai.control.approval import WRITE_KEY, LayeredApproval
from shield_ai.control.flags import FlagScope, LayeredFlags
from shield_ai.storage.flags import FlagRepo
from shield_ai.tools.base import Risk

NOW = datetime(2026, 12, 19, tzinfo=UTC)
DEV, USER, OTHER = 2, 3, 4
GUILD, OTHER_GUILD, CHANNEL = 100, 200, 300
KEY = "require_approval:fetch_url"


@dataclass
class Case:
    id: str
    expected: bool
    rows: dict[tuple[FlagScope, int, str], bool]
    risk: Risk = Risk.READ_EXTERNAL
    guild: int | None = GUILD


CASES = [
    Case("沒有設定：不用核准", False, {}),
    Case("DANGEROUS 一律要核准", True, {}, risk=Risk.DANGEROUS),
    Case(
        "DANGEROUS 設成 False 也關不掉",
        True,
        {("global", 0, "require_approval:fetch_url"): False},
        risk=Risk.DANGEROUS,
    ),
    Case("全域要求", True, {("global", 0, KEY): True}),
    Case("伺服器要求", True, {("guild", GUILD, KEY): True}),
    Case("別的伺服器要求不影響這裡", False, {("guild", OTHER_GUILD, KEY): True}),
    Case(
        "全域要求，伺服器設 False 也取消不了",
        True,
        {("global", 0, KEY): True, ("guild", GUILD, KEY): False},
    ),
    Case("私訊沒有伺服器層，全域照樣有效", True, {("global", 0, KEY): True}, guild=None),
    Case("頻道層不讀", False, {("channel", CHANNEL, KEY): True}),
    Case("使用者層的工具 key 不讀（只有 @write）", False, {("user", USER, KEY): True}),
    Case(
        "WRITE 也先問：WRITE 工具要核准", True, {("user", USER, WRITE_KEY): True}, risk=Risk.WRITE
    ),
    Case("WRITE 也先問：不影響 READ_EXTERNAL", False, {("user", USER, WRITE_KEY): True}),
    Case(
        "WRITE 也先問：別人開的不影響我", False, {("user", OTHER, WRITE_KEY): True}, risk=Risk.WRITE
    ),
    Case(
        "上層要求的 WRITE 工具，使用者沒開也要核准",
        True,
        {("guild", GUILD, KEY): True},
        risk=Risk.WRITE,
    ),
]


@pytest.mark.parametrize("case", CASES, ids=[c.id for c in CASES])
async def test_required(db_sessions: async_sessionmaker[AsyncSession], case: Case) -> None:
    repo = FlagRepo(db_sessions)
    flags = LayeredFlags(repo, defaults={}, clock=lambda: NOW)
    for (scope, scope_id, key), value in case.rows.items():
        await flags.set(scope, scope_id, key, value, actor_id=DEV, reason=None)
    policy = LayeredApproval(repo)
    got = await policy.required(
        "fetch_url", case.risk, guild_id=case.guild, channel_id=CHANNEL, user_id=USER
    )
    assert got is case.expected
