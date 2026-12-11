import json
import os
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import discord
import pytest
from discord.ext import commands
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from structlog.testing import capture_logs

from shield_ai.adapters.discord.admin import (
    ADMIN,
    DENIED,
    OWNER_ONLY,
    AdminPanel,
    Home,
    KeysModal,
    KillConfirm,
    KillReasonModal,
    ModelModal,
    ModelPick,
    ProviderModal,
    ProviderPick,
    RolesView,
    Status,
    VendorPick,
    home_text,
    make_admin_command,
    page_text,
    parse_prices,
    pick_options,
    probe,
    role_options,
    status_text,
    vendor_options,
)
from shield_ai.adapters.discord.client import ShieldBot
from shield_ai.adapters.discord.ui.budget import within_limits
from shield_ai.control.access import BETA_MODE, KILL_SWITCH, MAINTENANCE, AccessControl
from shield_ai.control.quotas import TrialQuota
from shield_ai.observability.status import ModelHealth, ModelStats, Space, StatusBoard, StatusReport
from shield_ai.providers.base import ChatChunk, ChatRequest, ProviderError
from shield_ai.providers.catalog import Catalog
from shield_ai.providers.discovery import Discovered
from shield_ai.providers.vendors import VENDORS
from shield_ai.storage.access import AccessRepo
from shield_ai.storage.audit import AuditRepo
from shield_ai.storage.catalog import CatalogRepo, NewModel, NewProvider, ProviderRecord
from shield_ai.storage.quotas import QuotaRepo
from shield_ai.storage.usage import UsageRecord, UsageRepo

SNAPSHOTS = Path(__file__).parent / "ui" / "snapshots"
OWNER = 7
DEV = 8
NOW = datetime(2026, 12, 11, 4, tzinfo=UTC)  # 台灣時間 12:00
IDLE = Status(
    {KILL_SWITCH: False, MAINTENANCE: False, BETA_MODE: False},
    {"daily": (0.0, 5.0), "monthly": (0.0, 100.0)},
)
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
    c = Catalog(catalog_repo, {"openai_chat": Echo}, environ=ENV, master_key=os.urandom(32))
    await c.reload()
    return c


@pytest.fixture
def stats() -> ModelStats:
    return ModelStats()


@pytest.fixture
def home(
    db_sessions: async_sessionmaker[AsyncSession],
    usage_repo: UsageRepo,
    quota_repo: QuotaRepo,
    stats: ModelStats,
    tmp_path: Path,
) -> Home:
    access = AccessControl(AccessRepo(db_sessions), owner_ids=[OWNER], clock=lambda: NOW)
    quota = TrialQuota(
        usage_repo,
        quota_repo,
        daily_turns_per_user=20,
        daily_budget_usd=5.0,
        monthly_budget_usd=100.0,
        rate_per_minute={"user": 0, "channel": 0, "guild": 0},
        daily_tool_uses={"user": 0, "guild": 0},
        clock=lambda: NOW,
    )
    board = StatusBoard(stats, usage_repo, disk_path=tmp_path, root=tmp_path, clock=lambda: NOW)
    return Home(access, quota, board)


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


def test_panel_snapshot(catalog: Catalog, home: Home) -> None:
    view = AdminPanel(catalog, no_discover, "owner", home, IDLE)
    view.page = ADMIN.page("models", "owner")  # type: ignore[assignment]
    view.render()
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


async def test_non_owner_is_denied(catalog: Catalog, home: Home) -> None:
    command = make_admin_command(catalog, no_discover, home)
    stranger = FakeInteraction(user_id=99)
    await command.callback(stranger)  # type: ignore[arg-type, call-arg]
    assert stranger.response.sent == [(DENIED, None)]
    # 面板上的按鈕也要檢查（面板被轉貼或別人點到）
    assert not await AdminPanel(catalog, no_discover, "owner", home, IDLE).interaction_check(
        FakeInteraction(user_id=99)
    )  # type: ignore[arg-type]


async def test_owner_gets_ephemeral_panel(catalog: Catalog, home: Home) -> None:
    command = make_admin_command(catalog, no_discover, home)
    owner = FakeInteraction()
    owner.response.send_message = AsyncMock()  # type: ignore[method-assign]
    await command.callback(owner)  # type: ignore[arg-type, call-arg]
    kwargs = owner.response.send_message.call_args.kwargs
    assert kwargs["ephemeral"] is True and isinstance(kwargs["view"], AdminPanel)


