import json
import os
from collections.abc import AsyncIterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import discord
import pytest
from discord.ext import commands
from structlog.testing import capture_logs

from shield_ai.adapters.discord.admin import (
    DENIED,
    ModelModal,
    ModelPick,
    ModelsPanel,
    ProviderModal,
    ProviderPick,
    make_admin_command,
    page_text,
    parse_prices,
    pick_options,
)
from shield_ai.adapters.discord.client import ShieldBot
from shield_ai.providers.base import ChatChunk, ChatRequest, ProviderError
from shield_ai.providers.catalog import Catalog
from shield_ai.providers.discovery import Discovered
from shield_ai.storage.catalog import CatalogRepo, NewModel, NewProvider, ProviderRecord

SNAPSHOTS = Path(__file__).parent / "ui" / "snapshots"
OWNER = 7
ENV = {"DS_KEYS": "sk-secret-1,sk-secret-2"}


class Echo:
    def __init__(self, record: ProviderRecord, key: str) -> None:
        pass

    async def stream(self, request: ChatRequest) -> AsyncIterator[ChatChunk]:
        yield ChatChunk(text_delta="ok")


@pytest.fixture
async def catalog(catalog_repo: CatalogRepo) -> Catalog:
    await catalog_repo.seed_if_empty(
        [
            NewProvider(
                "deepseek",
                "openai_chat",
                "https://api.deepseek.com",
                "DS_KEYS",
                (NewModel("deepseek-chat", "DeepSeek", "chat", 0.3, 1.2),),
            )
        ],
        {"default": [("deepseek", "deepseek-chat")]},
    )
    c = Catalog(catalog_repo, {"openai_chat": Echo}, environ=ENV)
    await c.reload()
    return c


class FakeResponse:
    def __init__(self) -> None:
        self.sent: list[tuple[str | None, Any]] = []
        self.edited: list[Any] = []
        self.modals: list[Any] = []

    async def send_message(self, content: str | None = None, **kwargs: Any) -> None:
        self.sent.append((content, kwargs.get("view")))

    async def edit_message(self, **kwargs: Any) -> None:
        self.edited.append(kwargs.get("view"))

    async def send_modal(self, modal: Any) -> None:
        self.modals.append(modal)

    async def defer(self, **_: Any) -> None:
        pass


class FakeInteraction:
    def __init__(self, *, user_id: int = OWNER, values: list[str] | None = None) -> None:
        self.user = SimpleNamespace(id=user_id)
        self.client = commands.Bot(
            command_prefix="!", intents=discord.Intents.none(), owner_id=OWNER
        )
        self.data = {"values": values or []}
        self.response = FakeResponse()
        self.original: list[Any] = []

    async def edit_original_response(self, **kwargs: Any) -> None:
        self.original.append(kwargs.get("view"))


async def no_discover(provider: ProviderRecord) -> list[Discovered]:
    return []


def fill(modal: Any, **values: str) -> None:
    for name, value in values.items():
        getattr(modal, name)._value = value


def test_page_text(catalog: Catalog) -> None:
    text = page_text(catalog)
    assert "🟢 deepseek" in text and "金鑰 `DS_KEYS`（2 把）" in text
    assert "DeepSeek `deepseek-chat` · chat · $0.3 / $1.2" in text
    assert "`default`：DeepSeek" in text and "`moderation`：（沒有可用的模型）" in text
    assert "sk-secret" not in text


def test_panel_snapshot(catalog: Catalog) -> None:
    view = ModelsPanel(catalog, no_discover)
    actual = json.dumps(view.to_components(), ensure_ascii=False, indent=2) + "\n"  # type: ignore[no-untyped-call]
    path = SNAPSHOTS / "admin_models.json"
    if os.environ.get("UPDATE_SNAPSHOTS"):
        path.write_text(actual, encoding="utf-8", newline="\n")
    assert actual == path.read_text(encoding="utf-8")


