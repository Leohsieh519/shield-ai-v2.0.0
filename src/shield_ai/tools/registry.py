"""工具註冊表（#233、docs/01 §5.2）：一個檔案一個工具，依固定清單載入。

每個工具模組提供 `build(deps) -> ToolSpec | None`（缺金鑰等依賴時回 None 並記日誌）。
加工具：新增一個檔案，再把它的 `build` 加到 `BUILDERS` 的**最後面**。
"""

from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field

import aiohttp

from shield_ai.inputs.attachments import Inputs
from shield_ai.memory.chats import ChatSearch
from shield_ai.memory.episodes import EpisodeStore
from shield_ai.memory.incognito import Incognito
from shield_ai.memory.profile import ProfileStore
from shield_ai.memory.store import MemoryStore
from shield_ai.memory.writes import TurnWrites
from shield_ai.safety.moderation.moderator import Moderator
from shield_ai.safety.moderation.violations import ViolationLog
from shield_ai.scheduler import Booking
from shield_ai.scheduler.watch import Read
from shield_ai.storage.scheduled_tasks import ScheduledTaskRepo
from shield_ai.tools.base import ToolSpec
from shield_ai.tools.builtin import (
    calculate,
    cancel_task,
    create_file,
    current_time,
    discord_lookup,
    fetch_url,
    forget,
    image_edit,
    image_gen,
    list_tasks,
    read_attachment,
    recall,
    remember,
    schedule_task,
    web_search,
)
from shield_ai.tools.builtin.discord_lookup import Lookup
from shield_ai.tools.builtin.image import ImageChain
from shield_ai.tools.builtin.memory import watch_external
from shield_ai.tools.pages import PageCache
from shield_ai.tools.sites import SiteOrderSource, no_order
from shield_ai.tools.taiwan import cwa_forecast, cwa_observation, ncdr_alerts


@dataclass(frozen=True, slots=True)
class ToolDeps:
    """工具需要的依賴；由 `app/container.py` 建立。金鑰是 None 的工具不提供。"""

    http: aiohttp.ClientSession
    """一般 session：位址固定或來自設定的 API（Exa、SearXNG、NCDR proxy）。"""
    web: aiohttp.ClientSession
    """`netguard.create_session()`：任意網址（使用者的連結、附件、CWA）。"""
    inputs: Inputs
    moderator: Moderator | None
    incognito: Incognito
    violations: ViolationLog | None
    memory: MemoryStore
    writes: TurnWrites
    profiles: ProfileStore | None
    lookup: Lookup
    tasks: ScheduledTaskRepo
    booking: Booking
    read_source: Read
    """讀監看的來源（#586）；用的是這裡建立的唯讀工具，見 `watching.SourceReader`。"""
    images: ImageChain | None = None
    """`image` 角色的模型；沒有設定這個角色時是 None。"""
    exa_key: str | None = None
    searxng_url: str | None = None
    searxng_proxy_url: str | None = None
    exa_first: Callable[[], Awaitable[bool]] | None = None
    """兩個搜尋來源都設定時，要不要先問 Exa（`control/search_default.py`）。"""
    site_order: SiteOrderSource = no_order
    """搜尋來源的順序（`control/search_sites.py`，#657）。"""
    cwa_key: str | None = None
    ncdr_proxy_url: str | None = None
    episodes: EpisodeStore | None = None
    """回顧記憶（#281）；None 時 `recall` 只查事實記憶。"""
    chats: ChatSearch | None = None
    """以前的對話原文（#734）；None 時 `recall` 不查。"""
    pages: PageCache = field(default_factory=PageCache)
    """`web_search` 和 `fetch_url` 共用的網頁全文（#623）。"""


Builder = Callable[[ToolDeps], ToolSpec | None]

BUILDERS: tuple[Builder, ...] = (
    web_search.build,
    fetch_url.build,
    calculate.build,
    current_time.build,
    create_file.build,
    read_attachment.build,
    ncdr_alerts.build,
    cwa_forecast.build,
    cwa_observation.build,
    image_gen.build,
    image_edit.build,
    remember.build,
    recall.build,
    forget.build,
    discord_lookup.build,
    schedule_task.build,
    list_tasks.build,
    cancel_task.build,
)
"""順序固定：工具清單是 prompt 前綴的一部分，順序變了快取就不會命中（05 §7）。"""

TOOL_NAMES: tuple[str, ...] = (
    "web_search",
    "fetch_url",
    "calculate",
    "current_time",
    "create_file",
    "read_attachment",
    "ncdr_alerts",
    "cwa_forecast",
    "cwa_observation",
    "image_gen",
    "image_edit",
    "remember",
    "recall",
    "forget",
    "discord_lookup",
    "schedule_task",
    "list_tasks",
    "cancel_task",
)
"""所有內建工具的名稱，不管有沒有設定金鑰（依賴都齊全時 `build_tools` 的結果，測試檢查）。"""

SKILL_TOOL_NAMES = (*TOOL_NAMES, "delegate")
"""delegate 由 AgentLoop 動態提供（#288）。

Skill 宣告的工具用這份檢查（#280）：沒設定金鑰的工具只是這次沒提供，不是打錯字，
Skill 不該因此整個被略過；載入 Skill 時本來就只帶入看得到的工具。
"""


def build_tools(deps: ToolDeps, builders: tuple[Builder, ...] = BUILDERS) -> list[ToolSpec]:
    """依 `builders` 的順序建立工具；名稱重複就啟動失敗。

    每個工具都經過 `watch_external`：`READ_EXTERNAL` 的工具、或回傳不可信內容的工具
    （例如 `read_attachment` 讀使用者的檔案），這回合就不能寫入記憶（#137）。
    """
    tools: list[ToolSpec] = []
    for build in builders:
        spec = build(deps)
        if spec is None:
            continue
        if any(t.name == spec.name for t in tools):
            raise ValueError(f"工具名稱重複：{spec.name}")
        tools.append(spec)
    return watch_external(tools, deps.writes)
