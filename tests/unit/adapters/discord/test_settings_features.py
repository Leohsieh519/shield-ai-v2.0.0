"""`/設定` →「🧰 功能」：使用者只能關、不能開上層關掉的（10 §3、02 §2、#135）。"""

import json
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from shield_ai.adapters.discord.features import (
    CLOSED_CHANNEL,
    CLOSED_GLOBAL,
    CLOSED_GUILD,
    load_features,
)
from shield_ai.adapters.discord.settings import SettingsPanel
from shield_ai.adapters.discord.ui.budget import within_limits
from shield_ai.control.flags import LayeredFlags
from shield_ai.memory.profile import ProfileStore
from shield_ai.storage.flags import FlagRepo

GUILD, CHANNEL = 7, 8


class FakeResponse:
    def __init__(self) -> None:
        self.edited: list[Any] = []

    async def edit_message(self, *, view: Any) -> None:
        self.edited.append(view)


class FakeInteraction:
    def __init__(self, values: list[str] | None = None) -> None:
        self.user = type("U", (), {"id": 1})()
        self.data = {"values": values or []}
        self.response = FakeResponse()


def make_flags(sessions: async_sessionmaker[AsyncSession], **defaults: bool) -> LayeredFlags:
    return LayeredFlags(FlagRepo(sessions), defaults=defaults)


def states(found: list[Any]) -> dict[str, tuple[bool, str | None]]:
    return {s.feature.key: (s.on, s.blocked) for s in found}


async def test_upper_layers_grey_out_with_reason(
    db_sessions: async_sessionmaker[AsyncSession],
) -> None:
    flags = make_flags(db_sessions, **{"tools.image_gen": False, "tools.image_edit": False})
    await flags.set("guild", GUILD, "tools.web_search", False, actor_id=9, reason=None)
    await flags.set("channel", CHANNEL, "tools.fetch_url", False, actor_id=9, reason=None)
    # 天氣類只關一部分：還有能用的，不算灰色
    await flags.set("global", 0, "tools.ncdr_alerts", False, actor_id=9, reason=None)

    found = states(await load_features(flags, 1, guild_id=GUILD, channel_id=CHANNEL))
    assert found["image"][1] == CLOSED_GLOBAL
    assert found["search"][1] == CLOSED_GUILD
    assert found["links"][1] == CLOSED_CHANNEL
    assert found["weather"] == (True, None) and found["files"] == (True, None)

    # 私訊沒有伺服器：伺服器的設定不影響
    dm = states(await load_features(flags, 1, guild_id=None, channel_id=99))
    assert dm["search"] == (True, None)


async def test_user_can_turn_off_and_back_on(
    db_sessions: async_sessionmaker[AsyncSession], profile_store: ProfileStore
) -> None:
    flags = make_flags(db_sessions)
    view = SettingsPanel(
        profile_store, 1, await profile_store.get(1), flags=flags, place=(GUILD, CHANNEL)
    )
    await view.load_features()
    view.page = view.panel.page("features", "user") or view.page
    view.render()
    assert within_limits(view)

    def button(suffix: str) -> Any:
        [found] = [c for c in view.walk_children() if getattr(c, "custom_id", "").endswith(suffix)]
        return found

    await button("features.image").callback(FakeInteraction())
    for key in ("tools.image_gen", "tools.image_edit"):
        assert not await flags.enabled(key, guild_id=GUILD, channel_id=CHANNEL, user_id=1)
        assert await flags.enabled(key, guild_id=GUILD, channel_id=CHANNEL, user_id=2)
    assert "生圖與修圖：關" in json.dumps(view.to_components(), ensure_ascii=False)

    await button("features.image").callback(FakeInteraction())
    assert await flags.enabled("tools.image_gen", guild_id=None, channel_id=None, user_id=1)

    await button("features.search").callback(FakeInteraction())
    await button("features.reset").callback(FakeInteraction())
    assert all(s.on for s in view.features)


