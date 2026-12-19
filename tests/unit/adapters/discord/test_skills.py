"""`/技能 列表`、`&技能`（#280）。"""

from pathlib import Path
from typing import Any

from shield_ai.adapters.discord.inbound import parse
from shield_ai.adapters.discord.skills import NO_SKILLS, make_skills_command, skills_text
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


class FakeResponse:
    def __init__(self) -> None:
        self.sent: list[tuple[str, dict[str, Any]]] = []

    async def send_message(self, content: str, **kwargs: Any) -> None:
        self.sent.append((content, kwargs))


async def test_list_command_is_ephemeral_and_lists_builtin_skills() -> None:
    skills = load_skills(BUILTIN_DIR, SKILL_TOOL_NAMES)
    group = make_skills_command(skills)
    [command] = group.commands
    interaction = type("I", (), {"response": FakeResponse()})()
    await command.callback(interaction)  # type: ignore[call-arg,arg-type]
    [(content, kwargs)] = interaction.response.sent
    assert kwargs == {"ephemeral": True}
    for name in ("deep-research", "translate", "code-helper", "taiwan-weather-brief"):
        assert f"**{name}**" in content
