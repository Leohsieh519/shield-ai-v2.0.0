"""`/admin` 的「💳 計費」「💳 等級與重置」與模型的倍率、最低等級（05 §4、P3-7 PR C、#318）。"""

import os
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from shield_ai.adapters.discord.billing_admin import (
    ANY_TIER,
    BillingView,
    CardModal,
    GrantModal,
    LimitModal,
    ModeModal,
    PriceModal,
    ResetModal,
    TargetBilling,
    TierModal,
    parse_multiplier,
    parse_time,
    price_text,
)
from shield_ai.adapters.discord.ui.budget import within_limits
from shield_ai.control.billing import Billing, BillingMode
from shield_ai.providers.catalog import Catalog
from shield_ai.storage.access import AccessRepo
from shield_ai.storage.audit import AuditRepo
from shield_ai.storage.campaigns import CampaignRepo
from shield_ai.storage.catalog import CatalogRepo, NewModel, NewProvider
from shield_ai.storage.resets import ResetRepo
from shield_ai.storage.tiers import TierInfo, TierRepo
from shield_ai.storage.usage import UsageRecord, UsageRepo

NOW = datetime(2026, 12, 22, 4, tzinfo=UTC)  # 台灣時間 12:00
DEV, GUILD, ROLE = 7, 77, 88
Sessions = async_sessionmaker[AsyncSession]


class FakeResponse:
    def __init__(self) -> None:
        self.sent: list[str | None] = []
        self.edited: list[Any] = []
        self.modals: list[Any] = []

    async def send_message(self, content: str | None = None, **_: Any) -> None:
        self.sent.append(content)

    async def edit_message(self, *, view: Any) -> None:
        self.edited.append(view)

    async def send_modal(self, modal: Any) -> None:
        self.modals.append(modal)


def click(*values: str) -> Any:
    guild = SimpleNamespace(get_role=lambda role_id: role_id if role_id == ROLE else None)
    return SimpleNamespace(
        user=SimpleNamespace(id=DEV),
        guild=guild,
        guild_id=GUILD,
        data={"values": list(values)},
        response=FakeResponse(),
    )


async def allow(interaction: Any) -> bool:
    return True


@pytest.fixture
def billing(db_sessions: Sessions) -> Billing:
    return Billing(
        AccessRepo(db_sessions),
        TierRepo(db_sessions),
        UsageRepo(db_sessions),
        CampaignRepo(db_sessions),
        ResetRepo(db_sessions),
        clock=lambda: NOW,
    )


@pytest.fixture
async def view(billing: Billing) -> BillingView:
    await billing.save_tier(TierInfo("free", "免費", 0, 20, True), actor_id=DEV)
    await billing.save_tier(TierInfo("plus", "進階", 10, 0, False), actor_id=DEV)
    return await BillingView(billing, allow, clock=lambda: NOW).load()


async def target(billing: Billing, kind: Any = "user", target_id: int = 123) -> TargetBilling:
    return await TargetBilling(kind, target_id, billing, allow, clock=lambda: NOW).load()


def text(view: Any) -> str:
    return "\n".join(c.content for c in view.walk_children() if hasattr(c, "content"))


def button(view: Any, action: str) -> Any:
    return next(
        c
        for c in view.walk_children()
        if getattr(c, "custom_id", None) == f"admin:billing:{action}"
    )


async def submit(modal: Any, **values: str) -> Any:
    """填欄位後送出；選單填選到的值，其他欄位沿用預設值。"""
    for name, value in values.items():
        field = getattr(modal, name)
        if hasattr(field, "options"):
            field._values = [value]
        else:
            field._value = value
    interaction = click()
    await modal.on_submit(interaction)
    return interaction


async def actions(db: Sessions) -> list[str]:
    return [row.action for row in await AuditRepo(db).recent(50)]


# ── 模式 ──


async def test_switch_needs_confirmation(
    view: BillingView, billing: Billing, db_sessions: Sessions
) -> None:
    await submit(ModeModal(view), mode="paid", at="", reason="開始收費")
    assert "確定要立即切換成正式計費嗎" in text(view) and "「免費」（每天 20 點）" in text(view)
    assert (await billing.status()).mode is BillingMode.TRIAL
    confirm = button(view, "confirm")
    await confirm.callback(click())
    assert (await billing.status()).mode is BillingMode.PAID
    assert "✅ 已切換成正式計費" in text(view)
    await confirm.callback(click())  # 連按兩次
    assert (await actions(db_sessions)).count("billing.set") == 1


async def test_cancel_keeps_mode(view: BillingView, billing: Billing) -> None:
    await submit(ModeModal(view), mode="paid", at="", reason="")
    await button(view, "cancel").callback(click())
    assert (await billing.status()).mode is BillingMode.TRIAL and "已取消" in text(view)
    await submit(ModeModal(view), mode="trial", at="", reason="")
    assert "現在就是試用期" in text(view)


