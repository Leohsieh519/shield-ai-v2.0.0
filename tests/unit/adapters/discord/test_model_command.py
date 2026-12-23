import json
import os
from collections.abc import AsyncIterator, Collection, Sequence
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from shield_ai.adapters.discord.client import ShieldBot
from shield_ai.adapters.discord.model_command import (
    FOLLOW_DEFAULT,
    LOCKED,
    ModelPicker,
    make_model_command,
    model_options,
    page_text,
)
from shield_ai.control.billing import Allowance
from shield_ai.providers.base import ChatChunk, ChatRequest
from shield_ai.providers.catalog import Catalog
from shield_ai.providers.router import Router, catalog_source
from shield_ai.storage.catalog import CatalogRepo, NewModel, NewProvider, ProviderRecord
from shield_ai.storage.models import Model
from shield_ai.storage.resets import Card
from shield_ai.storage.tiers import TierInfo

SNAPSHOTS = Path(__file__).parent / "ui" / "snapshots"
USER = 42


class Echo:
    def __init__(self, record: ProviderRecord, key: str) -> None:
        pass

    async def stream(self, request: ChatRequest) -> AsyncIterator[ChatChunk]:
        yield ChatChunk(text_delta=request.model)


@pytest.fixture
async def catalog(catalog_repo: CatalogRepo) -> Catalog:
    await catalog_repo.seed_if_empty(
        [
            NewProvider(
                "deepseek",
                "openai_chat",
                "https://api.deepseek.com",
                "DS",
                (
                    NewModel("flash", "DeepSeek Flash", "chat"),
                    NewModel("pro", "DeepSeek Pro", "chat"),
                ),
            ),
            NewProvider(
                "nim",
                "openai_chat",
                "https://nim",
                "NIM",
                (NewModel("guard", "Guard", "moderation"),),
            ),
        ],
        {"default": [("deepseek", "flash")], "moderation": [("nim", "guard")]},
    )
    c = Catalog(catalog_repo, {"openai_chat": Echo}, environ={"DS": "k", "NIM": "k"})
    await c.reload()
    return c


def ids(c: Catalog) -> dict[str, int]:
    return {m.model_id: m.id for m in c.models()}


class FakeResponse:
    def __init__(self) -> None:
        self.sent: list[tuple[str | None, dict[str, Any]]] = []
        self.edited: list[Any] = []

    async def send_message(self, content: str | None = None, **kwargs: Any) -> None:
        self.sent.append((content, kwargs))

    async def edit_message(self, **kwargs: Any) -> None:
        self.edited.append(kwargs.get("view"))


class FakeAccount:
    """沒給 `allowance` 就是試用期；用掉一張卡之後用量歸零。"""

    def __init__(self, allowance: Allowance | None = None, cards: Sequence[Card] = ()) -> None:
        self.now, self.left = allowance, list(cards)
        self.used: list[int] = []
        self.error = ""

    async def allowance(
        self, user_id: int, guild_id: int | None, role_ids: Collection[int]
    ) -> Allowance | None:
        return self.now

    async def cards(self, user_id: int) -> Sequence[Card]:
        return list(self.left)

    async def use_card(self, user_id: int, card_id: int) -> None:
        if self.error:
            raise ValueError(self.error)
        assert self.now is not None
        self.used.append(card_id)
        self.left = [c for c in self.left if c.id != card_id]
        self.now = replace(self.now, used=0)


def interaction(values: list[str] | None = None) -> Any:
    return SimpleNamespace(
        user=SimpleNamespace(id=USER, display_name="Leo"),
        guild_id=None,
        data={"values": values or []},
        response=FakeResponse(),
    )


def test_page_text_default(catalog: Catalog) -> None:
    text = page_text(catalog, None, (3, 20))
    assert "目前使用：**DeepSeek Flash**（預設）" in text
    assert "今天已經問了 3 / 20 次" in text


def test_page_text_unlimited(catalog: Catalog) -> None:
    # 每日回合數上限是 0 = 不限制
    text = page_text(catalog, None, (3, 0))
    assert "今天已經問了 3 次（不限次數）" in text and "/ 0" not in text


def test_page_text_chosen(catalog: Catalog) -> None:
    text = page_text(catalog, ids(catalog)["pro"], (0, 20))
    assert "**DeepSeek Pro**（你選的）" in text


async def test_disabled_pref_falls_back(catalog: Catalog) -> None:
    pro = ids(catalog)["pro"]
    await catalog.set_user_pref(USER, pro)
    await catalog.set_model_enabled(pro, False, actor_id=1)
    text = page_text(catalog, pro, (0, 20))
    assert "**DeepSeek Flash**（預設）" in text and "DeepSeek Pro 目前停用" in text
    # Router 也一樣改用 default 角色
    choices = await Router(catalog_source(catalog, preference=catalog.user_pref)).choices(USER)
    assert [c.model_id for c in choices] == ["flash"]


