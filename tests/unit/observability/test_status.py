import os
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from shield_ai.observability.status import (
    DISK_LIMIT_BYTES,
    STATS_WINDOW_S,
    ModelStats,
    Space,
    StatusBoard,
    disk_usage,
    memory_usage,
)
from shield_ai.providers.base import ChatChunk, ChatRequest, Message, ProviderError
from shield_ai.providers.router import Choice, Router
from shield_ai.storage.campaigns import CampaignRepo
from shield_ai.storage.usage import UsageRecord, UsageRepo

REQUEST = ChatRequest(model="", messages=(Message("user", "hi"),))
# 台灣時間 2026-12-06 10:00
NOW = datetime(2026, 12, 6, 2, tzinfo=UTC)


class Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


class Slow:
    """等 `delay` 秒才吐第一個 chunk；`status` 時改成丟出錯誤（`after` 時先吐一段）。"""

    def __init__(
        self, clock: Clock, delay: float = 0.0, status: int | None = None, after: bool = False
    ) -> None:
        self.clock, self.delay, self.status, self.after = clock, delay, status, after

    async def stream(self, request: ChatRequest) -> AsyncIterator[ChatChunk]:
        self.clock.now += self.delay
        if self.status is None or self.after:
            yield ChatChunk(text_delta="回答")
        if self.status is not None:
            raise ProviderError("x", status=self.status, retryable=self.status >= 500)


async def run(stats: ModelStats, clock: Clock, *choices: Choice) -> None:
    async def source(user_id: int) -> tuple[Choice, ...]:
        return choices

    router = Router(source, stats=stats, clock=clock)
    async for _ in router.stream(choices, REQUEST):
        clock.now += 5  # 使用者端處理的時間不算延遲


async def test_latency_and_error_rate() -> None:
    clock = Clock()
    stats = ModelStats(clock=clock)
    flash = Choice("1", "flash", "Flash", Slow(clock, delay=2))
    await run(stats, clock, flash)
    flash = Choice("1", "flash", "Flash", Slow(clock, delay=4))
    await run(stats, clock, flash)
    with pytest.raises(ProviderError):
        await run(stats, clock, Choice("1", "flash", "Flash", Slow(clock, status=400)))
    health = stats.snapshot()["1"]
    assert (health.name, health.calls, health.errors) == ("Flash", 3, 1)
    assert health.avg_latency_s == pytest.approx(3.0)
    assert health.error_rate == pytest.approx(1 / 3)


async def test_fallback_records_both_models() -> None:
    clock = Clock()
    stats = ModelStats(clock=clock)
    primary = Choice("1", "p", "主要", Slow(clock, delay=1, status=503))
    backup = Choice("2", "b", "備援", Slow(clock, delay=2))
    await run(stats, clock, primary, backup)
    snapshot = stats.snapshot()
    assert (snapshot["1"].calls, snapshot["1"].errors, snapshot["1"].avg_latency_s) == (1, 1, None)
    assert (snapshot["2"].calls, snapshot["2"].errors) == (1, 0)
    assert snapshot["2"].avg_latency_s == pytest.approx(2.0)  # 從備援開始算，不含主要模型的時間


async def test_failure_after_content_counts_as_error() -> None:
    clock = Clock()
    stats = ModelStats(clock=clock)
    with pytest.raises(ProviderError):
        await run(stats, clock, Choice("1", "p", "主要", Slow(clock, status=503, after=True)))
    assert stats.snapshot()["1"].errors == 1


def test_keeps_only_the_last_hour() -> None:
    clock = Clock()
    stats = ModelStats(clock=clock)
    stats.record("1", "Flash", ok=False)
    clock.now += STATS_WINDOW_S / 2
    stats.record("1", "Flash", ok=True, latency_s=1.0)
    clock.now += STATS_WINDOW_S / 2 + 1
    assert stats.snapshot()["1"].errors == 0
    clock.now += STATS_WINDOW_S
    assert stats.snapshot() == {}


def test_old_calls_are_dropped_without_snapshot() -> None:
    # 沒有人看狀態頁（不呼叫 snapshot）時，紀錄也只留最近 1 小時，記憶體不會一直長大
    clock = Clock()
    stats = ModelStats(clock=clock)
    for _ in range(100):
        stats.record("1", "Flash", ok=True, latency_s=1.0)
        clock.now += 60
    assert len(stats._calls["1"]) <= STATS_WINDOW_S / 60 + 1