async def test_schedule_and_unschedule(view: BillingView, billing: Billing) -> None:
    await submit(ModeModal(view), mode="paid", at="2027-01-01 00:00", reason="")
    planned = (await billing.status()).next
    assert planned is not None and planned.at == datetime(2026, 12, 31, 16, tzinfo=UTC)
    assert "2027-01-01 00:00 切換成正式計費" in text(view)
    await button(view, "unschedule").callback(click())
    assert (await billing.status()).next is None and "⏰" not in text(view)


@pytest.mark.parametrize(
    ("at", "error"), [("明天", "時間的格式"), ("2026-12-22 11:59", "要在現在之後")]
)
async def test_bad_schedule_is_refused(
    view: BillingView, billing: Billing, at: str, error: str
) -> None:
    await submit(ModeModal(view), mode="paid", at=at, reason="")
    assert "⛔" in text(view) and error in text(view)
    assert (await billing.status()).next is None


async def test_paid_without_tiers_is_refused(billing: Billing) -> None:
    view = await BillingView(billing, allow, clock=lambda: NOW).load()
    assert "要先建立等級" in text(view) and button(view, "grant_add").disabled
    await submit(ModeModal(view), mode="paid", at="", reason="")
    await button(view, "confirm").callback(click())
    assert "⛔ 要先建立等級" in text(view)
    assert (await billing.status()).mode is BillingMode.TRIAL


# ── 重置 ──


async def test_reset_one_user(billing: Billing, view: BillingView, db_sessions: Sessions) -> None:
    one = await target(billing)
    await submit(ResetModal(one), reason="")
    assert "⛔ 現在是試用期" in text(one) and button(view, "reset").disabled
    await billing.switch(BillingMode.PAID, actor_id=DEV, reason=None)
    await submit(ResetModal(one), reason="補償")
    assert "✅ 已重置使用者 `123` 的用量" in text(one)
    [row] = await AuditRepo(db_sessions).recent(1)
    assert (row.action, row.target, row.reason) == ("usage.reset", "user:123", "補償")


async def test_reset_everyone_needs_confirmation(view: BillingView, db_sessions: Sessions) -> None:
    await view.billing.switch(BillingMode.PAID, actor_id=DEV, reason=None)
    assert not button(await view.load(), "reset").disabled
    await submit(ResetModal(view), reason="")
    assert "確定要重置所有人" in text(view)
    assert "usage.reset" not in await actions(db_sessions)
    await button(view, "cancel").callback(click())
    assert "usage.reset" not in await actions(db_sessions)
    await submit(ResetModal(view), reason="")
    confirm = button(view, "confirm")
    for _ in range(2):  # 連按兩次
        await confirm.callback(click())
    assert (await actions(db_sessions)).count("usage.reset") == 1 and "所有人的用量" in text(view)


async def test_give_cards(billing: Billing, view: BillingView) -> None:
    one = await target(billing)
    assert "**重置卡**：0 張" in text(one)
    await submit(CardModal(one), count="2", days="7", reason="")
    assert "✅ 已送 2 張重置卡" in text(one)
    assert "**重置卡**：2 張，最近一張 2026-12-29 12:00 到期" in text(one)
    assert [c.expires_at for c in await billing.cards(123)] == [NOW + timedelta(days=7)] * 2


@pytest.mark.parametrize("changed", [{"count": "0"}, {"count": "101"}, {"days": "0"}])
async def test_bad_cards_are_refused(
    billing: Billing, view: BillingView, db_sessions: Sessions, changed: dict[str, str]
) -> None:
    one = await target(billing)
    await submit(CardModal(one), **({"count": "1", "days": "", "reason": ""} | changed))
    assert "⛔" in text(one) and "reset_card.give" not in await actions(db_sessions)


# ── 等級 ──


async def test_add_edit_and_delete_tier(view: BillingView, billing: Billing) -> None:
    await submit(
        TierModal(view, None), key="pro", name="專業", points="500", rank="20", default="no"
    )
    assert "專業 `pro`：每天 500 點" in text(view)

    await button(view, "tier").callback(click("pro"))
    opened = click()
    await button(view, "tier_edit").callback(opened)
    [modal] = opened.response.modals
    assert (modal.points.default, modal.rank.default) == ("500", "20")
    await submit(modal, name="專業", points="0", rank="20", default="yes")
    tiers = {t.id: t for t in await billing.tiers()}
    assert tiers["pro"].points == 0 and tiers["pro"].is_default
    assert not tiers["free"].is_default

    await button(view, "tier_del").callback(click())
    assert "⛔ 預設等級不能刪除" in text(view)
    await button(view, "tier").callback(click("free"))
    await button(view, "tier_del").callback(click())
    assert {t.id for t in await billing.tiers()} == {"plus", "pro"}
    assert button(view, "tier_del").disabled


