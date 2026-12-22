import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from shield_ai.adapters.discord.features import ADMIN_FEATURES
from shield_ai.app.import_v1 import FLAGS, import_v1, main, read_v1
from shield_ai.control.access import BETA_MODE, AccessControl
from shield_ai.control.flags import LayeredFlags
from shield_ai.storage.access import AccessRepo
from shield_ai.storage.audit import AuditRepo, Change
from shield_ai.storage.flags import FlagRepo

NOW = datetime(2026, 12, 22, 4, tzinfo=UTC)
Sessions = async_sessionmaker[AsyncSession]


def _v1(folder: Path, **files: dict[str, Any]) -> Path:
    """v1 的四個 JSON；沒指定的用 v1 的預設內容。"""
    defaults: dict[str, dict[str, Any]] = {
        "whitelist": {"users": [], "channels": [], "guilds": []},
        "blacklist": {"users": [], "channels": []},
        "features": {"edit_image_enabled": True},
        "limits": {"global_daily_limit": 10, "specific_limits": {}},
    }
    for name, content in (defaults | files).items():
        (folder / f"{name}.json").write_text(json.dumps(content), encoding="utf-8")
    return folder


def _access(sessions: Sessions) -> AccessControl:
    return AccessControl(AccessRepo(sessions), owner_ids=[], clock=lambda: NOW)


async def test_whitelist_becomes_beta(tmp_path: Path, db_sessions: Sessions) -> None:
    folder = _v1(tmp_path, whitelist={"users": ["11"], "channels": [], "guilds": ["22"]})
    await import_v1(read_v1(folder), db_sessions, NOW)

    access = _access(db_sessions)
    assert (await access.modes())[BETA_MODE]
    assert (await access.check(11, None, 1)).allowed
    assert (await access.check(99, 22, 1)).allowed
    assert not (await access.check(99, 33, 1)).allowed


@pytest.mark.parametrize(
    ("users", "features"),
    [([], {}), (["11"], {"access_control_enabled": False})],
    ids=["名單是空的", "v1 關閉存取控制"],
)
async def test_beta_mode_stays_off(
    tmp_path: Path, db_sessions: Sessions, users: list[str], features: dict[str, bool]
) -> None:
    folder = _v1(tmp_path, whitelist={"users": users}, features=features)
    await import_v1(read_v1(folder), db_sessions, NOW)
    assert (await _access(db_sessions).check(99, None, 1)).allowed


async def test_blacklist_is_permanent(tmp_path: Path, db_sessions: Sessions) -> None:
    folder = _v1(tmp_path, blacklist={"users": ["11"], "channels": ["44"]})
    # v2 已經有的冷卻會換成 v1 的永久封鎖
    await AccessRepo(db_sessions).add_block(
        "user",
        11,
        reason="冷卻",
        until=NOW + timedelta(hours=1),
        change=Change(0, "blacklist.add", "user:11", None),
        now=NOW,
    )
    await import_v1(read_v1(folder), db_sessions, NOW)

    access = _access(db_sessions)
    assert {(b.kind, b.target_id, b.until) for b in await access.blocks()} == {
        ("user", 11, None),
        ("channel", 44, None),
    }
    assert not (await access.check(11, None, 1)).allowed
    assert not (await access.check(99, 1, 44)).allowed


async def test_closed_features(tmp_path: Path, db_sessions: Sessions) -> None:
    # edit_image_enabled 沒寫時 v1 是關閉；其他沒寫的是開啟
    folder = _v1(tmp_path, features={"search_enabled": False, "image_enabled": True})
    await import_v1(read_v1(folder), db_sessions, NOW)

    flags = LayeredFlags(FlagRepo(db_sessions), defaults={})
    closed = {
        flag
        for flag in FLAGS.values()
        if not await flags.enabled(flag, guild_id=None, channel_id=None, user_id=None)
    }
    assert closed == {"tools.web_search", "tools.image_edit"}


def test_flags_exist_in_v2() -> None:
    known = {flag for feature in ADMIN_FEATURES for flag in feature.flags}
    # 計算是基本功能，不在 /admin 的類別裡
    assert set(FLAGS.values()) - known == {"tools.calculate"}


async def test_rerun_keeps_v2_settings(tmp_path: Path, db_sessions: Sessions) -> None:
    folder = _v1(
        tmp_path,
        whitelist={"users": ["11"]},
        blacklist={"users": ["12"]},
        features={"search_enabled": False},
    )
    data = read_v1(folder)
    first = await import_v1(data, db_sessions, NOW)
    audit = AuditRepo(db_sessions)
    rows = await audit.recent(100)
    assert len(rows) == len(first) == 5  # 名單、封鎖、兩個旗標、內測模式
    assert {(r.actor_id, r.reason) for r in rows} == {(0, "從 v1 匯入")}

    # 匯入後在 /admin 改過的設定，再跑一次不會被蓋掉
    access = _access(db_sessions)
    await access.set_runtime(BETA_MODE, False, actor_id=1, reason=None)
    flags = LayeredFlags(FlagRepo(db_sessions), defaults={})
    await flags.set("global", 0, "tools.web_search", True, actor_id=1, reason=None)

    assert await import_v1(data, db_sessions, NOW) == []
    assert not (await access.modes())[BETA_MODE]
    assert await flags.enabled("tools.web_search", guild_id=None, channel_id=None, user_id=None)
    assert len(await audit.recent(100)) == 7


def test_unmapped_items_are_listed(tmp_path: Path) -> None:
    folder = _v1(
        tmp_path,
        whitelist={"users": [], "channels": ["55"], "guilds": []},
        features={"moderation_enabled": False, "edit_image_enabled": True},
        limits={"global_daily_limit": 10, "specific_limits": {"11": 30}},
    )
    data = read_v1(folder)
    assert data.closed_flags == []
    manual = "\n".join(data.manual)
    for expected in (
        "頻道 55",
        "moderation_enabled",
        "搜尋上限 10 次",
        "使用者 11 的每日搜尋上限 30",
    ):
        assert expected in manual


def test_main_creates_one_database_file(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    folder = tmp_path / "v1"
    folder.mkdir()
    _v1(folder, whitelist={"users": ["11"]})
    database = tmp_path / "out" / "shield.db"
    main([str(folder), "--database", str(database)])

    # 只上傳 DB 檔，所以不能有內容留在 -wal 裡
    assert [p.name for p in database.parent.iterdir()] == ["shield.db"]
    assert "內測名單 user:11" in capsys.readouterr().out
    main([str(folder), "--database", str(database)])
    assert "已匯入 0 項" in capsys.readouterr().out
