from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from shield_ai.control.access import (
    BETA_MODE,
    BETA_REPLY,
    KILL_SWITCH,
    MAINTENANCE,
    MAINTENANCE_REPLY,
    AccessControl,
    Role,
    beta_reply,
)
from shield_ai.storage import access as access_storage
from shield_ai.storage.access import AccessRepo
from shield_ai.storage.audit import AuditRepo, Change
from shield_ai.storage.models import AuditLog

NOW = datetime(2026, 12, 10, 4, tzinfo=UTC)  # 台灣時間 12:00
OWNER, DEV, USER, OTHER = 1, 2, 3, 4
GUILD, OTHER_GUILD, CHANNEL = 100, 200, 300

PERMANENT = None
COOLDOWN = NOW + timedelta(hours=2)  # 台灣時間 14:00
EXPIRED = NOW - timedelta(minutes=1)


@pytest.fixture
def control(db_sessions: async_sessionmaker[AsyncSession]) -> AccessControl:
    return AccessControl(AccessRepo(db_sessions), owner_ids=[OWNER], clock=lambda: NOW)


@dataclass
class Case:
    id: str
    expected: str | None
    """None 是允許；否則是回覆文字裡要有的字。"""
    user: int = USER
    guild: int | None = GUILD
    modes: tuple[str, ...] = ()
    beta: tuple[tuple[str, int], ...] = ()
    blocks: dict[tuple[str, int], datetime | None] = field(default_factory=dict)


CASES = [
    Case("沒有任何限制", None),
    Case("私訊", None, guild=None),
    # 黑名單：永遠優先，關閉內測模式後仍然有效
    Case("使用者永久封鎖", "你已被停止使用", blocks={("user", USER): PERMANENT}),
    Case("伺服器永久封鎖", "這個伺服器已被停止使用", blocks={("guild", GUILD): PERMANENT}),
    Case("頻道永久封鎖", "這個頻道已被停止使用", blocks={("channel", CHANNEL): PERMANENT}),
    Case("使用者冷卻中", "2026-12-10 14:00（台灣時間）後恢復", blocks={("user", USER): COOLDOWN}),
    Case("冷卻已結束", None, blocks={("user", USER): EXPIRED}),
    Case("別的伺服器被封鎖不影響", None, blocks={("guild", OTHER_GUILD): PERMANENT}),
    Case("私訊不看伺服器黑名單", None, guild=None, blocks={("guild", GUILD): PERMANENT}),
    Case("私訊照樣看頻道黑名單", "這個頻道", guild=None, blocks={("channel", CHANNEL): PERMANENT}),
    Case(
        "永久封鎖優先於冷卻",
        "這個伺服器已被停止使用",
        blocks={("user", USER): COOLDOWN, ("guild", GUILD): PERMANENT},
    ),
    Case(
        "黑名單優先於內測名單",
        "你已被停止使用",
        modes=(BETA_MODE,),
        beta=(("user", USER),),
        blocks={("user", USER): PERMANENT},
    ),
    Case(
        "Developer 也會被黑名單擋下", "你已被停止使用", user=OWNER, blocks={("user", OWNER): None}
    ),
    # 內測模式：使用者名單或伺服器名單其中一個有就可以
    Case("內測：名單是空的也擋（v1 是全部放行）", BETA_REPLY, modes=(BETA_MODE,)),
    Case("內測：使用者在名單", None, modes=(BETA_MODE,), beta=(("user", USER),)),
    Case("內測：伺服器在名單", None, modes=(BETA_MODE,), beta=(("guild", GUILD),)),
    Case("內測：別的伺服器在名單", BETA_REPLY, modes=(BETA_MODE,), beta=(("guild", OTHER_GUILD),)),
    Case("內測：別的使用者在名單", BETA_REPLY, modes=(BETA_MODE,), beta=(("user", OTHER),)),
    Case(
        "內測：私訊只看使用者名單",
        BETA_REPLY,
        guild=None,
        modes=(BETA_MODE,),
        beta=(("guild", GUILD),),
    ),
    Case("內測：私訊、使用者在名單", None, guild=None, modes=(BETA_MODE,), beta=(("user", USER),)),
    Case("內測關閉時名單不影響", None, beta=(("guild", OTHER_GUILD),)),
    # Developer 不用在內測名單中
    Case("內測：主機設定的 Developer 不在名單", None, user=OWNER, modes=(BETA_MODE,)),
    Case("內測：Developer 不在名單", None, user=DEV, modes=(BETA_MODE,)),
    Case("內測：Developer 私訊、不在名單", None, user=DEV, guild=None, modes=(BETA_MODE,)),
    # 緊急停止：所有人都只看到「維護中」
    Case("緊急停止：一般使用者", MAINTENANCE_REPLY, modes=(KILL_SWITCH,)),
    Case("緊急停止：主機設定的 Developer", MAINTENANCE_REPLY, user=OWNER, modes=(KILL_SWITCH,)),
    Case("緊急停止：Developer", MAINTENANCE_REPLY, user=DEV, modes=(KILL_SWITCH,)),
    Case(
        "緊急停止：在內測名單也擋",
        MAINTENANCE_REPLY,
        modes=(KILL_SWITCH, BETA_MODE),
        beta=(("user", USER),),
    ),
    # 維護模式：只有 Developer 能用
    Case("維護：一般使用者", MAINTENANCE_REPLY, modes=(MAINTENANCE,)),
    Case("維護：主機設定的 Developer", None, user=OWNER, modes=(MAINTENANCE,)),
    Case("維護：Developer", None, user=DEV, modes=(MAINTENANCE,)),
    Case("維護 + 內測：Developer 不在名單", None, user=DEV, modes=(MAINTENANCE, BETA_MODE)),
    Case(
        "維護 + 內測：一般使用者在名單",
        MAINTENANCE_REPLY,
        modes=(MAINTENANCE, BETA_MODE),
        beta=(("user", USER),),
    ),
]


