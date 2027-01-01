"""前綴指令解析：比對前綴、找出指令、從原始訊息切出內容。

規則見 docs/11-user-flows.md §1.1–§1.5（D9、D10、D12、D14、D15、D18）：

- NFKC 正規化與大小寫折疊**只用在比對前綴與指令名稱**，內容一律從原始字串切出、原樣保留。
- 第一個詞不是指令名稱時當成 `問`，這個詞算在內容裡。
- 參數（`-m`、`-a`、`--`）只在內容開頭解析。

這個模組不 import `discord`：輸入是 `message.content` 字串，前綴清單與指令對照由呼叫端傳入。
"""

import unicodedata
from collections.abc import Iterable, Mapping
from dataclasses import dataclass

ASK = "問"
NEW_CHAT = "新對話"
INCOGNITO = "無痕"
MEMORY = "記憶"
HELP = "說明"
SETTINGS = "設定"
TASKS = "任務"
SKILLS = "技能"
ASSISTANTS = "助理"

_OPTIONS = {"-m": "model", "-a": "assistant"}


@dataclass(frozen=True, slots=True)
class ParsedCommand:
    command: str
    """標準指令名稱，例如 `問`、`新對話`。"""
    content: str
    """原樣保留的內容（只去掉開頭的空白）。"""
    model: str | None = None
    assistant: str | None = None


def _fold(text: str) -> str:
    return unicodedata.normalize("NFKC", text).casefold()


def _skip_space(text: str, i: int) -> int:
    # str.isspace 涵蓋半形空白、全形空白（U+3000）、換行、Tab。
    while i < len(text) and text[i].isspace():
        i += 1
    return i


def _word_end(text: str, i: int) -> int:
    while i < len(text) and not text[i].isspace():
        i += 1
    return i


def _match_prefix(text: str, start: int, prefix: str) -> int | None:
    """前綴對上時，回傳它在原始字串中的結束位置。

    逐字做 NFKC，才能把正規化後的比對結果對應回原始字串的位置（NFKC 可能改變長度）。
    """
    target = _fold(prefix)
    if not target:
        return None
    folded = ""
    i = start
    while len(folded) < len(target) and i < len(text):
        folded += _fold(text[i])
        i += 1
    if folded != target:
        return None
    # 文字型前綴（例如 metaai）後面必須接空白或換行，避免 metaaiXYZ 意外觸發。
    if target[-1].isalnum() and i < len(text) and not text[i].isspace():
        return None
    return i


def parse_prefix_command(
    text: str,
    *,
    prefixes: Iterable[str],
    commands: Mapping[str, str],
    is_dm: bool,
) -> ParsedCommand | None:
    """解析一則訊息。不是給 bot 的訊息回傳 `None`。

    - `prefixes`：這個地方可用的前綴，例如 `["&", "metaai"]`；全形 / 大小寫不用另外列。
    - `commands`：前綴可用的指令名稱與別名 → 標準指令名稱，
      例如 `{"ask": "問", "新對話": "新對話"}`。
    - `is_dm`：私訊沒有前綴時，整則訊息原樣當成 `問` 的內容（D12）。
    """
    start = _skip_space(text, 0)
    matches = [end for p in prefixes if (end := _match_prefix(text, start, p)) is not None]
    if not matches:
        return ParsedCommand(ASK, text) if is_dm else None

    pos = _skip_space(text, max(matches))
    word_end = _word_end(text, pos)
    folded_commands = {_fold(name): command for name, command in commands.items()}
    command = folded_commands.get(_fold(text[pos:word_end]))
    if command is None:
        command = ASK  # D14：這個詞算在內容裡，不跳過
    else:
        pos = _skip_space(text, word_end)

    values: dict[str, str] = {}
    while True:
        word_end = _word_end(text, pos)
        word = text[pos:word_end]
        if word == "--":
            pos = _skip_space(text, word_end)
            break
        if word not in _OPTIONS:
            break
        value_start = _skip_space(text, word_end)
        value_end = _word_end(text, value_start)
        if value_start == value_end:
            break  # 沒有值：`-m` 本身當成內容
        values[_OPTIONS[word]] = text[value_start:value_end]
        pos = _skip_space(text, value_end)

    return ParsedCommand(
        command,
        text[pos:],
        model=values.get("model"),
        assistant=values.get("assistant"),
    )
