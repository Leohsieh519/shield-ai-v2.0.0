import logging
from datetime import UTC, datetime

import pytest
import structlog
from pydantic import SecretStr

from shield_ai.observability import logging as console
from shield_ai.observability.logging import MASK, configure_logging

# 2026-12-15 06:03:22.123456 UTC = 台灣時間 14:03:22.123
NOW = datetime(2026, 12, 15, 6, 3, 22, 123456, tzinfo=UTC)
TIME = "2026-12-15 14:03:22.123"


@pytest.fixture(autouse=True)
def fixed_clock(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(console, "now", lambda: NOW)


def _lines(capsys: pytest.CaptureFixture[str]) -> list[str]:
    return [line for line in capsys.readouterr().out.splitlines() if line]


# 每個測試都在本體裡呼叫 configure_logging：handler 建立時才會綁到 capsys 替換後的
# sys.stdout（在 fixture 階段呼叫的話，綁到的是 pytest 全域擷取的 stdout）。


def test_one_readable_line_with_taipei_time(capsys: pytest.CaptureFixture[str]) -> None:
    configure_logging("DEBUG")
    log = structlog.get_logger("shield_ai.app.runner")
    log.info("啟動", python="3.12.8", n=1)
    log.warning("第二則")
    assert _lines(capsys) == [
        f"{TIME} INFO    [app.runner] 啟動 python=3.12.8 n=1",
        f"{TIME} WARNING [app.runner] 第二則",
    ]


def test_values_that_would_break_the_line_are_quoted(capsys: pytest.CaptureFixture[str]) -> None:
    configure_logging("DEBUG")
    structlog.get_logger("t").info(
        "多行\n事件",
        reason="有 空白",
        fake="x\n2026-01-01 00:00:00.000 ERROR 假的",
        data={"a": [1]},
    )
    [line] = _lines(capsys)
    assert line == (
        f'{TIME} INFO    [t] 多行\\n事件 reason="有 空白" '
        'fake="x\\n2026-01-01 00:00:00.000 ERROR 假的" data={"a": [1]}'
    )


def test_exception_traceback_follows_the_line(capsys: pytest.CaptureFixture[str]) -> None:
    configure_logging("DEBUG")
    try:
        raise ValueError("壞了")
    except ValueError:
        structlog.get_logger("t").exception("失敗")
    out = capsys.readouterr().out
    assert out.startswith(f"{TIME} ERROR   [t] 失敗\nTraceback")
    assert "ValueError: 壞了" in out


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
    assert f"api_key={MASK}" in out and f"master={MASK}" in out
    assert f'"password": "{MASK}"' in out and '"name": "deepseek"' in out


def test_numeric_token_counts_are_kept(capsys: pytest.CaptureFixture[str]) -> None:
    configure_logging("DEBUG")
    structlog.get_logger("test").info("用量", prompt_tokens=120, completion_tokens=30)
    assert _lines(capsys)[0].endswith("用量 prompt_tokens=120 completion_tokens=30")


def test_stdlib_logging_uses_same_format_and_masking(capsys: pytest.CaptureFixture[str]) -> None:
    configure_logging("DEBUG")
    logging.getLogger("discord.client").info(
        "連線中 %s", "shard=0", extra={"token": "discord-token"}
    )
    assert _lines(capsys) == [f"{TIME} INFO    [discord.client] 連線中 shard=0 token={MASK}"]


def test_level_filter(capsys: pytest.CaptureFixture[str]) -> None:
    configure_logging("WARNING")
    structlog.get_logger("test").info("不該出現")
    logging.getLogger("x").info("也不該出現")
    structlog.get_logger("test").warning("要出現")
    assert [line.split(" [test] ")[1] for line in _lines(capsys)] == ["要出現"]
