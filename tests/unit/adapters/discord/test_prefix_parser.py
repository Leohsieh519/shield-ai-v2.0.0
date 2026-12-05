"""前綴解析測試：docs/11-user-flows.md §1.5 的測試表，加上全形、大小寫、別名等情況。"""

import pytest

from shield_ai.adapters.discord.prefix import ParsedCommand, parse_prefix_command

COMMANDS = {
    "問": "問",
    "ask": "問",
    "q": "問",
    "新對話": "新對話",
    "newchat": "新對話",
    "設定": "設定",
}
SERVER_PREFIXES = ["&", "metaai", "$ai"]

CODE_MESSAGE = "&問 幫我看這段程式哪裡錯\n```python\ndef f(x):\n    return x*2\n```"


def parse(text: str, *, is_dm: bool = False) -> ParsedCommand | None:
    prefixes = ["&"] if is_dm else SERVER_PREFIXES
    return parse_prefix_command(text, prefixes=prefixes, commands=COMMANDS, is_dm=is_dm)


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("&問 你好", ParsedCommand("問", "你好")),
        ("＆問　你好", ParsedCommand("問", "你好")),
        ("&問\n第一行\n  第二行（縮排）", ParsedCommand("問", "第一行\n  第二行（縮排）")),
        ("&問今天天氣", ParsedCommand("問", "問今天天氣")),
        ("&今天天氣如何", ParsedCommand("問", "今天天氣如何")),
        ("&設定", ParsedCommand("設定", "")),
        ("metaai   翻譯 hello", ParsedCommand("問", "翻譯 hello")),
        ("metaaihello", None),
        (
            "$AI -m deepseek-pro 解釋 -m 參數",
            ParsedCommand("問", "解釋 -m 參數", model="deepseek-pro"),
        ),
        ("&問 -- -m 是什麼", ParsedCommand("問", "-m 是什麼")),
        (
            CODE_MESSAGE,
            ParsedCommand("問", "幫我看這段程式哪裡錯\n```python\ndef f(x):\n    return x*2\n```"),
        ),
    ],
)
def test_doc_table(text: str, expected: ParsedCommand | None) -> None:
    assert parse(text) == expected


def test_dm_without_prefix_is_ask_with_raw_content() -> None:
    assert parse("今天天氣如何", is_dm=True) == ParsedCommand("問", "今天天氣如何")


def test_dm_keeps_message_untouched() -> None:
    text = "  第一行\n\n  ```\n縮排\n```  "
    assert parse(text, is_dm=True) == ParsedCommand("問", text)


def test_dm_with_prefix_uses_same_flow() -> None:
    assert parse("&設定", is_dm=True) == ParsedCommand("設定", "")
    assert parse("&新對話", is_dm=True) == ParsedCommand("新對話", "")


def test_server_message_without_prefix_is_ignored() -> None:
    assert parse("今天天氣如何") is None


@pytest.mark.parametrize("text", ["＄ａｉ 你好", "$Ai 你好", "MetaAI 你好", "ＭＥＴＡＡＩ 你好"])
def test_prefix_ignores_width_and_case(text: str) -> None:
    assert parse(text) == ParsedCommand("問", "你好")


@pytest.mark.parametrize(
    ("text", "command"),
    [("&ask 你好", "問"), ("&Q 你好", "問"), ("&ＡＳＫ 你好", "問"), ("&newchat", "新對話")],
)
def test_aliases(text: str, command: str) -> None:
    parsed = parse(text)
    assert parsed is not None
    assert parsed.command == command


def test_english_name_not_in_commands_is_ask() -> None:
    # D18：help / model 不是前綴別名，`&help me 寫信` 要當成問。
    assert parse("&help me 寫信") == ParsedCommand("問", "help me 寫信")


def test_symbol_prefix_can_touch_command() -> None:
    parsed = parse_prefix_command("$ai!問 你好", prefixes=["$ai!"], commands=COMMANDS, is_dm=False)
    assert parsed == ParsedCommand("問", "你好")


def test_text_prefix_cannot_touch_command() -> None:
    assert parse("$ai問 你好") is None


def test_text_prefix_followed_by_newline() -> None:
    assert parse("metaai\n你好") == ParsedCommand("問", "你好")


def test_leading_whitespace_before_prefix() -> None:
    assert parse(" \n　&問 你好") == ParsedCommand("問", "你好")


def test_content_keeps_full_width_and_inner_spaces() -> None:
    assert parse("&問 ＡＢＣ  １２３\t｜") == ParsedCommand("問", "ＡＢＣ  １２３\t｜")


def test_assistant_and_model_options() -> None:
    assert parse("&問 -a 翻譯官 -m deepseek 你好") == ParsedCommand(
        "問", "你好", model="deepseek", assistant="翻譯官"
    )


def test_option_only_parsed_at_start() -> None:
    assert parse("&問 你好 -m deepseek") == ParsedCommand("問", "你好 -m deepseek")


def test_option_without_value_stays_in_content() -> None:
    assert parse("&問 -m") == ParsedCommand("問", "-m")


def test_option_must_be_separate_word() -> None:
    assert parse("&問 -mdeepseek 你好") == ParsedCommand("問", "-mdeepseek 你好")


def test_longest_prefix_wins() -> None:
    parsed = parse_prefix_command("&&問 你好", prefixes=["&", "&&"], commands=COMMANDS, is_dm=False)
    assert parsed == ParsedCommand("問", "你好")