@pytest.mark.parametrize("case", CASES, ids=[c.id for c in CASES])
async def test_combination(control: AccessControl, case: Case) -> None:
    await control.set_role(DEV, Role.DEVELOPER, actor_id=OWNER, reason=None)
    for key in case.modes:
        await control.set_runtime(key, True, actor_id=OWNER, reason=None)
    for kind, target in case.beta:
        await control.add_beta(kind, target, actor_id=OWNER, note=None)  # type: ignore[arg-type]
    for (kind, target), until in case.blocks.items():
        await control.add_blacklist(kind, target, actor_id=OWNER, reason="測試", until=until)  # type: ignore[arg-type]

    decision = await control.check(case.user, case.guild, CHANNEL)

    if case.expected is None:
        assert decision.allowed and decision.reason is None
    else:
        assert not decision.allowed
        assert decision.reason is not None and case.expected in decision.reason
        assert "測試" not in decision.reason  # 黑名單原因不給使用者看


def test_beta_reply_tells_how_to_apply() -> None:
    text = beta_reply("https://discord.gg/example", "小明")
    assert text.startswith(BETA_REPLY)
    assert "https://discord.gg/example" in text and "私訊**小明**申請" in text
    assert "私訊管理員申請" in beta_reply("https://discord.gg/example", None)
    assert beta_reply(None, "小明") == BETA_REPLY  # 沒有邀請連結就不提怎麼申請


async def test_mode_turned_off(control: AccessControl) -> None:
    await control.set_runtime(KILL_SWITCH, True, actor_id=OWNER, reason="事故")
    await control.set_runtime(KILL_SWITCH, False, actor_id=OWNER, reason="恢復")
    assert (await control.check(USER, GUILD, CHANNEL)).allowed


async def test_roles(control: AccessControl) -> None:
    # 主機設定的也是 Developer，而且不能取消（#222）
    assert await control.role(OWNER) == Role.DEVELOPER
    assert control.is_builtin(OWNER) and not control.is_builtin(DEV)
    assert await control.role(DEV) == Role.USER
    await control.set_role(DEV, Role.DEVELOPER, actor_id=OWNER, reason="加入團隊")
    assert await control.role(DEV) == Role.DEVELOPER
    await control.set_role(DEV, Role.USER, actor_id=OWNER, reason="離開")
    assert await control.role(DEV) == Role.USER


async def test_lists_for_admin_page(control: AccessControl) -> None:
    # 黑名單只列目前有效的：永久在前，冷卻依到期時間排序，已結束的不列
    await control.add_blacklist("user", USER, actor_id=OWNER, reason="洗版", until=COOLDOWN)
    later = NOW + timedelta(hours=5)
    await control.add_blacklist("guild", GUILD, actor_id=OWNER, reason=None, until=later)
    await control.add_blacklist("channel", CHANNEL, actor_id=OWNER, reason="垃圾", until=None)
    await control.add_blacklist("user", OTHER, actor_id=OWNER, reason="過期", until=EXPIRED)
    assert [(b.kind, b.target_id) for b in await control.blocks()] == [
        ("channel", CHANNEL),
        ("user", USER),
        ("guild", GUILD),
    ]
    assert control.now() == NOW

    assert await control.developers() == []
    await control.set_role(DEV, Role.DEVELOPER, actor_id=OWNER, reason=None)
    await control.set_role(OTHER, Role.DEVELOPER, actor_id=OWNER, reason=None)
    await control.set_role(OTHER, Role.USER, actor_id=OWNER, reason=None)  # 取消後不再列出
    assert await control.developers() == [DEV]


