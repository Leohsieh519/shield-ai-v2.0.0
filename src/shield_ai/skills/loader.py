"""讀 `SKILL.md`（06 §3.1、#280）。

- 一個 Skill 一個資料夾：`<name>/SKILL.md`，frontmatter 用 `yaml.safe_load`。
- 內建 Skill 放 `skills/builtin/<name>/`，從檔案載入、不進 DB；啟動時讀一次放記憶體。
- 格式不對的 Skill 記 warning 並略過，不讓 bot 起不來。
- `tools` 必須都是已註冊的工具；載入 Skill 時只會帶入目前看得到的（不擴權，#280 第 1 點）。
- `model_role` 先只讀不用（#280 第 3 點）；`visibility`、`author` 不讀。使用者自建的在 `custom.py`。
"""

import re
from collections.abc import Collection
from dataclasses import dataclass
from pathlib import Path

import structlog
import yaml

log = structlog.get_logger(__name__)

BUILTIN_DIR = Path(__file__).parent / "builtin"
SKILL_FILE = "SKILL.md"
NAME_RE = re.compile(r"[a-z0-9]+(?:-[a-z0-9]+)*")
MAX_NAME = 64
MAX_DESCRIPTION = 300
MAX_BODY = 20_000
"""`SKILL.md` 內文（去掉 frontmatter）的字數上限。"""
MAX_REFERENCE = 20_000
"""參考檔一次最多讀幾個字。"""
_FRONTMATTER = re.compile(r"\A---\s*\n(.*?)\n---\s*(?:\n|\Z)", re.DOTALL)


@dataclass(frozen=True, slots=True)
class Skill:
    name: str
    description: str
    body: str
    """`SKILL.md` 去掉 frontmatter 的內文。"""
    path: Path | None = None
    """Skill 的資料夾；使用者自建的沒有（#322）。"""
    tools: tuple[str, ...] = ()
    model_role: str | None = None
    version: str | None = None
    shared: bool = False
    """別人分享到這個伺服器的（#322）：套用時這回合不能寫入記憶。"""

    def references(self) -> list[str]:
        """資料夾裡 `SKILL.md` 以外的檔案（相對路徑），給模型知道有哪些參考檔。"""
        if self.path is None:
            return []
        return sorted(
            p.relative_to(self.path).as_posix()
            for p in self.path.rglob("*")
            if p.is_file() and p.name != SKILL_FILE and not p.name.startswith(".")
        )


class SkillError(ValueError):
    pass


def parse_skill(folder: Path, known_tools: Collection[str]) -> Skill:
    text = (folder / SKILL_FILE).read_text(encoding="utf-8")
    match = _FRONTMATTER.match(text)
    if match is None:
        raise SkillError("缺少 frontmatter")
    meta = yaml.safe_load(match.group(1))
    if not isinstance(meta, dict):
        raise SkillError("frontmatter 不是對照表")
    name = meta.get("name")
    if not isinstance(name, str) or not NAME_RE.fullmatch(name) or len(name) > MAX_NAME:
        raise SkillError("name 要是小寫英數與 -")
    if name != folder.name:
        raise SkillError("name 要和資料夾同名")
    description = meta.get("description")
    if not isinstance(description, str) or not description.strip():
        raise SkillError("缺少 description")
    if len(description) > MAX_DESCRIPTION:
        raise SkillError(f"description 超過 {MAX_DESCRIPTION} 字")
    tools = meta.get("tools") or []
    if not isinstance(tools, list) or not all(isinstance(t, str) for t in tools):
        raise SkillError("tools 要是工具名稱的清單")
    unknown = [t for t in tools if t not in known_tools]
    if unknown:
        raise SkillError(f"沒有這些工具：{', '.join(unknown)}")
    body = text[match.end() :].strip()
    if not body:
        raise SkillError("內文是空的")
    if len(body) > MAX_BODY:
        raise SkillError(f"內文超過 {MAX_BODY} 字")
    role, version = meta.get("model_role"), meta.get("version")
    return Skill(
        name,
        description.strip(),
        body,
        folder,
        tuple(tools),
        role if isinstance(role, str) else None,
        str(version) if version is not None else None,
    )


def load_skills(root: Path, known_tools: Collection[str]) -> list[Skill]:
    """`root` 底下每個有 `SKILL.md` 的資料夾；依名稱排序，同一份清單 prompt 快取才命中。"""
    if not root.is_dir():
        return []
    skills: list[Skill] = []
    for folder in sorted(p for p in root.iterdir() if (p / SKILL_FILE).is_file()):
        try:
            skills.append(parse_skill(folder, known_tools))
        except (SkillError, OSError, UnicodeDecodeError, yaml.YAMLError) as exc:
            log.warning("skill_skipped", folder=folder.name, reason=str(exc))
    return skills


def read_reference(skill: Skill, file: str) -> str | None:
    """Skill 自己資料夾裡的文字檔；路徑跑出資料夾（`..`、絕對路徑、連結）或不是文字檔時回 None。"""
    if skill.path is None:
        return None
    root = skill.path.resolve()
    try:
        target = (root / file).resolve()
    except (OSError, ValueError):
        return None
    if not target.is_relative_to(root) or not target.is_file() or target.name == SKILL_FILE:
        return None
    try:
        return target.read_text(encoding="utf-8")[:MAX_REFERENCE]
    except (OSError, UnicodeDecodeError):
        return None
