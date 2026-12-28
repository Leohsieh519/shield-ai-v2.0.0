"""`/技能 列表`、`&技能`（#280）。"""

from pathlib import Path
from types import SimpleNamespace
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from shield_ai.adapters.discord.inbound import parse
from shield_ai.adapters.discord.skills import (
    CLOSED,
    NO_SKILLS,
    SHARE_NEEDS_GUILD,
    make_skills_command,
    parse_run,
    skills_text,
    wants_form,
)
from shield_ai.skills import BUILTIN_DIR, Skill, SkillDraft, UserSkills, load_skills
from shield_ai.skills.custom import BAD_NAME, MISSING
from shield_ai.storage.skill_shares import SkillShareRepo
from shield_ai.storage.skills import SkillRepo
from shield_ai.tools.registry import SKILL_TOOL_NAMES

SKILL = Skill("translate", "翻譯時使用", "內文", Path("."))


def test_skills_text() -> None:
    assert skills_text([]) == NO_SKILLS
    text = skills_text([SKILL])
    assert "- **translate**：翻譯時使用" in text and "內文" not in text


def test_prefix_alias() -> None:
    for content in ("&技能", "&skill", "&技能 列表"):
        parsed = parse(content, ["&"], is_dm=False)
        assert parsed is not None and parsed.command == "技能", content


def test_parse_run() -> None:
    assert parse_run("") is None
    assert parse_run("列表") is None
    assert parse_run("執行 translate 把這段\n翻成英文") == ("translate", "把這段\n翻成英文")
    assert parse_run("  RUN translate hi") == ("translate", "hi")
    # 名稱後面換行、全形空白也算隔開
    assert parse_run("執行 translate\n第一行\n第二行") == ("translate", "第一行\n第二行")
    assert parse_run("執行\u3000translate\u3000你好") == ("translate", "你好")
    assert parse_run("執行") == ("", "")
    assert parse_run("執行 translate") == ("translate", "")


class FakeResponse:
    def __init__(self) -> None:
        self.sent: list[tuple[str, dict[str, Any]]] = []

    async def send_message(self, content: str = "", *, view: Any = None, **kwargs: Any) -> None:
        if view is not None and not content:  # 列表用文字元件
            content = view.children[0].content
        elif view is not None:
            kwargs["view"] = view
        self.sent.append((content, kwargs))

    async def send_modal(self, modal: Any) -> None:
        self.sent.append(("modal", {"modal": modal}))

    async def edit_message(self, **kwargs: Any) -> None:
        self.sent.append(("edit", kwargs))

    async def defer(self, **kwargs: Any) -> None:
        self.sent.append(("defer", kwargs))


class FakeFollowup:
    def __init__(self) -> None:
        self.sent: list[tuple[str, dict[str, Any]]] = []

    async def send(self, content: str, **kwargs: Any) -> None:
        self.sent.append((content, kwargs))


def make_interaction(user_id: int = 1, guild_id: int | None = 7, installed: bool = True) -> Any:
    return SimpleNamespace(
        response=FakeResponse(),
        followup=FakeFollowup(),
        user=SimpleNamespace(id=user_id),
        guild_id=guild_id,
        channel_id=8,
        is_guild_integration=lambda: installed,
    )


async def complete(command: Any, current: str = "", user_id: int = 1) -> list[str]:
    choices = await command._params["name"].autocomplete(make_interaction(user_id), current)
    return [c.value for c in choices]


async def test_list_command_is_ephemeral_and_lists_builtin_skills() -> None:
    skills = load_skills(BUILTIN_DIR, SKILL_TOOL_NAMES)
    group = make_skills_command(skills)
    [command] = group.commands
    interaction = make_interaction()
    await command.callback(interaction)  # type: ignore[call-arg,arg-type]
    [(content, kwargs)] = interaction.response.sent
    assert kwargs == {"ephemeral": True}
    assert len(skills) == 8
    for skill in skills:
        assert f"**{skill.name}**" in content


async def test_run_command_only_with_handler() -> None:
    skills = load_skills(BUILTIN_DIR, SKILL_TOOL_NAMES)
    assert [c.name for c in make_skills_command(skills).commands] == ["list"]
    group = make_skills_command(skills, handle=lambda *a, **k: None)  # type: ignore[arg-type,return-value]
    assert [c.name for c in group.commands] == ["list", "run"]
    run = group.commands[1]
    assert await complete(run) == [s.name for s in skills]
    assert await complete(run, "PDF") == ["pdf"]