async def test_toggle_model_and_audit(catalog: Catalog, home: Home) -> None:
    panel = AdminPanel(catalog, no_discover, "owner", home, IDLE)
    model = catalog.models()[0]
    interaction = FakeInteraction(values=[f"m:{model.id}"])
    with capture_logs() as logs:
        await panel._toggle(interaction)  # type: ignore[arg-type]
    assert not catalog.model(model.id).enabled  # type: ignore[union-attr]
    assert catalog.role("default") == ()
    assert interaction.response.edited == [panel]
    assert logs[-1]["action"] == "model_enabled" and logs[-1]["user_id"] == OWNER


async def test_add_provider(catalog: Catalog, home: Home) -> None:
    panel = AdminPanel(catalog, no_discover, "owner", home, IDLE)
    modal = ProviderModal(panel)
    fill(modal, name="qwen", base_url="https://dashscope.example/v1", key_env="QWEN_API_KEYS")
    interaction = FakeInteraction()
    with capture_logs() as logs:
        await modal.on_submit(interaction)  # type: ignore[arg-type]
    assert [p.name for p in catalog.providers()] == ["deepseek", "qwen"]
    assert "已新增 **qwen**" in _text(interaction.response.edited[0])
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
    catalog: Catalog, base_url: str, key_env: str, message: str, home: Home
) -> None:
    modal = ProviderModal(AdminPanel(catalog, no_discover, "owner", home, IDLE))
    fill(modal, name="x", base_url=base_url, key_env=key_env)
    interaction = FakeInteraction()
    await modal.on_submit(interaction)  # type: ignore[arg-type]
    assert message in (interaction.response.sent[0][0] or "")
    assert [p.name for p in catalog.providers()] == ["deepseek"]


async def test_explore_then_add_model(catalog: Catalog, home: Home) -> None:
    found = [Discovered("deepseek-chat"), Discovered("deepseek-reasoner", "R1", 0.55, 2.19)]

    async def discover(provider: ProviderRecord) -> list[Discovered]:
        return found

    panel = AdminPanel(catalog, discover, "owner", home, IDLE)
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


async def test_explore_failure_allows_manual(catalog: Catalog, home: Home) -> None:
    async def broken(provider: ProviderRecord) -> list[Discovered]:
        raise ProviderError("供應商回應 HTTP 401", status=401, retryable=False)

    panel = AdminPanel(catalog, broken, "owner", home, IDLE)
    provider = catalog.providers()[0]
    picked = FakeInteraction(values=[str(provider.id)])
    await ProviderPick(panel, [provider])._picked(picked)  # type: ignore[arg-type]
    text = json.dumps(picked.original[0].to_components(), ensure_ascii=False)
    assert "取得模型清單失敗" in text and "手動輸入" in text


async def test_add_model_kind_is_selected(catalog: Catalog, home: Home) -> None:
    # 種類改成用選的，不用打字（#104）
    modal = ModelModal(
        AdminPanel(catalog, no_discover, "owner", home, IDLE), catalog.providers()[0], None
    )
    assert [o.value for o in modal.kind.options if o.default] == ["chat"]
    fill(modal, model_id="g", display_name="G", prices="0/0")
    modal.kind._values = ["moderation"]
    await modal.on_submit(FakeInteraction())  # type: ignore[arg-type]
    assert catalog.models()[-1].kind == "moderation"


def test_guard_model_defaults_to_moderation(catalog: Catalog, home: Home) -> None:
    found = Discovered("nvidia/llama-3.1-nemotron-safety-guard-8b-v3")
    modal = ModelModal(
        AdminPanel(catalog, no_discover, "owner", home, IDLE), catalog.providers()[0], found
    )
    assert [o.value for o in modal.kind.options if o.default] == ["moderation"]


def _text(view: Any) -> str:
    """view 裡所有 TextDisplay 的文字。"""
    return "\n".join(
        i.content for i in view.walk_children() if isinstance(i, discord.ui.TextDisplay)
    )


def test_vendor_options(catalog: Catalog) -> None:
    # 已經加入的（deepseek）和還沒有適配器的不列；標出主機上有沒有金鑰；最後是「其他」
    options = vendor_options(catalog)
    values = [o.value for o in options]
    assert "deepseek" not in values
    assert not {v.name for v in VENDORS if v.adapter is None} & set(values)
    assert values[0] == "qwen" and values[-1] == "custom"
    assert options[0].description == "主機的 .env 還沒有 QWEN_API_KEYS"


