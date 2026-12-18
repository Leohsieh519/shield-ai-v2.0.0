"""主控台日誌：structlog 輸出易讀的一行文字到 stdout，並遮罩敏感欄位（#229）。

- 只輸出到 stdout（docs/09-deployment.md §3.3），由 Pterodactyl 面板的主控台收集。
- 每一行：`2026-12-15 14:03:22.123 INFO    [模組] 事件 欄位=值 …`，時間是台灣時間到毫秒。
  值有空白、引號、`=` 或換行時用 JSON 字串寫，一則日誌一定是一行（traceback 除外，接在下面）。
- 標準 `logging`（discord.py 等第三方套件使用）也走同一套格式與遮罩。
- 遮罩規則：欄位名稱看起來像金鑰 / token / 密碼，且值是字串時換成 `***`；
  `SecretStr` / `SecretBytes` 不論欄位名稱一律遮罩。數字不遮罩，
  所以 `prompt_tokens=120` 這類統計值會保留。
"""

import json
import logging
import re
import sys
from collections.abc import Callable, Mapping, MutableMapping
from datetime import datetime, timedelta, timezone
from typing import Any

import structlog
from pydantic import SecretBytes, SecretStr

MASK = "***"
TAIPEI = timezone(timedelta(hours=8))
LEVEL_WIDTH = len("WARNING")
_PLAIN = re.compile(r"[^\s\"'=]+")

now: Callable[[], datetime] = lambda: datetime.now(TAIPEI)  # noqa: E731
"""測試可以換掉。"""

_SENSITIVE_KEY = re.compile(
    r"token|secret|passw(or)?d|authorization|cookie|credential|api[_-]?key|(^|_)key($|_)",
    re.IGNORECASE,
)


def _mask(key: str | None, value: Any) -> Any:
    if isinstance(value, SecretStr | SecretBytes):
        return MASK
    if isinstance(value, Mapping):
        return {k: _mask(str(k), v) for k, v in value.items()}
    if isinstance(value, list | tuple):
        return type(value)(_mask(key, v) for v in value)
    if key is not None and isinstance(value, str | bytes) and _SENSITIVE_KEY.search(key):
        return MASK
    return value


def masked(value: Any) -> Any:
    """遮罩 dict / list 裡名稱像金鑰的欄位（同日誌的規則）；核准卡的參數預覽用（#269）。"""
    return _mask(None, value)


def mask_sensitive(
    _logger: Any, _method: str, event_dict: MutableMapping[str, Any]
) -> MutableMapping[str, Any]:
    """structlog processor：遮罩敏感欄位（含巢狀 dict / list）。"""
    for key, value in event_dict.items():
        if key != "event":
            event_dict[key] = _mask(key, value)
    return event_dict


def add_time(
    _logger: Any, _method: str, event_dict: MutableMapping[str, Any]
) -> MutableMapping[str, Any]:
    """台灣時間到毫秒：`2026-12-15 14:03:22.123`。"""
    event_dict["timestamp"] = now().astimezone(TAIPEI).strftime("%Y-%m-%d %H:%M:%S.%f")[:-3]
    return event_dict


def _value(value: Any) -> str:
    if isinstance(value, str):
        return value if _PLAIN.fullmatch(value) else json.dumps(value, ensure_ascii=False)
    if isinstance(value, Mapping | list | tuple):
        return json.dumps(value, ensure_ascii=False, default=str)
    return str(value)


def render_line(_logger: Any, _method: str, event_dict: MutableMapping[str, Any]) -> str:
    """一則日誌變成一行文字；有例外時 traceback 接在下一行。"""
    fields = dict(event_dict)
    parts = [
        str(fields.pop("timestamp", "")),
        str(fields.pop("level", "info")).upper().ljust(LEVEL_WIDTH),
    ]
    name = fields.pop("logger", None)
    if name:
        parts.append(f"[{str(name).removeprefix('shield_ai.')}]")
    # 事件本身換行也不能拆成好幾行，不然看起來像是另一則日誌
    parts.append(str(fields.pop("event", "")).replace("\r", "\\r").replace("\n", "\\n"))
    exception = fields.pop("exception", None)
    parts.extend(f"{key}={_value(value)}" for key, value in fields.items())
    line = " ".join(parts)
    return f"{line}\n{exception}" if exception else line


_SHARED_PROCESSORS: list[structlog.typing.Processor] = [
    structlog.contextvars.merge_contextvars,
    structlog.stdlib.add_log_level,
    structlog.stdlib.add_logger_name,
    add_time,
    mask_sensitive,
]


def configure_logging(level: str = "INFO") -> None:
    """設定 structlog 與標準 logging。由 app 啟動時呼叫一次。"""
    formatter = structlog.stdlib.ProcessorFormatter(
        # ExtraAdder：標準 logging 的 extra={...} 也會輸出並經過遮罩
        foreign_pre_chain=[structlog.stdlib.ExtraAdder(), *_SHARED_PROCESSORS],
        processors=[
            structlog.stdlib.ProcessorFormatter.remove_processors_meta,
            structlog.processors.format_exc_info,
            render_line,
        ],
    )
    handler = logging.StreamHandler(sys.stdout)
    handler.setFormatter(formatter)

    root = logging.getLogger()
    root.handlers.clear()
    root.addHandler(handler)
    root.setLevel(level.upper())

    structlog.configure(
        processors=[
            structlog.stdlib.filter_by_level,
            *_SHARED_PROCESSORS,
            structlog.stdlib.ProcessorFormatter.wrap_for_formatter,
        ],
        logger_factory=structlog.stdlib.LoggerFactory(),
        wrapper_class=structlog.stdlib.BoundLogger,
        cache_logger_on_first_use=True,
    )