@pytest.mark.parametrize(
    ("text", "expected"),
    [("0.3 / 1.2", (0.3, 1.2, 0.0)), ("$0.3/$1.2/0.006", (0.3, 1.2, 0.006)), ("1，2", (1, 2, 0))],
)
def test_parse_prices(text: str, expected: tuple[float, float, float]) -> None:
    assert parse_prices(text) == pytest.approx(expected)


@pytest.mark.parametrize("text", ["", "1", "1/2/3/4", "a/b", "-1/2"])
def test_parse_prices_rejects(text: str) -> None:
    with pytest.raises(ValueError):
        parse_prices(text)


def test_pick_options_hides_existing_and_filters() -> None:
    found = [Discovered("deepseek-chat"), Discovered("deepseek-reasoner"), Discovered("qwen-max")]
    assert [o.value for o in pick_options(found, {"deepseek-chat"})] == [
        "deepseek-reasoner",
        "qwen-max",
    ]
    assert [o.value for o in pick_options(found, set(), "QWEN")] == ["qwen-max"]
    many = [Discovered(f"m{i:03}") for i in range(40)]
    assert len(pick_options(many, set())) == 25


async def test_non_owner_is_denied(catalog: Catalog) -> None:
    command = make_admin_command(catalog, no_discover)
    stranger = FakeInteraction(user_id=99)
    await command.callback(stranger)  # type: ignore[arg-type, call-arg]
    assert stranger.response.sent == [(DENIED, None)]
    # 面板上的按鈕也要檢查（面板被轉貼或別人點到）
    assert not await ModelsPanel(catalog, no_discover).interaction_check(
        FakeInteraction(user_id=99)
    )  # type: ignore[arg-type]


async def test_owner_gets_ephemeral_panel(catalog: Catalog) -> None:
    command = make_admin_command(catalog, no_discover)
    owner = FakeInteraction()
    owner.response.send_message = AsyncMock()  # type: ignore[method-assign]
    await command.callback(owner)  # type: ignore[arg-type, call-arg]
    kwargs = owner.response.send_message.call_args.kwargs
    assert kwargs["ephemeral"] is True and isinstance(kwargs["view"], ModelsPanel)


async def test_toggle_model_and_audit(catalog: Catalog) -> None:
    panel = ModelsPanel(catalog, no_discover)
    model = catalog.models()[0]
    interaction = FakeInteraction(values=[f"m:{model.id}"])
    with capture_logs() as logs:
        await panel._toggle(interaction)  # type: ignore[arg-type]
    assert not catalog.model(model.id).enabled  # type: ignore[union-attr]
    assert catalog.role("default") == ()
    assert interaction.response.edited == [panel]
    assert logs[-1]["action"] == "model_enabled" and logs[-1]["user_id"] == OWNER


async def test_add_provider(catalog: Catalog) -> None:
    panel = ModelsPanel(catalog, no_discover)
    modal = ProviderModal(panel)
    fill(modal, name="qwen", base_url="https://dashscope.example/v1", key_env="QWEN_API_KEYS")
    interaction = FakeInteraction()
    with capture_logs() as logs:
        await modal.on_submit(interaction)  # type: ignore[arg-type]
    assert [p.name for p in catalog.providers()] == ["deepseek", "qwen"]
    assert interaction.response.edited == [panel]
    assert logs[-1]["key_env"] == "QWEN_API_KEYS"
    # 名稱重複
    again = FakeInteraction()
    await modal.on_submit(again)  # type: ignore[arg-type]
    assert "已經有" in (again.response.sent[0][0] or "")


