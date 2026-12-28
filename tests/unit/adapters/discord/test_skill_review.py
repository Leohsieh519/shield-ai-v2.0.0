"""分享到伺服器的技能：`/admin` 的審核與 `/伺服器設定` 的下架（06 §3.4、#322、#651）。"""

import json
from types import SimpleNamespace
from typing import Any

import pytest
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from shield_ai.adapters.discord.server import ServerPanel, ServerSettings, make_server_command
from shield_ai.adapters.discord.skill_review import DENIED, SkillAdminView, share_embed
from shield_ai.adapters.discord.ui.budget import within_limits
from shield_ai.skills import SkillDraft, UserSkills
from shield_ai.skills.custom import SHARE_DUPLICATE, SHARE_MISSING
from shield_ai.storage.guild_settings import GuildSettingsRepo
from shield_ai.storage.skill_shares import Share, SkillShareRepo
from shield_ai.storage.skills import SkillRepo

GUILD = 30
Sessions = async_sessionmaker[AsyncSession]


class FakeInteraction:
    """`sent`：新的訊息；`edited`：按鈕所在訊息的編輯；`refreshed`：面板的重畫。"""

    def __init__(self, *values: str, manage_guild: bool = True, guild_id: int = GUILD) -> None:
        self.user = SimpleNamespace(id=5)
        self.guild_id = guild_id
        self.permissions = SimpleNamespace(manage_guild=manage_guild)
        self.client = SimpleNamespace(
            get_guild=lambda i: SimpleNamespace(name="測試伺服器") if i == GUILD else None
        )
        self.data = {"values": list(values)}
        self.sent: list[tuple[Any, dict[str, Any]]] = []
        self.edited: list[dict[str, Any]] = []
        self.refreshed: list[Any] = []
        self.response = SimpleNamespace(send_message=self._send, edit_message=self._edit)

    async def _send(self, content: str | None = None, **kwargs: Any) -> None:
        self.sent.append((content, kwargs))

    async def _edit(self, **kwargs: Any) -> None:
        self.edited.append(kwargs)

    async def edit_original_response(self, *, view: Any) -> None:
        self.refreshed.append(view)


@pytest.fixture
def skills(db_sessions: Sessions) -> UserSkills:
    return UserSkills(SkillRepo(db_sessions), SkillShareRepo(db_sessions), None, None, builtin=[])


async def shared(skills: UserSkills, user_id: int = 1, body: str = "先問期間") -> Share:
    draft = SkillDraft("週報", "整理週報時使用", body)
    old = next(iter(await skills.owned(user_id)), None)
    assert (
        await skills.save(
            user_id, draft, guild_id=None, channel_id=1, skill_id=old.id if old else None
        )
        is None
    )
    [mine] = await skills.owned(user_id)
    assert await skills.share(user_id, mine.id, GUILD) is None
    return next(s for s in await skills.pending(GUILD) if s.owner_id == user_id)


async def open_panel(db_sessions: Sessions, skills: UserSkills) -> tuple[ServerPanel, Any]:
    interaction: Any = FakeInteraction()
    settings = ServerSettings(GuildSettingsRepo(db_sessions))
    await make_server_command(settings, None, skills).callback(interaction)  # type: ignore[call-arg]
    view = interaction.sent[0][1]["view"]
    view.page = view.panel.page("skills", "guild_admin")
    assert within_limits(view.render())
    return view, interaction


def select(view: Any, action: str) -> Any:
    found = [
        c for c in view.walk_children() if (getattr(c, "custom_id", "") or "").endswith(action)
    ]
    return found[0] if found else None


async def is_developer(interaction: Any) -> bool:
    return bool(interaction.user.id == 5)


async def open_admin(skills: UserSkills) -> tuple[SkillAdminView, Any]:
    interaction: Any = FakeInteraction()
    view = SkillAdminView(skills, is_developer)
    await view.show(interaction)
    assert interaction.sent[0][1]["ephemeral"]
    assert within_limits(view)
    return view, interaction


async def review(view: Any, action: str, share_id: int) -> Any:
    """從選單打開一個分享，回傳審核的按鈕。"""
    interaction: Any = FakeInteraction(str(share_id))
    await select(view, action).callback(interaction)
    [(_, kwargs)] = interaction.sent
    assert kwargs["ephemeral"]
    return kwargs["view"]


