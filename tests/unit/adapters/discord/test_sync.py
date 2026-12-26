from pathlib import Path
from typing import Any

import discord
import pytest

from shield_ai.adapters.discord.sync import commands_digest, sync_if_changed


class FakeCommand:
    def __init__(self, name: str) -> None:
        self.name = name

    def to_dict(self, tree: Any) -> dict[str, Any]:
        return {"name": self.name, "description": "d"}


class FakeRemoteCommand:
    def __init__(self, id: int, name: str, application_id: int) -> None:
        self.id = id
        self.name = name
        self.application_id = application_id

    def to_dict(self) -> dict[str, Any]:
        return {"id": self.id, "application_id": self.application_id, "name": self.name}


class FakeTree:
    def __init__(self, names: list[str]) -> None:
        self.commands = [FakeCommand(n) for n in names]
        self.synced: list[discord.Object | None] = []
        self.copied_to: list[discord.Object] = []
        self.translator: object | None = None
        self.remote: list[FakeRemoteCommand] = []

    def copy_global_to(self, *, guild: discord.Object) -> None:
        self.copied_to.append(guild)

    def get_commands(self, *, guild: discord.Object | None = None) -> list[FakeCommand]:
        return self.commands

    async def sync(self, *, guild: discord.Object | None = None) -> None:
        self.synced.append(guild)
        self.remote = [FakeRemoteCommand(i, c.name, 1) for i, c in enumerate(self.commands, 1)]

    async def fetch_commands(
        self, *, guild: discord.Object | None = None
    ) -> list[FakeRemoteCommand]:
        return self.remote


async def test_syncs_first_time_then_skips(tmp_path: Path) -> None:
    state = tmp_path / "data" / "sync.sha256"
    tree = FakeTree(["ping"])
    assert await sync_if_changed(tree, None, state) is True  # type: ignore[arg-type]
    assert await sync_if_changed(tree, None, state) is False  # type: ignore[arg-type]
    assert tree.synced == [None]


async def test_resyncs_when_commands_change(tmp_path: Path) -> None:
    state = tmp_path / "sync.sha256"
    await sync_if_changed(FakeTree(["ping"]), None, state)  # type: ignore[arg-type]
    tree = FakeTree(["ping", "help"])
    assert await sync_if_changed(tree, None, state) is True  # type: ignore[arg-type]


async def test_dev_guild_copies_globals_and_syncs_to_guild(tmp_path: Path) -> None:
    tree = FakeTree(["ping"])
    await sync_if_changed(tree, 123, tmp_path / "s")  # type: ignore[arg-type]
    assert [g.id for g in tree.copied_to] == [123]
    synced = tree.synced[0]
    assert synced is not None and synced.id == 123


def test_digest_depends_on_target() -> None:
    payload = [{"name": "ping"}]
    assert commands_digest("global", payload) != commands_digest("guild:1", payload)


class FakeTranslatedCommand(FakeCommand):
    def __init__(self, name: str, zh_tw: str) -> None:
        super().__init__(name)
        self.zh_tw = zh_tw

    async def get_translated_payload(self, tree: Any, translator: Any) -> dict[str, Any]:
        return {**self.to_dict(tree), "name_localizations": {"zh-TW": self.zh_tw}}


async def test_resyncs_when_localization_changes(tmp_path: Path) -> None:
    state = tmp_path / "sync.sha256"
    tree = FakeTree([])
    tree.translator = object()
    tree.commands = [FakeTranslatedCommand("newchat", "新對話")]  # type: ignore[list-item]
    assert await sync_if_changed(tree, None, state) is True  # type: ignore[arg-type]
    tree.commands = [FakeTranslatedCommand("newchat", "開新對話")]  # type: ignore[list-item]
    assert await sync_if_changed(tree, None, state) is True  # type: ignore[arg-type]


@pytest.mark.parametrize(
    "remote",
    [
        pytest.param([], id="被刪掉"),
        pytest.param([FakeRemoteCommand(9, "對話", 1)], id="被別的程式蓋掉"),
        pytest.param([FakeRemoteCommand(1, "ping", 2)], id="換了 bot"),
    ],
)
async def test_resyncs_when_discord_side_differs(
    tmp_path: Path, remote: list[FakeRemoteCommand]
) -> None:
    state = tmp_path / "sync.sha256"
    tree = FakeTree(["ping"])
    await sync_if_changed(tree, None, state)  # type: ignore[arg-type]
    tree.remote = remote
    assert await sync_if_changed(tree, None, state) is True  # type: ignore[arg-type]
    assert await sync_if_changed(tree, None, state) is False  # type: ignore[arg-type]


async def test_old_state_file_resyncs_once(tmp_path: Path) -> None:
    """舊版只存程式定義的雜湊值，更新後第一次啟動要重新同步。"""
    state = tmp_path / "sync.sha256"
    tree = FakeTree(["ping"])
    old = commands_digest("global", [c.to_dict(tree) for c in tree.commands])
    state.write_text(old, encoding="utf-8")
    assert await sync_if_changed(tree, None, state) is True  # type: ignore[arg-type]


async def test_order_from_discord_does_not_matter(tmp_path: Path) -> None:
    state = tmp_path / "sync.sha256"
    tree = FakeTree(["ping", "help"])
    await sync_if_changed(tree, None, state)  # type: ignore[arg-type]
    tree.remote.reverse()
    assert await sync_if_changed(tree, None, state) is False  # type: ignore[arg-type]