async def test_vendor_without_keys(catalog: Catalog, home: Home) -> None:
    pick = VendorPick(AdminPanel(catalog, no_discover, "owner", home, IDLE))
    interaction = FakeInteraction(values=["qwen"])
    with capture_logs() as logs:
        await pick._picked(interaction)  # type: ignore[arg-type]
    qwen = catalog.providers()[-1]
    assert (qwen.name, qwen.base_url, qwen.key_ref, qwen.extra) == (
        "qwen",
        "https://dashscope-intl.aliyuncs.com/compatible-mode/v1",
        "QWEN_API_KEYS",
        {"price_schedule": "flat"},
    )
    assert logs[-1]["action"] == "provider_added"
    assert "把 `QWEN_API_KEYS` 放進主機" in _text(interaction.original[0])


async def test_vendor_with_keys_lists_models(
    catalog: Catalog, monkeypatch: pytest.MonkeyPatch, home: Home
) -> None:
    # 有金鑰就直接列出 /models 的模型，可以接著新增
    monkeypatch.setitem(ENV, "QWEN_API_KEYS", "q1")

    async def discover(provider: ProviderRecord) -> list[Discovered]:
        assert provider.name == "qwen"
        return [Discovered("qwen-max")]

    pick = VendorPick(AdminPanel(catalog, discover, "owner", home, IDLE))
    interaction = FakeInteraction(values=["qwen"])
    await pick._picked(interaction)  # type: ignore[arg-type]
    view = interaction.original[0]
    assert isinstance(view, ModelPick)
    assert "已新增 **Qwen（阿里雲國際版）**" in _text(view) and "找到 1 個模型" in _text(view)


async def test_vendor_custom_opens_modal(catalog: Catalog, home: Home) -> None:
    pick = VendorPick(AdminPanel(catalog, no_discover, "owner", home, IDLE))
    interaction = FakeInteraction(values=["custom"])
    await pick._picked(interaction)  # type: ignore[arg-type]
    assert isinstance(interaction.response.modals[0], ProviderModal)
    assert len(catalog.providers()) == 1


async def test_admin_registered_only_in_dev_guild(
    catalog: Catalog, tmp_path: Path, home: Home
) -> None:
    for dev_guild_id in (123, None):
        bot = ShieldBot(
            dev_guild_id=dev_guild_id,
            sync_state_path=tmp_path / "s",
            admin=make_admin_command(catalog, no_discover, home),
        )
        bot.tree.sync = AsyncMock()  # type: ignore[method-assign]
        await bot.setup_hook()
        assert "admin" not in {c.name for c in bot.tree.get_commands()}  # 不是全域指令
        guild_commands = bot.tree.get_commands(guild=discord.Object(id=123))
        assert ("admin" in {c.name for c in guild_commands}) is (dev_guild_id is not None)
        await bot.close()
        (tmp_path / "s").unlink()


# ── 🎭 角色、🧪 測試（#90 PR 4b）──


async def add_models(catalog: Catalog) -> tuple[int, int, int]:
    """多加兩個 chat 模型與一個審查模型，回傳它們的 `models.id`。"""
    provider = catalog.providers()[0].id
    r1 = await catalog.add_model(provider, NewModel("deepseek-reasoner", "R1", "chat"))
    v3 = await catalog.add_model(provider, NewModel("deepseek-v3", "V3", "chat"))
    guard = await catalog.add_model(provider, NewModel("guard", "Guard", "moderation"))
    return r1, v3, guard


def ids(catalog: Catalog, role: str) -> list[str]:
    return [m.model_id for m in catalog.role(role)]


async def test_role_options_match_kind(catalog: Catalog) -> None:
    *_, guard = await add_models(catalog)
    chat = [o.description for o in role_options(catalog, "default", ())]
    assert chat == ["deepseek-chat", "deepseek-reasoner", "deepseek-v3"]
    assert [o.value for o in role_options(catalog, "moderation", ())] == [str(guard)]


async def test_roles_snapshot(catalog: Catalog, home: Home) -> None:
    await add_models(catalog)
    view = RolesView(AdminPanel(catalog, no_discover, "owner", home, IDLE))
    actual = json.dumps(view.to_components(), ensure_ascii=False, indent=2) + "\n"  # type: ignore[no-untyped-call]
    path = SNAPSHOTS / "admin_roles.json"
    if os.environ.get("UPDATE_SNAPSHOTS"):
        path.write_text(actual, encoding="utf-8", newline="\n")
    assert actual == path.read_text(encoding="utf-8")