async def test_run_without_content_opens_modal_carrying_skill() -> None:
    from shield_ai.adapters.discord.commands import AskModal

    group = make_skills_command([SKILL], handle=lambda *a, **k: None)  # type: ignore[arg-type,return-value]
    run = group.commands[1]
    interaction = make_interaction()
    await run.callback(interaction, "translate")  # type: ignore[call-arg,arg-type]
    [(kind, kwargs)] = interaction.response.sent
    assert kind == "modal" and isinstance(kwargs["modal"], AskModal)
    assert kwargs["modal"]._skill == "translate"


# ── 使用者自建的 Skill（#322）──

Sessions = async_sessionmaker[AsyncSession]


class Closed:
    async def enabled(self, key: str, **_: Any) -> bool:
        return key != "skills.user"


def user_skills(sessions: Sessions) -> UserSkills:
    return UserSkills(
        SkillRepo(sessions), SkillShareRepo(sessions), None, None, builtin=["translate"]
    )


async def add(skills: UserSkills, name: str = "週報", user_id: int = 1) -> None:
    draft = SkillDraft(name, "整理週報時使用", "先問期間")
    assert await skills.save(user_id, draft, guild_id=None, channel_id=1) is None


def commands(skills: UserSkills, flags: Any = None) -> dict[str, Any]:
    handle: Any = lambda *a, **k: None  # noqa: E731
    group = make_skills_command([SKILL], handle, skills, flags)
    return {c.name: c for c in group.commands}


def fill(modal: Any, **values: str) -> None:
    for name, value in values.items():
        getattr(modal, name)._value = value


def test_wants_form() -> None:
    assert wants_form("建立") and wants_form(" EDIT 週報")
    assert not wants_form("") and not wants_form("列表") and not wants_form("執行 建立 x")


async def test_list_and_autocomplete_show_only_my_own_skills(db_sessions: Sessions) -> None:
    skills = user_skills(db_sessions)
    await add(skills)
    await add(skills, "別人的", user_id=2)
    group = commands(skills)
    interaction = make_interaction()
    await group["list"].callback(interaction)
    [(text, kwargs)] = interaction.response.sent
    assert "**週報**：整理週報時使用" in text and "別人的" not in text
    assert "**translate**" in text and kwargs == {"ephemeral": True}
    assert await complete(group["run"]) == ["週報", "translate"]
    assert await complete(group["edit"]) == ["週報"]


async def test_list_fits_in_one_message(db_sessions: Sessions) -> None:
    skills = user_skills(db_sessions)
    for i in range(10):
        draft = SkillDraft(f"{i}" * 32, "_" * 100, "b")
        assert await skills.save(1, draft, guild_id=None, channel_id=1) is None
    text = skills_text(load_skills(BUILTIN_DIR, SKILL_TOOL_NAMES), await skills.owned(1))
    assert len(text) <= 4000


async def test_closed_flag_hides_own_skills_and_refuses_create(db_sessions: Sessions) -> None:
    skills = user_skills(db_sessions)
    await add(skills)
    group = commands(skills, Closed())
    interaction = make_interaction()
    await group["list"].callback(interaction)
    await group["create"].callback(interaction)
    listed, created = interaction.response.sent
    assert "週報" not in listed[0] and created[0] == CLOSED
    assert await complete(group["run"]) == ["translate"]
    assert await complete(group["edit"]) == ["週報"]  # 還是可以刪掉


async def test_create_saves_and_refusal_keeps_what_was_typed(db_sessions: Sessions) -> None:
    skills = user_skills(db_sessions)
    group = commands(skills)
    interaction = make_interaction()
    await group["create"].callback(interaction)
    modal = interaction.response.sent[0][1]["modal"]
    fill(modal, name="有 空白", description="說明", body="步驟")
    submitted = make_interaction()
    await modal.on_submit(submitted)
    # 審查可能超過 3 秒：先回應
    assert submitted.response.sent == [("defer", {"ephemeral": True, "thinking": True})]
    [(problem, kwargs)] = submitted.followup.sent
    assert problem == BAD_NAME and kwargs["ephemeral"] and await skills.owned(1) == []

    again = make_interaction()
    await kwargs["view"].retry.callback(again)
    modal = again.response.sent[0][1]["modal"]
    assert (modal.name.default, modal.body.default) == ("有 空白", "步驟")
    fill(modal, name="週報", description="說明", body="步驟")
    done = make_interaction()
    await modal.on_submit(done)
    assert "已儲存技能「週報」" in done.followup.sent[0][0]
    assert [s.name for s in await skills.owned(1)] == ["週報"]