def test_options_only_chat_models(catalog: Catalog) -> None:
    options = model_options(catalog, ids(catalog)["pro"])
    assert [(o.label, o.value, o.default) for o in options] == [
        ("跟隨預設（目前是 DeepSeek Flash）", FOLLOW_DEFAULT, False),
        ("DeepSeek Flash", str(ids(catalog)["flash"]), False),
        ("DeepSeek Pro", str(ids(catalog)["pro"]), True),
    ]
    assert options[1].description == "倍率 ×1"


def test_snapshot(catalog: Catalog) -> None:
    view = ModelPicker(catalog, None, (3, 20))
    actual = json.dumps(view.to_components(), ensure_ascii=False, indent=2) + "\n"  # type: ignore[no-untyped-call]
    path = SNAPSHOTS / "model_picker.json"
    if os.environ.get("UPDATE_SNAPSHOTS"):
        path.write_text(actual, encoding="utf-8", newline="\n")
    assert actual == path.read_text(encoding="utf-8")


async def test_pick_then_router_uses_it(catalog: Catalog) -> None:
    picker = ModelPicker(catalog, None, (0, 20))
    pro = ids(catalog)["pro"]
    i = interaction([str(pro)])
    await picker._picked(i)
    assert await catalog.user_pref(USER) == pro
    assert i.response.edited == [picker]
    router = Router(catalog_source(catalog, preference=catalog.user_pref))
    assert [c.model_id for c in await router.choices(USER)] == ["pro", "flash"]
    # 改回跟隨預設
    await picker._picked(interaction([FOLLOW_DEFAULT]))
    assert await catalog.user_pref(USER) is None


async def test_pick_disabled_model_is_rejected(catalog: Catalog) -> None:
    picker = ModelPicker(catalog, None, (0, 20))
    pro = ids(catalog)["pro"]
    await catalog.set_model_enabled(pro, False, actor_id=1)  # 面板開著的時候被停用
    i = interaction([str(pro)])
    await picker._picked(i)
    assert await catalog.user_pref(USER) is None
    assert i.response.sent[0][1]["ephemeral"] is True


async def test_command_is_ephemeral(catalog: Catalog) -> None:
    async def turns(user_id: int) -> tuple[int, int]:
        return 1, 20

    i = interaction()
    await make_model_command(catalog, turns, FakeAccount()).callback(i)  # type: ignore[call-arg]
    _, kwargs = i.response.sent[0]
    assert kwargs["ephemeral"] is True and isinstance(kwargs["view"], ModelPicker)


async def test_registered_globally(catalog: Catalog, tmp_path: Path) -> None:
    async def turns(user_id: int) -> tuple[int, int]:
        return 0, 20

    bot = ShieldBot(
        dev_guild_id=None,
        sync_state_path=tmp_path / "s",
        model=make_model_command(catalog, turns, FakeAccount()),
    )
    bot.tree.sync = AsyncMock()  # type: ignore[method-assign]
    await bot.setup_hook()
    assert "model" in {c.name for c in bot.tree.get_commands()}
    await bot.close()


# ── 正式計費（#318） ──


async def _lock_pro(catalog: Catalog, sessions: async_sessionmaker[AsyncSession]) -> int:
    pro = ids(catalog)["pro"]
    async with sessions.begin() as session:
        await session.execute(
            update(Model).where(Model.id == pro).values(min_tier="plus", multiplier=2.0)
        )
    await catalog.reload()
    return pro


def allowance(tier_id: str = "free", *, points: int = 20, used: int = 0) -> Allowance:
    tiers = ("free",) if tier_id == "free" else ("free", "plus")
    return Allowance(TierInfo(tier_id, "免費", 0, points, True), tiers, used)


async def test_paid_shows_tier_and_points(
    catalog: Catalog, db_sessions: async_sessionmaker[AsyncSession]
) -> None:
    pro = await _lock_pro(catalog, db_sessions)
    text = page_text(catalog, pro, (1, 20), allowance(used=15))
    assert "**DeepSeek Flash**（預設）" in text and "DeepSeek Pro 需要更高的等級" in text
    assert "等級：**免費**，今天剩下 18.5 / 20 點" in text and "點數不夠" not in text
    assert "點數不夠用這個模型" in page_text(catalog, None, (1, 20), allowance(used=195))
    assert "點數不限" in page_text(catalog, None, (1, 20), allowance(points=0, used=999))
    assert "**DeepSeek Pro**（你選的）" in page_text(catalog, pro, (1, 20), allowance("plus"))


