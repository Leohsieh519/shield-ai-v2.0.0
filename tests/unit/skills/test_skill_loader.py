"""`SKILL.md` 的讀取與檢查（06 §3.1、#280）。"""

from pathlib import Path

from structlog.testing import capture_logs

from shield_ai.skills import Skill, load_skills, read_reference

TOOLS = {"web_search", "create_file"}


def write(root: Path, folder: str, text: str) -> Path:
    path = root / folder
    path.mkdir(parents=True)
    (path / "SKILL.md").write_text(text, encoding="utf-8")
    return path


GOOD = """---
name: weekly-report
description: 整理週報時使用
tools: [create_file]
model_role: default
version: 1.2.0
---

# 週報

照 template.md 產出。
"""


def test_loads_skill_and_lists_references(tmp_path: Path) -> None:
    folder = write(tmp_path, "weekly-report", GOOD)
    (folder / "template.md").write_text("# 範本", encoding="utf-8")
    (folder / "examples").mkdir()
    (folder / "examples" / "a.md").write_text("例子", encoding="utf-8")
    [skill] = load_skills(tmp_path, TOOLS)
    assert (skill.name, skill.description, skill.tools) == (
        "weekly-report",
        "整理週報時使用",
        ("create_file",),
    )
    assert skill.body.startswith("# 週報") and "---" not in skill.body
    assert (skill.model_role, skill.version) == ("default", "1.2.0")
    assert skill.references() == ["examples/a.md", "template.md"]


def test_invalid_skills_are_skipped_with_warning(tmp_path: Path) -> None:
    write(tmp_path, "ok", GOOD.replace("weekly-report", "ok"))
    write(tmp_path, "no-frontmatter", "# 沒有 frontmatter")
    write(tmp_path, "wrong-name", GOOD)  # name 和資料夾不同
    write(
        tmp_path,
        "bad-tool",
        GOOD.replace("weekly-report", "bad-tool").replace("create_file", "rm_rf"),
    )
    write(tmp_path, "Upper", GOOD.replace("weekly-report", "Upper"))
    write(tmp_path, "empty", "---\nname: empty\ndescription: x\n---\n")
    write(tmp_path, "yaml", "---\nname: [\n---\n內文")
    with capture_logs() as logs:
        skills = load_skills(tmp_path, TOOLS)
    assert [s.name for s in skills] == ["ok"]
    assert sorted(e["folder"] for e in logs if e["event"] == "skill_skipped") == [
        "Upper",
        "bad-tool",
        "empty",
        "no-frontmatter",
        "wrong-name",
        "yaml",
    ]


def test_missing_root_has_no_skills(tmp_path: Path) -> None:
    assert load_skills(tmp_path / "nope", TOOLS) == []


def test_reference_stays_inside_the_skill_folder(tmp_path: Path) -> None:
    folder = write(tmp_path, "weekly-report", GOOD)
    (folder / "template.md").write_text("# 範本", encoding="utf-8")
    (tmp_path / "secret.txt").write_text("秘密", encoding="utf-8")
    skill = Skill("weekly-report", "d", "b", folder)
    assert read_reference(skill, "template.md") == "# 範本"
    for path in ("../secret.txt", str(tmp_path / "secret.txt"), "SKILL.md", "missing.md", "."):
        assert read_reference(skill, path) is None, path
    (folder / "link.md").symlink_to(tmp_path / "secret.txt")
    assert read_reference(skill, "link.md") is None