async def test_edit_changes_and_deletes_after_confirmation(db_sessions: Sessions) -> None:
    skills = user_skills(db_sessions)
    await add(skills)
    group = commands(skills)
    opened = make_interaction()
    await group["edit"].callback(opened, "週報")
    view = opened.response.sent[0][1]["view"]

    editing = make_interaction()
    await view.edit.callback(editing)
    modal = editing.response.sent[0][1]["modal"]
    assert modal.name.default == "週報" and modal.body.default == "先問期間"
    fill(modal, name="月報", description="說明", body="新步驟")
    await modal.on_submit(make_interaction())
    [changed] = await skills.owned(1)
    assert (changed.name, changed.body) == ("月報", "新步驟")

    deleting = make_interaction()
    await view.delete.callback(deleting)
    assert len(await skills.owned(1)) == 1  # 還沒確認
    confirm = deleting.response.sent[0][1]["view"]
    await confirm.confirm.callback(make_interaction())
    assert await skills.owned(1) == []
    gone = make_interaction()
    await view.edit.callback(gone)
    assert gone.response.sent[0][1]["content"] == MISSING


async def test_cannot_open_someone_elses_skill(db_sessions: Sessions) -> None:
    skills = user_skills(db_sessions)
    await add(skills, user_id=2)
    interaction = make_interaction()
    await commands(skills)["edit"].callback(interaction, "週報")
    assert interaction.response.sent == [(MISSING, {"ephemeral": True})]


# ── 分享到伺服器 ──


async def share(skills: UserSkills, *, name: str = "週報", user_id: int = 1, **where: Any) -> str:
    interaction = make_interaction(user_id, **where)
    await commands(skills)["share"].callback(interaction, name)
    [(text, kwargs)] = interaction.response.sent
    assert kwargs == {"ephemeral": True}
    return str(text)


async def listed(skills: UserSkills, flags: Any = None, **who: Any) -> str:
    interaction = make_interaction(**who)
    await commands(skills, flags)["list"].callback(interaction)
    return str(interaction.response.sent[0][0])


async def test_share_then_everyone_in_the_guild_sees_it(db_sessions: Sessions) -> None:
    skills = user_skills(db_sessions)
    await add(skills)
    assert "已送審" in await share(skills)
    [waiting] = await skills.pending(7)
    assert "（審核中）" in await listed(skills)
    assert "週報" not in await listed(skills, user_id=2)

    assert await skills.approve(7, waiting.id, actor_id=9) is None
    assert "（已分享）" in await listed(skills)
    assert "### 這個伺服器\n- **週報**" in await listed(skills, user_id=2)
    assert await complete(commands(skills)["run"], user_id=2) == ["translate", "週報"]
    assert await complete(commands(skills)["share"], user_id=2) == []
    for elsewhere in (8, None):
        assert "週報" not in await listed(skills, user_id=2, guild_id=elsewhere)
    assert "週報" not in await listed(skills, Closed(), user_id=2)


async def test_share_refusals(db_sessions: Sessions) -> None:
    skills = user_skills(db_sessions)
    await add(skills)
    assert await share(skills, guild_id=None) == SHARE_NEEDS_GUILD
    assert await share(skills, installed=False) == SHARE_NEEDS_GUILD
    assert await share(skills, user_id=2) == MISSING
    closed = make_interaction()
    await commands(skills, Closed())["share"].callback(closed, "週報")
    assert closed.response.sent == [(CLOSED, {"ephemeral": True})]
    assert await skills.pending(7) == []


def test_full_list_fits_in_one_message() -> None:
    from shield_ai.storage.skill_shares import Share
    from shield_ai.storage.skills import StoredSkill

    mine = [StoredSkill(i, "_" * 32, "說" * 100, "b") for i in range(10)]
    shared = [Share(i, i, 2, "approved", "_" * 32, "明" * 100, "b", 7) for i in range(20)]
    statuses = {i: ["approved", "pending"] for i in range(10)}
    builtin = load_skills(BUILTIN_DIR, SKILL_TOOL_NAMES)
    text = skills_text(builtin, mine, shared, statuses)
    assert len(text) <= 4000 and "### 這個伺服器" in text and "明" not in text