@pytest.mark.parametrize(
    ("base_url", "key_env", "message"),
    [
        ("http://x.example", "QWEN_API_KEYS", "https"),
        ("https://x.example", "sk-abc123", "環境變數名稱"),  # 把金鑰貼進來時拒絕
        # #97 審查：不能指到主機的其他機密
        ("https://x.example", "DISCORD_TOKEN", "_API_KEY"),
        ("https://x.example", "MASTER_KEY", "_API_KEY"),
    ],
)
async def test_add_provider_rejects(
    catalog: Catalog, base_url: str, key_env: str, message: str
) -> None:
    modal = ProviderModal(ModelsPanel(catalog, no_discover))
    fill(modal, name="x", base_url=base_url, key_env=key_env)
    interaction = FakeInteraction()
    await modal.on_submit(interaction)  # type: ignore[arg-type]
    assert message in (interaction.response.sent[0][0] or "")
    assert [p.name for p in catalog.providers()] == ["deepseek"]


async def test_explore_then_add_model(catalog: Catalog) -> None:
    found = [Discovered("deepseek-chat"), Discovered("deepseek-reasoner", "R1", 0.55, 2.19)]

    async def discover(provider: ProviderRecord) -> list[Discovered]:
        return found

    panel = ModelsPanel(catalog, discover)
    panel.origin = FakeInteraction()  # type: ignore[assignment]
    provider = catalog.providers()[0]

    picked = FakeInteraction(values=[str(provider.id)])
    await ProviderPick(panel, [provider])._picked(picked)  # type: ignore[arg-type]
    pick = picked.original[0]
    assert isinstance(pick, ModelPick)

    chosen = FakeInteraction(values=["deepseek-reasoner"])
    await pick._picked(chosen)  # type: ignore[arg-type]
    modal = chosen.response.modals[0]
    assert isinstance(modal, ModelModal)
    assert (modal.model_id.value, modal.display_name.value, modal.prices.value) == (
        "deepseek-reasoner",
        "R1",
        "0.55 / 2.19",
    )

    submit = FakeInteraction()
    await modal.on_submit(submit)  # type: ignore[arg-type]
    added = [m for m in catalog.models() if m.model_id == "deepseek-reasoner"]
    assert [(m.display_name, m.kind, m.price_in, m.price_out) for m in added] == [
        ("R1", "chat", 0.55, 2.19)
    ]
    assert panel.origin.original == [panel]  # type: ignore[union-attr]  # 面板跟著更新


async def test_explore_failure_allows_manual(catalog: Catalog) -> None:
    async def broken(provider: ProviderRecord) -> list[Discovered]:
        raise ProviderError("供應商回應 HTTP 401", status=401, retryable=False)

    panel = ModelsPanel(catalog, broken)
    provider = catalog.providers()[0]
    picked = FakeInteraction(values=[str(provider.id)])
    await ProviderPick(panel, [provider])._picked(picked)  # type: ignore[arg-type]
    text = json.dumps(picked.original[0].to_components(), ensure_ascii=False)
    assert "取得模型清單失敗" in text and "手動輸入" in text


async def test_add_model_rejects_bad_kind(catalog: Catalog) -> None:
    modal = ModelModal(ModelsPanel(catalog, no_discover), catalog.providers()[0], None)
    fill(modal, model_id="x", display_name="X", kind="image", prices="1/2")
    interaction = FakeInteraction()
    await modal.on_submit(interaction)  # type: ignore[arg-type]
    assert "chat 或 moderation" in (interaction.response.sent[0][0] or "")
    assert len(catalog.models()) == 1


async def test_admin_registered_only_in_dev_guild(catalog: Catalog, tmp_path: Path) -> None:
    for dev_guild_id in (123, None):
        bot = ShieldBot(
            dev_guild_id=dev_guild_id,
            sync_state_path=tmp_path / "s",
            admin=make_admin_command(catalog, no_discover),
        )
        bot.tree.sync = AsyncMock()  # type: ignore[method-assign]
        await bot.setup_hook()
        assert "admin" not in {c.name for c in bot.tree.get_commands()}  # 不是全域指令
        guild_commands = bot.tree.get_commands(guild=discord.Object(id=123))
        assert ("admin" in {c.name for c in guild_commands}) is (dev_guild_id is not None)
        await bot.close()
        (tmp_path / "s").unlink()