async def test_set_primary_keeps_fallbacks(catalog: Catalog, home: Home) -> None:
    r1, v3, _ = await add_models(catalog)
    view = RolesView(AdminPanel(catalog, no_discover, "owner", home, IDLE))
    interaction = FakeInteraction(values=[str(v3)])
    with capture_logs() as logs:
        await view._fallbacks("default", interaction)  # type: ignore[arg-type]
    assert ids(catalog, "default") == ["deepseek-chat", "deepseek-v3"]
    # 換主要模型：原本的主要模型不會自動變備援，原本的備援保留
    await view._primary("default", FakeInteraction(values=[str(r1)]))  # type: ignore[arg-type]
    assert ids(catalog, "default") == ["deepseek-reasoner", "deepseek-v3"]
    assert logs[-1] == {
        "event": "admin_change",
        "log_level": "info",
        "user_id": OWNER,
        "action": "role_set",
        "role": "default",
        "models": ["deepseek-chat", "deepseek-v3"],
    }
    assert interaction.response.edited == [view]


async def test_fallbacks_follow_catalog_order(catalog: Catalog, home: Home) -> None:
    r1, v3, _ = await add_models(catalog)
    view = RolesView(AdminPanel(catalog, no_discover, "owner", home, IDLE))
    await view._fallbacks("default", FakeInteraction(values=[str(v3), str(r1)]))  # type: ignore[arg-type]
    assert ids(catalog, "default") == ["deepseek-chat", "deepseek-reasoner", "deepseek-v3"]


async def test_disabled_fallback_survives_edit(catalog: Catalog, home: Home) -> None:
    # 暫時停用的備援不在選單裡，改角色時不能被洗掉
    r1, v3, _ = await add_models(catalog)
    view = RolesView(AdminPanel(catalog, no_discover, "owner", home, IDLE))
    await view._fallbacks("default", FakeInteraction(values=[str(r1), str(v3)]))  # type: ignore[arg-type]
    await catalog.set_model_enabled(r1, False)
    await view._fallbacks("default", FakeInteraction(values=[str(v3)]))  # type: ignore[arg-type]
    await catalog.set_model_enabled(r1, True)
    assert ids(catalog, "default") == ["deepseek-chat", "deepseek-v3", "deepseek-reasoner"]


async def test_moderation_role_shows_missing_models(catalog: Catalog, home: Home) -> None:
    view = RolesView(AdminPanel(catalog, no_discover, "owner", home, IDLE))
    assert "`moderation`：沒有可用的 moderation 模型" in json.dumps(
        view.to_components(),  # type: ignore[no-untyped-call]
        ensure_ascii=False,
    )


async def test_probe_ok(catalog: Catalog) -> None:
    result = await probe(catalog, catalog.providers()[0])
    assert result.startswith("✅ **deepseek**（`deepseek-chat`）回應正常")


async def test_probe_error(catalog_repo: CatalogRepo, catalog: Catalog) -> None:
    class Down(Echo):
        async def stream(self, request: ChatRequest) -> AsyncIterator[ChatChunk]:
            assert request.params.max_tokens == 1  # 最小請求
            raise ProviderError("供應商回應 HTTP 503", status=503, retryable=True)
            yield ChatChunk()  # pragma: no cover

    down = Catalog(catalog_repo, {"openai_chat": Down}, environ=ENV)
    await down.reload()
    result = await probe(down, down.providers()[0])
    assert result == "❌ **deepseek**（`deepseek-chat`）：供應商回應 HTTP 503"
    assert "sk-secret" not in result


async def test_probe_image_model(catalog_repo: CatalogRepo) -> None:
    # 第一個模型是生圖模型時，🧪 生一張測試圖（#125）
    class Painter:
        def __init__(self, record: ProviderRecord, key: str, model: str) -> None:
            self.model = model

        async def generate(self, prompt: str, *, image: str | None = None) -> str:
            if self.model == "broken":
                raise ProviderError("供應商回應 HTTP 400", status=400, retryable=False)
            return "https://cdn.example/t.png"

    images = (NewModel("agnes-image", "Agnes Image", "image"),)
    await catalog_repo.seed_if_empty(
        [NewProvider("agnes", "openai_chat", "https://a.example", "DS_KEYS", images)], {}
    )
    catalog = Catalog(catalog_repo, {"openai_chat": Echo}, environ=ENV)
    await catalog.reload()
    agnes = catalog.providers()[0]
    assert "不支援生圖" in await probe(catalog, agnes)
    catalog = Catalog(
        catalog_repo, {"openai_chat": Echo}, environ=ENV, image_adapters={"openai_chat": Painter}
    )
    await catalog.reload()
    result = await probe(catalog, agnes)
    assert result.startswith("✅ **agnes**（`agnes-image`）生圖正常")
    assert result.endswith("[測試圖](https://cdn.example/t.png)")


