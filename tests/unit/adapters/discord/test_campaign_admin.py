"""`/admin` 的「🎉 試用活動」（05 §4、P3-7 PR F、#318）。"""

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from shield_ai.adapters.discord.campaign_admin import (
    NO_TIER,
    BasicModal,
    CampaignView,
    OfferModal,
    ScopeModal,
)
from shield_ai.adapters.discord.ui.budget import within_limits
from shield_ai.control.billing import MAX_BANNER, Billing, BillingMode
from shield_ai.storage.access import AccessRepo
from shield_ai.storage.audit import AuditRepo
from shield_ai.storage.campaigns import CampaignInfo, CampaignRepo
from shield_ai.storage.resets import ResetRepo
from shield_ai.storage.tiers import TierInfo, TierRepo
from shield_ai.storage.usage import UsageRepo

NOW = datetime(2026, 12, 22, 4, tzinfo=UTC)  # 台灣時間 12:00
DEV, USER, GUILD, ROLE = 7, 8, 77, 88
Sessions = async_sessionmaker[AsyncSession]


class FakeResponse:
    def __init__(self) -> None:
        self.modals: list[Any] = []

    async def edit_message(self, *, view: Any) -> None:
        pass

    async def send_modal(self, modal: Any) -> None:
        self.modals.append(modal)


def click(*values: str) -> Any:
    guild = SimpleNamespace(get_role=lambda role_id: role_id if role_id == ROLE else None)
    return SimpleNamespace(
        user=SimpleNamespace(id=DEV),
        guild=guild,
        data={"values": list(values)},
        response=FakeResponse(),
    )


async def allow(interaction: Any) -> bool:
    return True


@pytest.fixture
async def billing(db_sessions: Sessions) -> Billing:
    b = Billing(
        AccessRepo(db_sessions),
        TierRepo(db_sessions),
        UsageRepo(db_sessions),
        CampaignRepo(db_sessions),
        ResetRepo(db_sessions),
        clock=lambda: NOW,
    )
    await b.save_tier(TierInfo("free", "免費", 0, 20, True), actor_id=DEV)
    await b.save_tier(TierInfo("plus", "進階", 10, 0, False), actor_id=DEV)
    await b.switch(BillingMode.PAID, actor_id=DEV, reason=None)
    return b


@pytest.fixture
async def view(billing: Billing) -> CampaignView:
    return await CampaignView(billing, allow, clock=lambda: NOW).load()


def text(view: Any) -> str:
    return "\n".join(c.content for c in view.walk_children() if hasattr(c, "content"))


def button(view: Any, action: str) -> Any:
    wanted = f"admin:campaign:{action}"
    return next(c for c in view.walk_children() if getattr(c, "custom_id", None) == wanted)


async def press(view: Any, action: str, *values: str) -> Any:
    """按按鈕或選單；有打開 Modal 時回傳它。"""
    interaction = click(*values)
    await button(view, action).callback(interaction)
    return interaction.response.modals[0] if interaction.response.modals else None


async def submit(modal: Any, **values: str) -> None:
    """填欄位後送出；沒填的欄位沿用預設值。"""
    for name, field in vars(modal).items():
        if hasattr(field, "options"):
            chosen = [o.value for o in field.options if o.default]
            field._values = [values[name]] if name in values else chosen
        elif name in values:
            field._value = values[name]
        elif hasattr(field, "default"):
            field._value = field.default or ""
    await modal.on_submit(click())


BASIC = {"name": "歲末", "ends": "2027-01-01 00:00", "places": "100", "banner": "🎉 歲末試用"}


async def fill(view: CampaignView, **offer: str) -> None:
    await submit(await press(view, "add"), **BASIC)
    await submit(await press(view, "offer"), **offer)


async def actions(db: Sessions) -> list[str]:
    return [row.action for row in await AuditRepo(db).recent(50)]


async def test_create_after_review(
    view: CampaignView, billing: Billing, db_sessions: Sessions
) -> None:
    await submit(await press(view, "add"), **BASIC)
    assert "還沒儲存" in text(view) and "⚠️ 還沒設定" in text(view)
    assert button(view, "save").disabled
    await submit(await press(view, "offer"), benefit="points_bonus", amount="30")
    await submit(await press(view, "scope"), scope="new_users", days="7")
    assert "每天多 30 點" in text(view) and "第一次使用在 7 天內的人" in text(view)
    assert await billing.campaigns(9) == []  # 按儲存之前不寫入
    save = button(view, "save")
    for _ in range(2):  # 連按兩次
        await save.callback(click())
    [saved] = await billing.campaigns(9)
    assert saved == CampaignInfo(
        "歲末",
        NOW,
        datetime(2026, 12, 31, 16, tzinfo=UTC),
        scope="new_users",
        new_user_days=7,
        benefit="points_bonus",
        amount=30,
        banner_text="🎉 歲末試用",
        max_users=100,
        id=saved.id,
    )
    assert "✅ 已儲存「歲末」" in text(view) and "🟢 進行中 ・ 領取 0 / 100" in text(view)
    assert (await actions(db_sessions)).count("campaign.set") == 1
    # 建好的活動真的領得到
    allowance = await billing.allowance(USER, None, ())
    assert allowance is not None and allowance.bonus == 30


@pytest.mark.parametrize(
    ("offer", "shown"),
    [
        ({"benefit": "tier", "tier": "plus"}, "暫時升級成「進階」"),
        ({"benefit": "multiplier_discount", "amount": "20"}, "每次少扣 20%"),
        ({"benefit": "reset_card", "amount": "2"}, "送 2 張重置卡（不會過期）"),
        ({"benefit": "reset_card", "amount": "2", "card_days": "5"}, "領取後 5 天內有效"),
    ],
)
async def test_every_offer(
    view: CampaignView, billing: Billing, offer: dict[str, str], shown: str
) -> None:
    await fill(view, **offer)
    await press(view, "save")
    assert shown in text(view) and len(await billing.campaigns(9)) == 1


