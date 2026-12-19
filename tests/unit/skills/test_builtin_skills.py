"""內建 Skill 都要通過格式檢查（#280，Will 在 #309 的建議）。

格式錯誤在執行時只會記 warning 並略過，沒有這個測試就沒人發現。
"""

from structlog.testing import capture_logs

from shield_ai.skills import BUILTIN_DIR, load_skills
from shield_ai.tools.registry import SKILL_TOOL_NAMES


def test_every_builtin_skill_parses() -> None:
    folders = sorted(p.name for p in BUILTIN_DIR.iterdir() if (p / "SKILL.md").is_file())
    with capture_logs() as logs:
        skills = load_skills(BUILTIN_DIR, SKILL_TOOL_NAMES)
    assert [e for e in logs if e["event"] == "skill_skipped"] == []
    assert [s.name for s in skills] == folders
    assert folders == ["code-helper", "deep-research", "taiwan-weather-brief", "translate"]