def event(model: str, cost: float, at: datetime, purpose: str = "chat") -> UsageRecord:
    return UsageRecord(1, None, "s", model, purpose, 1, 1, 0, 0, cost, at)


async def test_cost_today_by_model(
    usage_repo: UsageRepo, db_sessions: async_sessionmaker[AsyncSession], tmp_path: Path
) -> None:
    # 台灣時間 12-05 23:30 是昨天；12-06 00:10 是今天
    yesterday = datetime(2026, 12, 5, 15, 30, tzinfo=UTC)
    today = yesterday + timedelta(minutes=40)
    for record in [
        event("flash", 9.0, yesterday),
        event("flash", 0.25, today),
        event("flash", 0.5, NOW, purpose="memory"),
        event("pro", 1.0, NOW),
        event("web_search", 0.0, NOW, purpose="tool"),
    ]:
        await usage_repo.add(record)
    board = StatusBoard(
        ModelStats(),
        usage_repo,
        CampaignRepo(db_sessions),
        disk_path=tmp_path,
        root=tmp_path,
        clock=lambda: NOW,
    )
    report = await board.report()
    assert report.cost_today_by_model == {"flash": pytest.approx(0.75), "pro": pytest.approx(1.0)}
    assert report.cost_today_usd == pytest.approx(1.75)
    assert report.memory is None  # tmp_path 底下沒有 /proc、cgroup
    assert report.disk is not None and report.disk.total_bytes == DISK_LIMIT_BYTES


def write(root: Path, name: str, text: str) -> None:
    (root / name).parent.mkdir(parents=True, exist_ok=True)
    (root / name).write_text(text)


def test_memory_from_cgroup_limit(tmp_path: Path) -> None:
    write(tmp_path, "sys/fs/cgroup/memory.current", "200\n")
    write(tmp_path, "sys/fs/cgroup/memory.max", "512\n")
    assert memory_usage(tmp_path) == Space(200, 512)


def test_memory_without_cgroup_limit_reads_meminfo(tmp_path: Path) -> None:
    write(tmp_path, "sys/fs/cgroup/memory.current", "200\n")
    write(tmp_path, "sys/fs/cgroup/memory.max", "max\n")
    write(tmp_path, "proc/meminfo", "MemTotal:  4 kB\nMemFree:  1 kB\nMemAvailable:  3 kB\n")
    assert memory_usage(tmp_path) == Space(1024, 4096)


def test_unreadable_host_info_is_none(tmp_path: Path) -> None:
    assert memory_usage(tmp_path) is None
    write(tmp_path, "proc/meminfo", "壞掉的內容\n")
    assert memory_usage(tmp_path) is None
    assert disk_usage(tmp_path / "不存在") is None


def test_disk_usage_counts_only_the_folder(tmp_path: Path) -> None:
    """#223：是 bot 資料夾的大小，不是整顆硬碟；包含子資料夾，不跟著符號連結走到外面。"""
    home, outside = tmp_path / "home", tmp_path / "outside"
    (home / "data").mkdir(parents=True)
    outside.mkdir()
    empty = disk_usage(home)
    assert empty is not None and empty.used_bytes == 0
    (home / "a.bin").write_bytes(b"x" * 100_000)
    (home / "data" / "b.bin").write_bytes(b"x" * 200_000)
    (outside / "big.bin").write_bytes(b"x" * 5_000_000)
    try:
        (home / "folder").symlink_to(outside, target_is_directory=True)
        (home / "file").symlink_to(outside / "big.bin")
    except OSError:
        pass  # Windows 沒有開發人員模式時不能建立符號連結
    found = disk_usage(home)
    assert found is not None and found.total_bytes == 512 * 2**20
    assert 300_000 <= found.used_bytes < 1_000_000


def test_disk_usage_skips_files_deleted_during_the_scan(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "gone").write_bytes(b"x" * 50_000)
    (tmp_path / "kept").write_bytes(b"x" * 50_000)
    real = os.lstat

    def lstat(path: str) -> os.stat_result:
        if str(path).endswith("gone"):
            raise FileNotFoundError(path)
        return real(path)

    monkeypatch.setattr("shield_ai.observability.status.os.lstat", lstat)
    found = disk_usage(tmp_path)
    assert found is not None and 50_000 <= found.used_bytes < 100_000
