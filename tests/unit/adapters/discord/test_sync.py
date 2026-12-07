from pathlib import Path
from typing import Any

import discord

from shield_ai.adapters.discord.sync import commands_digest, sync_if_changed


class FakeCommand:
    def __init__(self, name: str) -> None:
        self.name = name

    def to_dict(self, tree: Any) -> dict[str, Any]:
        return {"name": self.name, "description": "d"}


class FakeTree:
    def __init__(self, names: list[str]) -> None:
        self.commands = [FakeCommand(n) for n in names]
        self.synced: list[discord.Object | None] = []
        self.copied_to: list[discord.Object] = []
        self.translator: object | None = None

    def copy_global_to(self, *, guild: discord.Object) -> None:
        self.copied_to.append(guild)

    def get_commands(self, *, guild: discord.Object | None = None) -> list[FakeCommand]:
        return self.commands

    async def sync(self, *, guild: discord.Object | None = None) -> None:
        self.synced.append(guild)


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
