"""`/技能 列表`、`&技能`（#280）。"""

from pathlib import Path
from typing import Any

from shield_ai.adapters.discord.inbound import parse
from shield_ai.adapters.discord.skills import (
    NO_SKILLS,
    make_skills_command,
    parse_run,
    skills_text,
)
from shield_ai.skills import BUILTIN_DIR, Skill, load_skills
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

    async def send_message(self, content: str, **kwargs: Any) -> None:
        self.sent.append((content, kwargs))

    async def send_modal(self, modal: Any) -> None:
        self.sent.append(("modal", {"modal": modal}))


async def test_list_command_is_ephemeral_and_lists_builtin_skills() -> None:
    skills = load_skills(BUILTIN_DIR, SKILL_TOOL_NAMES)
    group = make_skills_command(skills)
    [command] = group.commands
    interaction = type("I", (), {"response": FakeResponse()})()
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
    assert sorted(c.value for c in run.parameters[0].choices) == sorted(s.name for s in skills)


async def test_run_without_content_opens_modal_carrying_skill() -> None:
    from discord import app_commands

    from shield_ai.adapters.discord.commands import AskModal

    group = make_skills_command([SKILL], handle=lambda *a, **k: None)  # type: ignore[arg-type,return-value]
    run = group.commands[1]
    interaction = type("I", (), {"response": FakeResponse()})()
    await run.callback(interaction, app_commands.Choice(name="translate", value="translate"))  # type: ignore[call-arg,arg-type]
    [(kind, kwargs)] = interaction.response.sent
    assert kind == "modal" and isinstance(kwargs["modal"], AskModal)
    assert kwargs["modal"]._skill == "translate"