async def test_probe_without_models(catalog: Catalog) -> None:
    provider = await catalog.add_provider(
        NewProvider("qwen", "openai_chat", "https://q.example", "QWEN_API_KEYS", ())
    )
    record = catalog.provider(provider)
    assert record is not None
    assert "還沒有模型" in await probe(catalog, record)


async def test_test_flow_shows_result_above_picker(catalog: Catalog, home: Home) -> None:
    panel = AdminPanel(catalog, no_discover, "owner", home, IDLE)
    pick = ProviderPick(panel, list(catalog.providers()), purpose="test")
    interaction = FakeInteraction(values=[str(catalog.providers()[0].id)])
    await pick._picked(interaction)  # type: ignore[arg-type]
    (view,) = interaction.original
    text = json.dumps(view.to_components(), ensure_ascii=False)
    assert "✅ **deepseek**" in text and "admin:test_provider" in text


async def test_role_without_keys_not_saved(catalog: Catalog, home: Home) -> None:
    # 金鑰還沒放進 .env 的供應商：設成 moderation 會讓 bot 拒絕所有訊息（fail-closed），所以不存
    provider = await catalog.add_provider(
        NewProvider(
            "nim",
            "openai_chat",
            "https://nim.example",
            "NIM_API_KEY",
            (NewModel("guard", "Guard", "moderation"),),
        )
    )
    guard = catalog.models(provider)[0].id
    view = RolesView(AdminPanel(catalog, no_discover, "owner", home, IDLE))
    interaction = FakeInteraction(values=[str(guard)])
    await view._primary("moderation", interaction)  # type: ignore[arg-type]
    assert catalog.role("moderation") == ()
    assert "沒有金鑰" in (interaction.response.sent[0][0] or "")


async def _guarded(catalog: Catalog, *names: str) -> list[int]:
    # 有金鑰的審查模型，依序設成 moderation 角色
    provider = await catalog.add_provider(
        NewProvider(
            "nim",
            "openai_chat",
            "https://nim.example",
            "DS_KEYS",
            tuple(NewModel(n, n, "moderation") for n in names),
        )
    )
    ids = [m.id for m in catalog.models(provider)]
    await catalog.set_role("moderation", ids)
    return ids


async def test_toggle_last_moderation_model_refused(catalog: Catalog, home: Home) -> None:
    # #102：停用最後一個審查模型，bot 會拒絕所有訊息（fail-closed），所以不停用
    (guard,) = await _guarded(catalog, "guard")
    panel = AdminPanel(catalog, no_discover, "owner", home, IDLE)
    interaction = FakeInteraction(values=[f"m:{guard}"])
    await panel._toggle(interaction)  # type: ignore[arg-type]
    assert catalog.model(guard).enabled  # type: ignore[union-attr]
    assert "沒有能用的審查模型" in (interaction.response.sent[0][0] or "")
    assert interaction.response.edited == []


async def test_toggle_moderation_provider_refused(catalog: Catalog, home: Home) -> None:
    await _guarded(catalog, "guard-a", "guard-b")
    nim = catalog.providers()[-1]
    interaction = FakeInteraction(values=[f"p:{nim.id}"])
    await AdminPanel(catalog, no_discover, "owner", home, IDLE)._toggle(interaction)  # type: ignore[arg-type]
    assert catalog.provider(nim.id).enabled  # type: ignore[union-attr]
    assert interaction.response.sent


async def test_toggle_moderation_model_with_backup(catalog: Catalog, home: Home) -> None:
    # 還有備援的話照常停用；重新啟用也不擋
    first, _ = await _guarded(catalog, "guard-a", "guard-b")
    panel = AdminPanel(catalog, no_discover, "owner", home, IDLE)
    for enabled in (False, True):
        interaction = FakeInteraction(values=[f"m:{first}"])
        await panel._toggle(interaction)  # type: ignore[arg-type]
        assert catalog.model(first).enabled is enabled  # type: ignore[union-attr]
        assert interaction.response.sent == []


