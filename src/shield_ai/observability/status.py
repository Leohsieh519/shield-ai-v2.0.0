"""`/admin`「📊 狀態」頁的統計（02 §3.0、01 §8、#139）。

- 各模型的延遲與錯誤率：`Router` 每次呼叫模型後寫進 `ModelStats`。只放記憶體
  （01 §8：單一行程），保留**最近 1 小時**，重啟後歸零。
- 今日費用：`usage_events` 從台灣時間今天 00:00 起加總（和 `control/quotas.py` 的「一天」相同）。
- 主機記憶體與磁碟：只用標準函式庫，讀不到就是 `None`。磁碟是 bot 資料夾的大小，
  不是整顆硬碟的用量（#223）。
"""

import asyncio
import os
import time
from collections import deque
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

from shield_ai.control.quotas import TAIPEI
from shield_ai.storage.campaigns import CampaignRepo, CampaignStats
from shield_ai.storage.usage import UsageRecord, UsageRepo

STATS_WINDOW_S = 3600.0
DISK_LIMIT_BYTES = 512 * 2**20
"""託管主機的儲存額度 512 MiB，程式、相依、資料都算在內（09 §4、H1）。"""


@dataclass(frozen=True, slots=True)
class ModelHealth:
    """一個模型最近 1 小時的呼叫統計。"""

    name: str
    """顯示名稱（最後一次呼叫時的名稱）。"""
    calls: int
    errors: int
    avg_latency_s: float | None
    """成功呼叫的平均延遲（到第一個 chunk）；沒有成功的呼叫時是 `None`。"""

    @property
    def error_rate(self) -> float:
        return self.errors / self.calls if self.calls else 0.0


def _prune(calls: deque[tuple[float, bool, float | None]], cutoff: float) -> None:
    while calls and calls[0][0] < cutoff:
        calls.popleft()


class ModelStats:
    """各模型的延遲與錯誤率（只存記憶體，保留最近 1 小時）。

    以 `Choice.key`（和熔斷相同）區分模型。每一次嘗試記一筆：主要模型失敗改用備援時，
    主要模型記一次失敗、備援記它自己的結果。和熔斷不同，400 / 401 / 內容被拒也算失敗，
    總覽才看得到金鑰或設定的問題。
    """

    def __init__(self, *, clock: Callable[[], float] = time.monotonic) -> None:
        self._clock = clock
        self._calls: dict[str, deque[tuple[float, bool, float | None]]] = {}
        self._names: dict[str, str] = {}

    def record(self, key: str, name: str, *, ok: bool, latency_s: float | None = None) -> None:
        now = self._clock()
        self._names[key] = name
        calls = self._calls.setdefault(key, deque())
        calls.append((now, ok, latency_s))
        # 寫入時也清掉過期的紀錄：沒有人看總覽時記憶體也不會一直長大
        _prune(calls, now - STATS_WINDOW_S)

    def snapshot(self) -> dict[str, ModelHealth]:
        """最近 1 小時有呼叫過的模型。"""
        cutoff = self._clock() - STATS_WINDOW_S
        result = {}
        for key, calls in self._calls.items():
            _prune(calls, cutoff)
            if not calls:
                continue
            latencies = [s for _, ok, s in calls if ok and s is not None]
            result[key] = ModelHealth(
                name=self._names[key],
                calls=len(calls),
                errors=sum(1 for _, ok, _ in calls if not ok),
                avg_latency_s=sum(latencies) / len(latencies) if latencies else None,
            )
        return result


@dataclass(frozen=True, slots=True)
class Space:
    used_bytes: int
    total_bytes: int


def memory_usage(root: Path = Path("/")) -> Space | None:
    """記憶體用量。Linux 容器（Pterodactyl）先讀 cgroup v2 的用量與上限，
    沒有上限時讀 `/proc/meminfo`；macOS 沒有這些檔案，回傳 `None`。
    """
    try:
        cgroup = root / "sys/fs/cgroup"
        used = int((cgroup / "memory.current").read_text())
        limit = (cgroup / "memory.max").read_text().strip()
        if limit != "max":
            return Space(used, int(limit))
    except (OSError, ValueError):
        pass
    try:
        info = {}
        for line in (root / "proc/meminfo").read_text().splitlines():
            name, value = line.split(":", 1)
            info[name] = int(value.split()[0]) * 1024
        return Space(info["MemTotal"] - info["MemAvailable"], info["MemTotal"])
    except (OSError, ValueError, KeyError, IndexError):
        return None


def disk_usage(path: Path) -> Space | None:
    """`path` 資料夾裡所有檔案佔用的空間，上限是主機的額度；資料夾不存在回傳 `None`。

    不用 `shutil.disk_usage`：在容器裡讀到的是底下整顆硬碟，包含其他客戶的用量（#223）。
    不跟著符號連結走；掃描途中被刪掉、讀不到的檔案略過。會讀很多檔案，要在執行緒裡呼叫。
    """
    if not path.is_dir():
        return None
    used = 0
    for folder, _, names in os.walk(path):
        for name in names:
            try:
                info = os.lstat(os.path.join(folder, name))
            except OSError:
                continue
            # 實際佔用的區塊；Windows 沒有 `st_blocks`，用檔案大小
            blocks: int | None = getattr(info, "st_blocks", None)
            used += info.st_size if blocks is None else blocks * 512
    return Space(used, DISK_LIMIT_BYTES)


CAMPAIGNS = 5
"""列出最近幾個試用活動。"""


@dataclass(frozen=True, slots=True)
class StatusReport:
    models: dict[str, ModelHealth]
    """`Choice.key` → 最近 1 小時的統計。"""
    cost_today_usd: float
    cost_today_by_model: dict[str, float]
    """送給供應商的模型 ID → 今日費用（USD），不含工具的使用紀錄。"""
    memory: Space | None
    disk: Space | None
    campaigns: Sequence[CampaignStats] = ()
    """最近幾個試用活動的成效（#318）。"""


class StatusBoard:
    """總覽的查詢介面。"""

    def __init__(
        self,
        stats: ModelStats,
        usage: UsageRepo,
        campaigns: CampaignRepo,
        *,
        disk_path: Path = Path("."),
        root: Path = Path("/"),
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        self._stats = stats
        self._usage = usage
        self._campaigns = campaigns
        self._disk_path = disk_path
        self._root = root
        self._clock = clock

    async def turn(self, session_id: str, since: datetime) -> list[UsageRecord]:
        """一次回答用了哪些模型與工具（「⚙️ 系統」頁，#681）。"""
        return await self._usage.of_session(session_id, since)

    async def report(self) -> StatusReport:
        local = self._clock().astimezone(TAIPEI)
        today = local.replace(hour=0, minute=0, second=0, microsecond=0)
        by_model = await self._usage.cost_by_model_since(today)
        return StatusReport(
            models=self._stats.snapshot(),
            cost_today_usd=sum(by_model.values()),
            cost_today_by_model=by_model,
            memory=memory_usage(self._root),
            disk=await asyncio.to_thread(disk_usage, self._disk_path),
            campaigns=await self._campaigns.stats(CAMPAIGNS),
        )