async def test_developer_reads_full_text_then_approves(
    db_sessions: Sessions, skills: UserSkills
) -> None:
    share = await shared(skills, body="第一步\n" * 5)
    admin, opened = await open_admin(skills)
    assert select(admin, "approved") is None
    assert "測試伺服器" in select(admin, "pending").options[0].description
    assert "第一步\n第一步" in (share_embed(share).description or "")

    buttons = await review(admin, "pending", share.id)
    assert [b.label for b in buttons.children] == ["核准", "拒絕"]
    pressed: Any = FakeInteraction()
    await buttons.approve.callback(pressed)
    assert "已核准" in pressed.edited[0]["content"] and pressed.edited[0]["view"] is None
    assert [s.id for s in await skills.approved(GUILD)] == [share.id]
    # 清單跟著更新
    refreshed = json.dumps(opened.refreshed[-1].to_components(), ensure_ascii=False)
    assert "沒有等待審核的技能" in refreshed
    assert select(admin, "pending") is None

    # 核准錯了，Developer 也可以下架
    buttons = await review(admin, "approved", share.id)
    assert [b.label for b in buttons.children] == ["下架"]
    await buttons.unshare.callback(FakeInteraction())
    assert await skills.approved(GUILD) == []


async def test_developer_sees_every_guild(skills: UserSkills) -> None:
    await shared(skills)
    other = await shared(skills, user_id=2)
    assert await skills.share(2, other.skill_id, 31) is None
    admin, _ = await open_admin(skills)
    described = [o.description for o in select(admin, "pending").options]
    assert [d.split("｜")[0] for d in described] == ["測試伺服器", "測試伺服器", "伺服器 31"]
    assert await skills.pending_count() == 3


async def test_reject(skills: UserSkills) -> None:
    share = await shared(skills)
    admin, _ = await open_admin(skills)
    buttons = await review(admin, "pending", share.id)
    await buttons.reject.callback(FakeInteraction())
    assert await skills.pending(GUILD) == [] and await skills.approved(GUILD) == []


async def test_only_developer_can_press(skills: UserSkills) -> None:
    share = await shared(skills)
    admin, _ = await open_admin(skills)
    buttons = await review(admin, "pending", share.id)
    manager: Any = FakeInteraction()
    manager.user.id = 6  # 有「管理伺服器」權限，但不是 Developer
    assert not await buttons.interaction_check(manager)
    assert not await admin.interaction_check(manager)
    assert await buttons.interaction_check(FakeInteraction())


async def test_manager_can_only_unshare(db_sessions: Sessions, skills: UserSkills) -> None:
    share = await shared(skills)
    panel, _ = await open_panel(db_sessions, skills)
    assert select(panel, "pending") is None and select(panel, "approved") is None
    # 直接送等待中的編號也打不開
    forged: Any = FakeInteraction(str(share.id))
    await panel._open_share(forged, share.id)
    assert forged.sent == [(SHARE_MISSING, {"ephemeral": True})]

    assert await skills.approve(GUILD, share.id, actor_id=5) is None
    panel, opened = await open_panel(db_sessions, skills)
    buttons = await review(panel, "approved", share.id)
    assert [b.label for b in buttons.children] == ["下架"]
    for other in (FakeInteraction(manage_guild=False), FakeInteraction(guild_id=31)):
        assert not await buttons.interaction_check(other)
        assert other.sent == [(DENIED, {"ephemeral": True})]
    assert await buttons.interaction_check(FakeInteraction())
    await buttons.unshare.callback(FakeInteraction())
    assert await skills.approved(GUILD) == []
    refreshed = json.dumps(opened.refreshed[-1].to_components(), ensure_ascii=False)
    assert "已核准：0 / 20 個" in refreshed


async def test_resubmitted_while_reviewing_is_not_approved(skills: UserSkills) -> None:
    seen = await shared(skills)
    admin, _ = await open_admin(skills)
    buttons = await review(admin, "pending", seen.id)
    await shared(skills, body="沒看過的內容")
    pressed: Any = FakeInteraction()
    await buttons.approve.callback(pressed)
    assert SHARE_MISSING in pressed.edited[0]["content"]
    assert await skills.approved(GUILD) == []
    # 清單還列著舊的編號時，選了也只會說已經處理過
    stale: Any = FakeInteraction(str(seen.id))
    await admin._open(stale, seen.id)
    assert stale.sent == [(SHARE_MISSING, {"ephemeral": True})]


async def test_same_name_cannot_be_approved(skills: UserSkills) -> None:
    first, second = await shared(skills), await shared(skills, user_id=2)
    assert await skills.approve(GUILD, first.id, actor_id=5) is None
    admin, _ = await open_admin(skills)
    buttons = await review(admin, "pending", second.id)
    pressed: Any = FakeInteraction()
    await buttons.approve.callback(pressed)
    assert SHARE_DUPLICATE in pressed.edited[0]["content"]
    assert "view" not in pressed.edited[0]  # 下架原本的之後還能再按


def test_embed_shows_raw_text_within_limits() -> None:
    body = "```" * 1333 + "x"
    share = Share(1, 1, 2, "pending", "_" * 32, "說" * 100, body, GUILD)
    embed = share_embed(share)
    assert embed.description is not None and len(embed.description) <= 4096
    # 內文不能提早結束程式碼區塊
    assert embed.description.count("```") == 2
    assert len(embed) <= 6000
