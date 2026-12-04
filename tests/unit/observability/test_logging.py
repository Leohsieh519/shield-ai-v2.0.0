import json
import logging
from typing import Any

import pytest
import structlog
from pydantic import SecretStr

from shield_ai.observability.logging import MASK, configure_logging


def _lines(capsys: pytest.CaptureFixture[str]) -> list[dict[str, Any]]:
    out = capsys.readouterr().out
    return [json.loads(line) for line in out.splitlines() if line]


# 每個測試都在本體裡呼叫 configure_logging：handler 建立時才會綁到 capsys 替換後的
# sys.stdout（在 fixture 階段呼叫的話，綁到的是 pytest 全域擷取的 stdout）。


def test_output_is_one_json_object_per_line(capsys: pytest.CaptureFixture[str]) -> None:
    configure_logging("DEBUG")
    log = structlog.get_logger("test")
    log.info("第一則", n=1)
    log.warning("第二則")
    lines = _lines(capsys)
    assert [line["event"] for line in lines] == ["第一則", "第二則"]
    assert lines[0]["level"] == "info"
    assert lines[0]["n"] == 1
    assert "timestamp" in lines[0]


def test_sensitive_fields_are_masked(capsys: pytest.CaptureFixture[str]) -> None:
    configure_logging("DEBUG")
    structlog.get_logger("test").info(
        "呼叫供應商",
        api_key="sk-live-abc",
        token="discord-token",
        provider={"name": "deepseek", "auth": {"password": "hunter2", "Authorization": "Bearer x"}},
        keys=[{"secret": "s1"}],
        master=SecretStr("m"),
    )
    out = capsys.readouterr().out
    for raw in ("sk-live-abc", "discord-token", "hunter2", "Bearer x", "s1"):
        assert raw not in out
    line = json.loads(out)
    assert line["api_key"] == MASK
    assert line["provider"]["name"] == "deepseek"
    assert line["provider"]["auth"]["password"] == MASK
    assert line["master"] == MASK


def test_numeric_token_counts_are_kept(capsys: pytest.CaptureFixture[str]) -> None:
    configure_logging("DEBUG")
    structlog.get_logger("test").info("用量", prompt_tokens=120, completion_tokens=30)
    line = _lines(capsys)[0]
    assert line["prompt_tokens"] == 120
    assert line["completion_tokens"] == 30


def test_stdlib_logging_uses_same_format_and_masking(capsys: pytest.CaptureFixture[str]) -> None:
    configure_logging("DEBUG")
    logging.getLogger("discord.client").info("連線中", extra={"token": "discord-token"})
    out = capsys.readouterr().out
    line = json.loads(out)
    assert line["event"] == "連線中"
    assert line["logger"] == "discord.client"
    assert line["token"] == MASK
    assert "discord-token" not in out


def test_level_filter(capsys: pytest.CaptureFixture[str]) -> None:
    configure_logging("WARNING")
    structlog.get_logger("test").info("不該出現")
    logging.getLogger("x").info("也不該出現")
    structlog.get_logger("test").warning("要出現")
    assert [line["event"] for line in _lines(capsys)] == ["要出現"]