async def test_beta_list(control: AccessControl) -> None:
    assert await control.beta_list() == []
    await control.add_beta("user", USER, actor_id=OWNER, note="朋友")
    await control.add_beta("guild", GUILD, actor_id=OWNER, note=None)
    await control.add_beta("user", OTHER, actor_id=OWNER, note=None)
    await control.add_beta("user", USER, actor_id=OWNER, note="重複")  # 已在名單上，不變
    await control.remove_beta("guild", GUILD, actor_id=OWNER, reason=None)
    await control.add_beta("guild", OTHER_GUILD, actor_id=OWNER, note=None)
    assert [(b.kind, b.target_id, b.note) for b in await control.beta_list()] == [
        ("guild", OTHER_GUILD, None),
        ("user", USER, "朋友"),
        ("user", OTHER, None),
    ]


async def test_modes(control: AccessControl) -> None:
    assert await control.modes() == {KILL_SWITCH: False, MAINTENANCE: False, BETA_MODE: False}
    await control.set_runtime(MAINTENANCE, True, actor_id=OWNER, reason=None)
    await control.set_runtime(KILL_SWITCH, False, actor_id=OWNER, reason=None)
    assert await control.modes() == {KILL_SWITCH: False, MAINTENANCE: True, BETA_MODE: False}


async def test_every_change_is_audited(
    control: AccessControl, db_sessions: async_sessionmaker[AsyncSession]
) -> None:
    await control.set_runtime(MAINTENANCE, True, actor_id=OWNER, reason="升級")
    await control.add_beta("guild", GUILD, actor_id=DEV, note="第一批")
    await control.add_beta("guild", GUILD, actor_id=DEV, note="重複")  # 沒有變更，不寫
    await control.remove_beta("guild", GUILD, actor_id=DEV, reason="結束")
    await control.remove_beta("guild", GUILD, actor_id=DEV, reason="重複")  # 沒有變更，不寫
    await control.add_blacklist("user", USER, actor_id=DEV, reason="洗版", until=COOLDOWN)
    await control.add_blacklist("user", USER, actor_id=DEV, reason="再犯", until=None)
    await control.remove_blacklist("user", USER, actor_id=OWNER, reason="申訴")
    await control.set_role(DEV, Role.DEVELOPER, actor_id=OWNER, reason=None)

    rows = await AuditRepo(db_sessions).recent(20)
    got = [(r.actor_id, r.action, r.target, r.old, r.new, r.reason, r.at) for r in reversed(rows)]
    cooldown = {"reason": "洗版", "until": COOLDOWN.isoformat()}
    permanent = {"reason": "再犯", "until": None}
    assert got == [
        (OWNER, "runtime.set", "runtime:maintenance", None, True, "升級", NOW),
        (DEV, "beta.add", f"guild:{GUILD}", None, True, "第一批", NOW),
        (DEV, "beta.remove", f"guild:{GUILD}", True, None, "結束", NOW),
        (DEV, "blacklist.add", f"user:{USER}", None, cooldown, "洗版", NOW),
        (DEV, "blacklist.add", f"user:{USER}", cooldown, permanent, "再犯", NOW),
        (OWNER, "blacklist.remove", f"user:{USER}", permanent, None, "申訴", NOW),
        (OWNER, "role.set", f"user:{DEV}", None, "developer", None, NOW),
    ]


async def test_change_rolls_back_when_audit_fails(
    control: AccessControl,
    db_sessions: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # 02 §2：每個變更都要有稽核紀錄。稽核寫不進去時，變更也不能生效。
    await control.add_blacklist("user", USER, actor_id=DEV, reason="洗版", until=None)

    def broken_audit(session: AsyncSession, change: Change, old: Any, new: Any, at: Any) -> None:
        session.add(AuditLog(actor_id=None, action=change.action, target=change.target, at=at))

    monkeypatch.setattr(access_storage, "add_audit", broken_audit)
    writes = [
        control.set_runtime(KILL_SWITCH, True, actor_id=OWNER, reason=None),
        control.add_beta("user", USER, actor_id=OWNER, note=None),
        control.remove_blacklist("user", USER, actor_id=OWNER, reason=None),
        control.set_role(DEV, Role.DEVELOPER, actor_id=OWNER, reason=None),
    ]
    for write in writes:
        with pytest.raises(IntegrityError):
            await write
    monkeypatch.undo()

    repo = AccessRepo(db_sessions)
    assert await repo.runtime([KILL_SWITCH]) == {}
    assert not await repo.in_beta(USER, None)
    assert await repo.active_blocks([("user", USER)], NOW) != []  # 黑名單還在
    assert await repo.role(DEV) is None
    assert len(await AuditRepo(db_sessions).recent(20)) == 1  # 只有一開始的 blacklist.add