@pytest.mark.parametrize(
    ("changed", "error"),
    [
        ({"key": "Pro!"}, "「代號」"),
        ({"key": "free"}, "已經有代號是 `free`"),
        ({"name": "  "}, "請填等級的名稱"),
        ({"points": "-1"}, "「點數」"),
        ({"rank": "1.5"}, "「高低順序」"),
    ],
)
async def test_bad_tier_is_refused(
    view: BillingView, billing: Billing, changed: dict[str, str], error: str
) -> None:
    before = await billing.tiers()
    values = {"key": "pro", "name": "專業", "points": "5", "rank": "9", "default": "no"}
    await submit(TierModal(view, None), **(values | changed))
    assert error in text(view) and await billing.tiers() == before


async def test_set_period_and_short_window(view: BillingView, billing: Billing) -> None:
    assert button(view, "limits").disabled
    await button(view, "tier").callback(click("free"))
    opened = click()
    await button(view, "limits").callback(opened)
    [modal] = opened.response.modals
    assert [o.value for o in modal.period.options if o.default] == ["day"]
    await submit(modal, period="week", points="100", window_points="20", window_hours="5")
    assert "✅ 「免費」改成每週 100 點、每 5 小時最多 20 點。" in text(view)
    assert "- 免費 `free`：每週 100 點、每 5 小時最多 20 點" in text(view)
    # 修改名稱時不會把週期與短時間上限改回預設
    await submit(TierModal(view, view.tier()), name="基本", default="yes")
    free = view.tier()
    assert free is not None and free.is_default
    assert (free.name, free.period, free.window_points, free.window_hours) == (
        "基本",
        "week",
        20,
        5,
    )


@pytest.mark.parametrize(
    ("changed", "error"),
    [
        ({"points": "x"}, "「每個週期的點數」"),
        ({"window_points": "5"}, "短時間上限要一起填"),
        ({"window_hours": "5"}, "短時間上限要一起填"),
        ({"window_points": "5", "window_hours": "169"}, "「每幾小時」"),
    ],
)
async def test_bad_limits_are_refused(
    view: BillingView, billing: Billing, changed: dict[str, str], error: str
) -> None:
    before = await billing.tiers()
    await submit(LimitModal(view, before[0]), period="week", **changed)
    assert error in text(view) and await billing.tiers() == before


async def test_target_shows_points(
    view: BillingView, billing: Billing, db_sessions: Sessions
) -> None:
    assert "**點數**" not in text(await target(billing))  # 試用期
    await billing.switch(BillingMode.PAID, actor_id=DEV, reason=None)
    await UsageRepo(db_sessions).add(
        UsageRecord(123, None, "s", "m", "chat", 0, 0, 0, 0, 0.0, NOW, points=15)
    )
    shown = text(await target(billing))
    assert "**點數**（免費；不含角色與伺服器的授予）" in shown
    assert "- 今天剩下 18.5 / 20 點（12/23 00:00 重新計算）" in shown
    await billing.grant("user", 123, "plus", actor_id=DEV)
    assert "**點數**（進階；不含角色與伺服器的授予）\n- 點數不限" in text(await target(billing))
    assert "**點數**" not in text(await target(billing, "guild", GUILD))


# ── 授予 ──


async def test_grant_and_revoke(view: BillingView, billing: Billing, db_sessions: Sessions) -> None:
    one, guild = await target(billing), await target(billing, "guild", GUILD)
    await submit(GrantModal(one, "user", 123), tier="plus", days="30")
    assert "- 進階，2027-01-21 12:00 到期" in text(one)
    await submit(GrantModal(guild, "guild", GUILD), tier="plus", days="")
    await submit(GrantModal(view, "role", None), target=f"<@&{ROLE}>", tier="plus", days="")
    role, server, user = await billing.grants()
    assert (user.target_id, user.guild_id) == (123, None)
    assert user.expires_at == NOW + timedelta(days=30)
    assert (server.target_type, server.target_id, server.expires_at) == ("guild", GUILD, None)
    assert (role.target_id, role.guild_id, role.expires_at) == (ROLE, GUILD, None)
    # 計費畫面列出全部；對象的畫面只有自己的
    assert "使用者 <@123> `123` → 進階，2027-01-21 12:00 到期" in text(view)
    assert [g.id for g in (await one.load()).grants] == [user.id]
    assert [g.id for g in guild.grants] == [server.id]

    for shown, grant in ((one, user), (view, role)):
        assert button(shown, "grant_del").disabled
        await button(shown, "grant").callback(click(str(grant.id)))
        await button(shown, "grant_del").callback(click())
        assert (await actions(db_sessions))[0] == "tier.revoke"
    assert [g.id for g in await billing.grants()] == [server.id]
    assert "- 沒有；預設是「免費」" in text(one)


