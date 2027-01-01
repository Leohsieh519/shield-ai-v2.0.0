"""自訂助理的檢查、審查與儲存（01 §5.11、#724）。"""

import asyncio
from datetime import UTC, datetime
from typing import Any

import pytest
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from shield_ai.assistants import AssistantDraft, UserAssistants
from shield_ai.assistants.custom import (
    BAD_ICON,
    BAD_NAME,
    BAD_PERSONA,
    BLOCKED,
    DEFAULT_ICON,
    DUPLICATE,
    FULL,
    MAX_PER_USER,
    MISSING,
    UNAVAILABLE,
)
from shield_ai.safety.moderation.base import ModerationUnavailable
from shield_ai.safety.moderation.categories import Action, Category
from shield_ai.safety.moderation.moderator import Verdict
from shield_ai.storage.assistants import AssistantRepo, user_key

ME, OTHER = 1, 2
DRAFT = AssistantDraft("英文老師", "🎓", "有耐心，先稱讚再糾正文法。")
NOW = datetime(2027, 1, 1, tzinfo=UTC)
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


def make(sessions: Sessions, moderator: FakeModerator | None = None) -> UserAssistants:
    return UserAssistants(AssistantRepo(sessions), moderator or FakeModerator(), None)  # type: ignore[arg-type]


async def save(
    assistants: UserAssistants, draft: AssistantDraft = DRAFT, user: int = ME, **kw: Any
) -> str | None:
    return await assistants.save(user, draft, guild_id=7, channel_id=8, **kw)


async def test_saved_assistant_is_only_visible_to_its_owner(db_sessions: Sessions) -> None:
    moderator = FakeModerator()
    assistants = make(db_sessions, moderator)
    assert await save(assistants) is None
    [found] = await assistants.owned(ME)
    assert (found.name, found.icon, found.persona) == (DRAFT.name, DRAFT.icon, DRAFT.persona)
    assert found.model_id is None
    assert await assistants.owned(OTHER) == []
    assert DRAFT.name in moderator.checked[0] and DRAFT.persona in moderator.checked[0]
    # 別人不能改也不能刪
    assert await save(assistants, user=OTHER, assistant_id=found.id) == MISSING
    assert not await assistants.delete(OTHER, found.id)
    assert len(await assistants.owned(ME)) == 1


@pytest.mark.parametrize(
    ("draft", "problem"),
    [
        (AssistantDraft("", "🎓", "x"), BAD_NAME),
        (AssistantDraft("a b", "🎓", "x"), BAD_NAME),
        (AssistantDraft("<@123>", "🎓", "x"), BAD_NAME),
        (AssistantDraft("[a](b)", "🎓", "x"), BAD_NAME),
        (AssistantDraft("字" * 21, "🎓", "x"), BAD_NAME),
        (AssistantDraft("a", "老師", "x"), BAD_ICON),
        (AssistantDraft("a", "<:x:1>", "x"), BAD_ICON),
        (AssistantDraft("a", "# 🎓", "x"), BAD_ICON),
        (AssistantDraft("a", "🎓" * 11, "x"), BAD_ICON),
        (AssistantDraft("a", "🎓", " "), BAD_PERSONA),
        (AssistantDraft("a", "🎓", "字" * 1501), BAD_PERSONA),
    ],
)
async def test_invalid_draft_is_refused(
    db_sessions: Sessions, draft: AssistantDraft, problem: str
) -> None:
    moderator = FakeModerator()
    assistants = make(db_sessions, moderator)
    assert await save(assistants, draft) == problem
    assert await assistants.owned(ME) == [] and moderator.checked == []


@pytest.mark.parametrize("icon", ["🎓", "❤️", "👩🏽‍🏫", "🇹🇼", ""])
async def test_icons(db_sessions: Sessions, icon: str) -> None:
    assistants = make(db_sessions)
    assert await save(assistants, AssistantDraft("a", icon, "x")) is None
    assert (await assistants.owned(ME))[0].icon == (icon or DEFAULT_ICON)


@pytest.mark.parametrize(
    ("moderator", "problem"),
    [(FakeModerator(Action.BLOCK), BLOCKED), (FakeModerator(broken=True), UNAVAILABLE)],
)
async def test_refused_content_is_not_saved(
    db_sessions: Sessions, moderator: FakeModerator, problem: str
) -> None:
    assistants = make(db_sessions)
    assert await save(assistants) is None
    [found] = await assistants.owned(ME)
    refused = make(db_sessions, moderator)
    changed = AssistantDraft("英文老師", "🎓", "違規內容")
    assert await save(refused, changed, assistant_id=found.id) == problem
    assert await refused.owned(ME) == [found]  # 原本的還在


async def test_names_are_unique_per_owner_and_limited(db_sessions: Sessions) -> None:
    assistants = make(db_sessions)
    assert await save(assistants, AssistantDraft("Tutor", "🎓", "x")) is None
    assert await save(assistants, AssistantDraft("tutor", "🎓", "x")) == DUPLICATE
    assert await save(assistants, AssistantDraft("tutor", "🎓", "x"), user=OTHER) is None
    [found] = await assistants.owned(ME)
    assert await save(assistants, AssistantDraft("TUTOR", "🎓", "y"), assistant_id=found.id) is None
    # 同時送出也不會超過上限
    drafts = [AssistantDraft(f"a{n}", "🎓", "x") for n in range(MAX_PER_USER)]
    results = await asyncio.gather(*(save(assistants, d) for d in drafts))
    assert results.count(FULL) == 1 and len(await assistants.owned(ME)) == MAX_PER_USER


async def test_choice_is_per_user_and_place_and_ends_with_the_assistant(
    db_sessions: Sessions,
) -> None:
    repo, assistants = AssistantRepo(db_sessions), make(db_sessions)
    assert await save(assistants) is None
    [found] = await assistants.owned(ME)
    key = user_key(found.id)
    await repo.choose(ME, 10, "builtin:x")
    await repo.choose(ME, 10, key)  # 換成另一個
    await repo.choose(ME, 11, "builtin:x")
    await repo.choose(OTHER, 10, "builtin:x")
    assert await repo.chosen(ME, 10) == key
    await repo.choose(OTHER, 10, None)
    assert await repo.chosen(OTHER, 10) is None
    assert await assistants.delete(ME, found.id)
    assert await repo.chosen(ME, 10) is None and await repo.chosen(ME, 11) == "builtin:x"
    # 新建的不會用到舊的編號：不會接到舊助理的對話
    assert await save(assistants) is None
    assert (await assistants.owned(ME))[0].id != found.id