async def test_paste_keys(catalog: Catalog, catalog_repo: CatalogRepo, home: Home) -> None:
    # 🔑 Owner 貼上金鑰：加密存 DB，和 .env 的一起輪替，不用重啟（05 §2、#104）
    panel = AdminPanel(catalog, no_discover, "owner", home, IDLE)
    provider = catalog.providers()[0]
    pick = ProviderPick(panel, [provider], purpose="keys")
    opened = FakeInteraction(values=[str(provider.id)])
    await pick._picked(opened)  # type: ignore[arg-type]
    modal = opened.response.modals[0]
    assert isinstance(modal, KeysModal) and modal.keys.default is None

    fill(modal, keys="fake-aaaa1111,\nfake-bbbb2222")
    interaction = FakeInteraction()
    with capture_logs() as logs:
        await modal.on_submit(interaction)  # type: ignore[arg-type]
    assert len(catalog.key_pool(provider.id)) == 4  # .env 2 把 + 貼上 2 把
    assert catalog.stored_keys(provider.id) == ["fake-aaaa1111", "fake-bbbb2222"]
    text = _text(interaction.response.edited[0])
    assert "`…1111`、`…2222`" in text and "fake-" not in text
    assert logs[-1]["action"] == "provider_keys_set" and logs[-1]["count"] == 2
    assert "fake-" not in str(logs)
    assert "其中 /admin 貼上 2 把" in page_text(catalog) and "fake-" not in page_text(catalog)
    # DB 裡是密文
    (stored,) = [p.key_encrypted for p in await catalog_repo.providers()]
    assert stored is not None and b"fake-" not in stored

    # 留空 = 清掉
    fill(modal, keys="")
    await modal.on_submit(FakeInteraction())  # type: ignore[arg-type]
    assert catalog.stored_keys(provider.id) == [] and len(catalog.key_pool(provider.id)) == 2


async def test_pasted_keys_survive_restart(catalog: Catalog, catalog_repo: CatalogRepo) -> None:
    # 重啟後用同一把 MASTER_KEY 解開
    key = os.urandom(32)
    first = Catalog(catalog_repo, {"openai_chat": Echo}, environ={}, master_key=key)
    await first.reload()
    provider = first.providers()[0]
    await first.set_keys(provider.id, ["sk-a"])
    again = Catalog(catalog_repo, {"openai_chat": Echo}, environ={}, master_key=key)
    await again.reload()
    assert again.key_pool(provider.id).acquire() == "sk-a"


# ── 🏠 首頁（#132）──


def _snapshot(view: Any, name: str) -> None:
    actual = json.dumps(view.to_components(), ensure_ascii=False, indent=2) + "\n"
    path = SNAPSHOTS / name
    if os.environ.get("UPDATE_SNAPSHOTS"):
        path.write_text(actual, encoding="utf-8", newline="\n")
    assert actual == path.read_text(encoding="utf-8")


async def test_home_is_first_page_and_reads_status(
    catalog: Catalog, home: Home, usage_repo: UsageRepo
) -> None:
    await usage_repo.add(UsageRecord(1, None, "s", "m", "chat", 1, 1, 0, 0, 1.25, NOW))
    await home.access.set_runtime(MAINTENANCE, True, actor_id=OWNER, reason=None)
    panel = AdminPanel(catalog, no_discover, "owner", home, await home.status())
    assert panel.page.key == "home"
    text = home_text(panel.status)
    assert "維護模式：**開啟中**" in text and "緊急停止：關閉" in text
    assert "今天：$1.2500 / $5（25%）" in text and "本月：$1.2500 / $100（1%）" in text
    _snapshot(panel, "admin_home.json")


def test_home_text_zero_budget() -> None:
    status = Status(
        {KILL_SWITCH: True, MAINTENANCE: False, BETA_MODE: True},
        {"daily": (0.0, 0.0), "monthly": (0.0, 100.0)},
    )
    text = home_text(status)
    assert "緊急停止：**開啟中**" in text and "內測模式：**開啟中**" in text
    assert "今天：$0.0000 / $0（預算是 0，已停止服務）" in text


async def _runtime_audit(db: async_sessionmaker[AsyncSession]) -> list[Any]:
    rows = await AuditRepo(db).recent(10)
    return [(r.actor_id, r.action, r.target, r.old, r.new, r.reason) for r in reversed(rows)]


