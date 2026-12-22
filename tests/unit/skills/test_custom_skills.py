"""使用者自建 Skill 的檢查、審查與儲存（06 §3.4、#322）。"""

import asyncio
from typing import Any

import pytest
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from shield_ai.safety.moderation.base import ModerationUnavailable
from shield_ai.safety.moderation.categories import Action, Category
from shield_ai.safety.moderation.moderator import Verdict
from shield_ai.skills import SkillDraft, UserSkills
from shield_ai.skills.custom import (
    BAD_BODY,
    BAD_DESCRIPTION,
    BAD_NAME,
    BLOCKED,
    BUILTIN_NAME,
    DUPLICATE,
    FULL,
    MAX_PER_USER,
    MISSING,
    UNAVAILABLE,
)
from shield_ai.storage.skills import SkillRepo

ME, OTHER = 1, 2
DRAFT = SkillDraft("週報整理", "整理週報時使用", "1. 先問期間\n2. 列重點")
Sessions = async_sessionmaker[AsyncSession]


class FakeModerator:
    def __init__(self, action: Action = Action.ALLOW, *, broken: bool = False) -> None:
        self.action = action
        self.broken = broken
        self.checked: list[str] = []

    async def check(self, text: str, *, allow_fail_open: bool = True) -> Verdict:
        assert not allow_fail_open  # 存下來會一直用：fail-open 期間也不放行
        self.checked.append(text)
        if self.broken:
            raise ModerationUnavailable("HTTP 503")
        return Verdict(self.action, frozenset({Category.HATE}), "stub")


class Violations:
    def __init__(self) -> None:
        self.events: list[Any] = []

    async def record(self, event: Any) -> None:
        self.events.append(event)


def make(
    sessions: Sessions, moderator: FakeModerator | None = None, violations: Any = None
) -> UserSkills:
    return UserSkills(
        SkillRepo(sessions),
        moderator or FakeModerator(),  # type: ignore[arg-type]
        violations,
        builtin=["translate"],
    )


async def save(skills: UserSkills, draft: SkillDraft = DRAFT, user: int = ME, **kw: Any) -> Any:
    return await skills.save(user, draft, guild_id=7, channel_id=8, **kw)


async def test_saved_skill_is_only_visible_to_owner(db_sessions: Sessions) -> None:
    moderator = FakeModerator()
    skills = make(db_sessions, moderator)
    assert await save(skills) is None
    [skill] = await skills.available(ME)
    assert (skill.name, skill.description, skill.body) == (
        DRAFT.name,
        DRAFT.description,
        DRAFT.body,
    )
    assert skill.tools == () and skill.references() == []
    assert await skills.available(OTHER) == []
    # 名稱、說明與內容都有審查
    assert all(t in moderator.checked[0] for t in (DRAFT.name, DRAFT.description, DRAFT.body))


@pytest.mark.parametrize(
    ("draft", "problem"),
    [
        (SkillDraft("", "d", "b"), BAD_NAME),
        (SkillDraft("a b", "d", "b"), BAD_NAME),
        (SkillDraft("a\nb", "d", "b"), BAD_NAME),
        (SkillDraft("**a**", "d", "b"), BAD_NAME),
        (SkillDraft("字" * 33, "d", "b"), BAD_NAME),
        (SkillDraft("Translate", "d", "b"), BUILTIN_NAME),
        (SkillDraft("ｔranslate", "d", "b"), BUILTIN_NAME),  # 全形字
        (SkillDraft("a", " ", "b"), BAD_DESCRIPTION),
        (SkillDraft("a", "一\n- fake: 二", "b"), BAD_DESCRIPTION),
        (SkillDraft("a", "字" * 101, "b"), BAD_DESCRIPTION),
        (SkillDraft("a", "d", " "), BAD_BODY),
        (SkillDraft("a", "d", "字" * 4001), BAD_BODY),
    ],
)
async def test_invalid_draft_is_refused(
    db_sessions: Sessions, draft: SkillDraft, problem: str
) -> None:
    moderator = FakeModerator()
    skills = make(db_sessions, moderator)
    assert await save(skills, draft) == problem
    assert await skills.owned(ME) == [] and moderator.checked == []


async def test_blocked_content_is_not_saved_and_counts_as_violation(db_sessions: Sessions) -> None:
    violations = Violations()
    skills = make(db_sessions, FakeModerator(Action.BLOCK), violations)
    assert await save(skills) == BLOCKED
    assert await skills.owned(ME) == []
    [event] = violations.events
    assert (event.user_id, event.guild_id, event.channel_id, event.target) == (ME, 7, 8, "input")


async def test_warned_content_is_saved_and_recorded(db_sessions: Sessions) -> None:
    violations = Violations()
    skills = make(db_sessions, FakeModerator(Action.WARN), violations)
    assert await save(skills) is None
    assert len(await skills.owned(ME)) == 1 and len(violations.events) == 1


async def test_nothing_is_saved_when_moderation_is_unavailable(db_sessions: Sessions) -> None:
    skills = make(db_sessions, FakeModerator(broken=True))
    assert await save(skills) == UNAVAILABLE
    assert await skills.owned(ME) == []


async def test_edit_is_moderated_and_limited_to_owner(db_sessions: Sessions) -> None:
    skills = make(db_sessions)
    await save(skills)
    [mine] = await skills.owned(ME)
    changed = SkillDraft("週報", "新的說明", "新的內容")
    assert await save(skills, changed, OTHER, skill_id=mine.id) == MISSING
    blocked = make(db_sessions, FakeModerator(Action.BLOCK))
    assert await save(blocked, changed, skill_id=mine.id) == BLOCKED
    assert await skills.owned(ME) == [mine]

    assert await save(skills, changed, skill_id=mine.id) is None
    [edited] = await skills.owned(ME)
    assert (edited.id, edited.name, edited.body) == (mine.id, "週報", "新的內容")


async def test_duplicate_names(db_sessions: Sessions) -> None:
    skills = make(db_sessions)
    await save(skills)
    assert await save(skills) == DUPLICATE
    assert await save(skills, user=OTHER) is None  # 別人可以同名
    await save(skills, SkillDraft("另一個", "d", "b"))
    other = next(s for s in await skills.owned(ME) if s.name == "另一個")
    assert await save(skills, skill_id=other.id) == DUPLICATE


async def test_limit_holds_for_concurrent_saves(db_sessions: Sessions) -> None:
    skills = make(db_sessions)
    for i in range(MAX_PER_USER - 1):
        assert await save(skills, SkillDraft(f"s{i}", "d", "b")) is None
    results = await asyncio.gather(
        *(save(skills, SkillDraft(name, "d", "b")) for name in ("x", "y"))
    )
    assert sorted(results, key=str) == sorted([None, FULL], key=str)
    first = (await skills.owned(ME))[0]
    # 滿了還是可以修改原本的
    assert await save(skills, SkillDraft(first.name, "改", "b"), skill_id=first.id) is None


async def test_delete_is_limited_to_owner(db_sessions: Sessions) -> None:
    skills = make(db_sessions)
    await save(skills)
    [mine] = await skills.owned(ME)
    assert not await skills.delete(OTHER, mine.id)
    assert await skills.delete(ME, mine.id)
    assert await skills.owned(ME) == [] and not await skills.delete(ME, mine.id)