async def test_paid_shows_campaign_offers(catalog: Catalog) -> None:
    tier = TierInfo("free", "免費", 0, 20, True)
    offer = Allowance(tier, ("free",), 295, bonus=10, discount=50)
    text = page_text(catalog, None, (1, 20), offer)
    assert "今天剩下 0.5 / 30 點" in text and "點數不夠" not in text  # ×1 打折後扣 0.5 點
    assert "試用活動：每天多 10 點、每次少扣 50%。" in text
    assert "試用活動" not in page_text(catalog, None, (1, 20), allowance())


async def test_locked_model_is_marked_and_rejected(
    catalog: Catalog, db_sessions: async_sessionmaker[AsyncSession]
) -> None:
    pro = await _lock_pro(catalog, db_sessions)
    options = {o.value: o.description for o in model_options(catalog, None, allowance())}
    assert options[str(pro)] == "🔒 需要更高的等級 ・ 倍率 ×2"
    i = interaction([str(pro)])
    await ModelPicker(catalog, None, (0, 20), allowance())._picked(i)
    assert i.response.sent == [(LOCKED, {"ephemeral": True})]
    assert await catalog.user_pref(USER) is None
    await ModelPicker(catalog, None, (0, 20), allowance("plus"))._picked(interaction([str(pro)]))
    assert await catalog.user_pref(USER) == pro


def _shown(view: Any) -> str:
    return "\n".join(c.content for c in view.walk_children() if hasattr(c, "content"))


def _card_button(view: Any) -> Any:
    found = [c for c in view.walk_children() if getattr(c, "custom_id", "") == "model:card"]
    return found[0] if found else None


async def _open(catalog: Catalog, account: FakeAccount) -> Any:
    async def turns(user_id: int) -> tuple[int, int]:
        return (0 if account.used else 5), 20

    i = interaction()
    await make_model_command(catalog, turns, account).callback(i)  # type: ignore[call-arg]
    return i.response.sent[0][1]["view"]


async def test_reset_card_needs_second_click(catalog: Catalog) -> None:
    soon = Card(1, datetime(2027, 1, 1, tzinfo=UTC))
    account = FakeAccount(allowance(used=195), [soon, Card(2, None)])
    view = await _open(catalog, account)
    assert "重置卡 2 張，最近一張 <t:" in _shown(view) and "剩下 0.5 / 20 點" in _shown(view)
    await _card_button(view).callback(interaction())
    assert account.used == [] and _card_button(view).label == "確定使用 1 張"
    i = interaction()
    await _card_button(view).callback(i)
    assert account.used == [1] and i.response.edited == [view]  # 先用快到期的
    assert "剩下 20 / 20 點" in _shown(view) and "今天已經問了 0 / 20 次" in _shown(view)
    assert "重置卡 1 張：" in _shown(view) and _card_button(view).label == "使用重置卡"


async def test_reset_card_error_is_shown(catalog: Catalog) -> None:
    account = FakeAccount(allowance(), [Card(1, None)])
    view = await _open(catalog, account)
    account.error = "你今天還沒用過額度，先把重置卡留著。"
    await _card_button(view).callback(interaction())
    i = interaction()
    await _card_button(view).callback(i)
    assert i.response.sent == [(account.error, {"ephemeral": True})] and i.response.edited == []


@pytest.mark.parametrize("paid", [True, False])
async def test_no_card_button_without_cards_or_in_trial(catalog: Catalog, paid: bool) -> None:
    account = FakeAccount(allowance()) if paid else FakeAccount(None, [Card(1, None)])
    assert _card_button(await _open(catalog, account)) is None


async def test_more_than_24_models_are_paged(catalog: Catalog) -> None:
    """下拉選單最多 25 項：第 25 個以後的模型也要選得到。"""
    provider = next(p.id for p in catalog.providers() if p.name == "deepseek")
    for n in range(24):
        await catalog.add_model(provider, NewModel(f"m{n}", f"模型 {n}", "chat"), actor_id=1)
    models = catalog.chat_models()
    assert len(models) == 26

    view = ModelPicker(catalog, None, (0, 20))
    pages = []
    for _ in range(2):
        components = json.dumps(view.to_components(), ensure_ascii=False)  # type: ignore[no-untyped-call]
        pages.append({m.id for m in models if f'"value": "{m.id}"' in components})
        await view._turn(1, interaction())
    assert pages[0] | pages[1] == {m.id for m in models} and len(pages[0]) == 24

    last = ModelPicker(catalog, models[-1].id, (0, 20))  # 停在目前選的模型那一頁
    options = model_options(catalog, models[-1].id, page=last._page)
    assert [o.value for o in options if o.default] == [str(models[-1].id)]