async def test_kill_switch_needs_confirmation(
    catalog: Catalog, home: Home, db_sessions: async_sessionmaker[AsyncSession]
) -> None:
    panel = AdminPanel(catalog, no_discover, "owner", home, IDLE)
    panel.origin = FakeInteraction()  # type: ignore[assignment]
    click = FakeInteraction()
    await panel._kill(click)  # type: ignore[arg-type]
    confirm = click.response.sent[0][1]
    assert isinstance(confirm, KillConfirm)
    assert not (await home.access.modes())[KILL_SWITCH]  # 還沒確認，不會停止

    cancel = FakeInteraction()
    await confirm._cancel(cancel)  # type: ignore[arg-type]
    assert not (await home.access.modes())[KILL_SWITCH]

    # 確定停止 → 跳 Modal 填原因，送出才停止
    press = FakeInteraction()
    await confirm._confirm(press)  # type: ignore[arg-type]
    modal = press.response.modals[0]
    assert isinstance(modal, KillReasonModal) and modal.reason.required
    assert modal.reason.max_length == 200
    assert not (await home.access.modes())[KILL_SWITCH]

    blank = FakeInteraction()
    fill(modal, reason="   ")
    await modal.on_submit(blank)  # type: ignore[arg-type]
    assert not (await home.access.modes())[KILL_SWITCH] and blank.response.sent

    submit = FakeInteraction()
    fill(modal, reason=" 供應商帳單異常 ")
    await modal.on_submit(submit)  # type: ignore[arg-type]
    assert (await home.access.modes())[KILL_SWITCH] and submit.response.edited
    assert await _runtime_audit(db_sessions) == [
        (OWNER, "runtime.set", "runtime:kill_switch", None, True, "供應商帳單異常")
    ]
    # 主面板重新讀狀態並重畫：按鈕變成解除
    assert panel.status.modes[KILL_SWITCH] and panel.origin.original == [panel]  # type: ignore[attr-defined]
    assert "解除緊急停止" in json.dumps(panel.to_components(), ensure_ascii=False)  # type: ignore[no-untyped-call]

    # 解除不用二次確認
    resume = FakeInteraction()
    await panel._kill(resume)  # type: ignore[arg-type]
    assert not (await home.access.modes())[KILL_SWITCH]
    assert resume.response.edited == [panel]


async def test_kill_switch_owner_only(catalog: Catalog, home: Home) -> None:
    panel = AdminPanel(catalog, no_discover, "developer", home, IDLE)
    components = json.dumps(panel.to_components(), ensure_ascii=False)  # type: ignore[no-untyped-call]
    kill = next(
        c
        for c in panel.walk_children()
        if isinstance(c, discord.ui.Button) and c.label == "🛑 緊急停止"
    )
    assert kill.disabled and "開啟維護模式" in components
    click = FakeInteraction(user_id=DEV)
    await panel._kill(click)  # type: ignore[arg-type]
    assert click.response.sent == [(OWNER_ONLY, None)]
    assert not (await home.access.modes())[KILL_SWITCH]
    # 確認訊息本身也只有 Owner 能按
    assert not await KillConfirm(panel).interaction_check(FakeInteraction(user_id=DEV))  # type: ignore[arg-type]
    # 填原因的 Modal 也只有 Owner 能送出
    assert not await KillReasonModal(panel).interaction_check(FakeInteraction(user_id=DEV))  # type: ignore[arg-type]


async def test_maintenance_toggle_is_audited(
    catalog: Catalog, home: Home, db_sessions: async_sessionmaker[AsyncSession]
) -> None:
    panel = AdminPanel(catalog, no_discover, "developer", home, IDLE)
    on = FakeInteraction(user_id=DEV)
    await panel._maintenance(on)  # type: ignore[arg-type]
    assert panel.status.modes[MAINTENANCE] and on.response.edited == [panel]
    await panel._maintenance(FakeInteraction(user_id=DEV))  # type: ignore[arg-type]
    assert not (await home.access.modes())[MAINTENANCE]
    assert await _runtime_audit(db_sessions) == [
        (DEV, "runtime.set", "runtime:maintenance", None, True, None),
        (DEV, "runtime.set", "runtime:maintenance", True, False, None),
    ]


# ── 📊 狀態（#139）──

MiB = 2**20
REPORT = StatusReport(
    models={
        "1:a": ModelHealth("DeepSeek", calls=12, errors=0, avg_latency_s=0.8123),
        "2:b": ModelHealth("Gemini", calls=40, errors=10, avg_latency_s=1.5),
        "3:c": ModelHealth("壞掉的模型", calls=3, errors=3, avg_latency_s=None),
    },
    cost_today_usd=0.375,
    cost_today_by_model={"deepseek-chat": 0.125, "gemini-2.5-flash": 0.25},
    memory=Space(300 * MiB, 512 * MiB),
    disk=Space(3 * 2**30, 10 * 2**30),
)


def _status_panel(catalog: Catalog, home: Home, report: StatusReport) -> AdminPanel:
    panel = AdminPanel(catalog, no_discover, "owner", home, IDLE)
    panel.report = report
    panel.page = ADMIN.page("status", "owner")  # type: ignore[assignment]
    panel.render()
    return panel