@pytest.mark.parametrize(
    ("modal", "values", "error"),
    [
        ("basic", {"ends": "明天"}, "時間的格式"),
        ("basic", {"places": "-1"}, "名額"),
        ("scope", {"scope": "guild", "target": "我的伺服器"}, "ID"),
        ("scope", {"scope": "role", "target": "99"}, "沒有這個角色"),
        ("scope", {"scope": "new_users", "days": ""}, "幾天內"),
        ("offer", {"benefit": "tier", "tier": NO_TIER}, "哪個等級"),
        ("offer", {"benefit": "points_bonus", "amount": "很多"}, "數量"),
    ],
)
async def test_bad_input_keeps_the_draft(
    view: CampaignView, modal: str, values: dict[str, str], error: str
) -> None:
    await fill(view, benefit="points_bonus", amount="30")
    before = view.draft
    await submit(await press(view, modal), **values)
    assert "⛔" in text(view) and error in text(view) and view.draft == before


async def test_refused_save_keeps_the_draft(view: CampaignView, billing: Billing) -> None:
    await fill(view, benefit="points_bonus", amount="30")
    await submit(await press(view, "basic"), ends="2026-12-22 11:00")
    await press(view, "save")
    assert "⛔ 結束時間" in text(view) and view.draft is not None
    await press(view, "cancel")
    assert view.draft is None and await billing.campaigns(9) == []


async def test_claimed_offer_is_locked(
    view: CampaignView, billing: Billing, db_sessions: Sessions
) -> None:
    await fill(view, benefit="points_bonus", amount="30")
    await press(view, "save")
    await press(view, "edit")
    stale = await press(view, "offer")  # 還沒人領的時候打開的表單
    await billing.allowance(USER, None, ())
    await submit(stale, amount="50")
    await press(view, "save")
    assert "⛔ 已經有人領取" in text(view)
    await press(view, "cancel")
    await press(view, "edit")
    assert button(view, "offer").disabled and "已經有 1 人領取" in text(view)
    # 其他設定照樣能改
    await submit(await press(view, "basic"), places="5")
    await press(view, "save")
    [saved] = await billing.campaigns(9)
    assert (saved.max_users, saved.amount, saved.claimed) == (5, 30, 1)


async def test_disable_stops_new_claims_only(
    view: CampaignView, billing: Billing, db_sessions: Sessions
) -> None:
    await fill(view, benefit="points_bonus", amount="30")
    await press(view, "save")
    await billing.allowance(USER, None, ())
    await press(view, "toggle")
    assert "⏸️ 停用 ・ 領取 1 / 100" in text(view)
    old, new = [await billing.allowance(u, None, ()) for u in (USER, USER + 1)]
    assert old is not None and old.bonus == 30 and new is not None and new.bonus == 0
    # 修改停用的活動不會重新啟用
    await press(view, "edit")
    await submit(await press(view, "basic"), name="改名")
    await press(view, "save")
    assert not (await billing.campaigns(9))[0].enabled
    await press(view, "toggle")
    assert "🟢 進行中" in text(view)
    assert (await actions(db_sessions)).count("campaign.enable") == 2


@pytest.mark.parametrize(
    "changed",
    [
        {"name": ""},
        {"ends_at": NOW},
        {"starts_at": NOW + timedelta(days=9)},
        {"banner_text": "字" * (MAX_BANNER + 1)},
        {"banner_text": "兩\n行"},
        {"max_users": -1},
        {"scope": "guild"},
        {"scope": "new_users", "new_user_days": 0},
        {"scope": "別的"},
        {"benefit": ""},
        {"benefit": "tier"},
        {"benefit": "tier", "tier_id": "沒有"},
        {"amount": 0},
        {"benefit": "multiplier_discount", "amount": 100},
        {"benefit": "reset_card", "amount": 101},
        {"benefit": "reset_card", "amount": 1, "card_days": 0},
    ],
)
async def test_rules_are_checked_on_the_server(billing: Billing, changed: dict[str, Any]) -> None:
    settings = {
        "name": "活動",
        "starts_at": NOW,
        "ends_at": NOW + timedelta(days=9),
        "benefit": "points_bonus",
        "amount": 1,
    }
    with pytest.raises(ValueError):
        await billing.save_campaign(CampaignInfo(**(settings | changed)), actor_id=DEV)
    assert await billing.campaigns(9) == []


async def test_every_item_checks_permission(view: CampaignView) -> None:
    async def deny(interaction: Any) -> bool:
        return False

    draft = CampaignInfo("活動", NOW, NOW + timedelta(days=1))
    view._check = deny
    modals = (BasicModal(view, None), ScopeModal(view, draft), OfferModal(view, draft))
    for item in (view, *modals):
        assert not await item.interaction_check(click())


async def test_trial_mode_warns_and_full_list_fits(view: CampaignView, billing: Billing) -> None:
    await billing.switch(BillingMode.TRIAL, actor_id=DEV, reason=None)
    for n in range(30):
        info = CampaignInfo(
            f"{n}" + "名" * 30, NOW, NOW + timedelta(days=1), benefit="points_bonus", amount=1
        )
        await billing.save_campaign(info, actor_id=DEV)
    await view.load()
    assert within_limits(view) and "現在是試用期" in text(view)
    assert "比較舊的活動" in text(view)