async def test_blocked_button_is_disabled_and_cannot_turn_on(
    db_sessions: async_sessionmaker[AsyncSession], profile_store: ProfileStore
) -> None:
    flags = make_flags(db_sessions, **{"tools.create_file": False})
    view = SettingsPanel(profile_store, 1, await profile_store.get(1), flags=flags)
    await view.load_features()
    view.page = view.panel.page("features", "user") or view.page
    view.render()
    [files] = [
        c for c in view.walk_children() if getattr(c, "custom_id", "").endswith("features.files")
    ]
    assert files.disabled
    await files.callback(FakeInteraction())
    assert not await flags.enabled("tools.create_file", guild_id=None, channel_id=None, user_id=1)
    assert "目前不開放" in json.dumps(view.to_components(), ensure_ascii=False)


async def test_write_confirm_toggle(
    db_sessions: async_sessionmaker[AsyncSession], profile_store: ProfileStore
) -> None:
    """「寫入前先問我」：`WRITE` 工具要核准、`READ` 不用；只影響自己（10 §3、#279 PR C2b）。"""
    from shield_ai.adapters.discord.features import ApprovalOverrides
    from shield_ai.control.approval import LayeredApproval
    from shield_ai.tools.base import Risk

    repo = FlagRepo(db_sessions)
    flags = LayeredFlags(repo, defaults={})
    view = SettingsPanel(
        profile_store,
        1,
        await profile_store.get(1),
        flags=flags,
        overrides=ApprovalOverrides(flags, repo),
        place=(GUILD, CHANNEL),
    )
    await view.load_features()
    view.page = view.panel.page("features", "user") or view.page
    view.render()
    assert within_limits(view)
    assert view.write_confirm is False

    [button] = [
        c for c in view.walk_children() if getattr(c, "custom_id", "").endswith("write_confirm")
    ]
    await button.callback(FakeInteraction())
    assert view.write_confirm is True
    assert "執行前先問我：開" in json.dumps(view.to_components(), ensure_ascii=False)
    policy = LayeredApproval(repo)
    place: dict[str, Any] = {"guild_id": GUILD, "channel_id": CHANNEL}
    assert await policy.required("create_file", Risk.WRITE, user_id=1, **place)
    assert not await policy.required("web_search", Risk.READ_EXTERNAL, user_id=1, **place)
    assert not await policy.required("create_file", Risk.WRITE, user_id=2, **place)


async def test_proactive_switch_on_notify_page(
    db_sessions: async_sessionmaker[AsyncSession], profile_store: ProfileStore
) -> None:
    """🔔 通知：全部暫停提醒與排程（#586）；系統沒有開放時不顯示。"""

    async def opened(flags: LayeredFlags) -> SettingsPanel:
        # 伺服器關掉不影響：提醒與排程在私訊執行
        await flags.set("guild", GUILD, "proactive", False, actor_id=9, reason=None)
        view = SettingsPanel(
            profile_store, 1, await profile_store.get(1), flags=flags, place=(GUILD, CHANNEL)
        )
        await view.load_features()
        view.page = view.panel.page("notify", "user") or view.page
        view.render()
        return view

    async def runs(flags: LayeredFlags, user_id: int) -> bool:
        return await flags.enabled("proactive", guild_id=None, channel_id=None, user_id=user_id)

    def button(view: SettingsPanel, name: str) -> Any:
        suffix = f"notify.{name}"
        [found] = [c for c in view.walk_children() if getattr(c, "custom_id", "").endswith(suffix)]
        return found

    closed = await opened(make_flags(db_sessions, proactive=False))
    assert "提醒與排程" not in json.dumps(closed.to_components(), ensure_ascii=False)

    flags = make_flags(db_sessions)
    view = await opened(flags)
    await button(view, "proactive").callback(FakeInteraction())
    assert not await runs(flags, 1) and await runs(flags, 2)
    assert "關（全部暫停）" in json.dumps(view.to_components(), ensure_ascii=False)
    # 監看的勿擾時段
    await button(view, "quiet").callback(FakeInteraction(values=["22-7"]))
    assert (await profile_store.get(1)).quiet_hours == "22-7"
    assert "・監看的勿擾時段：22:00–07:00" in json.dumps(view.to_components(), ensure_ascii=False)
    await button(view, "quiet").callback(FakeInteraction(values=["off"]))
    assert (await profile_store.get(1)).quiet_hours is None
    await button(view, "quiet").callback(FakeInteraction(values=["0-8"]))
    await button(view, "reset").callback(FakeInteraction())
    assert await runs(flags, 1) and (await profile_store.get(1)).quiet_hours is None