def test_status_text() -> None:
    text = status_text(REPORT)
    # 呼叫數多的排前面；費用高的排前面
    assert text.index("Gemini") < text.index("DeepSeek") < text.index("壞掉的模型")
    assert "- **Gemini**：40 次 · 錯誤 10（25%） · 平均延遲 1500 ms" in text
    assert "- **DeepSeek**：12 次 · 錯誤 0（0%） · 平均延遲 812 ms" in text
    assert "- **壞掉的模型**：3 次 · 錯誤 3（100%） · 平均延遲 —" in text
    assert "合計 **$0.3750**" in text
    assert text.index("`gemini-2.5-flash`：$0.2500") < text.index("`deepseek-chat`：$0.1250")
    assert "記憶體：300 MiB / 512 MiB（59%）" in text and "磁碟：3.0 GiB / 10.0 GiB（30%）" in text


def test_status_text_empty() -> None:
    text = status_text(StatusReport({}, 0.0, {}, None, None))
    assert "最近 1 小時沒有呼叫模型。" in text and "今天還沒有費用紀錄。" in text
    assert "合計 **$0.0000**" in text
    assert "記憶體：讀不到" in text and "磁碟：讀不到" in text


def test_status_page_snapshot(catalog: Catalog, home: Home) -> None:
    _snapshot(_status_panel(catalog, home, REPORT), "admin_status.json")


def test_status_page_within_limits(catalog: Catalog, home: Home) -> None:
    # 模型很多、名稱很長時也不超過 Components V2 的字數與元件數
    many = StatusReport(
        {str(i): ModelHealth("模" * 100 + str(i), 1, 0, 1.0) for i in range(200)},
        1.0,
        {"m" * 100 + str(i): 0.01 for i in range(200)},
        None,
        None,
    )
    panel = _status_panel(catalog, home, many)
    assert within_limits(panel) and status_text(many).endswith("…")


def test_admin_pages_within_limits(catalog: Catalog, home: Home) -> None:
    # 每一頁：一列最多 5 個按鈕、字數與元件數在上限內
    panel = AdminPanel(catalog, no_discover, "owner", home, IDLE)
    panel.report = REPORT
    for page in ADMIN.pages_for("owner"):
        panel.page = page
        panel.render()
        assert within_limits(panel), page.key
        rows = [c for c in panel.walk_children() if isinstance(c, discord.ui.ActionRow)]
        assert all(len(r.children) <= 5 for r in rows), page.key


def test_status_page_visible_to_staff_only() -> None:
    assert ADMIN.page("status", "owner") and ADMIN.page("status", "developer")
    assert ADMIN.page("status", "guild_admin") is None and ADMIN.page("status", "user") is None


async def test_switch_to_status_and_refresh(
    catalog: Catalog, home: Home, stats: ModelStats, usage_repo: UsageRepo, tmp_path: Path
) -> None:
    cgroup = tmp_path / "sys/fs/cgroup"
    cgroup.mkdir(parents=True)
    (cgroup / "memory.current").write_text(str(256 * MiB))
    (cgroup / "memory.max").write_text(str(512 * MiB))
    stats.record("1:deepseek-chat", "DeepSeek", ok=True, latency_s=0.5)
    await usage_repo.add(UsageRecord(1, None, "s", "deepseek-chat", "chat", 1, 1, 0, 0, 0.5, NOW))
    panel = AdminPanel(catalog, no_discover, "owner", home, IDLE)
    assert panel.report is None  # 開面板時不讀，切到狀態頁才讀

    # 從首頁切到狀態頁：先讀統計再畫
    switch = FakeInteraction(values=["status"])
    await panel._switch(switch)  # type: ignore[arg-type]
    assert panel.page.key == "status" and switch.response.edited == [panel]
    text = _text(panel)
    assert "**DeepSeek**：1 次 · 錯誤 0（0%） · 平均延遲 500 ms" in text
    assert "`deepseek-chat`：$0.5000" in text and "記憶體：256 MiB / 512 MiB（50%）" in text

    # 🔄 重新整理：重新讀統計
    stats.record("1:deepseek-chat", "DeepSeek", ok=False)
    refresh = FakeInteraction()
    await panel._refresh_status(refresh)  # type: ignore[arg-type]
    assert "**DeepSeek**：2 次 · 錯誤 1（50%）" in _text(panel)
    assert refresh.response.edited == [panel]

    # 切回首頁
    back = FakeInteraction(values=["home"])
    await panel._switch(back)  # type: ignore[arg-type]
    assert panel.page.key == "home" and "## 🏠 首頁" in _text(panel)