async def test_target_without_tiers(billing: Billing) -> None:
    one = await target(billing)
    assert "還沒有建立等級" in text(one) and button(one, "grant_add").disabled


async def test_guild_has_no_reset_or_cards(view: BillingView, billing: Billing) -> None:
    guild = await target(billing, "guild", GUILD)
    ids = {getattr(c, "custom_id", None) for c in guild.walk_children()}
    assert not ids & {"admin:billing:reset", "admin:billing:cards"} and "重置卡" not in text(guild)


@pytest.mark.parametrize(
    ("role", "days", "error"),
    [
        ("Leo", "", "請填對象的 ID"),
        ("999", "", "沒有這個角色"),
        (str(ROLE), "0", "「幾天後到期」"),
    ],
)
async def test_bad_grant_is_refused(
    view: BillingView, billing: Billing, role: str, days: str, error: str
) -> None:
    await submit(GrantModal(view, "role", None), target=role, tier="plus", days=days)
    assert error in text(view) and await billing.grants() == []


# ── 權限與大小 ──


async def test_everything_rechecks_permission(view: BillingView, catalog: Catalog) -> None:
    async def deny(interaction: Any) -> bool:
        return False

    async def saved(interaction: Any) -> None: ...

    view._check = deny
    model = catalog.models()[0]
    for item in (
        view,
        ModeModal(view),
        TierModal(view, None),
        LimitModal(view, view.tiers[0]),
        TargetBilling("user", 123, view.billing, deny),
        GrantModal(view, "role", None),
        ResetModal(view),
        CardModal(TargetBilling("user", 123, view.billing, deny)),
        PriceModal(catalog, model, view.tiers, deny, saved),
    ):
        assert not await item.interaction_check(click())


async def test_full_view_fits_discord_limits(view: BillingView, billing: Billing) -> None:
    for n in range(30):
        await billing.save_tier(TierInfo(f"t{n}", "名" * 32, n, 5, False), actor_id=DEV)
        await billing.grant("user", 10**18 + n, "plus", actor_id=DEV)
    assert within_limits(await view.load())
    assert "還有 20 筆沒有列出" in text(view)
    for n in range(30):
        await billing.grant("user", 123, f"t{n}", actor_id=DEV)
    one = await target(billing)
    assert within_limits(one) and "**授予的等級**（30）" in text(one)


# ── 模型的倍率與最低等級 ──


@pytest.fixture
async def catalog(catalog_repo: CatalogRepo) -> Catalog:
    models = (NewModel("m", "M", "chat", 0.3, 1.2),)
    await catalog_repo.seed_if_empty(
        [NewProvider("p", "openai_chat", "https://example.com", "KEYS", models)], {}
    )
    c = Catalog(catalog_repo, {}, environ={}, master_key=os.urandom(32))
    await c.reload()
    return c


async def test_model_price(view: BillingView, catalog: Catalog, db_sessions: Sessions) -> None:
    refreshed: list[Any] = []

    async def saved(interaction: Any) -> None:
        refreshed.append(interaction)

    def modal() -> PriceModal:
        return PriceModal(catalog, catalog.models()[0], view.tiers, allow, saved)

    await submit(modal(), multiplier="0.5", tier="plus")
    await submit(modal(), multiplier="0.5", tier="plus")  # 沒有變更不寫稽核
    model = catalog.models()[0]
    assert (model.multiplier, model.min_tier, len(refreshed)) == (0.5, "plus", 2)
    assert price_text(model, view.tiers) == "倍率 ×0.5 ・ 最低等級：進階"
    assert (await actions(db_sessions)).count("model.price") == 1

    for values, error in (
        ({"multiplier": "abc", "tier": ANY_TIER}, "「倍率」"),
        ({"multiplier": "1", "tier": "gone"}, "沒有這個等級"),
    ):
        refused = await submit(modal(), **values)
        assert error in refused.response.sent[0]
    assert catalog.models()[0] == model

    await submit(modal(), multiplier="1", tier=ANY_TIER)
    assert catalog.models()[0].min_tier is None


def test_parsing() -> None:
    assert parse_multiplier("×1.25") == 1.25 and parse_multiplier("0") == 0
    assert parse_time(" ") is None
    for bad in ("-1", "101", "1.234", ""):
        with pytest.raises(ValueError):
            parse_multiplier(bad)
