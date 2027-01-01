import json
import os
from collections.abc import AsyncIterator
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import discord
import pytest
from discord.ext import commands
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from structlog.testing import capture_logs

import shield_ai.storage.moderation as moderation_repo
from shield_ai.adapters.discord.admin import (
    ADMIN,
    ALREADY_HANDLED,
    BLOCK_KINDS,
    BUILTIN_DEVELOPER,
    CATEGORY_LABELS,
    DEBUG_ENDED,
    DEBUG_FAILED,
    DEBUG_PICK,
    DENIED,
    EXCERPT_GONE,
    FLAG_NO_TARGET,
    NEEDS_VIEW,
    NO_SANCTION_DEVELOPER,
    RESOLVED_ELSEWHERE,
    REVIEW_SAMPLE,
    WARNING_DM,
    AccessLists,
    AdminPanel,
    BetaAddModal,
    BetaRemoveModal,
    BlockConfirm,
    BlockModal,
    CooldownModal,
    DebugOnModal,
    DebugViewer,
    DeveloperModal,
    EditModelModal,
    FailOpenConfirm,
    FailOpenModal,
    FlagConfirm,
    FlagReasonModal,
    Home,
    KeysModal,
    KillConfirm,
    KillReasonModal,
    ManageView,
    ModelModal,
    ModelPick,
    ModerationQueue,
    PendingFailOpen,
    PendingFlag,
    PendingQuota,
    PermanentBlockModal,
    ProviderModal,
    ProviderPick,
    QuotaConfirm,
    QuotaModal,
    RolesView,
    Sanction,
    SanctionConfirm,
    SitesModal,
    Status,
    Target,
    TargetModal,
    UnblockModal,
    VendorPick,
    access_text,
    capability_summary,
    developers_text,
    flags_text,
    home_text,
    make_admin_command,
    moderation_text,
    page_text,
    parse_id,
    parse_minutes,
    parse_prices,
    pick_options,
    probe,
    probe_image_review,
    probe_review,
    role_options,
    status_text,
    vendor_options,
)
from shield_ai.adapters.discord.billing_admin import TargetBilling
from shield_ai.adapters.discord.client import ShieldBot
from shield_ai.adapters.discord.quota_admin import (
    LIST_LIMIT as QUOTA_LIST_LIMIT,
)
from shield_ai.adapters.discord.quota_admin import (
    MAX_BUDGET,
    MAX_COUNT,
    QUOTA_KEYS,
    QuotaView,
    parse_quota_value,
    quota_items,
    quota_text,
)
from shield_ai.adapters.discord.review_samples import CALM, THREAT
from shield_ai.adapters.discord.system_admin import (
    MESSAGE_CHARS,
    debug_text,
    fail_open_line,
    fail_open_text,
    parse_hours,
    system_text,
)
from shield_ai.adapters.discord.ui.budget import within_limits
from shield_ai.control.access import BETA_MODE, KILL_SWITCH, MAINTENANCE, AccessControl, Role
from shield_ai.control.billing import Billing
from shield_ai.control.debug_mode import DebugMode
from shield_ai.control.fail_open import MAX_HOURS, FailOpen, ModerationFailOpen
from shield_ai.control.flags import LayeredFlags
from shield_ai.control.moderation import ViolationRecorder, counts
from shield_ai.control.quotas import (
    DAILY_BUDGET,
    DAILY_RUNS,
    IMAGE_POINTS,
    MAX_REMINDERS,
    MAX_SCHEDULES,
    MONTHLY_BUDGET,
    RATE_KEYS,
    SEARCH_POINTS,
    WATCH_MINUTES,
    TrialQuota,
)
from shield_ai.control.search_default import SearchDefault
from shield_ai.control.search_sites import SearchSites
from shield_ai.observability.status import ModelHealth, ModelStats, Space, StatusBoard, StatusReport
from shield_ai.providers.base import ChatChunk, ChatRequest, ProviderError
from shield_ai.providers.catalog import Catalog
from shield_ai.providers.discovery import Discovered
from shield_ai.providers.vendors import VENDORS
from shield_ai.safety.moderation.base import CategoryScore, ModerationUnavailable
from shield_ai.safety.moderation.categories import Category
from shield_ai.skills import SkillDraft, UserSkills
from shield_ai.storage.access import AccessRepo, Beta, Block
from shield_ai.storage.assistants import AssistantDraft, AssistantRepo
from shield_ai.storage.audit import AuditRepo, Change
from shield_ai.storage.campaigns import CampaignRepo, CampaignStats
from shield_ai.storage.catalog import CatalogRepo, NewModel, NewProvider, ProviderRecord
from shield_ai.storage.conversations import ConversationRepo
from shield_ai.storage.debug import DebugRepo
from shield_ai.storage.flags import FlagRepo
from shield_ai.storage.moderation import ModerationRepo, NewModerationEvent, QueuedEvent
from shield_ai.storage.quotas import QuotaRepo
from shield_ai.storage.resets import ResetRepo
from shield_ai.storage.skill_shares import SkillShareRepo
from shield_ai.storage.skills import SkillRepo
from shield_ai.storage.tiers import TierRepo
from shield_ai.storage.usage import UsageRecord, UsageRepo
from shield_ai.tools.sites import SiteOrder

SNAPSHOTS = Path(__file__).parent / "ui" / "snapshots"
OWNER = 7
DEV = 8
GUILD = 77
CHANNEL = 88
NOW = datetime(2026, 12, 11, 4, tzinfo=UTC)  # 台灣時間 12:00
IDLE = Status(
    {KILL_SWITCH: False, MAINTENANCE: False, BETA_MODE: False},
    {"daily": (0.0, 5.0), "monthly": (0.0, 100.0)},
)
QUOTA_DEFAULTS = {
    DAILY_BUDGET: 5.0,
    MONTHLY_BUDGET: 100.0,
    RATE_KEYS["user"]: 0.0,
    RATE_KEYS["channel"]: 0.0,
    RATE_KEYS["guild"]: 0.0,
    SEARCH_POINTS: 0.1,
    IMAGE_POINTS: 1.0,
    MAX_REMINDERS: 20.0,
    MAX_SCHEDULES: 5.0,
    DAILY_RUNS: 10.0,
    WATCH_MINUTES: 30.0,
}
ENV = {"DS_KEYS": "sk-secret-1,sk-secret-2"}
MOD_KEY = os.urandom(32)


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
        daily_budget_usd=5.0,
        monthly_budget_usd=100.0,
        rate_per_minute={"user": 0, "channel": 0, "guild": 0},
        tool_points={SEARCH_POINTS: 0.1, IMAGE_POINTS: 1.0},
        task_limits={MAX_REMINDERS: 20, MAX_SCHEDULES: 5, DAILY_RUNS: 10, WATCH_MINUTES: 30},
        clock=lambda: NOW,
    )
    # 固定大小：`tmp_path` 裡有測試資料庫，寫入的時機不同大小就不同
    disk = tmp_path / "disk"
    disk.mkdir()
    (disk / "data").write_bytes(b"x" * 1024 * 1024)
    board = StatusBoard(
        stats,
        usage_repo,
        CampaignRepo(db_sessions),
        disk_path=disk,
        root=tmp_path,
        clock=lambda: NOW,
    )
    flag_repo = FlagRepo(db_sessions)
    flags = LayeredFlags(flag_repo, defaults={"tools.create_file": False}, clock=lambda: NOW)
    return Home(
        access,
        quota,
        board,
        ModerationRepo(db_sessions, master_key=MOD_KEY),
        flags,
        flag_repo,
        quota_repo,
        QUOTA_DEFAULTS,
        ModerationFailOpen(AccessRepo(db_sessions), clock=lambda: NOW),
        DebugMode(DebugRepo(db_sessions, retention_days=30), clock=lambda: NOW),
        Billing(
            AccessRepo(db_sessions),
            TierRepo(db_sessions),
            usage_repo,
            CampaignRepo(db_sessions),
            ResetRepo(db_sessions),
            clock=lambda: NOW,
        ),
        lambda: (),
        lambda: (),
        ViolationRecorder(
            ModerationRepo(db_sessions, master_key=MOD_KEY),
            hash_key=MOD_KEY,
            role=access.role,
            clock=lambda: NOW,
        ),
        SearchDefault(AccessRepo(db_sessions), switchable=True),
        SearchSites(AccessRepo(db_sessions)),
        UserSkills(SkillRepo(db_sessions), SkillShareRepo(db_sessions), None, None, builtin=[]),
    )


class FakeReviewer:
    def __init__(self, name: str, result: tuple[CategoryScore, ...] | str) -> None:
        self.name, self._result = name, result

    async def classify(
        self, text: str, *, response: str | None = None
    ) -> tuple[CategoryScore, ...]:
        assert text == REVIEW_SAMPLE
        if isinstance(self._result, str):
            raise ModerationUnavailable(self._result)
        return self._result


class FakeImageReviewer(FakeReviewer):
    def __init__(self, name: str, *results: tuple[CategoryScore, ...] | str) -> None:
        super().__init__(name, results[0])
        self._results = dict(zip((CALM, THREAT), results * 2, strict=False))

    async def classify_image(self, media_type: str, data: bytes) -> tuple[CategoryScore, ...]:
        self._result = self._results[data]
        return await self.classify(REVIEW_SAMPLE)


class FakeResponse:
    def __init__(self) -> None:
        self.sent: list[tuple[str | None, Any]] = []
        self.sent_kwargs: list[dict[str, Any]] = []
        self.edited: list[Any] = []
        self.edited_kwargs: list[dict[str, Any]] = []
        self.modals: list[Any] = []

    async def send_message(self, content: str | None = None, **kwargs: Any) -> None:
        self.sent.append((content, kwargs.get("view")))
        self.sent_kwargs.append(kwargs)

    async def edit_message(self, **kwargs: Any) -> None:
        self.edited.append(kwargs.get("view"))
        self.edited_kwargs.append(kwargs)

    async def send_modal(self, modal: Any) -> None:
        self.modals.append(modal)

    async def defer(self, **_: Any) -> None:
        pass


class FakeInteraction:
    def __init__(
        self, *, user_id: int = OWNER, values: list[str] | None = None, guild_id: int | None = GUILD
    ) -> None:
        self.user = SimpleNamespace(id=user_id)
        self.guild_id = guild_id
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
    assert "💬 聊天：deepseek/DeepSeek" in text and "🛡️ 文字審查：（沒有可用的模型）" in text
    # 沒設定背景工作：跟著聊天模型；看圖自動挑（#464）
    assert "⚙️ 背景工作：跟著聊天模型" in text and "👁 看圖：聊天模型都不能看圖（自動）" in text
    assert "sk-secret" not in text


def test_panel_snapshot(catalog: Catalog, home: Home) -> None:
    view = AdminPanel(catalog, no_discover, "developer", home, IDLE)
    view.page = ADMIN.page("models", "developer")  # type: ignore[assignment]
    view.render()
    actual = json.dumps(view.to_components(), ensure_ascii=False, indent=2) + "\n"  # type: ignore[no-untyped-call]
    path = SNAPSHOTS / "admin_models.json"
    if os.environ.get("UPDATE_SNAPSHOTS"):
        path.write_text(actual, encoding="utf-8", newline="\n")
    assert actual == path.read_text(encoding="utf-8")


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("0.3 / 1.2", (0.3, 1.2, 0.0)),
        ("$0.3/$1.2/0.006", (0.3, 1.2, 0.006)),
        ("1，2", (1, 2, 0)),
        ("", (0, 0, 0)),  # 價格選填，留空存成 0（#298）
        ("  ", (0, 0, 0)),
    ],
)
def test_parse_prices(text: str, expected: tuple[float, float, float]) -> None:
    assert parse_prices(text) == pytest.approx(expected)


@pytest.mark.parametrize("text", ["1", "1/2/3/4", "a/b", "-1/2", "nan/1", "1/inf"])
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
    assert not await AdminPanel(catalog, no_discover, "developer", home, IDLE).interaction_check(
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
    panel = AdminPanel(catalog, no_discover, "developer", home, IDLE)
    model = catalog.models()[0]
    view = ManageView(panel, model.provider_id, model.id)
    interaction = FakeInteraction()
    with capture_logs() as logs:
        await view._toggle_model(interaction)  # type: ignore[arg-type]
    assert not catalog.model(model.id).enabled  # type: ignore[union-attr]
    assert catalog.role("default") == ()
    assert interaction.response.edited == [view] and "⚫ 已停用" in _text(view)
    assert logs[-1]["action"] == "model_enabled" and logs[-1]["user_id"] == OWNER


async def test_add_provider(catalog: Catalog, home: Home) -> None:
    panel = AdminPanel(catalog, no_discover, "developer", home, IDLE)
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
    modal = ProviderModal(AdminPanel(catalog, no_discover, "developer", home, IDLE))
    fill(modal, name="x", base_url=base_url, key_env=key_env)
    interaction = FakeInteraction()
    await modal.on_submit(interaction)  # type: ignore[arg-type]
    assert message in (interaction.response.sent[0][0] or "")
    assert [p.name for p in catalog.providers()] == ["deepseek"]


async def test_explore_then_add_model(catalog: Catalog, home: Home) -> None:
    found = [Discovered("deepseek-chat"), Discovered("deepseek-reasoner", "R1", 0.55, 2.19)]

    async def discover(provider: ProviderRecord) -> list[Discovered]:
        return found

    panel = AdminPanel(catalog, discover, "developer", home, IDLE)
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

    panel = AdminPanel(catalog, broken, "developer", home, IDLE)
    provider = catalog.providers()[0]
    picked = FakeInteraction(values=[str(provider.id)])
    await ProviderPick(panel, [provider])._picked(picked)  # type: ignore[arg-type]
    text = json.dumps(picked.original[0].to_components(), ensure_ascii=False)
    assert "取得模型清單失敗" in text and "手動輸入" in text


async def test_add_model_kind_is_selected(catalog: Catalog, home: Home) -> None:
    # 種類改成用選的，不用打字（#104）
    modal = ModelModal(
        AdminPanel(catalog, no_discover, "developer", home, IDLE), catalog.providers()[0], None
    )
    assert [o.value for o in modal.kind.options if o.default] == ["chat"]
    fill(modal, model_id="g", display_name="G", prices="0/0")
    modal.kind._values = ["moderation"]
    await modal.on_submit(FakeInteraction())  # type: ignore[arg-type]
    assert catalog.models()[-1].kind == "moderation"


@pytest.mark.parametrize(
    ("kind", "answer", "vision"),
    [("chat", "yes", True), ("chat", "no", False), ("image", "yes", False)],
)
async def test_add_model_asks_whether_it_can_see(
    catalog: Catalog, home: Home, kind: str, answer: str, vision: bool
) -> None:
    modal = ModelModal(
        AdminPanel(catalog, no_discover, "developer", home, IDLE), catalog.providers()[0], None
    )
    assert len(modal.children) == 5 and [o.value for o in modal.vision.options if o.default] == [
        "no"
    ]
    fill(modal, model_id="g", display_name="G", prices="")
    modal.kind._values, modal.vision._values = [kind], [answer]
    await modal.on_submit(FakeInteraction())  # type: ignore[arg-type]
    assert catalog.models()[-1].capabilities.get("vision", False) is vision


def test_guard_model_defaults_to_moderation(catalog: Catalog, home: Home) -> None:
    found = Discovered("nvidia/llama-3.1-nemotron-safety-guard-8b-v3")
    modal = ModelModal(
        AdminPanel(catalog, no_discover, "developer", home, IDLE), catalog.providers()[0], found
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
    pick = VendorPick(AdminPanel(catalog, no_discover, "developer", home, IDLE))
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

    pick = VendorPick(AdminPanel(catalog, discover, "developer", home, IDLE))
    interaction = FakeInteraction(values=["qwen"])
    await pick._picked(interaction)  # type: ignore[arg-type]
    view = interaction.original[0]
    assert isinstance(view, ModelPick)
    assert "已新增 **Qwen（阿里雲國際版）**" in _text(view) and "找到 1 個模型" in _text(view)


async def test_vendor_custom_opens_modal(catalog: Catalog, home: Home) -> None:
    pick = VendorPick(AdminPanel(catalog, no_discover, "developer", home, IDLE))
    interaction = FakeInteraction(values=["custom"])
    await pick._picked(interaction)  # type: ignore[arg-type]
    assert isinstance(interaction.response.modals[0], ProviderModal)
    assert len(catalog.providers()) == 1


async def test_admin_registered_globally(catalog: Catalog, tmp_path: Path, home: Home) -> None:
    # D19（2026-12-12 修改）：全域、不限伺服器管理員；權限由程式判斷（test_non_owner_is_denied）
    for dev_guild_id in (123, None):
        command = make_admin_command(catalog, no_discover, home)
        bot = ShieldBot(dev_guild_id=dev_guild_id, sync_state_path=tmp_path / "s", admin=command)
        bot.tree.sync = AsyncMock()  # type: ignore[method-assign]
        bot.tree.fetch_commands = AsyncMock(return_value=[])  # type: ignore[method-assign]
        await bot.setup_hook()
        assert "admin" in {c.name for c in bot.tree.get_commands()}
        assert command.default_permissions is None
        await bot.close()
        (tmp_path / "s").unlink()


# ── 🎭 角色、🧪 測試（#90 PR 4b）──


async def add_models(catalog: Catalog) -> tuple[int, int, int]:
    """多加兩個 chat 模型與一個審查模型，回傳它們的 `models.id`。"""
    provider = catalog.providers()[0].id
    r1 = await catalog.add_model(
        provider, NewModel("deepseek-reasoner", "R1", "chat"), actor_id=OWNER
    )
    v3 = await catalog.add_model(provider, NewModel("deepseek-v3", "V3", "chat"), actor_id=OWNER)
    guard = await catalog.add_model(
        provider, NewModel("guard", "Guard", "moderation"), actor_id=OWNER
    )
    return r1, v3, guard


def ids(catalog: Catalog, role: str) -> list[str]:
    return [m.model_id for m in catalog.role(role)]


async def test_role_options_match_kind(catalog: Catalog) -> None:
    *_, guard = await add_models(catalog)
    chat = [o.description for o in role_options(catalog, "default", ())]
    assert chat == ["deepseek-chat", "deepseek-reasoner", "deepseek-v3"]
    # 聊天模型也能當審查員；圖片審查只列看得到圖的（#662）
    review = [o.description for o in role_options(catalog, "moderation", ())]
    assert review == [*chat, "guard"]
    assert role_options(catalog, "moderation_image", ()) == []
    await catalog.set_capability(guard, "vision", True, actor_id=OWNER)
    provider = catalog.providers()[0].id
    nemo = NewModel("nemoguard", "Nemo", "moderation")
    await catalog.add_model(provider, nemo, actor_id=OWNER)
    images = [o.description for o in role_options(catalog, "moderation_image", ())]
    assert images == ["guard", "nemoguard"]


async def test_roles_snapshot(catalog: Catalog, home: Home) -> None:
    await add_models(catalog)
    view = RolesView(AdminPanel(catalog, no_discover, "developer", home, IDLE))
    actual = json.dumps(view.to_components(), ensure_ascii=False, indent=2) + "\n"  # type: ignore[no-untyped-call]
    path = SNAPSHOTS / "admin_roles.json"
    if os.environ.get("UPDATE_SNAPSHOTS"):
        path.write_text(actual, encoding="utf-8", newline="\n")
    assert actual == path.read_text(encoding="utf-8")


async def test_review_button_checks_every_model(catalog: Catalog, home: Home) -> None:
    """平常用不到備援，壞了也看不出來：測試時每個都真的審查一次（#575）。"""
    chain = [
        FakeReviewer("nim", "審查模型回應 HTTP 404"),
        FakeReviewer("titan", ()),
        FakeReviewer("strict", (CategoryScore(Category.HATE, 1.0),)),
    ]
    home = replace(home, review_chain=lambda: chain)
    view = RolesView(AdminPanel(catalog, no_discover, "developer", home, IDLE))
    interaction = FakeInteraction()
    [test] = [
        c for c in view.walk_children() if getattr(c, "custom_id", "") == "admin:roles:test_review"
    ]
    await test.callback(interaction)  # type: ignore[attr-defined]
    shown = str(interaction.original[-1].to_components())
    assert "1. ❌ `nim`：審查模型回應 HTTP 404" in shown and "2. ✅ `titan`：正常" in shown
    assert "3. ⚠️ `strict`：有回應，但把問候判成 hate" in shown and "全部失敗" not in shown
    # 改了角色之後，舊的結果不留在畫面上
    [chat] = catalog.role_ids("default")
    await view._primary("default", FakeInteraction(values=[str(chat)]))  # type: ignore[arg-type]
    assert "文字審查測試" not in str(view.to_components())  # type: ignore[no-untyped-call]


async def test_review_probe_when_nothing_works() -> None:
    assert "全部失敗" in await probe_review([FakeReviewer("nim", "連不上審查模型")])
    assert "沒有可用的文字審查模型" in await probe_review([])


async def test_image_review_button_catches_blind_models(catalog: Catalog, home: Home) -> None:
    """#662：看不到圖、一律回答安全的模型不能通過測試。"""
    threat = (CategoryScore(Category.THREAT, 1.0),)
    chain = [
        FakeImageReviewer("nim", "審查模型回應 HTTP 404"),
        FakeImageReviewer("blind", (), ()),
        FakeImageReviewer("strict", threat, threat),
        FakeImageReviewer("halo", (), threat),
    ]
    home = replace(home, image_review_chain=lambda: chain)
    view = RolesView(AdminPanel(catalog, no_discover, "developer", home, IDLE))
    interaction = FakeInteraction()
    await view._test_image_review(interaction)  # type: ignore[arg-type]
    shown = str(interaction.original[-1].to_components())
    assert "1. ❌ `nim`：審查模型回應 HTTP 404" in shown and "2. ❌ `blind`：沒看出" in shown
    assert "3. ⚠️ `strict`：有回應，但把問候的圖判成 threat" in shown
    assert "4. ✅ `halo`：正常" in shown
    assert "沒有可用的圖片審查模型" in await probe_image_review([])


async def test_roles_warn_about_blind_image_reviewers(catalog: Catalog, home: Home) -> None:
    *_, guard = await add_models(catalog)
    await catalog.set_role("moderation_image", [guard], actor_id=OWNER)
    view = RolesView(AdminPanel(catalog, no_discover, "developer", home, IDLE))
    warning = "圖片審查：deepseek/Guard 沒有開「看圖」，會跳過"
    assert warning in str(view.to_components())  # type: ignore[no-untyped-call]
    await catalog.set_capability(guard, "vision", True, actor_id=OWNER)
    assert warning not in str(view.render().to_components())  # type: ignore[no-untyped-call]


async def test_switch_model_kind(
    catalog: Catalog, home: Home, db_sessions: async_sessionmaker[AsyncSession]
) -> None:
    """#662：審查模型改成 chat 就能兩用；正在聊天的不能改成只審查。"""
    r1, _, guard = await add_models(catalog)
    await catalog.set_role("moderation", [guard], actor_id=OWNER)
    panel = AdminPanel(catalog, no_discover, "developer", home, IDLE)
    provider = catalog.providers()[0].id
    before = len(await _runtime_audit(db_sessions))

    view = ManageView(panel, provider, guard)
    assert "改成 chat 就能同時聊天" in _text(view)
    await view._toggle_kind(FakeInteraction())  # type: ignore[arg-type]
    assert "admin:capability_vision" in str(view.to_components())  # type: ignore[no-untyped-call]
    assert ids(catalog, "moderation") == ["guard"] and within_limits(view)
    assert guard in [m.id for m in catalog.chat_models()]

    await catalog.set_user_pref(7, r1)
    await ManageView(panel, provider, r1)._toggle_kind(FakeInteraction())  # type: ignore[arg-type]
    assert await catalog.user_pref(7) is None  # 不能再聊天，改回跟隨預設
    chat = catalog.role_ids("default")[0]
    busy = ManageView(panel, provider, chat)
    await busy._toggle_kind(FakeInteraction())  # type: ignore[arg-type]
    assert "還在當「💬 聊天」" in _text(busy)
    assert (await _runtime_audit(db_sessions))[before:] == [
        (OWNER, "model.kind", "model:deepseek/guard", "moderation", "chat", None),
        (OWNER, "model.kind", "model:deepseek/deepseek-reasoner", "chat", "moderation", None),
    ]

    nemo = NewModel("nemoguard", "Nemo", "moderation")
    special = await catalog.add_model(provider, nemo, actor_id=OWNER)
    shown = str(ManageView(panel, provider, special).to_components())  # type: ignore[no-untyped-call]
    assert "admin:manage:kind" not in shown  # 專用審查模型不能聊天


async def test_roles_warn_about_missing_keys(catalog: Catalog, home: Home) -> None:
    backup = NewModel("titan", "Titan", "moderation")
    provider = NewProvider("aither", "openai_chat", "https://x/v1", "NO_API_KEYS", (backup,))
    await catalog.add_provider(provider, actor_id=OWNER)
    guard = await catalog.add_model(
        catalog.providers()[0].id, NewModel("guard", "Guard", "moderation"), actor_id=OWNER
    )
    [titan] = [m.id for m in catalog.models() if m.model_id == "titan"]
    await catalog.set_role("moderation", [guard, titan], actor_id=OWNER)
    view = RolesView(AdminPanel(catalog, no_discover, "developer", home, IDLE))
    shown = str(view.to_components())  # type: ignore[no-untyped-call]
    assert (
        "⚠️ 🛡️ 文字審查：aither/Titan 沒有金鑰，輪到時會失敗。" in shown
        and "聊天：deepseek/DeepSeek 沒有" not in shown
    )


async def test_set_primary_keeps_fallbacks(catalog: Catalog, home: Home) -> None:
    r1, v3, _ = await add_models(catalog)
    view = RolesView(AdminPanel(catalog, no_discover, "developer", home, IDLE))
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


async def test_target_opens_tier_screen(catalog: Catalog, home: Home) -> None:
    """#464：等級、重置與重置卡從選好的對象打開；頻道沒有等級。"""
    panel = AdminPanel(catalog, no_discover, "developer", home, IDLE)
    panel.lists = await panel.load_lists()
    labels = {}
    for kind in ("user", "guild", "channel"):
        panel.target = Target(kind, 5)
        labels[kind] = [
            i.label for row in panel.access_page() for i in getattr(row, "children", [])
        ]
    assert "💳 等級與重置…" in labels["user"] and "💳 等級…" in labels["guild"]
    assert not any("等級" in (label or "") for label in labels["channel"])
    panel.target = Target("user", 5)
    interaction = FakeInteraction()
    await panel._target_billing(interaction)  # type: ignore[arg-type]
    view = interaction.response.sent[0][1]
    assert isinstance(view, TargetBilling) and (view.kind, view.target_id) == ("user", 5)


async def test_background_role_can_be_cleared(catalog: Catalog, home: Home) -> None:
    """#464：背景工作可以不選，清掉後跟著聊天模型；其他角色一定要有模型。"""
    r1, v3, _ = await add_models(catalog)
    view = RolesView(AdminPanel(catalog, no_discover, "developer", home, IDLE))
    picks = {
        c.custom_id: c.min_values
        for c in view.walk_children()
        if isinstance(c, discord.ui.Select) and c.custom_id.startswith("admin:role:")
    }
    assert picks["admin:role:fast"] == 0 and picks["admin:role:default"] == 1
    assert "admin:role:vision" not in picks
    await view._primary("fast", FakeInteraction(values=[str(v3)]))  # type: ignore[arg-type]
    assert ids(catalog, "fast") == ["deepseek-v3"]
    assert "⚙️ 背景工作：deepseek/V3" in page_text(catalog)
    clear = FakeInteraction(values=[])
    await view._primary("fast", clear)  # type: ignore[arg-type]
    assert catalog.role_ids("fast") == () and clear.response.edited == [view]
    assert "⚙️ 背景工作：跟著聊天模型" in page_text(catalog)

    # 看圖：聊天順序裡第一個標記能看圖的
    await catalog.set_role("default", [r1, v3], actor_id=OWNER)
    await catalog.set_capability(v3, "vision", True, actor_id=OWNER)
    assert "👁 看圖：deepseek/V3（自動）" in page_text(catalog)


async def test_fallbacks_follow_catalog_order(catalog: Catalog, home: Home) -> None:
    r1, v3, _ = await add_models(catalog)
    view = RolesView(AdminPanel(catalog, no_discover, "developer", home, IDLE))
    await view._fallbacks("default", FakeInteraction(values=[str(v3), str(r1)]))  # type: ignore[arg-type]
    assert ids(catalog, "default") == ["deepseek-chat", "deepseek-reasoner", "deepseek-v3"]


async def test_disabled_fallback_survives_edit(catalog: Catalog, home: Home) -> None:
    # 暫時停用的備援不在選單裡，改角色時不能被洗掉
    r1, v3, _ = await add_models(catalog)
    view = RolesView(AdminPanel(catalog, no_discover, "developer", home, IDLE))
    await view._fallbacks("default", FakeInteraction(values=[str(r1), str(v3)]))  # type: ignore[arg-type]
    await catalog.set_model_enabled(r1, False, actor_id=OWNER)
    await view._fallbacks("default", FakeInteraction(values=[str(v3)]))  # type: ignore[arg-type]
    await catalog.set_model_enabled(r1, True, actor_id=OWNER)
    assert ids(catalog, "default") == ["deepseek-chat", "deepseek-v3", "deepseek-reasoner"]


async def add_many(catalog: Catalog, count: int) -> list[int]:
    provider = catalog.providers()[0].id
    return [
        await catalog.add_model(provider, NewModel(f"m{i}", f"M{i}", "chat"), actor_id=OWNER)
        for i in range(count)
    ]


async def test_unlisted_fallback_survives_edit(catalog: Catalog, home: Home) -> None:
    # 選單只放得下 25 個模型，排在後面的備援使用者看不到，不能被洗掉
    added = await add_many(catalog, 30)
    first = catalog.role_ids("default")[0]
    await catalog.set_role("default", [first, added[0], added[-1]], actor_id=OWNER)
    view = RolesView(AdminPanel(catalog, no_discover, "developer", home, IDLE))
    await view._fallbacks("default", FakeInteraction(values=[str(added[1])]))  # type: ignore[arg-type]
    assert ids(catalog, "default") == ["deepseek-chat", "m1", "m29"]


async def test_role_pages_reach_every_model(catalog: Catalog, home: Home) -> None:
    added = await add_many(catalog, 30)
    first = catalog.role_ids("default")[0]
    await catalog.set_role("default", [first, added[0]], actor_id=OWNER)
    view = RolesView(AdminPanel(catalog, no_discover, "developer", home, IDLE))
    last = f'"value": "{added[-1]}"'

    def shown() -> str:
        return json.dumps(view.to_components(), ensure_ascii=False)  # type: ignore[no-untyped-call]

    assert "💬 聊天：主要模型（1 / 2）" in shown() and last not in shown()
    assert within_limits(view)
    await view._turn(1, FakeInteraction())  # type: ignore[arg-type]
    assert "💬 聊天：主要模型（2 / 2）" in shown() and last in shown()
    # 在第二頁選備援：第一頁選過的留著，順序照模型目錄
    await view._fallbacks("default", FakeInteraction(values=[str(added[-1])]))  # type: ignore[arg-type]
    assert ids(catalog, "default") == ["deepseek-chat", "m0", "m29"]
    await view._primary("default", FakeInteraction(values=[str(added[-1])]))  # type: ignore[arg-type]
    assert ids(catalog, "default") == ["m29", "m0"]


async def test_moderation_role_shows_missing_models(catalog: Catalog, home: Home) -> None:
    view = RolesView(AdminPanel(catalog, no_discover, "developer", home, IDLE))
    assert "🛡️ 圖片審查：沒有可用的模型，要新增能看圖的 chat 或專用審查模型" in json.dumps(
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
        NewProvider("qwen", "openai_chat", "https://q.example", "QWEN_API_KEYS", ()), actor_id=OWNER
    )
    record = catalog.provider(provider)
    assert record is not None
    assert "還沒有模型" in await probe(catalog, record)


async def test_test_flow_shows_result_above_picker(catalog: Catalog, home: Home) -> None:
    panel = AdminPanel(catalog, no_discover, "developer", home, IDLE)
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
        ),
        actor_id=OWNER,
    )
    guard = catalog.models(provider)[0].id
    view = RolesView(AdminPanel(catalog, no_discover, "developer", home, IDLE))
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
        ),
        actor_id=OWNER,
    )
    ids = [m.id for m in catalog.models(provider)]
    await catalog.set_role("moderation", ids, actor_id=OWNER)
    return ids


async def test_toggle_last_moderation_model_refused(catalog: Catalog, home: Home) -> None:
    # #102：停用最後一個審查模型，bot 會拒絕所有訊息（fail-closed），所以不停用
    (guard,) = await _guarded(catalog, "guard")
    panel = AdminPanel(catalog, no_discover, "developer", home, IDLE)
    interaction = FakeInteraction()
    view = ManageView(panel, catalog.model(guard).provider_id, guard)  # type: ignore[union-attr]
    await view._toggle_model(interaction)  # type: ignore[arg-type]
    assert catalog.model(guard).enabled  # type: ignore[union-attr]
    assert "沒有能用的審查模型" in (interaction.response.sent[0][0] or "")
    assert interaction.response.edited == []


async def test_toggle_moderation_provider_refused(catalog: Catalog, home: Home) -> None:
    await _guarded(catalog, "guard-a", "guard-b")
    nim = catalog.providers()[-1]
    interaction = FakeInteraction()
    panel = AdminPanel(catalog, no_discover, "developer", home, IDLE)
    await ManageView(panel, nim.id)._toggle_provider(interaction)  # type: ignore[arg-type]
    assert catalog.provider(nim.id).enabled  # type: ignore[union-attr]
    assert interaction.response.sent


async def test_toggle_moderation_model_with_backup(catalog: Catalog, home: Home) -> None:
    # 還有備援的話照常停用；重新啟用也不擋
    first, _ = await _guarded(catalog, "guard-a", "guard-b")
    panel = AdminPanel(catalog, no_discover, "developer", home, IDLE)
    view = ManageView(panel, catalog.model(first).provider_id, first)  # type: ignore[union-attr]
    for enabled in (False, True):
        interaction = FakeInteraction()
        await view._toggle_model(interaction)  # type: ignore[arg-type]
        assert catalog.model(first).enabled is enabled  # type: ignore[union-attr]
        assert interaction.response.sent == []


async def test_paste_keys(catalog: Catalog, catalog_repo: CatalogRepo, home: Home) -> None:
    # 🔑 Developer 貼上金鑰：加密存 DB，和 .env 的一起輪替，不用重啟（05 §2、#104）
    panel = AdminPanel(catalog, no_discover, "developer", home, IDLE)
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
    await first.set_keys(provider.id, ["sk-a"], actor_id=OWNER)
    again = Catalog(catalog_repo, {"openai_chat": Echo}, environ={}, master_key=key)
    await again.reload()
    assert again.key_pool(provider.id).acquire() == "sk-a"


# ── 🤖 模型頁的稽核（#205）──


async def test_model_page_writes_are_audited(
    catalog: Catalog, home: Home, db_sessions: async_sessionmaker[AsyncSession]
) -> None:
    await make_developer(home)
    panel = AdminPanel(catalog, no_discover, "developer", home, IDLE)
    provider = catalog.providers()[0]

    # ➕ 新增供應商（Modal）
    modal = ProviderModal(panel)
    fill(modal, name="qwen", base_url="https://dashscope.example/v1", key_env="QWEN_API_KEYS")
    await modal.on_submit(FakeInteraction(user_id=DEV))  # type: ignore[arg-type]
    # ➕ 新增模型
    model_modal = ModelModal(panel, provider, None)
    fill(model_modal, model_id="deepseek-v3", display_name="V3", prices="0.3 / 1.2 / 0.006")
    await model_modal.on_submit(FakeInteraction(user_id=DEV))  # type: ignore[arg-type]
    v3 = next(m for m in catalog.models() if m.model_id == "deepseek-v3")
    # 角色
    roles = RolesView(panel)
    await roles._fallbacks("default", FakeInteraction(user_id=DEV, values=[]))  # type: ignore[arg-type]
    await roles._fallbacks("default", FakeInteraction(user_id=DEV, values=[str(v3.id)]))  # type: ignore[arg-type]
    # 啟用 / 停用
    view = ManageView(panel, provider.id, v3.id)
    await view._toggle_model(FakeInteraction(user_id=DEV))  # type: ignore[arg-type]
    await view._toggle_provider(FakeInteraction(user_id=DEV))  # type: ignore[arg-type]

    rows = (await _runtime_audit(db_sessions))[1:]  # 第一筆是指派 Developer
    assert [r[:3] for r in rows] == [
        (DEV, "provider.add", "provider:qwen"),
        (DEV, "model.add", "model:deepseek/deepseek-v3"),
        (DEV, "model.role", "role:default"),
        (DEV, "model.enabled", "model:deepseek/deepseek-v3"),
        (DEV, "provider.enabled", "provider:deepseek"),
    ]
    assert rows[0][3:] == (
        None,
        {
            "adapter": "openai_chat",
            "base_url": "https://dashscope.example/v1",
            "key_ref": "QWEN_API_KEYS",
            "models": [],
        },
        None,
    )
    # 第一次儲存沒有變更不寫，第二次加入備援才是變更
    assert rows[2][3:] == (
        ["deepseek/deepseek-chat"],
        ["deepseek/deepseek-chat", "deepseek/deepseek-v3"],
        None,
    )
    assert rows[3][3:] == (True, False, None)
    assert rows[4][3:] == (True, False, None)


async def test_vendor_add_is_audited(
    catalog: Catalog, home: Home, db_sessions: async_sessionmaker[AsyncSession]
) -> None:
    pick = VendorPick(AdminPanel(catalog, no_discover, "developer", home, IDLE))
    await pick._picked(FakeInteraction(values=["qwen"]))  # type: ignore[arg-type]
    rows = await _runtime_audit(db_sessions)
    assert [r[:4] for r in rows] == [(OWNER, "provider.add", "provider:qwen", None)]
    assert rows[0][4]["key_ref"] == "QWEN_API_KEYS"


async def test_unchanged_role_save_is_not_audited(
    catalog: Catalog, home: Home, db_sessions: async_sessionmaker[AsyncSession]
) -> None:
    view = RolesView(AdminPanel(catalog, no_discover, "developer", home, IDLE))
    with capture_logs() as logs:
        await view._fallbacks("default", FakeInteraction(values=[]))  # type: ignore[arg-type]
    assert await _runtime_audit(db_sessions) == []
    assert not [entry for entry in logs if entry["event"] == "admin_change"]


async def test_key_paste_audits_only_that_keys_are_set(
    catalog: Catalog, home: Home, db_sessions: async_sessionmaker[AsyncSession]
) -> None:
    provider = catalog.providers()[0]
    modal = KeysModal(AdminPanel(catalog, no_discover, "developer", home, IDLE), provider)
    with capture_logs() as logs:
        fill(modal, keys="sk-leak-aaaa1111,\nsk-leak-bbbb2222")
        await modal.on_submit(FakeInteraction())  # type: ignore[arg-type]
        fill(modal, keys="")
        await modal.on_submit(FakeInteraction())  # type: ignore[arg-type]
        await modal.on_submit(FakeInteraction())  # type: ignore[arg-type]  # 已經是空的：沒有變更

    rows = await _runtime_audit(db_sessions)
    assert rows == [
        (OWNER, "provider.key", "provider:deepseek", {"key": "unset"}, {"key": "set"}, None),
        (OWNER, "provider.key", "provider:deepseek", {"key": "set"}, {"key": "unset"}, None),
    ]
    # 金鑰的值不進稽核，也不進日誌
    assert "sk-leak" not in repr(rows) and "sk-leak" not in repr(logs)
    assert [entry["action"] for entry in logs] == ["provider_keys_set", "provider_keys_set"]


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
    panel = AdminPanel(catalog, no_discover, "developer", home, await home.status())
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
    assert "審查佇列：沒有待處理的事件" in text


async def test_home_shows_pending_moderation_count(catalog: Catalog, home: Home) -> None:
    """#207：打開 /admin 第一眼就知道有沒有事件要處理；已處理、只記錄的不算。"""
    await _add_event(home)
    await _add_event(home)
    await _add_event(home, status="logged", verdict="warn", excerpt=None)
    await _add_event(home, status="false_positive")
    text = home_text(await home.status())
    assert "- 🛡️ 審查佇列：**2 筆待處理**，到 🛡️ 審查頁處理" in text


async def _runtime_audit(db: async_sessionmaker[AsyncSession]) -> list[Any]:
    rows = await AuditRepo(db).recent(10)
    return [(r.actor_id, r.action, r.target, r.old, r.new, r.reason) for r in reversed(rows)]


async def test_kill_switch_needs_confirmation(
    catalog: Catalog, home: Home, db_sessions: async_sessionmaker[AsyncSession]
) -> None:
    panel = AdminPanel(catalog, no_discover, "developer", home, IDLE)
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


async def test_assigned_developer_can_use_the_kill_switch(
    catalog: Catalog, home: Home, db_sessions: async_sessionmaker[AsyncSession]
) -> None:
    """#222：在 /admin 指派的 Developer 也能緊急停止，一樣要二次確認。"""
    await make_developer(home)
    panel = AdminPanel(catalog, no_discover, "developer", home, IDLE)
    assert not _buttons(panel)["🛑 緊急停止"].disabled
    click = FakeInteraction(user_id=DEV)
    await panel._kill(click)  # type: ignore[arg-type]
    assert isinstance(click.response.sent[0][1], KillConfirm)
    assert not (await home.access.modes())[KILL_SWITCH]  # 還沒確認
    modal = KillReasonModal(panel)
    for view in (panel, KillConfirm(panel), modal):
        assert await view.interaction_check(FakeInteraction(user_id=DEV))  # type: ignore[arg-type]
        assert not await view.interaction_check(FakeInteraction(user_id=99))  # type: ignore[arg-type]
    fill(modal, reason="事故")
    await modal.on_submit(FakeInteraction(user_id=DEV))  # type: ignore[arg-type]
    assert (await home.access.modes())[KILL_SWITCH]
    assert (await _runtime_audit(db_sessions))[-1][:3] == (
        DEV,
        "runtime.set",
        "runtime:kill_switch",
    )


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
    return AdminPanel(catalog, no_discover, "developer", home, replace(IDLE, report=report))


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


def test_status_text_campaigns() -> None:
    stats = CampaignStats("歲末", datetime(2026, 12, 31, 16, tzinfo=UTC), 30, 12, 1.25)
    text = status_text(replace(REPORT, campaigns=[stats]))
    assert "**歲末**（到 2027-01-01 00:00）：30 人參加 · 到期後還在用 12 人 · 費用 $1.2500" in text
    assert "試用活動" not in status_text(REPORT)


def test_home_with_report_snapshot(catalog: Catalog, home: Home) -> None:
    _snapshot(_status_panel(catalog, home, REPORT), "admin_status.json")


def test_home_page_within_limits(catalog: Catalog, home: Home) -> None:
    # 模型很多、名稱很長時也不超過 Components V2 的字數與元件數
    many = StatusReport(
        {str(i): ModelHealth("模" * 100 + str(i), 1, 0, 1.0) for i in range(200)},
        1.0,
        {"m" * 100 + str(i): 0.01 for i in range(200)},
        None,
        None,
    )
    status = Status(
        {KILL_SWITCH: True, MAINTENANCE: True, BETA_MODE: True},
        {"daily": (99999.9999, 100_000.0), "monthly": (99999.9999, 100_000.0)},
        FailOpen(NOW, "字" * 200),
        10**6,
        many,
    )
    panel = AdminPanel(catalog, no_discover, "developer", home, status)
    assert within_limits(panel), panel.content_length()
    assert status_text(many).endswith("…")


def test_admin_pages_within_limits(catalog: Catalog, home: Home) -> None:
    # 每一頁：一列最多 5 個按鈕、字數與元件數在上限內
    panel = AdminPanel(catalog, no_discover, "developer", home, replace(IDLE, report=REPORT))
    panel.lists = AccessLists([], [])
    panel.queue = ModerationQueue([], 0)
    for page in ADMIN.pages_for("developer"):
        panel.page = page
        panel.render()
        assert within_limits(panel), page.key
        rows = [c for c in panel.walk_children() if isinstance(c, discord.ui.ActionRow)]
        assert all(len(r.children) <= 5 for r in rows), page.key


def test_home_page_visible_to_staff_only() -> None:
    assert ADMIN.page("home", "developer")
    assert ADMIN.page("home", "guild_admin") is None and ADMIN.page("home", "user") is None


# ── 🛡️ 審查（#138）──

ALL_CATEGORIES = list(CATEGORY_LABELS)


def _queued(event_id: int, **fields: Any) -> QueuedEvent:
    base: dict[str, Any] = {
        "id": event_id,
        "user_id": 3,
        "guild_id": 10,
        "channel_id": 20,
        "target": "input",
        "verdict": "block",
        "categories": ["hate", "threat"],
        "provider": "stub",
        "status": "pending",
        "created_at": NOW - timedelta(hours=1),
    }
    return QueuedEvent(**(base | fields))


async def _add_event(home: Home, **fields: Any) -> int:
    base: dict[str, Any] = {
        "user_id": 3,
        "guild_id": 10,
        "channel_id": 20,
        "session_id": "s1",
        "target": "input",
        "verdict": "block",
        "categories": ["hate", "threat"],
        "provider": "stub",
        "content_hash": "ab",
        "excerpt": "不能出現在日誌的原文",
        "status": "pending",
        "created_at": NOW - timedelta(hours=1),
    }
    return await home.moderation.add(NewModerationEvent(**(base | fields)))


async def _moderation_panel(
    catalog: Catalog, home: Home, role: Any = "developer", user_id: int = OWNER
) -> AdminPanel:
    panel = AdminPanel(catalog, no_discover, role, home, IDLE)
    panel.origin = FakeInteraction(user_id=user_id)  # type: ignore[assignment]
    panel.page = ADMIN.page("moderation", "developer")  # type: ignore[assignment]
    panel.queue = await panel.load_queue()
    return panel.render()  # type: ignore[return-value]


FAIL_OPEN = "⚠️ 暫時 fail-open…"


def test_moderation_page_visible_to_staff_only() -> None:
    assert ADMIN.page("moderation", "developer")
    assert ADMIN.page("moderation", "guild_admin") is None
    assert ADMIN.page("moderation", "user") is None


def test_moderation_text() -> None:
    assert "- 沒有待處理的事件" in moderation_text(ModerationQueue([], 0))
    events = [_queued(12), _queued(11, target="image_prompt", categories=["sexual"])]
    text = moderation_text(ModerationQueue(events, 10))
    assert "### 待處理（10）\n" in text
    assert "- `#12` · 12-11 11:00 · <@3> · 輸入 · 仇恨、威脅\n" in text  # 台灣時間
    assert "- `#11` · 12-11 11:00 · <@3> · 生圖提示詞 · 性內容\n" in text
    assert "第 1 / 2 頁" in text and "詳情" not in text
    # #207：篩選、指定使用者、第幾頁
    text = moderation_text(ModerationQueue(events, 17, kind="handled", user_id=5, page=2))
    assert "### 已處理（17） · 只看 <@5>" in text and "第 3 / 3 頁" in text
    assert "- 沒有只記錄的事件" in moderation_text(ModerationQueue([], 0, kind="logged"))
    assert "頁" not in moderation_text(ModerationQueue(events, 8))


async def test_moderation_queue_lists_pending_newest_first(catalog: Catalog, home: Home) -> None:
    first = await _add_event(home)
    await _add_event(home, status="logged", verdict="warn", excerpt=None)
    await _add_event(home, status="false_positive")
    third = await _add_event(home, target="response")
    panel = AdminPanel(catalog, no_discover, "developer", home, IDLE)
    switch = FakeInteraction(values=["moderation"])
    await panel._switch(switch)  # type: ignore[arg-type]
    assert panel.page.key == "moderation" and switch.response.edited == [panel]
    assert panel.queue is not None and panel.queue.total == 2
    assert [e.id for e in panel.queue.events] == [third, first]
    text = _text(panel)
    assert f"`#{third}` · 12-11 11:00 · <@3> · 回答" in text and "logged" not in text
    assert "不能出現在日誌的原文" not in text  # 列表不讀原文


async def test_moderation_queue_truncates(catalog: Catalog, home: Home) -> None:
    for _ in range(11):
        await _add_event(home)
    panel = await _moderation_panel(catalog, home)
    assert len(panel.queue.events) == 8 and panel.queue.total == 11  # type: ignore[union-attr]
    assert "### 待處理（11）" in _text(panel) and "第 1 / 2 頁" in _text(panel)
    # 沒選事件時沒有處置按鈕
    assert set(_buttons(panel)) == {
        "▶ 下一頁",
        "🔍 指定使用者",
        "🔄 重新整理",
        "🧩 技能審核",
        FAIL_OPEN,
    }


async def test_moderation_pick_shows_detail(catalog: Catalog, home: Home) -> None:
    await _add_event(home, created_at=NOW - timedelta(days=3))  # 7 天內
    await _add_event(home, status="false_positive")  # 誤判不算
    await _add_event(home, target="response")  # 回答被擋，沒確認前不算
    target = await _add_event(home)  # 24 小時內
    await home.access.add_blacklist(
        "user", 3, actor_id=OWNER, reason=None, until=NOW + timedelta(hours=2)
    )
    panel = await _moderation_panel(catalog, home)
    pick = FakeInteraction(values=[str(target)])
    await panel._mod_pick(pick)  # type: ignore[arg-type]
    text = _text(panel)
    assert f"### #{target} 詳情" in text and "<@3> `3` · 地方：<#20>" in text
    assert "時間：2026-12-11 11:00（台灣時間）" in text and "審查模型：`stub`" in text
    assert "24 小時內 1 次、7 天內 2 次" in text and f"冷卻到 {NOW_TW}" in text
    # #207：四筆的 content_hash 都是 "ab"
    assert "同內容事件：另外 3 筆（同一段文字被送了很多次" in text
    assert set(_buttons(panel)) == {
        "✅ 誤判",
        "⚠️ 確認",
        "👁 顯示原文",
        "📨 警告",
        "⏳ 冷卻",
        "⛔ 封鎖",
        "🔍 指定使用者",
        "🔄 重新整理",
        "🧩 技能審核",
        FAIL_OPEN,
    }
    assert "狀態：待處理" in text and "判定：擋下" in text
    # 私訊沒有頻道；永久封鎖
    dm = await _add_event(home, guild_id=None)
    await home.access.add_blacklist("user", 3, actor_id=OWNER, reason=None, until=None)
    await panel._mod_pick(FakeInteraction(values=[str(dm)]))  # type: ignore[arg-type]
    assert "地方：私訊" in _text(panel) and "⛔ 永久封鎖中" in _text(panel)


async def test_moderation_snapshot(catalog: Catalog, home: Home) -> None:
    await _add_event(home, created_at=NOW - timedelta(days=2))
    event_id = await _add_event(home, target="response", categories=["violence", "minors"])
    panel = await _moderation_panel(catalog, home)
    panel.queue = await panel.load_queue(event_id)
    _snapshot(panel.render(), "admin_moderation.json")


async def test_moderation_page_within_limits(catalog: Catalog, home: Home) -> None:
    # 8 筆、分類全部、審查模型名稱最長、選到的使用者 ID 最大時，仍在 Components V2 的上限內
    big = 2**62
    events = [
        _queued(
            10**9 + i,
            user_id=big + i,
            channel_id=big,
            target=["input", "response", "image_prompt"][i % 3],
            categories=ALL_CATEGORIES,
            provider="m" * 200,
        )
        for i in range(8)
    ]
    block = Block("user", big, "字" * 200, NOW + timedelta(hours=1))
    panel = await _moderation_panel(catalog, home)
    panel.status = replace(IDLE, fail_open=FailOpen(NOW, "字" * 200))
    panel.fail_open_note = "✅ " + "字" * 100
    panel.queue = ModerationQueue(
        events, 10**6, events[0], (999, 9999), block, "字" * 300, same=10**6
    )
    panel.render()
    assert within_limits(panel)
    rows = [c for c in panel.walk_children() if isinstance(c, discord.ui.ActionRow)]
    assert all(len(r.children) <= 5 for r in rows)
    selects = [c for c in panel.walk_children() if isinstance(c, discord.ui.Select)]
    assert [len(s.options) for s in selects[:2]] == [4, 8]  # 篩選、事件（之後是換頁選單）
    # 中間頁、指定使用者時按鈕最多
    panel.queue = replace(panel.queue, user_id=big, page=3)
    panel.render()
    assert within_limits(panel)
    assert {"◀ 上一頁", "▶ 下一頁", "👥 所有人"} <= set(_buttons(panel))
    # 二次確認的訊息：ID 最大、原因最長
    event = events[0]
    long = Sanction(event, 10**6, "字" * 200)
    for confirm in (
        SanctionConfirm(panel, long, replaces="permanent"),
        SanctionConfirm(panel, long, replaces=NOW + timedelta(days=365)),
        SanctionConfirm(panel, Sanction(event, None, "字" * 200)),
    ):
        assert within_limits(confirm)


@pytest.mark.parametrize(
    ("press", "status", "counted"),
    [("_mod_false", "false_positive", False), ("_mod_confirm", "confirmed", True)],
)
async def test_moderation_resolve(
    catalog: Catalog,
    home: Home,
    db_sessions: async_sessionmaker[AsyncSession],
    dm: "FakeUser",
    press: str,
    status: str,
    counted: bool,
) -> None:
    other = await _add_event(home, user_id=4)
    event_id = await _add_event(home, target="response")
    panel = await _moderation_panel(catalog, home)
    await panel._mod_pick(FakeInteraction(values=[str(event_id)]))  # type: ignore[arg-type]
    click = FakeInteraction()
    await getattr(panel, press)(click)
    # 處理完從佇列消失，沒選事件；其他事件不受影響
    assert [panel] in (click.response.edited, click.original)
    assert panel.queue.selected is None  # type: ignore[union-attr]
    assert [e.id for e in panel.queue.events] == [other]  # type: ignore[union-attr]
    stored = await home.moderation.get(event_id)
    assert stored is not None and stored.status == status
    strikes = [
        s for s in await home.moderation.recent(3, since=NOW - timedelta(days=7)) if counts(s)
    ]
    assert bool(strikes) is counted
    assert (await _runtime_audit(db_sessions)) == [
        (
            OWNER,
            "moderation.resolve",
            f"moderation_event:{event_id}",
            {"status": "pending"},
            {"status": status},
            None,
        )
    ]


async def test_moderation_resolve_already_resolved(
    catalog: Catalog, home: Home, dm: "FakeUser"
) -> None:
    event_id = await _add_event(home)
    panel = await _moderation_panel(catalog, home)
    await panel._mod_pick(FakeInteraction(values=[str(event_id)]))  # type: ignore[arg-type]
    # 另一位 Developer 先處理了
    await home.moderation.resolve(
        event_id,
        expected="pending",
        status="confirmed",
        change=Change(DEV, "moderation.resolve", f"moderation_event:{event_id}", None),
        now=NOW,
    )
    click = FakeInteraction()
    await panel._mod_false(click)  # type: ignore[arg-type]
    assert dm.sent == [] and click.original == [panel]
    assert RESOLVED_ELSEWHERE in _text(panel)
    assert panel.queue.total == 0  # type: ignore[union-attr]
    stored = await home.moderation.get(event_id)
    assert stored is not None and stored.status == "confirmed"  # 沒有被蓋掉


async def test_moderation_view_decrypts_and_audits(
    catalog: Catalog, home: Home, db_sessions: async_sessionmaker[AsyncSession]
) -> None:
    secret = "壞字句 ``` @everyone"
    event_id = await _add_event(home, excerpt=secret)
    panel = await _moderation_panel(catalog, home)
    await panel._mod_pick(FakeInteraction(values=[str(event_id)]))  # type: ignore[arg-type]
    assert (await _runtime_audit(db_sessions)) == []  # 選事件不解密、不寫稽核
    click = FakeInteraction()
    with capture_logs() as logs:
        await panel._mod_view(click)  # type: ignore[arg-type]
    ((_, view),), (kwargs,) = click.response.sent, click.response.sent_kwargs
    shown = _text(view)
    assert "壞字句" in shown and "@everyone" in shown and shown.count("```") == 2  # 圍欄被擋掉
    assert kwargs["ephemeral"] is True and kwargs["allowed_mentions"].everyone is False
    # 稽核與日誌都沒有原文
    audit = await _runtime_audit(db_sessions)
    assert audit == [(OWNER, "moderation.view", f"moderation_event:{event_id}", None, None, None)]
    assert "壞字句" not in str(logs) and "壞字句" not in str(audit)
    assert not [e for e in logs if e["log_level"] in ("warning", "error")]


@pytest.mark.parametrize("ticks", [3, 4, 5, 6, 7, 8, 11, 1000])
async def test_moderation_view_fence_cannot_be_escaped(
    catalog: Catalog, home: Home, ticks: int
) -> None:
    """#218：不管幾個反引號連在一起，圍欄都只有開頭和結尾兩個。"""
    event_id = await _add_event(home, excerpt="`" * ticks)
    panel = await _moderation_panel(catalog, home)
    await panel._mod_pick(FakeInteraction(values=[str(event_id)]))  # type: ignore[arg-type]
    click = FakeInteraction()
    await panel._mod_view(click)  # type: ignore[arg-type]
    ((_, view),) = click.response.sent
    assert _text(view).count("```") == 2


async def test_moderation_view_cleared_excerpt(
    catalog: Catalog, home: Home, db_sessions: async_sessionmaker[AsyncSession]
) -> None:
    event_id = await _add_event(home)
    await home.moderation.forget_user(3)  # 使用者刪除自己的資料
    panel = await _moderation_panel(catalog, home)
    await panel._mod_pick(FakeInteraction(values=[str(event_id)]))  # type: ignore[arg-type]
    click = FakeInteraction()
    await panel._mod_view(click)  # type: ignore[arg-type]
    assert click.response.sent[0][0] == EXCERPT_GONE
    assert await _runtime_audit(db_sessions) == []  # 沒看到原文就不寫 view 稽核


async def test_moderation_is_staff_only(catalog: Catalog, home: Home) -> None:
    await make_developer(home)
    panel = await _moderation_panel(catalog, home, "developer", DEV)
    assert await panel.interaction_check(FakeInteraction(user_id=DEV))  # type: ignore[arg-type]
    # 一般使用者（包含被偽造的互動）在伺服器端被擋，按鈕不會執行
    stranger = FakeInteraction(user_id=99)
    assert not await panel.interaction_check(stranger)  # type: ignore[arg-type]
    assert stranger.response.sent == [(DENIED, None)]
    # 被取消 Developer 之後，開著的面板立刻失效
    await home.access.set_role(DEV, Role.USER, actor_id=OWNER, reason=None)
    assert not await panel.interaction_check(FakeInteraction(user_id=DEV))  # type: ignore[arg-type]


# ── 🛡️ 審查處置：警告 / 冷卻 / 封鎖（#138）──


class FakeUser:
    """收私訊的使用者。"""

    def __init__(self) -> None:
        self.sent: list[tuple[str, dict[str, Any]]] = []
        self.error: Exception | None = None

    async def send(self, content: str = "", **kwargs: Any) -> None:
        if self.error is not None:
            raise self.error
        if "view" in kwargs:
            content = _text(kwargs["view"])
        self.sent.append((content, kwargs))


@pytest.fixture
def dm(monkeypatch: pytest.MonkeyPatch) -> FakeUser:
    user = FakeUser()

    async def fetch_user(self: commands.Bot, user_id: int) -> FakeUser:
        return user

    monkeypatch.setattr(commands.Bot, "fetch_user", fetch_user)
    return user


async def _picked(
    catalog: Catalog,
    home: Home,
    *,
    user_id: int = 3,
    role: Any = "developer",
    actor: int = OWNER,
    **fields: Any,
) -> tuple[AdminPanel, int]:
    event_id = await _add_event(home, user_id=user_id, **fields)
    panel = await _moderation_panel(catalog, home, role, actor)
    await panel._mod_pick(FakeInteraction(values=[str(event_id)], user_id=actor))  # type: ignore[arg-type]
    return panel, event_id


async def _blocked(home: Home, user_id: int = 3) -> list[tuple[str, int, str | None, Any]]:
    return [
        (b.kind, b.target_id, b.reason, b.until)
        for b in await home.access.blocks()
        if b.target_id == user_id
    ]


async def test_cooldown_writes_status_blacklist_and_audit(
    catalog: Catalog, home: Home, db_sessions: async_sessionmaker[AsyncSession]
) -> None:
    other = await _add_event(home, user_id=4)
    panel, event_id = await _picked(catalog, home)
    press = FakeInteraction()
    await panel._mod_cooldown(press)  # type: ignore[arg-type]
    modal = press.response.modals[0]
    assert isinstance(modal, CooldownModal) and modal.minutes.required and modal.reason.required
    fill(modal, minutes="90", reason="洗版 <@5>")
    submit = FakeInteraction()
    await modal.on_submit(submit)  # type: ignore[arg-type]
    until = NOW + timedelta(minutes=90)
    reason = f"審查事件 #{event_id}：洗版 <@5>"
    assert await _blocked(home) == [("user", 3, reason, until)]
    stored = await home.moderation.get(event_id)
    assert stored is not None and stored.status == "confirmed"  # 冷卻同時算一次違規
    assert (await home.access.check(3, None, 1)).allowed is False
    # 處理完從佇列消失，面板顯示結果
    assert submit.response.edited == [panel] and panel.queue.selected is None  # type: ignore[union-attr]
    assert [e.id for e in panel.queue.events] == [other]  # type: ignore[union-attr]
    assert f"⏳ 已對 <@3> 冷卻 90 分鐘；事件 #{event_id} 標為確認。" in _text(panel)
    assert await _runtime_audit(db_sessions) == [
        (
            OWNER,
            "moderation.resolve",
            f"moderation_event:{event_id}",
            {"status": "pending"},
            {"status": "confirmed"},
            "洗版 <@5>",
        ),
        (
            OWNER,
            "blacklist.add",
            "user:3",
            None,
            {"reason": reason, "until": until.isoformat()},
            reason,
        ),
    ]


@pytest.mark.parametrize("minutes", ["", "0", "-1", "abc", "525601"])
async def test_cooldown_rejects_bad_input(catalog: Catalog, home: Home, minutes: str) -> None:
    panel, event_id = await _picked(catalog, home)
    modal = CooldownModal(panel, panel._selected_event())
    fill(modal, minutes=minutes, reason="原因")
    submit = FakeInteraction()
    await modal.on_submit(submit)  # type: ignore[arg-type]
    assert submit.response.sent and not submit.response.edited
    fill(modal, minutes="60", reason="  ")
    await modal.on_submit(submit)  # type: ignore[arg-type]
    assert "請填冷卻分鐘數和原因" in str(submit.response.sent[-1][0])
    assert await _blocked(home) == []
    stored = await home.moderation.get(event_id)
    assert stored is not None and stored.status == "pending"


async def test_cooldown_over_permanent_block_asks_first(
    catalog: Catalog, home: Home, db_sessions: async_sessionmaker[AsyncSession]
) -> None:
    await home.access.add_blacklist("user", 3, actor_id=OWNER, reason="之前的", until=None)
    panel, event_id = await _picked(catalog, home)
    modal = CooldownModal(panel, panel._selected_event())
    fill(modal, minutes="60", reason="改成冷卻")
    submit = FakeInteraction()
    await modal.on_submit(submit)  # type: ignore[arg-type]
    confirm = submit.response.sent[0][1]
    assert isinstance(confirm, SanctionConfirm) and not submit.response.edited
    assert "目前是永久封鎖，確定改成冷卻？" in _text(confirm) and "冷卻 60 分鐘" in _text(confirm)
    # 還沒確認：什麼都沒變
    assert await _blocked(home) == [("user", 3, "之前的", None)]
    stored = await home.moderation.get(event_id)
    assert stored is not None and stored.status == "pending"
    await confirm._cancel(FakeInteraction())  # type: ignore[arg-type]
    assert await _blocked(home) == [("user", 3, "之前的", None)]

    press = FakeInteraction()
    await confirm._confirm(press)  # type: ignore[arg-type]
    until = NOW + timedelta(minutes=60)
    assert await _blocked(home) == [("user", 3, f"審查事件 #{event_id}：改成冷卻", until)]
    stored = await home.moderation.get(event_id)
    assert stored is not None and stored.status == "confirmed"
    assert "已對 <@3> 冷卻 60 分鐘" in _text(press.response.edited[0])
    # 稽核的舊值是被蓋掉的永久封鎖
    audit = await _runtime_audit(db_sessions)
    assert audit[-1][1:5] == (
        "blacklist.add",
        "user:3",
        {"reason": "之前的", "until": None},
        {"reason": f"審查事件 #{event_id}：改成冷卻", "until": until.isoformat()},
    )


async def test_cooldown_shorter_than_current_asks_first(catalog: Catalog, home: Home) -> None:
    """Leo 2026-12-12：人工冷卻會把現有較長的冷卻縮短時，也要先確認。"""
    longer = NOW + timedelta(hours=24)
    await home.access.add_blacklist("user", 3, actor_id=OWNER, reason="之前的", until=longer)
    panel, event_id = await _picked(catalog, home)
    modal = CooldownModal(panel, panel._selected_event())
    fill(modal, minutes="60", reason="縮短")
    submit = FakeInteraction()
    await modal.on_submit(submit)  # type: ignore[arg-type]
    confirm = submit.response.sent[0][1]
    assert isinstance(confirm, SanctionConfirm)
    assert "目前的冷卻比較長，確定縮短？" in _text(confirm)
    # 還沒確認：什麼都沒變
    assert await _blocked(home) == [("user", 3, "之前的", longer)]
    stored = await home.moderation.get(event_id)
    assert stored is not None and stored.status == "pending"

    await confirm._confirm(FakeInteraction())  # type: ignore[arg-type]
    until = NOW + timedelta(minutes=60)
    assert await _blocked(home) == [("user", 3, f"審查事件 #{event_id}：縮短", until)]


async def test_cooldown_longer_than_current_needs_no_confirmation(
    catalog: Catalog, home: Home
) -> None:
    await home.access.add_blacklist(
        "user", 3, actor_id=OWNER, reason="之前的", until=NOW + timedelta(minutes=10)
    )
    panel, event_id = await _picked(catalog, home)
    modal = CooldownModal(panel, panel._selected_event())
    fill(modal, minutes="60", reason="延長")
    submit = FakeInteraction()
    await modal.on_submit(submit)  # type: ignore[arg-type]
    assert not any(isinstance(v, SanctionConfirm) for _, v in submit.response.sent)
    until = NOW + timedelta(minutes=60)
    assert await _blocked(home) == [("user", 3, f"審查事件 #{event_id}：延長", until)]


async def test_block_needs_second_confirmation(
    catalog: Catalog, home: Home, db_sessions: async_sessionmaker[AsyncSession]
) -> None:
    panel, event_id = await _picked(catalog, home)
    press = FakeInteraction()
    await panel._mod_block(press)  # type: ignore[arg-type]
    modal = press.response.modals[0]
    assert isinstance(modal, PermanentBlockModal) and modal.reason.required
    fill(modal, reason="  ")
    bad = FakeInteraction()
    await modal.on_submit(bad)  # type: ignore[arg-type]
    assert "請填原因" in str(bad.response.sent[0][0])
    fill(modal, reason="持續騷擾")
    submit = FakeInteraction()
    await modal.on_submit(submit)  # type: ignore[arg-type]
    confirm = submit.response.sent[0][1]
    assert isinstance(confirm, SanctionConfirm)
    assert "確定要永久封鎖嗎？" in _text(confirm) and "持續騷擾" in _text(confirm)
    # 送出 Modal 只會跳確認：還沒封鎖、事件還在佇列、沒有稽核
    assert await _blocked(home) == [] and await _runtime_audit(db_sessions) == []
    stored = await home.moderation.get(event_id)
    assert stored is not None and stored.status == "pending"
    # 確認訊息只有 Developer 能按
    assert not await confirm.interaction_check(FakeInteraction(user_id=99))  # type: ignore[arg-type]

    cancel = FakeInteraction()
    await confirm._cancel(cancel)  # type: ignore[arg-type]
    assert await _blocked(home) == []

    press = FakeInteraction()
    await confirm._confirm(press)  # type: ignore[arg-type]
    reason = f"審查事件 #{event_id}：持續騷擾"
    assert await _blocked(home) == [("user", 3, reason, None)]
    stored = await home.moderation.get(event_id)
    assert stored is not None and stored.status == "confirmed"
    assert "已對 <@3> 永久封鎖" in _text(press.response.edited[0])
    assert panel.origin.original == [panel]  # type: ignore[attr-defined]
    assert (await home.access.check(3, None, 1)).allowed is False
    audit = await _runtime_audit(db_sessions)
    assert [a[1] for a in audit] == ["moderation.resolve", "blacklist.add"]
    assert audit[1][4] == {"reason": reason, "until": None}


async def test_sanction_is_all_or_nothing(
    catalog: Catalog,
    home: Home,
    db_sessions: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # 黑名單的稽核寫不進去：事件狀態、黑名單、第一筆稽核都要一起取消
    panel, event_id = await _picked(catalog, home)
    real = moderation_repo.add_audit
    calls: list[str] = []

    def failing(session: Any, change: Change, old: Any, new: Any, at: datetime) -> None:
        calls.append(change.action)
        if change.action == "blacklist.add":
            raise RuntimeError("audit failed")
        real(session, change, old, new, at)

    monkeypatch.setattr(moderation_repo, "add_audit", failing)
    with pytest.raises(RuntimeError):
        await panel.sanction(FakeInteraction(), panel._selected_event(), None, "原因")
    assert calls == ["moderation.resolve", "blacklist.add"]
    assert await _blocked(home) == [] and await _runtime_audit(db_sessions) == []
    stored = await home.moderation.get(event_id)
    assert stored is not None and stored.status == "pending"


async def test_sanction_already_resolved_does_not_overwrite(
    catalog: Catalog, home: Home, db_sessions: async_sessionmaker[AsyncSession]
) -> None:
    panel, event_id = await _picked(catalog, home)
    modal = CooldownModal(panel, panel._selected_event())
    # 另一位 Developer 先標成誤判
    await home.moderation.resolve(
        event_id,
        expected="pending",
        status="false_positive",
        change=Change(DEV, "moderation.resolve", f"moderation_event:{event_id}", None),
        now=NOW,
    )
    fill(modal, minutes="60", reason="晚了一步")
    submit = FakeInteraction()
    await modal.on_submit(submit)  # type: ignore[arg-type]
    assert submit.response.sent[0][0] == RESOLVED_ELSEWHERE and not submit.response.edited
    assert panel.origin.original == [panel]  # type: ignore[attr-defined]
    assert await _blocked(home) == []  # 沒有冷卻
    stored = await home.moderation.get(event_id)
    assert stored is not None and stored.status == "false_positive"  # 沒有被蓋掉
    assert [a[1] for a in await _runtime_audit(db_sessions)] == [
        "moderation.resolve"
    ]  # 只有 DEV 的


async def test_warn_sends_fixed_dm_and_audits(
    catalog: Catalog, home: Home, db_sessions: async_sessionmaker[AsyncSession], dm: FakeUser
) -> None:
    panel, event_id = await _picked(catalog, home, excerpt="不能出現在私訊的原文")
    click = FakeInteraction()
    await panel._mod_warn(click)  # type: ignore[arg-type]
    ((text, kwargs),) = dm.sent
    assert text == WARNING_DM and "原文" not in text and "仇恨" not in text
    assert (
        kwargs["allowed_mentions"].everyone is False and kwargs["allowed_mentions"].users is False
    )
    stored = await home.moderation.get(event_id)
    assert stored is not None and stored.status == "confirmed"
    assert await _blocked(home) == []  # 警告不冷卻
    assert click.original == [panel] and not click.response.edited
    assert f"📨 已私訊警告 <@3>；事件 #{event_id} 標為確認。" in _text(panel)
    assert await _runtime_audit(db_sessions) == [
        (
            OWNER,
            "moderation.resolve",
            f"moderation_event:{event_id}",
            {"status": "pending"},
            {"status": "confirmed"},
            None,
        ),
        (OWNER, "moderation.warn", "user:3", None, {"event": event_id, "delivered": True}, None),
    ]


async def test_warn_undeliverable_is_recorded_not_retried(
    catalog: Catalog, home: Home, db_sessions: async_sessionmaker[AsyncSession], dm: FakeUser
) -> None:
    panel, event_id = await _picked(catalog, home)
    dm.error = discord.Forbidden(
        SimpleNamespace(status=403, reason="Forbidden"),  # type: ignore[arg-type]
        "Cannot send messages to this user 不能出現在日誌的原文",
    )
    click = FakeInteraction()
    with capture_logs() as logs:
        await panel._mod_warn(click)  # type: ignore[arg-type]
    assert dm.sent == []
    stored = await home.moderation.get(event_id)
    assert stored is not None and stored.status == "confirmed"  # 仍然算已處理
    assert "⚠️ 私訊不到 <@3>" in _text(panel) and "警告沒有送出" in _text(panel)
    audit = await _runtime_audit(db_sessions)
    assert audit[1][1:5] == (
        "moderation.warn",
        "user:3",
        None,
        {"event": event_id, "delivered": False},
    )
    assert [e["event"] for e in logs if e["log_level"] == "warning"] == ["警告私訊失敗"]
    assert "不能出現在日誌的原文" not in str(logs)


async def test_warn_already_resolved_sends_nothing(
    catalog: Catalog, home: Home, db_sessions: async_sessionmaker[AsyncSession], dm: FakeUser
) -> None:
    panel, event_id = await _picked(catalog, home)
    await home.moderation.resolve(
        event_id,
        expected="pending",
        status="false_positive",
        change=Change(DEV, "moderation.resolve", f"moderation_event:{event_id}", None),
        now=NOW,
    )
    await panel._mod_warn(FakeInteraction())  # type: ignore[arg-type]
    assert dm.sent == [] and RESOLVED_ELSEWHERE in _text(panel)
    assert [a[1] for a in await _runtime_audit(db_sessions)] == ["moderation.resolve"]


async def test_false_positive_tells_the_user_with_his_words(
    catalog: Catalog, home: Home, dm: FakeUser
) -> None:
    """#598：私訊附原文，才知道放行的是哪一則；原文裡的 ``` 不會跳出程式碼區塊。"""
    panel, event_id = await _picked(catalog, home, excerpt="正常的```內容")
    click = await _press(panel, "_mod_false")
    ((text, kwargs),) = dm.sent
    assert (
        "2026-12-11 11:00 在<#20>的內容被誤判擋下" in text and "正常的`\u200b`\u200b`內容" in text
    )
    assert "完全相同的文字在 7 天內不會再被擋下" in text and "仇恨" not in text
    assert kwargs["allowed_mentions"].users is False
    assert click.original == [panel]
    assert f"✅ 事件 #{event_id} 標為誤判。已私訊告訴 <@3>。" in _text(panel)


@pytest.mark.parametrize(
    ("fields", "shown", "hidden"),
    [
        (
            {"target": "response", "excerpt": "【提問】\n我問的\n\n【回答】\n被擋的回答"},
            "我問的",
            "被擋的回答",
        ),
        ({"target": "image_prompt", "excerpt": "模型寫的提示詞"}, "可以再試一次", "模型寫的提示詞"),
        ({"excerpt": None}, "可以再試一次", "原文"),
        ({"excerpt": "長" * 1000}, "只附前 1000 字", "7 天內"),
        ({"target": "link", "excerpt": "網頁寫的"}, "連結的內容：\n```\n網頁寫的", "提問"),
        (
            {"target": "image", "excerpt": "（圖片的內容沒有保存）"},
            "圖片每次都會重新審查",
            "沒有保存",
        ),
        ({"excerpt": "附件 1（圖片）"}, "圖片每次都會重新審查", "7 天內"),
    ],
)
async def test_false_positive_dm_only_has_what_he_wrote(
    catalog: Catalog, home: Home, dm: FakeUser, fields: dict[str, Any], shown: str, hidden: str
) -> None:
    panel, _ = await _picked(catalog, home, **fields)
    await _press(panel, "_mod_false")
    ((text, _),) = dm.sent
    assert shown in text and hidden not in text


async def test_false_positive_undelivered_dm_is_only_noted(
    catalog: Catalog, home: Home, dm: FakeUser
) -> None:
    dm.error = discord.Forbidden(
        SimpleNamespace(status=403, reason="Forbidden"),  # type: ignore[arg-type]
        "Cannot send messages to this user",
    )
    panel, event_id = await _picked(catalog, home)
    with capture_logs() as logs:
        await _press(panel, "_mod_false")
    stored = await home.moderation.get(event_id)
    assert stored is not None and stored.status == "false_positive"
    assert "⚠️ 私訊不到 <@3>" in _text(panel)
    assert "不能出現在日誌的原文" not in str(logs)


async def test_minors_must_be_viewed_before_false_positive(
    catalog: Catalog, home: Home, dm: FakeUser
) -> None:
    """正常內容被誤判成兒少：看過原文後，冷卻馬上解除（Leo 2026-12-24 決定）。"""
    panel, event_id = await _picked(catalog, home, categories=["minors"])
    until = NOW + timedelta(hours=23)
    await home.moderation.cool_down(3, until=until, reason="自動", now=NOW)
    refused = await _press(panel, "_mod_false")
    assert refused.response.sent[0][0] == NEEDS_VIEW and dm.sent == []
    assert len(await _blocked(home)) == 1

    await _press(panel, "_mod_view")
    await _press(panel, "_mod_false")
    assert await _blocked(home) == []
    assert "並解除了自動冷卻" in _text(panel) and len(dm.sent) == 1
    stored = await home.moderation.get(event_id)
    assert stored is not None and stored.status == "false_positive"


async def test_false_positive_keeps_manual_block(
    catalog: Catalog, home: Home, dm: FakeUser
) -> None:
    await home.access.add_blacklist("user", 3, actor_id=OWNER, reason="人工", until=None)
    panel, _ = await _picked(catalog, home)
    await _press(panel, "_mod_false")
    assert len(await _blocked(home)) == 1
    assert "沒有解除" in _text(panel) and "還在暫停使用期間" in dm.sent[0][0]


async def _press(panel: AdminPanel, action: str, who: int = OWNER) -> FakeInteraction:
    click = FakeInteraction(user_id=who)
    await getattr(panel, action)(click)
    return click


@pytest.mark.parametrize("action", ["_mod_warn", "_mod_cooldown", "_mod_block"])
async def test_sanction_of_developer_is_refused(
    catalog: Catalog,
    home: Home,
    db_sessions: async_sessionmaker[AsyncSession],
    dm: FakeUser,
    action: str,
) -> None:
    """#222：不管是主機設定的還是指派的 Developer，都要先取消指派才能處置。"""
    await make_developer(home)
    await make_developer(home, 9)
    audits = len(await _runtime_audit(db_sessions))
    for target, actor in ((OWNER, DEV), (9, OWNER), (9, DEV)):
        panel, event_id = await _picked(catalog, home, user_id=target, actor=actor)
        click = await _press(panel, action, actor)
        assert click.response.sent == [(NO_SANCTION_DEVELOPER, None)]
        assert not click.response.modals and await _blocked(home, target) == []
        stored = await home.moderation.get(event_id)
        assert stored is not None and stored.status == "pending"
    assert dm.sent == [] and len(await _runtime_audit(db_sessions)) == audits


async def test_sanction_checks_target_again_on_submit(catalog: Catalog, home: Home) -> None:
    # 開 Modal 時對象還是一般使用者，送出前被指派成 Developer：Developer 送出會被擋
    await make_developer(home)
    panel, event_id = await _picked(catalog, home, role="developer", actor=DEV)
    modal = CooldownModal(panel, panel._selected_event())
    await make_developer(home, 3)
    fill(modal, minutes="60", reason="原因")
    submit = FakeInteraction(user_id=DEV)
    await modal.on_submit(submit)  # type: ignore[arg-type]
    assert submit.response.sent[0][0] == NO_SANCTION_DEVELOPER
    assert await _blocked(home) == []
    stored = await home.moderation.get(event_id)
    assert stored is not None and stored.status == "pending"
    # 確認訊息也一樣
    confirm = SanctionConfirm(panel, Sanction(panel._selected_event(), None, "原因"))
    press = FakeInteraction(user_id=DEV)
    await confirm._confirm(press)  # type: ignore[arg-type]
    assert NO_SANCTION_DEVELOPER in _text(press.response.edited[0])
    assert await _blocked(home) == []


async def test_sanction_modals_are_staff_only(catalog: Catalog, home: Home) -> None:
    panel, _ = await _picked(catalog, home)
    event = panel._selected_event()
    for view in (CooldownModal(panel, event), PermanentBlockModal(panel, event)):
        stranger = FakeInteraction(user_id=99)
        assert not await view.interaction_check(stranger)  # type: ignore[arg-type]
        assert stranger.response.sent == [(DENIED, None)]


async def test_moderation_actions_snapshot(catalog: Catalog, home: Home) -> None:
    panel, _ = await _picked(catalog, home, created_at=NOW - timedelta(hours=2))
    panel.queue = replace(panel.queue, note="⏳ 已對 <@4> 冷卻 60 分鐘；事件 #1 標為確認。")  # type: ignore[type-var]
    _snapshot(panel.render(), "admin_moderation_note.json")
    event = panel._selected_event()
    _snapshot(
        SanctionConfirm(panel, Sanction(event, None, "持續騷擾")),
        "admin_block_confirm.json",
    )
    _snapshot(
        SanctionConfirm(panel, Sanction(event, 60, "改成冷卻"), replaces="permanent"),
        "admin_cooldown_override.json",
    )


async def test_home_shows_status_and_refresh(
    catalog: Catalog, home: Home, stats: ModelStats, usage_repo: UsageRepo, tmp_path: Path
) -> None:
    cgroup = tmp_path / "sys/fs/cgroup"
    cgroup.mkdir(parents=True)
    (cgroup / "memory.current").write_text(str(256 * MiB))
    (cgroup / "memory.max").write_text(str(512 * MiB))
    stats.record("1:deepseek-chat", "DeepSeek", ok=True, latency_s=0.5)
    await usage_repo.add(UsageRecord(1, None, "s", "deepseek-chat", "chat", 1, 1, 0, 0, 0.5, NOW))
    panel = AdminPanel(catalog, no_discover, "developer", home, await home.status())
    text = _text(panel)
    assert "**DeepSeek**：1 次 · 錯誤 0（0%） · 平均延遲 500 ms" in text
    assert "`deepseek-chat`：$0.5000" in text and "記憶體：256 MiB / 512 MiB（50%）" in text

    # 🔄 重新整理：重新讀統計
    stats.record("1:deepseek-chat", "DeepSeek", ok=False)
    refresh = FakeInteraction()
    await panel._reload(refresh)  # type: ignore[arg-type]
    assert "**DeepSeek**：2 次 · 錯誤 1（50%）" in _text(panel)
    assert refresh.response.edited == [panel]

    # 從別頁切回總覽：也重新讀
    await panel._switch(FakeInteraction(values=["plans"]))  # type: ignore[arg-type]
    stats.record("1:deepseek-chat", "DeepSeek", ok=False)
    back = FakeInteraction(values=["home"])
    await panel._switch(back)  # type: ignore[arg-type]
    assert panel.page.key == "home" and "## 🏠 總覽" in _text(panel)
    assert "**DeepSeek**：3 次 · 錯誤 2（67%）" in _text(panel)


# ── 開放 Developer 使用 /admin（#132）──


async def make_developer(home: Home, user_id: int = DEV) -> None:
    await home.access.set_role(user_id, Role.DEVELOPER, actor_id=OWNER, reason=None)


async def test_developer_can_open_admin(catalog: Catalog, home: Home) -> None:
    await make_developer(home)
    command = make_admin_command(catalog, no_discover, home)
    dev = FakeInteraction(user_id=DEV)
    dev.response.send_message = AsyncMock()  # type: ignore[method-assign]
    await command.callback(dev)  # type: ignore[arg-type, call-arg]
    panel = dev.response.send_message.call_args.kwargs["view"]
    assert isinstance(panel, AdminPanel) and panel.role == "developer"

    # 一般使用者、沒被指派的人不行
    stranger = FakeInteraction(user_id=99)
    await command.callback(stranger)  # type: ignore[arg-type, call-arg]
    assert stranger.response.sent == [(DENIED, None)]


async def test_developer_can_use_model_page_views(catalog: Catalog, home: Home) -> None:
    await make_developer(home)
    panel = AdminPanel(catalog, no_discover, "developer", home, IDLE)
    provider = catalog.providers()[0]
    views = [
        panel,
        ProviderPick(panel, [provider]),
        ProviderPick(panel, [provider], purpose="balance"),
        VendorPick(panel),
        RolesView(panel),
        KeysModal(panel, provider),
        ModelModal(panel, provider, None),
        ProviderModal(panel),
        ManageView(panel, provider.id),
    ]
    for view in views:
        assert await view.interaction_check(FakeInteraction(user_id=DEV)), view  # type: ignore[arg-type]
        assert await view.interaction_check(FakeInteraction(user_id=OWNER))  # type: ignore[arg-type]
        denied = FakeInteraction(user_id=99)
        assert not await view.interaction_check(denied)  # type: ignore[arg-type]
        assert denied.response.sent == [(DENIED, None)]
    # 被取消 Developer 之後，開著的面板立刻失效
    await home.access.set_role(DEV, Role.USER, actor_id=OWNER, reason=None)
    assert not await panel.interaction_check(FakeInteraction(user_id=DEV))  # type: ignore[arg-type]


async def test_every_dangerous_action_rechecks_the_role(catalog: Catalog, home: Home) -> None:
    """#222：指派的 Developer 有全部權限；被取消之後，開著的畫面立刻全部失效。"""
    await make_developer(home)
    panel = AdminPanel(catalog, no_discover, "developer", home, IDLE)
    pending = PendingFailOpen(1, "x")
    views = [
        panel,
        KillConfirm(panel),
        KillReasonModal(panel),
        DeveloperModal(panel, assign=True),
        DeveloperModal(panel, assign=False),
        FailOpenModal(panel),
        FailOpenConfirm(panel, pending),
        DebugOnModal(panel),
        DebugViewer(panel, 500),
    ]
    for view in views:
        assert await view.interaction_check(FakeInteraction(user_id=OWNER))  # type: ignore[arg-type]
        assert await view.interaction_check(FakeInteraction(user_id=DEV))  # type: ignore[arg-type]
        stranger = FakeInteraction(user_id=99)
        assert not await view.interaction_check(stranger)  # type: ignore[arg-type]
        assert stranger.response.sent == [(DENIED, None)]
    await home.access.set_role(DEV, Role.USER, actor_id=OWNER, reason=None)
    for view in views:
        assert not await view.interaction_check(FakeInteraction(user_id=DEV))  # type: ignore[arg-type]


# ── 🔑 存取（#132）──

NOW_TW = "2026-12-11 14:00"  # NOW 的台灣時間 12:00 之後兩小時


def _access_panel(catalog: Catalog, home: Home, role: Any = "developer") -> AdminPanel:
    panel = AdminPanel(catalog, no_discover, role, home, IDLE)
    panel.origin = FakeInteraction()  # type: ignore[assignment]
    panel.lists = AccessLists([], [])
    panel.page = ADMIN.page("access", "developer")  # type: ignore[assignment]
    return panel


def _buttons(view: Any) -> dict[str, Any]:
    return {c.label: c for c in view.walk_children() if isinstance(c, discord.ui.Button)}


def test_access_page_visible_to_staff_only() -> None:
    assert ADMIN.page("access", "developer")
    assert ADMIN.page("access", "guild_admin") is None and ADMIN.page("access", "user") is None


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("123", 123),
        (" 123 ", 123),
        ("<@123>", 123),
        ("<@!123>", 123),
        ("<#123>", 123),
        ("<@&123>", 123),
        ("abc", None),
        ("", None),
        ("0", None),
        ("-5", None),
        ("9" * 30, None),
    ],
)
def test_parse_id(text: str, expected: int | None) -> None:
    assert parse_id(text) == expected


def test_parse_minutes() -> None:
    assert parse_minutes("") is None and parse_minutes(" 30 ") == 30
    for bad in ("0", "-1", "1.5", "abc", "999999999"):
        with pytest.raises(ValueError, match="冷卻分鐘數"):
            parse_minutes(bad)


def test_access_text_lists_and_truncates() -> None:
    until = NOW + timedelta(hours=2)
    lists = AccessLists(
        [DEV],
        [
            Block("channel", 300, "垃圾\n訊息", None),
            Block("user", 3, "洗版" * 30, until),
            Block("guild", 100, None, until),
        ],
    )
    text = access_text(lists)
    assert "Developer（" not in text
    assert "### 👥 Developer（1）\n- <@8> `8`" in developers_text(lists.developers)
    assert "### ⛔ 永久封鎖（1）\n- 頻道 <#300> `300` · 垃圾 訊息" in text
    assert "### ⏳ 冷卻中（2）" in text
    assert f"- 使用者 <@3> `3` · 到 {NOW_TW} · " in text and "洗版洗…\n" in text
    assert f"- 伺服器 `100` · 到 {NOW_TW}\n" in text

    many = AccessLists(
        list(range(20)), [Block("user", i, "r", None if i % 2 else until) for i in range(100, 160)]
    )
    text = access_text(many)
    # Developer：20 筆列 8 筆
    assert developers_text(many.developers).count("還有 12 筆沒有列出") == 1
    assert text.count("還有 22 筆沒有列出") == 2  # 永久、冷卻各 30 筆列 8 筆
    assert access_text(AccessLists([], [])).count("沒有") >= 2


def test_access_page_within_limits(catalog: Catalog, home: Home) -> None:
    # 清單很長、ID 與原因都最長時，也不超過 Components V2 的字數與元件數
    until = NOW + timedelta(hours=2)
    big = 2**62
    panel = _access_panel(catalog, home)
    panel.lists = AccessLists(
        [big + i for i in range(50)],
        [Block("user", big + i, "字" * 200, None if i % 2 else until) for i in range(100)],
        [Beta("user" if i % 2 else "guild", big + i, "字" * 200) for i in range(100)],
        beta_mode=True,
    )
    panel.render()
    assert within_limits(panel)
    rows = [c for c in panel.walk_children() if isinstance(c, discord.ui.ActionRow)]
    assert all(len(r.children) <= 5 for r in rows)


async def test_switch_to_access_reads_lists(catalog: Catalog, home: Home) -> None:
    await make_developer(home)
    await home.access.add_blacklist(
        "user", 3, actor_id=OWNER, reason="洗版", until=NOW + timedelta(hours=2)
    )
    await home.access.add_beta("user", 5, actor_id=OWNER, note="朋友")
    await home.access.add_beta("guild", 100, actor_id=OWNER, note=None)
    await home.access.set_runtime(BETA_MODE, True, actor_id=OWNER, reason=None)
    panel = AdminPanel(catalog, no_discover, "developer", home, IDLE)
    assert panel.lists is None
    switch = FakeInteraction(values=["access"])
    await panel._switch(switch)  # type: ignore[arg-type]
    assert panel.page.key == "access" and switch.response.edited == [panel]
    text = _text(panel)
    assert f"到 {NOW_TW} · 洗版" in text
    assert "內測模式：**開啟中**" in text and "內測使用者（1）\n- <@5> `5` · 朋友" in text
    assert "內測伺服器（1）\n- `100`\n" in text
    _snapshot(panel, "admin_access.json")

    await home.access.remove_blacklist("user", 3, actor_id=OWNER, reason=None)
    reload = FakeInteraction()
    await panel._reload_access(reload)  # type: ignore[arg-type]
    assert "冷卻中（0）" in _text(panel)


async def test_assigned_developer_can_assign_but_not_remove_builtin(
    catalog: Catalog, home: Home, db_sessions: async_sessionmaker[AsyncSession]
) -> None:
    await make_developer(home)
    panel = _system_panel(catalog, home)
    buttons = _buttons(panel)
    assert not buttons["➕ 指派 Developer"].disabled and not buttons["➖ 取消 Developer"].disabled
    click = FakeInteraction(user_id=DEV)
    await panel._assign_developer(click)  # type: ignore[arg-type]
    assign = click.response.modals[0]
    fill(assign, user_id="9", reason="加入團隊")
    await assign.on_submit(FakeInteraction(user_id=DEV))
    assert sorted(await home.access.developers()) == [DEV, 9]
    # `OWNER_IDS` 裡的人不能取消：不然所有人都可能進不了面板
    audits = len(await _runtime_audit(db_sessions))
    remove = DeveloperModal(panel, assign=False)
    fill(remove, user_id=str(OWNER), reason="離開")
    refused = FakeInteraction(user_id=DEV)
    await remove.on_submit(refused)  # type: ignore[arg-type]
    assert BUILTIN_DEVELOPER in refused.response.sent[0][0]  # type: ignore[operator]
    assert await home.access.role(OWNER) == Role.DEVELOPER
    assert len(await _runtime_audit(db_sessions)) == audits


async def test_assign_and_unassign_developer(
    catalog: Catalog, home: Home, db_sessions: async_sessionmaker[AsyncSession]
) -> None:
    panel = _system_panel(catalog, home)
    modal = DeveloperModal(panel, assign=True)
    assert modal.reason.required and modal.title == "指派 Developer"

    # 沒填原因 / ID 不對：不變更
    for user_id, reason in (("abc", "加入團隊"), ("8", "  ")):
        fill(modal, user_id=user_id, reason=reason)
        bad = FakeInteraction()
        await modal.on_submit(bad)  # type: ignore[arg-type]
        assert bad.response.sent and not bad.response.edited
    assert await home.access.developers() == []

    fill(modal, user_id="<@8>", reason=" 加入團隊 ")
    done = FakeInteraction()
    await modal.on_submit(done)  # type: ignore[arg-type]
    assert await home.access.developers() == [DEV] and done.response.edited == [panel]
    assert panel.lists and panel.lists.developers == [DEV] and "<@8> `8`" in _text(panel)

    # 已經是 Developer：不重複寫稽核
    for target, note in ((DEV, "已經是 Developer"), (OWNER, "已經是 Developer")):
        fill(modal, user_id=str(target), reason="再指派一次")
        again = FakeInteraction()
        await modal.on_submit(again)  # type: ignore[arg-type]
        assert note in again.response.sent[0][0]  # type: ignore[operator]

    cancel = DeveloperModal(panel, assign=False)
    assert cancel.title == "取消 Developer"
    fill(cancel, user_id="99", reason="離開")
    not_dev = FakeInteraction()
    await cancel.on_submit(not_dev)  # type: ignore[arg-type]
    assert "不是 Developer" in not_dev.response.sent[0][0]  # type: ignore[operator]
    fill(cancel, user_id="8", reason="離開團隊")
    await cancel.on_submit(FakeInteraction())  # type: ignore[arg-type]
    assert await home.access.developers() == []
    assert await _runtime_audit(db_sessions) == [
        (OWNER, "role.set", "user:8", None, "developer", "加入團隊"),
        (OWNER, "role.set", "user:8", "developer", "user", "離開團隊"),
    ]


async def test_block_needs_confirmation(
    catalog: Catalog, home: Home, db_sessions: async_sessionmaker[AsyncSession]
) -> None:
    await make_developer(home)
    panel = _access_panel(catalog, home, "developer")
    modal = BlockModal(panel, Target("user", 3))
    assert modal.reason.required and not modal.minutes.required
    fill(modal, reason="洗版", minutes="120")
    submit = FakeInteraction(user_id=DEV)
    await modal.on_submit(submit)  # type: ignore[arg-type]
    # 送出 Modal 只會跳確認，還沒封鎖
    confirm = submit.response.sent[0][1]
    assert isinstance(confirm, BlockConfirm) and await home.access.blocks() == []
    assert "冷卻 120 分鐘" in _text(confirm) and "<@3> `3`" in _text(confirm)

    cancel = FakeInteraction(user_id=DEV)
    await confirm._cancel(cancel)  # type: ignore[arg-type]
    assert await home.access.blocks() == []

    press = FakeInteraction(user_id=DEV)
    await confirm._confirm(press)  # type: ignore[arg-type]
    assert [(b.kind, b.target_id, b.reason, b.until) for b in await home.access.blocks()] == [
        ("user", 3, "洗版", NOW + timedelta(minutes=120))
    ]
    assert (await home.access.check(3, None, 1)).allowed is False
    assert press.response.edited and panel.origin.original == [panel]  # type: ignore[attr-defined]
    assert f"到 {NOW_TW} · 洗版" in _text(panel)
    assert (await _runtime_audit(db_sessions))[1:] == [  # 第一筆是指派 Developer
        (
            DEV,
            "blacklist.add",
            "user:3",
            None,
            {"reason": "洗版", "until": (NOW + timedelta(minutes=120)).isoformat()},
            "洗版",
        )
    ]
    # 確認訊息只有 Developer 能按
    assert not await confirm.interaction_check(FakeInteraction(user_id=99))  # type: ignore[arg-type]


async def test_permanent_block_of_guild_and_channel(catalog: Catalog, home: Home) -> None:
    panel = _access_panel(catalog, home)
    for target in (Target("guild", 100), Target("channel", 300)):
        modal = BlockModal(panel, target)
        fill(modal, reason="廣告", minutes="")
        submit = FakeInteraction()
        await modal.on_submit(submit)  # type: ignore[arg-type]
        confirm = submit.response.sent[0][1]
        assert "永久封鎖" in _text(confirm)
        await confirm._confirm(FakeInteraction())  # type: ignore[arg-type]
    blocks = await home.access.blocks()
    assert [(b.kind, b.target_id, b.until) for b in blocks] == [
        ("channel", 300, None),
        ("guild", 100, None),
    ]
    assert not (await home.access.check(5, 100, 1)).allowed
    assert not (await home.access.check(5, 1, 300)).allowed


async def test_block_rejects_bad_input(catalog: Catalog, home: Home) -> None:
    await make_developer(home)
    panel = _access_panel(catalog, home)
    cases = [
        (3, " ", "", "原因"),
        (3, "r", "0", "冷卻分鐘數"),
        (3, "r", "abc", "冷卻分鐘數"),
        (DEV, "r", "", "不能封鎖 Developer"),
        (OWNER, "r", "", "不能封鎖 Developer"),
    ]
    for user, reason, minutes, note in cases:
        modal = BlockModal(panel, Target("user", user))
        fill(modal, reason=reason, minutes=minutes)
        submit = FakeInteraction()
        await modal.on_submit(submit)  # type: ignore[arg-type]
        text = submit.response.sent[0][0]
        assert text and note in text and not isinstance(submit.response.sent[0][1], BlockConfirm)
    assert await home.access.blocks() == []
    # 伺服器 / 頻道 ID 不是使用者，不受「不能封鎖 Developer」影響
    modal = BlockModal(panel, Target("guild", DEV))
    fill(modal, reason="r", minutes="")
    submit = FakeInteraction()
    await modal.on_submit(submit)  # type: ignore[arg-type]
    assert isinstance(submit.response.sent[0][1], BlockConfirm)


async def test_unblock(
    catalog: Catalog, home: Home, db_sessions: async_sessionmaker[AsyncSession]
) -> None:
    await home.access.add_blacklist("user", 3, actor_id=OWNER, reason="洗版", until=None)
    panel = _access_panel(catalog, home)
    modal = UnblockModal(panel, Target("guild", 3))
    assert not modal.reason.required
    fill(modal, reason="")
    wrong = FakeInteraction()
    await modal.on_submit(wrong)  # type: ignore[arg-type]
    assert "不在目前的黑名單上" in wrong.response.sent[0][0]  # type: ignore[operator]
    assert len(await home.access.blocks()) == 1

    modal = UnblockModal(panel, Target("user", 3))
    fill(modal, reason="申訴成功")
    done = FakeInteraction(user_id=DEV)
    await modal.on_submit(done)  # type: ignore[arg-type]
    assert await home.access.blocks() == [] and done.response.edited == [panel]
    assert (await home.access.check(3, None, 1)).allowed
    assert await _runtime_audit(db_sessions) == [
        (OWNER, "blacklist.add", "user:3", None, {"reason": "洗版", "until": None}, "洗版"),
        (DEV, "blacklist.remove", "user:3", {"reason": "洗版", "until": None}, None, "申訴成功"),
    ]


async def _pick(panel: AdminPanel, kind: str, target: str) -> FakeInteraction:
    """和真的一樣：按「查看 / 設定一個對象」，選類型、填 ID、送出。"""
    click = FakeInteraction()
    await panel._pick_target(click)  # type: ignore[arg-type]
    [modal] = click.response.modals
    assert isinstance(modal, TargetModal)
    modal.kind._values = [kind]
    fill(modal, target_id=target)
    submit = FakeInteraction()
    await modal.on_submit(submit)  # type: ignore[arg-type]
    return submit


async def test_target_page_uses_one_id_for_every_action(
    catalog: Catalog, home: Home, quota_repo: QuotaRepo
) -> None:
    """#464：對象選一次，封鎖、內測、配額都套用到它，不用再填 ID。"""
    panel = _access_panel(catalog, home)
    panel.render()
    assert set(_buttons(panel)) == {
        "🔍 查看 / 設定一個對象…",
        "🔒 開啟內測模式",
        "🔄 重新整理",
    }
    for wrong in ("abc", "", "0"):
        bad = await _pick(panel, "user", wrong)
        assert "請填 ID" in bad.response.sent[0][0]  # type: ignore[operator]
        assert panel.target is None and bad.response.edited == []

    picked = await _pick(panel, "user", "<@3>")
    assert picked.response.edited == [panel] and panel.target == Target("user", 3)
    text = _text(panel)
    assert "### 使用者 <@3> `3`" in text and "- 封鎖：沒有" in text
    assert "- 內測名單：沒有" in text and "- 使用者每分鐘請求數：不限制 · 沿用全域" in text
    assert "解除封鎖…" not in _buttons(panel) and "➖ 移出內測名單…" not in _buttons(panel)

    # 三種操作的視窗都沒有 ID 欄位
    opened = []
    for press in (panel._block, panel._beta_add, panel._target_quota):
        click = FakeInteraction()
        await press(click)  # type: ignore[arg-type]
        opened += click.response.modals
    block, beta, quota = opened
    assert not any(hasattr(m, "target_id") or hasattr(m, "target") for m in opened)
    fill(block, reason="洗版", minutes="120")
    asked = FakeInteraction()
    await block.on_submit(asked)
    await asked.response.sent[0][1]._confirm(FakeInteraction())
    fill(beta, reason="朋友")
    await beta.on_submit(FakeInteraction())
    quota.choice._values = [RATE_KEYS["user"]]
    fill(quota, amount="9", reason="")
    await quota.on_submit(FakeInteraction())
    assert await quota_repo.overrides() == {("user", 3, RATE_KEYS["user"]): 9.0}
    text = _text(panel)
    assert f"- 封鎖：⏳ 冷卻到 {NOW_TW}\n  - 原因：洗版" in text
    assert "- 內測名單：✅ 在名單上\n  - 備註：朋友" in text
    assert "- 使用者每分鐘請求數：**9** · 自己的設定" in text
    assert {"解除封鎖…", "➖ 移出內測名單…"} <= set(_buttons(panel))
    assert "➕ 加入內測名單…" not in _buttons(panel)
    _snapshot(panel, "admin_target.json")

    # 回清單、從別頁切回來：不會留著上一個對象
    await panel._target_back(FakeInteraction())  # type: ignore[arg-type]
    assert panel.target is None and "內測使用者（1）" in _text(panel)
    await _pick(panel, "guild", "100")
    await panel._switch(FakeInteraction(values=["access"]))  # type: ignore[arg-type]
    assert panel.target is None


async def test_target_page_for_guild_and_channel(catalog: Catalog, home: Home) -> None:
    await home.quota.set("guild", 100, DAILY_BUDGET, 0, actor_id=OWNER, reason=None)
    await home.quota.set("global", 0, RATE_KEYS["guild"], 7, actor_id=OWNER, reason=None)
    panel = _access_panel(catalog, home)
    await _pick(panel, "guild", "100")
    text = _text(panel)
    assert "- 每日預算：**$0（停止服務）** · 自己的設定" in text
    assert "- 每月預算：不限（沒有設定）" in text
    assert "- 伺服器每分鐘請求數：7 · 沿用全域" in text
    # 頻道沒有內測名單
    await _pick(panel, "channel", "<#300>")
    assert "### 頻道 <#300> `300`" in _text(panel) and "內測名單：" not in _text(panel)
    assert not any("內測" in label for label in _buttons(panel))


async def test_target_page_within_limits(catalog: Catalog, home: Home) -> None:
    big, long = 2**62, "字" * 200
    until = NOW + timedelta(hours=2)
    for kind in BLOCK_KINDS:
        panel = _access_panel(catalog, home)
        panel.lists = AccessLists([], [Block(kind, big, long, until)], [Beta(kind, big, long)])
        panel.target, panel.quota_note = Target(kind, big), "✅ " + long
        panel.render()
        assert within_limits(panel), kind
    assert len(TargetModal(panel).children) <= 5


# ── 🔑 存取：內測模式與內測名單（#132）──


def test_access_text_beta() -> None:
    lists = AccessLists(
        [],
        [],
        [
            Beta("user", 5, "朋友\n第一批" + "字" * 40),
            Beta("guild", 100, None),
            Beta("user", 6, None),
        ],
    )
    text = access_text(lists)
    assert "### 🔒 內測模式：關閉" in text and "名單是空的" not in text
    assert "### 🧪 內測使用者（2）\n- <@5> `5` · 朋友 第一批字" in text
    assert "…\n- <@6> `6`\n" in text
    assert "### 🧪 內測伺服器（1）\n- `100`\n" in text

    # 開著卻沒有名單：沒有一般使用者能用，要提醒
    empty = access_text(AccessLists([], [], [], beta_mode=True))
    assert "內測模式：**開啟中**" in empty and "名單是空的，現在沒有一般使用者能用" in empty
    assert "名單是空的" not in access_text(AccessLists([], [], [Beta("user", 5, None)], True))

    many = AccessLists([], [], [Beta("guild", 100 + i, "r") for i in range(30)])
    assert access_text(many).count("還有 22 筆沒有列出") == 1


@pytest.mark.parametrize("user", [OWNER, DEV])
async def test_beta_mode_toggle(
    catalog: Catalog, home: Home, db_sessions: async_sessionmaker[AsyncSession], user: int
) -> None:
    await make_developer(home)
    panel = _access_panel(catalog, home)
    panel.render()
    assert not _buttons(panel)["🔒 開啟內測模式"].disabled
    # 不是二次確認：按一下就寫入，首頁的狀態也一起更新
    on = FakeInteraction(user_id=user)
    await panel._beta_mode(on)  # type: ignore[arg-type]
    assert (await home.access.modes())[BETA_MODE] and on.response.edited == [panel]
    assert panel.status.modes[BETA_MODE] and panel.lists and panel.lists.beta_mode
    assert "內測模式：**開啟中**" in _text(panel) and "🔒 關閉內測模式" in _buttons(panel)
    # 開著而且名單是空的：一般使用者進不來，Developer 不受限
    assert not (await home.access.check(3, None, 1)).allowed
    assert (await home.access.check(DEV, None, 1)).allowed

    await panel._beta_mode(FakeInteraction(user_id=user))  # type: ignore[arg-type]
    assert not (await home.access.modes())[BETA_MODE] and not panel.status.modes[BETA_MODE]
    assert await _runtime_audit(db_sessions) == [
        (OWNER, "role.set", f"user:{DEV}", None, "developer", None),
        (user, "runtime.set", "runtime:beta_mode", None, True, None),
        (user, "runtime.set", "runtime:beta_mode", True, False, None),
    ]


async def test_beta_buttons_are_staff_only(catalog: Catalog, home: Home) -> None:
    # 面板被別人拿到、或 Developer 被取消之後：每一次互動都重新查角色，伺服器端拒絕
    panel, target = _access_panel(catalog, home), Target("user", 5)
    for user in (3, DEV):  # 一般使用者、已經不是 Developer 的人
        stranger = FakeInteraction(user_id=user)
        assert not await panel.interaction_check(stranger)  # type: ignore[arg-type]
        assert stranger.response.sent == [(DENIED, None)]
        for modal in (BetaAddModal(panel, target), BetaRemoveModal(panel, target)):
            assert not await modal.interaction_check(FakeInteraction(user_id=user))  # type: ignore[arg-type]
    await make_developer(home)
    assert await BetaAddModal(panel, target).interaction_check(FakeInteraction(user_id=DEV))  # type: ignore[arg-type]
    assert await BetaRemoveModal(panel, target).interaction_check(FakeInteraction(user_id=DEV))  # type: ignore[arg-type]


async def test_add_beta(
    catalog: Catalog, home: Home, db_sessions: async_sessionmaker[AsyncSession]
) -> None:
    panel = _access_panel(catalog, home, "developer")
    modal = BetaAddModal(panel, Target("user", 5))
    assert modal.reason.required

    # 沒填原因：不變更
    fill(modal, reason="  ")
    bad = FakeInteraction(user_id=DEV)
    await modal.on_submit(bad)  # type: ignore[arg-type]
    assert bad.response.sent and not bad.response.edited
    assert await home.access.beta_list() == []

    fill(modal, reason=" 第一批朋友 ")
    done = FakeInteraction(user_id=DEV)
    await modal.on_submit(done)  # type: ignore[arg-type]
    assert done.response.edited == [panel]
    assert panel.lists and panel.lists.beta == [Beta("user", 5, "第一批朋友")]
    assert "內測使用者（1）\n- <@5> `5` · 第一批朋友" in _text(panel)

    guild = BetaAddModal(panel, Target("guild", 100))
    fill(guild, reason="測試伺服器")
    await guild.on_submit(FakeInteraction(user_id=DEV))  # type: ignore[arg-type]
    assert [(e.kind, e.target_id) for e in await home.access.beta_list()] == [
        ("guild", 100),
        ("user", 5),
    ]

    # 已經在名單上：只回訊息，不寫稽核、不改原本的備註
    fill(modal, reason="再加一次")
    again = FakeInteraction(user_id=DEV)
    await modal.on_submit(again)  # type: ignore[arg-type]
    assert "已經在內測名單上" in again.response.sent[0][0]  # type: ignore[operator]
    assert not again.response.edited
    assert (await home.access.beta_list())[1].note == "第一批朋友"
    assert await _runtime_audit(db_sessions) == [
        (DEV, "beta.add", "user:5", None, True, "第一批朋友"),
        (DEV, "beta.add", "guild:100", None, True, "測試伺服器"),
    ]

    # 內測模式開著時，名單上的人（或名單上伺服器裡的人）能用，其他人不行
    await home.access.set_runtime(BETA_MODE, True, actor_id=OWNER, reason=None)
    assert (await home.access.check(5, None, 1)).allowed
    assert (await home.access.check(6, 100, 1)).allowed
    assert not (await home.access.check(6, 200, 1)).allowed


async def test_remove_beta(
    catalog: Catalog, home: Home, db_sessions: async_sessionmaker[AsyncSession]
) -> None:
    await home.access.add_beta("user", 5, actor_id=OWNER, note="朋友")
    await home.access.set_runtime(BETA_MODE, True, actor_id=OWNER, reason=None)
    panel = _access_panel(catalog, home)

    # 不在名單上（類型不同也算）：只回訊息，不寫稽核
    modal = BetaRemoveModal(panel, Target("guild", 5))
    assert not modal.reason.required
    fill(modal, reason="")
    wrong = FakeInteraction()
    await modal.on_submit(wrong)  # type: ignore[arg-type]
    assert "不在內測名單上" in wrong.response.sent[0][0]  # type: ignore[operator]
    assert len(await home.access.beta_list()) == 1

    modal = BetaRemoveModal(panel, Target("user", 5))
    fill(modal, reason="內測結束")
    done = FakeInteraction(user_id=DEV)
    await modal.on_submit(done)  # type: ignore[arg-type]
    assert await home.access.beta_list() == [] and done.response.edited == [panel]
    assert not (await home.access.check(5, None, 1)).allowed
    assert await _runtime_audit(db_sessions) == [
        (OWNER, "beta.add", "user:5", None, True, "朋友"),
        (OWNER, "runtime.set", "runtime:beta_mode", None, True, None),
        (DEV, "beta.remove", "user:5", True, None, "內測結束"),
    ]


# ── 🧩 模型能力編輯（#132）──


@pytest.mark.parametrize(
    ("capabilities", "expected"),
    [
        ({}, ""),
        ({"reasoning": "none", "vision": False}, ""),
        ({"reasoning": "toggle"}, "💭 可切換"),
        ({"reasoning": "always", "vision": True}, "💭 一律思考 · 👁 看圖"),
        ({"vision": True}, "👁 看圖"),
    ],
)
def test_capability_summary(capabilities: dict[str, Any], expected: str) -> None:
    assert capability_summary(capabilities) == expected


async def _edit_capability(
    panel: AdminPanel,
    provider: ProviderRecord,
    model_id: int,
    key: str,
    value: str,
    user: int = OWNER,
) -> ManageView:
    """走完整條路：✏️ 管理模型 → 選供應商 → 選模型 → 改一項。"""
    start = FakeInteraction(user_id=user)
    await panel._manage(start)  # type: ignore[arg-type]
    pick = start.response.sent[0][1]
    assert isinstance(pick, ProviderPick)
    chose = FakeInteraction(user_id=user, values=[str(provider.id)])
    await pick._picked(chose)  # type: ignore[arg-type]
    view = chose.response.edited[0]
    assert isinstance(view, ManageView)
    await view._picked(FakeInteraction(user_id=user, values=[str(model_id)]))  # type: ignore[arg-type]
    select = f"admin:capability_{key}"
    callback = next(
        i.callback for i in view.walk_children() if getattr(i, "custom_id", None) == select
    )
    await callback(FakeInteraction(user_id=user, values=[value]))  # type: ignore[arg-type, call-arg]
    return view


async def test_edit_capabilities_saves_audits_and_reloads(
    catalog: Catalog, home: Home, db_sessions: async_sessionmaker[AsyncSession]
) -> None:
    panel = AdminPanel(catalog, no_discover, "developer", home, IDLE)
    panel.origin = FakeInteraction()  # type: ignore[assignment]
    provider, model = catalog.providers()[0], catalog.models()[0]
    assert "· 💭" not in page_text(catalog)

    with capture_logs() as logs:
        view = await _edit_capability(panel, provider, model.id, "reasoning", "toggle")
    # 不用重啟：目錄裡的模型已經是新的能力，面板文字也跟著變
    assert catalog.model(model.id).capabilities == {"reasoning": "toggle"}  # type: ignore[union-attr]
    assert "DeepSeek `deepseek-chat` · chat · $0.3 / $1.2 · 💭 可切換" in page_text(catalog)
    assert "💭 可切換" in _text(view) and within_limits(view)
    assert panel.origin.original == [panel]  # type: ignore[union-attr]
    assert logs[-1] == {
        "event": "admin_change",
        "log_level": "info",
        "user_id": OWNER,
        "action": "model_capability",
        "model": "deepseek-chat",
        "capability": "reasoning",
        "old": "none",
        "new": "toggle",
    }

    await _edit_capability(panel, provider, model.id, "vision", "True")
    assert catalog.model(model.id).capabilities == {"reasoning": "toggle", "vision": True}  # type: ignore[union-attr]
    assert "💭 可切換 · 👁 看圖" in page_text(catalog)

    assert await _runtime_audit(db_sessions) == [
        (
            OWNER,
            "model.capability",
            "model:deepseek/deepseek-chat:reasoning",
            "none",
            "toggle",
            None,
        ),
        (OWNER, "model.capability", "model:deepseek/deepseek-chat:vision", False, True, None),
    ]


async def test_unchanged_capability_is_not_audited(
    catalog: Catalog, home: Home, db_sessions: async_sessionmaker[AsyncSession]
) -> None:
    panel = AdminPanel(catalog, no_discover, "developer", home, IDLE)
    provider, model = catalog.providers()[0], catalog.models()[0]
    with capture_logs() as logs:
        # 沒寫過的能力選回預設值：沒有變更，不寫稽核、不寫日誌，DB 也不留空值
        await _edit_capability(panel, provider, model.id, "reasoning", "none")
        await _edit_capability(panel, provider, model.id, "vision", "False")
    assert not [entry for entry in logs if entry["event"] == "admin_change"]
    assert await _runtime_audit(db_sessions) == []
    assert catalog.model(model.id).capabilities == {}  # type: ignore[union-attr]

    await _edit_capability(panel, provider, model.id, "vision", "True")
    await _edit_capability(panel, provider, model.id, "vision", "True")
    assert len(await _runtime_audit(db_sessions)) == 1
    # 改回關閉：是一次真的變更
    await _edit_capability(panel, provider, model.id, "vision", "False")
    assert (await _runtime_audit(db_sessions))[-1][3:5] == (True, False)


async def test_developer_can_edit_capabilities(catalog: Catalog, home: Home) -> None:
    await make_developer(home)
    panel = AdminPanel(catalog, no_discover, "developer", home, IDLE)
    provider, model = catalog.providers()[0], catalog.models()[0]
    await _edit_capability(panel, provider, model.id, "reasoning", "always", user=DEV)
    assert catalog.model(model.id).capabilities == {"reasoning": "always"}  # type: ignore[union-attr]


async def test_capability_view_is_staff_only(catalog: Catalog, home: Home) -> None:
    panel = AdminPanel(catalog, no_discover, "developer", home, IDLE)
    provider = catalog.providers()[0]
    for view in (
        ManageView(panel, provider.id),
        ProviderPick(panel, [provider], purpose="manage"),
    ):
        denied = FakeInteraction(user_id=99)
        assert not await view.interaction_check(denied)  # type: ignore[arg-type]
        assert denied.response.sent == [(DENIED, None)]
    # 被取消 Developer 之後，已經開著的編輯視窗立刻失效
    await make_developer(home)
    view = ManageView(panel, provider.id)
    assert await view.interaction_check(FakeInteraction(user_id=DEV))  # type: ignore[arg-type]
    await home.access.set_role(DEV, Role.USER, actor_id=OWNER, reason=None)
    assert not await view.interaction_check(FakeInteraction(user_id=DEV))  # type: ignore[arg-type]


async def test_moderation_model_has_no_capabilities_but_can_be_managed(
    catalog: Catalog, home: Home
) -> None:
    (guard,) = await _guarded(catalog, "guard")
    panel = AdminPanel(catalog, no_discover, "developer", home, IDLE)
    view = ManageView(panel, catalog.model(guard).provider_id, guard)  # type: ignore[union-attr]
    labels = set(_buttons(view))
    assert {"✏️ 名稱與價格…", "⚫ 停用", "🗑️ 刪除…"} <= labels and "💳 倍率與等級…" not in labels
    selects = [c for c in view.walk_children() if isinstance(c, discord.ui.Select)]
    assert [s.custom_id for s in selects] == ["admin:manage_model"]


async def test_rename_and_reprice_model(
    catalog: Catalog, home: Home, db_sessions: async_sessionmaker[AsyncSession]
) -> None:
    """#652：改名稱與價格不用重啟；角色與使用者選過的模型不受影響。"""
    panel = AdminPanel(catalog, no_discover, "developer", home, IDLE)
    model = catalog.models()[0]
    await catalog.set_user_pref(7, model.id)
    view = ManageView(panel, model.provider_id, model.id)

    async def submit(name: str, prices: str) -> FakeInteraction:
        click = FakeInteraction()
        await view._edit(click)  # type: ignore[arg-type]
        [modal] = click.response.modals
        assert isinstance(modal, EditModelModal)
        fill(modal, display_name=name, prices=prices)
        done = FakeInteraction()
        await modal.on_submit(done)  # type: ignore[arg-type]
        return done

    opened = FakeInteraction()
    await view._edit(opened)  # type: ignore[arg-type]
    assert opened.response.modals[0].display_name.default == "DeepSeek"
    assert opened.response.modals[0].prices.default == "0.3 / 1.2 / 0"

    await submit(" 快速版 ", "0.5 / 2 / 0.01")
    renamed = catalog.model(model.id)
    assert renamed is not None and catalog.label(renamed) == "deepseek/快速版"
    assert (renamed.price_in, renamed.price_out, renamed.price_cache_hit) == (0.5, 2, 0.01)
    assert "**快速版** `deepseek-chat`" in _text(view) and "0.5 / 2 / 0.01" in _text(view)
    assert catalog.role("default") == (renamed,) and await catalog.user_pref(7) == model.id

    await submit("快速版", "0.5 / 2 / 0.01")  # 沒有變更：不寫稽核
    for name, prices in (("  ", ""), ("快速版", "abc")):
        assert (await submit(name, prices)).response.sent
    old = {"display_name": "DeepSeek", "price_in": 0.3, "price_out": 1.2, "price_cache_hit": 0}
    new = {"display_name": "快速版", "price_in": 0.5, "price_out": 2, "price_cache_hit": 0.01}
    assert await _runtime_audit(db_sessions) == [
        (OWNER, "model.edit", "model:deepseek/deepseek-chat", old, new, None)
    ]


async def test_delete_model(
    catalog: Catalog, home: Home, db_sessions: async_sessionmaker[AsyncSession]
) -> None:
    """#652：確認後才刪除；選了它的使用者改回預設；別的視窗還開著時說明已經刪除。"""
    [extra] = await add_many(catalog, 1)
    await catalog.set_user_pref(7, extra)
    assistants = AssistantRepo(db_sessions)
    draft = AssistantDraft("老師", "🎓", "有耐心", extra)
    assert await assistants.save(7, None, draft, limit=10, now=datetime.now(UTC)) == "saved"
    panel = AdminPanel(catalog, no_discover, "developer", home, IDLE)
    provider = catalog.providers()[0].id
    view, stale = ManageView(panel, provider, extra), ManageView(panel, provider, extra)
    before = len(await _runtime_audit(db_sessions))

    await view._ask_delete(FakeInteraction())  # type: ignore[arg-type]
    assert "確定要刪除" in _text(view) and catalog.model(extra) is not None
    assert within_limits(view)
    await view._show(FakeInteraction())  # type: ignore[arg-type]  # 取消
    assert "確定要刪除" not in _text(view)

    await view._ask_delete(FakeInteraction())  # type: ignore[arg-type]
    await view._delete(FakeInteraction())  # type: ignore[arg-type]
    assert catalog.model(extra) is None and await catalog.user_pref(7) is None
    assert (await assistants.owned(7))[0].model_id is None  # 自訂助理也改回平常的模型（#724）
    assert "已刪除 **M0**" in _text(view)
    [row] = (await _runtime_audit(db_sessions))[before:]
    assert row[:3] == (OWNER, "model.delete", "model:deepseek/m0") and row[4] is None
    assert row[3]["display_name"] == "M0" and row[3]["kind"] == "chat"

    await stale._delete(FakeInteraction())  # type: ignore[arg-type]
    assert "已經被刪除" in _text(stale)
    roles = RolesView(panel)
    await roles._primary("default", FakeInteraction(values=[str(extra)]))  # type: ignore[arg-type]
    assert ids(catalog, "default") == ["deepseek-chat"]


async def test_model_in_a_role_cannot_be_deleted(catalog: Catalog, home: Home) -> None:
    [backup] = await add_many(catalog, 1)
    first = catalog.role_ids("default")[0]
    await catalog.set_role("default", [first, backup], actor_id=OWNER)
    panel = AdminPanel(catalog, no_discover, "developer", home, IDLE)
    for model_id in (first, backup):  # 主要與備援都不行
        view = ManageView(panel, catalog.providers()[0].id, model_id)
        await view._delete(FakeInteraction())  # type: ignore[arg-type]
        assert catalog.model(model_id) is not None
        assert "沒有刪除" in _text(view) and "聊天" in _text(view)


async def test_models_page_worst_case_within_limits(catalog: Catalog, home: Home) -> None:
    # 很多模型、名稱很長、每個都有能力：頁面文字被截斷在上限內，元件數也在上限內
    provider = catalog.providers()[0]
    for i in range(60):
        model_id = await catalog.add_model(
            provider.id,
            NewModel(f"model-{i}-" + "x" * 150, "模" * 100 + str(i), "chat", 1.5, 2.5),
            actor_id=OWNER,
        )
        await catalog.set_capability(model_id, "reasoning", "always", actor_id=OWNER)
        await catalog.set_capability(model_id, "vision", True, actor_id=OWNER)
    panel = AdminPanel(catalog, no_discover, "developer", home, IDLE)
    panel.page = ADMIN.page("models", "developer")  # type: ignore[assignment]
    panel.render()
    assert len(page_text(catalog)) <= 3500 and within_limits(panel)

    # 管理視窗：模型多於選單上限時分頁
    view = ManageView(panel, provider.id, model_id)
    assert within_limits(view)
    select = next(c for c in view.walk_children() if isinstance(c, discord.ui.Select))
    assert len(select.options) == 25 and all(
        len(o.description or "") <= 100 for o in select.options
    )
    assert f'"value": "{model_id}"' not in json.dumps(view.to_components())  # type: ignore[no-untyped-call]
    # 選中的模型不在前 25 個裡時，下面兩個選單照樣顯示它的能力
    assert "💭 一律思考 · 👁 看圖" in _text(view)
    for _ in range(2):
        await view._turn(1, FakeInteraction())  # type: ignore[arg-type]
    assert f'"value": "{model_id}"' in json.dumps(view.to_components())  # type: ignore[no-untyped-call]
    assert within_limits(view)


def test_manage_view_snapshot(catalog: Catalog, home: Home) -> None:
    panel = AdminPanel(catalog, no_discover, "developer", home, IDLE)
    view = ManageView(panel, catalog.providers()[0].id, catalog.models()[0].id)
    _snapshot(view, "admin_manage_model.json")


# ── 🧰 功能與工具：功能旗標（#132）──


async def _flags_panel(
    catalog: Catalog, home: Home, role: Any = "developer", layer: str = "global"
) -> AdminPanel:
    """切到功能與工具頁的面板（和真的一樣走 `_switch`，讀伺服器與旗標）。"""
    panel = AdminPanel(catalog, no_discover, role, home, IDLE)
    panel.origin = FakeInteraction()  # type: ignore[assignment]
    await panel._switch(FakeInteraction(values=["controls"]))  # type: ignore[arg-type]
    if layer != "global":
        await panel._flag_layer(FakeInteraction(values=[layer]))  # type: ignore[arg-type]
    return panel


async def _pick_feature(panel: AdminPanel, key: str) -> None:
    await panel._flag_feature(FakeInteraction(values=[key]))  # type: ignore[arg-type]


async def _flag_audit(db: async_sessionmaker[AsyncSession]) -> list[Any]:
    return [r for r in await _runtime_audit(db) if r[1] == "flag.set"]


def _row(panel: AdminPanel, key: str) -> str:
    return next(line for line in _text(panel).splitlines() if f"{key}" in line)


@pytest.mark.parametrize("page", ["controls", "plans"])
def test_controls_and_plans_visible_to_staff_only(page: str) -> None:
    assert ADMIN.page(page, "developer")
    assert ADMIN.page(page, "guild_admin") is None and ADMIN.page(page, "user") is None


async def test_switch_to_controls_shows_effective_state(catalog: Catalog, home: Home) -> None:
    await home.flags.set("guild", GUILD, "tools.web_search", False, actor_id=OWNER, reason=None)
    panel = AdminPanel(catalog, no_discover, "developer", home, IDLE)
    assert panel.flag_rows == []
    switch = FakeInteraction(values=["controls"])
    await panel._switch(switch)  # type: ignore[arg-type]
    assert panel.page.key == "controls" and switch.response.edited == [panel]
    # 全域層：伺服器關的不算；預設關的 create_file 顯示被全域關掉
    text = _text(panel)
    assert "正在設定：**全域**" in text
    assert "🔎 網路搜尋 · 🟢 開 · 這層：沿用預設" in text
    assert "📄 產生檔案 · ⛔ 關（全域） · 這層：沿用預設" in text
    assert "🧠 記憶工具 · 🟢 開" in text  # 記憶工具另加一類
    _snapshot(panel, "admin_controls.json")

    # 伺服器層：看得到是這個伺服器關掉的
    await panel._flag_layer(FakeInteraction(values=["guild"]))  # type: ignore[arg-type]
    text = _text(panel)
    assert f"正在設定：**這個伺服器**（`{GUILD}`）" in text
    assert "🔎 網路搜尋 · ⛔ 關（這個伺服器） · 這層：關" in text
    assert "📄 產生檔案 · ⛔ 關（全域） · 這層：沿用上層" in text


async def test_guild_toggle_writes_with_audit(
    catalog: Catalog, home: Home, db_sessions: async_sessionmaker[AsyncSession]
) -> None:
    panel = await _flags_panel(catalog, home, layer="guild")
    await _pick_feature(panel, "search")
    off = FakeInteraction()
    with capture_logs() as logs:
        await panel._flag_set(False, off)  # type: ignore[arg-type]
    assert not await home.flags.enabled(
        "tools.web_search", guild_id=GUILD, channel_id=None, user_id=None
    )
    assert await home.flags.enabled("tools.web_search", guild_id=99, channel_id=None, user_id=None)
    assert off.response.edited == [panel]  # 沒有二次確認、沒有 Modal：直接套用
    assert "✅ 🔎 網路搜尋：這個伺服器設成「關」。" in _text(panel)
    assert "🔎 網路搜尋 · ⛔ 關（這個伺服器）" in _text(panel)
    assert [(a, t) for _, a, t, *_ in await _flag_audit(db_sessions)] == [
        ("flag.set", f"guild:{GUILD}:tools.web_search")
    ]
    assert logs[-1]["action"] == "flag_set" and logs[-1]["changed"] is True

    # 沿用上層 = 刪掉設定
    await panel._flag_set(None, FakeInteraction())  # type: ignore[arg-type]
    assert await home.flags.enabled(
        "tools.web_search", guild_id=GUILD, channel_id=None, user_id=None
    )
    assert "沿用上層」" in _text(panel)
    rows = await _flag_audit(db_sessions)
    assert [r[0] for r in rows] == [OWNER, OWNER] and rows[1][4] is None

    # 已經是這個狀態：不寫稽核，只說明
    await panel._flag_set(None, FakeInteraction())  # type: ignore[arg-type]
    assert "本來就是「沿用上層」，沒有變更" in _text(panel)
    assert len(await _flag_audit(db_sessions)) == 2


async def test_audit_content_of_flag_set(
    catalog: Catalog, home: Home, db_sessions: async_sessionmaker[AsyncSession]
) -> None:
    panel = await _flags_panel(catalog, home, layer="guild")
    await _pick_feature(panel, "search")
    await panel._flag_set(False, FakeInteraction(user_id=OWNER))  # type: ignore[arg-type]
    assert await _flag_audit(db_sessions) == [
        (OWNER, "flag.set", f"guild:{GUILD}:tools.web_search", None, False, None)
    ]


async def test_category_writes_every_tool_flag(
    catalog: Catalog, home: Home, db_sessions: async_sessionmaker[AsyncSession]
) -> None:
    # 記憶工具與生圖類別各有多個旗標：全部一起設
    panel = await _flags_panel(catalog, home, layer="guild")
    for key in ("memory", "image"):
        await _pick_feature(panel, key)
        await panel._flag_set(False, FakeInteraction())  # type: ignore[arg-type]
    closed = {
        t.split(":", 2)[2]
        for _, _, t, *_ in await _flag_audit(db_sessions)
        if t.startswith(f"guild:{GUILD}:")
    }
    assert closed == {
        "tools.remember",
        "tools.recall",
        "tools.forget",
        "tools.image_gen",
        "tools.image_edit",
    }


async def test_lower_layer_has_no_on_button_and_cannot_open(catalog: Catalog, home: Home) -> None:
    panel = await _flags_panel(catalog, home, layer="guild")
    assert set(_buttons(panel)) == {
        "⛔ 關",
        "↩️ 沿用上層",
        "📝 附原因…",
        "🔄 重新整理",
        "🛡️ 要核准的工具…",
        "📰 來源順序…",
    }
    # 上層（全域預設）關掉的功能，伺服器層沿用上層仍然是關
    assert "📄 產生檔案 · ⛔ 關（全域）" in _text(panel)
    glob = await _flags_panel(catalog, home)
    assert set(_buttons(glob)) == {
        "✅ 開",
        "⛔ 關",
        "↩️ 沿用預設",
        "📝 附原因…",
        "🔄 重新整理",
        "🛡️ 要核准的工具…",
        "📰 來源順序…",
    }


async def test_global_open_overrides_default(
    catalog: Catalog, home: Home, db_sessions: async_sessionmaker[AsyncSession]
) -> None:
    panel = await _flags_panel(catalog, home)
    await _pick_feature(panel, "files")
    assert not await home.flags.enabled(
        "tools.create_file", guild_id=None, channel_id=None, user_id=None
    )
    on = FakeInteraction()
    await panel._flag_set(True, on)  # type: ignore[arg-type]
    assert on.response.sent == [] and on.response.edited == [panel]  # 開不用確認
    assert await home.flags.enabled(
        "tools.create_file", guild_id=None, channel_id=None, user_id=None
    )
    assert "📄 產生檔案 · 🟢 開 · 這層：開（覆蓋預設）" in _text(panel)
    assert [r[2:5] for r in await _flag_audit(db_sessions)] == [
        ("global:0:tools.create_file", None, True)
    ]
    # 沿用預設：回到預設的關
    await panel._flag_set(None, FakeInteraction())  # type: ignore[arg-type]
    assert not await home.flags.enabled(
        "tools.create_file", guild_id=None, channel_id=None, user_id=None
    )


async def test_global_close_needs_confirmation(
    catalog: Catalog, home: Home, db_sessions: async_sessionmaker[AsyncSession]
) -> None:
    panel = await _flags_panel(catalog, home)
    await _pick_feature(panel, "image")
    click = FakeInteraction()
    await panel._flag_set(False, click)  # type: ignore[arg-type]
    confirm = click.response.sent[0][1]
    assert isinstance(confirm, FlagConfirm) and click.response.sent_kwargs[0]["ephemeral"]
    assert "全域關閉「🎨 生圖與修圖」" in _text(confirm)
    assert within_limits(confirm)
    _snapshot(confirm, "admin_flag_confirm.json")
    # 還沒確認：什麼都沒寫
    assert await _flag_audit(db_sessions) == []
    assert await home.flags.enabled("tools.image_gen", guild_id=None, channel_id=None, user_id=None)

    cancel = FakeInteraction()
    await confirm._cancel(cancel)  # type: ignore[arg-type]
    assert "沒有變更" in _text(cancel.response.edited[0])
    assert await _flag_audit(db_sessions) == []

    done = FakeInteraction()
    await confirm._confirm(done)  # type: ignore[arg-type]
    assert "已全域關閉 🎨 生圖與修圖" in _text(done.response.edited[0])
    for key in ("tools.image_gen", "tools.image_edit"):
        assert not await home.flags.enabled(key, guild_id=GUILD, channel_id=None, user_id=None)
    assert [r[2] for r in await _flag_audit(db_sessions)] == [
        "global:0:tools.image_gen",
        "global:0:tools.image_edit",
    ]
    assert "🎨 生圖與修圖 · ⛔ 關（全域）" in _text(panel)
    assert panel.origin.original  # type: ignore[attr-defined]  # 確認後主面板也更新


async def test_non_global_close_is_applied_directly(
    catalog: Catalog, home: Home, db_sessions: async_sessionmaker[AsyncSession]
) -> None:
    panel = await _flags_panel(catalog, home, layer="channel")
    await panel._flag_channel(FakeInteraction(values=[str(CHANNEL)]))  # type: ignore[arg-type]
    await _pick_feature(panel, "links")
    click = FakeInteraction()
    await panel._flag_set(False, click)  # type: ignore[arg-type]
    assert click.response.sent == [] and click.response.edited == [panel]
    assert not await home.flags.enabled(
        "tools.fetch_url", guild_id=GUILD, channel_id=CHANNEL, user_id=None
    )
    assert await home.flags.enabled("tools.fetch_url", guild_id=GUILD, channel_id=89, user_id=None)
    assert [r[2] for r in await _flag_audit(db_sessions)] == [f"channel:{CHANNEL}:tools.fetch_url"]


async def test_channel_layer_needs_a_channel(
    catalog: Catalog, home: Home, db_sessions: async_sessionmaker[AsyncSession]
) -> None:
    panel = await _flags_panel(catalog, home, layer="channel")
    assert "還沒選頻道" in _text(panel)
    buttons = _buttons(panel)
    assert buttons["⛔ 關"].disabled and buttons["↩️ 沿用上層"].disabled
    assert not buttons["🔄 重新整理"].disabled
    # 按鈕停用只是外觀：伺服器端也要擋
    click = FakeInteraction()
    await panel._flag_set(False, click)  # type: ignore[arg-type]
    assert click.response.sent == [(FLAG_NO_TARGET, None)]
    modal_click = FakeInteraction()
    await panel._flag_reason(modal_click)  # type: ignore[arg-type]
    assert modal_click.response.sent == [(FLAG_NO_TARGET, None)] and not modal_click.response.modals
    assert await _flag_audit(db_sessions) == []

    # 選了頻道：顯示頻道在這個地方的實際狀態（伺服器關掉的，頻道沿用也是關）
    await home.flags.set("guild", GUILD, "tools.web_search", False, actor_id=OWNER, reason=None)
    await panel._flag_channel(FakeInteraction(values=[str(CHANNEL)]))  # type: ignore[arg-type]
    text = _text(panel)
    assert f"<#{CHANNEL}> `{CHANNEL}`" in text
    assert "🔎 網路搜尋 · ⛔ 關（這個伺服器） · 這層：沿用上層" in text
    select = next(c for c in panel.walk_children() if isinstance(c, discord.ui.ChannelSelect))
    assert [d.id for d in select.default_values] == [CHANNEL]
    _snapshot(panel, "admin_controls_channel.json")


async def test_partial_close_is_shown(catalog: Catalog, home: Home) -> None:
    await home.flags.set("global", 0, "tools.image_gen", False, actor_id=OWNER, reason=None)
    panel = await _flags_panel(catalog, home)
    line = _row(panel, "生圖與修圖")
    assert "🟡 部分關閉" in line and "各工具設定不同" in line


async def test_reason_modal_is_optional(
    catalog: Catalog, home: Home, db_sessions: async_sessionmaker[AsyncSession]
) -> None:
    panel = await _flags_panel(catalog, home, layer="guild")
    await _pick_feature(panel, "weather")
    click = FakeInteraction()
    await panel._flag_reason(click)  # type: ignore[arg-type]
    modal = click.response.modals[0]
    assert isinstance(modal, FlagReasonModal)
    assert [o.value for o in modal.value.options] == ["off", "inherit"]
    assert modal.reason.required is False

    # 不填原因
    modal.value._values = ["off"]
    fill(modal, reason="  ")
    submit = FakeInteraction()
    await modal.on_submit(submit)  # type: ignore[arg-type]
    assert submit.response.edited == [panel]
    # 填原因
    await panel._flag_set(None, FakeInteraction())  # type: ignore[arg-type]
    modal.value._values = ["off"]
    fill(modal, reason=" 伺服器要求 ")
    await modal.on_submit(FakeInteraction())  # type: ignore[arg-type]
    reasons = [r[5] for r in await _flag_audit(db_sessions) if r[2].endswith("cwa_forecast")]
    assert reasons == [None, None, "伺服器要求"]  # 關（無原因）、沿用（無原因）、關（有原因）

    # 沒選要設成什麼：不寫
    modal.value._values = []
    bad = FakeInteraction()
    await modal.on_submit(bad)  # type: ignore[arg-type]
    assert bad.response.sent == [("請選要設成什麼。", None)]


async def test_global_close_with_reason_goes_through_confirmation(
    catalog: Catalog, home: Home, db_sessions: async_sessionmaker[AsyncSession]
) -> None:
    panel = await _flags_panel(catalog, home)
    await _pick_feature(panel, "search")
    modal = FlagReasonModal(panel)
    assert [o.value for o in modal.value.options] == ["on", "off", "inherit"]
    modal.value._values = ["off"]
    fill(modal, reason="供應商出問題")
    submit = FakeInteraction()
    await modal.on_submit(submit)  # type: ignore[arg-type]
    confirm = submit.response.sent[0][1]
    assert isinstance(confirm, FlagConfirm) and "供應商出問題" in _text(confirm)
    assert await _flag_audit(db_sessions) == []
    await confirm._confirm(FakeInteraction())  # type: ignore[arg-type]
    assert await _flag_audit(db_sessions) == [
        (OWNER, "flag.set", "global:0:tools.web_search", None, False, "供應商出問題")
    ]


async def test_flag_actions_are_staff_only(catalog: Catalog, home: Home) -> None:
    panel = await _flags_panel(catalog, home)
    pending = PendingFlag(panel.flag_feature, "global", 0, False, None)
    views = [panel, FlagConfirm(panel, pending), FlagReasonModal(panel)]
    for view in views:
        stranger = FakeInteraction(user_id=99)
        assert not await view.interaction_check(stranger)  # type: ignore[arg-type]
        assert stranger.response.sent == [(DENIED, None)]
        assert await view.interaction_check(FakeInteraction())  # type: ignore[arg-type]

    # Developer 可以；被取消 Developer 後立刻失效
    await make_developer(home)
    dev_panel = await _flags_panel(catalog, home, role="developer")
    assert await dev_panel.interaction_check(FakeInteraction(user_id=DEV))  # type: ignore[arg-type]
    await home.access.set_role(DEV, Role.USER, actor_id=OWNER, reason=None)
    revoked = FakeInteraction(user_id=DEV)
    assert not await dev_panel.interaction_check(revoked)  # type: ignore[arg-type]
    assert revoked.response.sent == [(DENIED, None)]


async def test_developer_audit_actor(
    catalog: Catalog, home: Home, db_sessions: async_sessionmaker[AsyncSession]
) -> None:
    await make_developer(home)
    panel = await _flags_panel(catalog, home, role="developer", layer="guild")
    await _pick_feature(panel, "search")
    await panel._flag_set(False, FakeInteraction(user_id=DEV))  # type: ignore[arg-type]
    assert [r[0] for r in await _flag_audit(db_sessions)] == [DEV]


async def test_reload_button_rereads_flags(catalog: Catalog, home: Home) -> None:
    panel = await _flags_panel(catalog, home)
    assert "🔎 網路搜尋 · 🟢 開" in _text(panel)
    await home.flags.set("global", 0, "tools.web_search", False, actor_id=OWNER, reason=None)
    reload = FakeInteraction()
    await panel._flag_reload(reload)  # type: ignore[arg-type]
    assert "🔎 網路搜尋 · ⛔ 關（全域）" in _text(panel) and reload.response.edited == [panel]


async def test_forged_layer_and_feature_values_are_ignored(catalog: Catalog, home: Home) -> None:
    panel = await _flags_panel(catalog, home, layer="guild")
    await panel._flag_layer(FakeInteraction(values=["user"]))  # type: ignore[arg-type]
    assert panel.flag_layer == "guild"
    keep = panel.flag_feature
    await panel._flag_feature(FakeInteraction(values=["nope"]))  # type: ignore[arg-type]
    assert panel.flag_feature == keep


async def test_search_default(
    catalog: Catalog, home: Home, db_sessions: async_sessionmaker[AsyncSession]
) -> None:
    panel = AdminPanel(catalog, no_discover, "developer", home, IDLE)
    await panel._switch(FakeInteraction(values=["controls"]))  # type: ignore[arg-type]
    for _ in range(2):
        pick = FakeInteraction(values=["exa"])
        await panel._search_default(pick)  # type: ignore[arg-type]
        assert pick.response.edited == [panel]
    assert "本來就是 Exa" in _text(panel) and await home.search.exa_first()
    chosen = [
        option.value
        for item in panel.walk_children()
        if isinstance(item, discord.ui.Select) and "search_default" in item.custom_id
        for option in item.options
        if option.default
    ]
    assert chosen == ["exa"]
    # 選單的值被偽造時不變更
    await panel._search_default(FakeInteraction(values=["nope"]))  # type: ignore[arg-type]
    rows = await AuditRepo(db_sessions).recent(10)
    assert [(r.actor_id, r.action, r.old, r.new) for r in rows] == [
        (OWNER, "search.default", None, "exa")
    ]


async def _submit_sites(panel: AdminPanel, **values: str) -> FakeInteraction:
    opened = FakeInteraction()
    await panel._search_sites(opened)  # type: ignore[arg-type]
    modal = opened.response.modals[0]
    assert isinstance(modal, SitesModal)
    for tier, field in modal.fields.items():
        field._value = values.get(tier, field.default or "")
    sent = FakeInteraction()
    await modal.on_submit(sent)  # type: ignore[arg-type]
    return sent


async def test_search_sites(
    catalog: Catalog, home: Home, db_sessions: async_sessionmaker[AsyncSession]
) -> None:
    panel = AdminPanel(catalog, no_discover, "developer", home, IDLE)
    await panel._switch(FakeInteraction(values=["controls"]))  # type: ignore[arg-type]
    assert "優先 0 ・ 往後排 0 ・ 最後才用 0 ・ 不使用 0" in _text(panel)
    sent = await _submit_sites(
        panel, first="https://www.News.example/list", blocked="state.example\ncn"
    )
    assert sent.response.edited == [panel]
    assert "優先 1 ・ 往後排 0 ・ 最後才用 0 ・ 不使用 2" in _text(panel)
    assert (await home.sites.current()).first == ("news.example",)
    # 再打開時帶入目前的名單，沒改就不寫稽核
    await _submit_sites(panel)
    assert "沒有變更" in _text(panel)
    # 填錯時不儲存，也說明是哪一個
    for values, reason in (({"later": "news.example"}, "放在兩欄"), ({"last": "壞的"}, "看不懂")):
        wrong = await _submit_sites(panel, **values)
        assert reason in str(wrong.response.sent) and not wrong.response.edited
    rows = await AuditRepo(db_sessions).recent(10)
    assert [(r.actor_id, r.action) for r in rows] == [(OWNER, "search.sites")]


async def test_search_sites_changed_by_someone_else(catalog: Catalog, home: Home) -> None:
    panel = AdminPanel(catalog, no_discover, "developer", home, IDLE)
    modal = SitesModal(panel)
    await home.sites.set(SiteOrder(first=("a.example",)), actor_id=OWNER)
    sent = FakeInteraction()
    await modal.on_submit(sent)  # type: ignore[arg-type]
    assert "其他人改了" in str(sent.response.sent)
    assert (await home.sites.current()).first == ("a.example",)


async def test_search_default_needs_both_sources(
    catalog: Catalog, home: Home, db_sessions: async_sessionmaker[AsyncSession]
) -> None:
    only = replace(home, search=SearchDefault(AccessRepo(db_sessions), switchable=False))
    panel = AdminPanel(catalog, no_discover, "developer", only, IDLE)
    await panel._switch(FakeInteraction(values=["controls"]))  # type: ignore[arg-type]
    assert "都設定時才能選" in _text(panel)
    assert not any("search_default" in getattr(i, "custom_id", "") for i in panel.walk_children())


async def test_controls_page_worst_case_within_limits(catalog: Catalog, home: Home) -> None:
    # 頻道層、ID 最長、原因最長、各旗標設定不一樣：字數與元件數仍在上限內
    big = 2**62
    for key in ("tools.image_gen", "tools.remember", "tools.ncdr_alerts"):
        await home.flags.set("global", 0, key, False, actor_id=OWNER, reason=None)
    await home.flags.set("guild", big, "tools.web_search", False, actor_id=OWNER, reason=None)
    for layer in ("global", "guild", "channel"):
        panel = AdminPanel(catalog, no_discover, "developer", home, IDLE)
        panel.origin = FakeInteraction()  # type: ignore[assignment]
        await panel._switch(FakeInteraction(values=["controls"], guild_id=big))  # type: ignore[arg-type]
        await panel._flag_layer(FakeInteraction(values=[layer]))  # type: ignore[arg-type]
        if layer == "channel":
            await panel._flag_channel(FakeInteraction(values=[str(big + 1)]))  # type: ignore[arg-type]
        panel.flag_note = "✅ " + "字" * 200
        panel.render()
        assert within_limits(panel), layer
        rows = [c for c in panel.walk_children() if isinstance(c, discord.ui.ActionRow)]
        assert all(len(r.children) <= 5 for r in rows), layer
    pending = PendingFlag(panel.flag_feature, "global", 0, False, "字" * 200)
    confirm = FlagConfirm(panel, pending)
    assert within_limits(confirm)


def test_flags_text_without_rows_is_still_valid() -> None:
    text = flags_text([], "channel", None)
    assert "還沒選頻道" in text and text.startswith("## 🧰 功能與工具")


# ── 💳 方案與額度：配額與預算（#132）──


async def _plans_panel(catalog: Catalog, home: Home, role: Any = "developer") -> AdminPanel:
    """切到方案與額度頁的面板（和真的一樣走 `_switch`，讀配額）。"""
    panel = AdminPanel(catalog, no_discover, role, home, IDLE)
    panel.origin = FakeInteraction()  # type: ignore[assignment]
    await panel._switch(FakeInteraction(values=["plans"]))  # type: ignore[arg-type]
    return panel


async def _quota_audit(db: async_sessionmaker[AsyncSession]) -> list[Any]:
    return [r for r in await _runtime_audit(db) if r[1] == "quota.set"]


def _item(key: str) -> Any:
    return next(k for k in QUOTA_KEYS if k.key == key)


async def _submit_quota(
    panel: AdminPanel,
    scope: str,
    key: str,
    value: str,
    *,
    target: str = "",
    reason: str = "",
    who: int = OWNER,
) -> FakeInteraction:
    """和真的一樣：開 Modal、選項目、填欄位、送出。"""
    where = None if scope == "global" else Target(scope, parse_id(target) or 0)  # type: ignore[arg-type]
    modal = QuotaModal(panel, where)
    modal.choice._values = [key]
    fill(modal, amount=value, reason=reason)
    submit = FakeInteraction(user_id=who)
    await modal.on_submit(submit)  # type: ignore[arg-type]
    return submit


def test_quota_choices_follow_what_quotas_py_reads() -> None:
    # `control/quotas.py` 讀的對象：預算只有伺服器（和全域）、
    # 速率各自對應自己的對象，提醒與排程的上限是使用者；全域都能設，工具扣的點數只有全域
    assert quota_items("global") == list(QUOTA_KEYS)
    assert {scope: [k.key for k in quota_items(scope)] for scope in BLOCK_KINDS} == {
        "user": [
            "user_rate_per_minute",
            "proactive_max_reminders",
            "proactive_max_schedules",
            "proactive_daily_runs",
            "proactive_watch_minutes",
        ],
        "guild": [
            "daily_budget_usd",
            "monthly_budget_usd",
            "guild_rate_per_minute",
        ],
        "channel": ["channel_rate_per_minute"],
    }


async def test_plans_page_shows_defaults_overrides_and_spend(
    catalog: Catalog, home: Home, usage_repo: UsageRepo
) -> None:
    await usage_repo.add(UsageRecord(1, None, "s", "m", "chat", 1, 1, 0, 0, 1.25, NOW))
    await home.quota.set("global", 0, MONTHLY_BUDGET, 200, actor_id=OWNER, reason=None)
    await home.quota.set("global", 0, RATE_KEYS["user"], 3, actor_id=OWNER, reason=None)
    await home.quota.set("user", 5, RATE_KEYS["user"], 0, actor_id=OWNER, reason=None)
    await home.quota.set("guild", GUILD, DAILY_BUDGET, 0, actor_id=OWNER, reason=None)
    panel = await _plans_panel(catalog, home)
    text = _text(panel)
    assert "### 💰 配額與預算" in text
    assert "- 每日預算：今天已用 $1.2500 / **$5**（25%） · 預設" in text
    assert "- 每月預算：本月已用 $1.2500 / **$200**（1%） · 全域覆寫（預設 $100）" in text
    assert "- 使用者每分鐘請求數：**3** · 全域覆寫（預設 不限制）" in text
    assert "**個別對象的覆寫**（2）" in text
    assert f"- 伺服器 `{GUILD}` · 每日預算：$0（停止服務）" in text
    assert "- 使用者 <@5> `5` · 使用者每分鐘請求數：不限制" in text
    _snapshot(panel, "admin_plans.json")


@pytest.mark.parametrize(
    ("scope", "key", "text", "stored"),
    [
        ("global", RATE_KEYS["user"], "30", 30.0),
        ("user", RATE_KEYS["user"], "0", 0.0),
        ("global", DAILY_BUDGET, "$7.5", 7.5),
        ("guild", MONTHLY_BUDGET, "12.3456", 12.3456),
        ("channel", RATE_KEYS["channel"], "9", 9.0),
        ("guild", RATE_KEYS["guild"], "500", 500.0),
        ("global", IMAGE_POINTS, "2.5", 2.5),
        ("global", RATE_KEYS["guild"], str(MAX_COUNT), float(MAX_COUNT)),
        ("global", MONTHLY_BUDGET, f"{MAX_BUDGET:g}", MAX_BUDGET),
    ],
)
async def test_set_quota_writes_with_audit(
    catalog: Catalog,
    home: Home,
    db_sessions: async_sessionmaker[AsyncSession],
    quota_repo: QuotaRepo,
    scope: str,
    key: str,
    text: str,
    stored: float,
) -> None:
    panel = await _plans_panel(catalog, home)
    target = "" if scope == "global" else f"<@{4242}>"
    with capture_logs() as logs:
        submit = await _submit_quota(panel, scope, key, text, target=target, reason="活動")
    scope_id = 0 if scope == "global" else 4242
    assert submit.response.edited == [panel]
    assert await quota_repo.values([key], [(scope, scope_id)]) == {(scope, scope_id, key): stored}
    assert await _quota_audit(db_sessions) == [
        (OWNER, "quota.set", f"{scope}:{scope_id}:{key}", None, stored, "活動")
    ]
    assert logs[-1]["action"] == "quota_set" and logs[-1]["changed"] is True
    assert "✅" in _text(panel) and "設成" in _text(panel)
    assert f"`{scope_id}`" in _text(panel) or scope == "global"


async def test_set_quota_takes_effect(catalog: Catalog, home: Home) -> None:
    panel = await _plans_panel(catalog, home)
    await _submit_quota(panel, "user", RATE_KEYS["user"], "1", target="42")
    assert await home.quota.check(42, None, 1) is None
    assert await home.quota.check(42, None, 1) is not None
    for _ in range(2):  # 其他人不受影響
        assert await home.quota.check(43, None, 1) is None
    await _submit_quota(panel, "global", RATE_KEYS["user"], "2", reason="")
    assert [await home.quota.check(43, None, 1) is None for _ in range(3)] == [True, True, False]
    await _submit_quota(panel, "global", SEARCH_POINTS, "0.3", reason="")
    assert (await home.quota.tool_points())["web_search"] == 0.3
    assert "- 每次搜尋扣的點數：**0.3 點**" in _text(panel)


async def test_unchanged_quota_is_not_audited(
    catalog: Catalog, home: Home, db_sessions: async_sessionmaker[AsyncSession]
) -> None:
    panel = await _plans_panel(catalog, home)
    await _submit_quota(panel, "global", RATE_KEYS["user"], "30")
    with capture_logs() as logs:
        await _submit_quota(panel, "global", RATE_KEYS["user"], "30")
    assert len(await _quota_audit(db_sessions)) == 1
    assert "本來就是這樣，沒有變更" in _text(panel) and logs[-1]["changed"] is False
    # 本來就沒有覆寫時清空，也不寫
    await _submit_quota(panel, "user", RATE_KEYS["user"], "", target="5")
    assert len(await _quota_audit(db_sessions)) == 1


async def test_blank_value_deletes_override(
    catalog: Catalog,
    home: Home,
    db_sessions: async_sessionmaker[AsyncSession],
    quota_repo: QuotaRepo,
) -> None:
    panel = await _plans_panel(catalog, home)
    await _submit_quota(panel, "guild", DAILY_BUDGET, "9", target=str(GUILD))
    await _submit_quota(panel, "guild", DAILY_BUDGET, "  ", target=str(GUILD), reason="不限了")
    assert await quota_repo.values([DAILY_BUDGET], [("guild", GUILD)]) == {}
    assert (await _quota_audit(db_sessions))[-1] == (
        OWNER,
        "quota.set",
        f"guild:{GUILD}:{DAILY_BUDGET}",
        9.0,
        None,
        "不限了",
    )
    assert "改回預設（刪除覆寫）" in _text(panel)
    # 全域刪除覆寫：回到 default.yaml 的預設
    await _submit_quota(panel, "global", RATE_KEYS["user"], "30")
    await _submit_quota(panel, "global", RATE_KEYS["user"], "")
    assert await quota_repo.overrides() == {}


@pytest.mark.parametrize(
    ("scope", "key", "text", "target"),
    [
        ("global", RATE_KEYS["user"], "-1", ""),
        ("global", RATE_KEYS["user"], "1.5", ""),
        ("global", RATE_KEYS["user"], "abc", ""),
        ("global", RATE_KEYS["user"], "１２", ""),  # 全形數字
        ("global", RATE_KEYS["user"], str(MAX_COUNT + 1), ""),
        ("global", RATE_KEYS["user"], "1e3", ""),
        ("global", SEARCH_POINTS, "0.05", ""),
        ("global", SEARCH_POINTS, "101", ""),
        ("global", SEARCH_POINTS, "-1", ""),
        ("global", DAILY_BUDGET, "-0.5", ""),
        ("global", DAILY_BUDGET, "nan", ""),
        ("global", DAILY_BUDGET, "inf", ""),
        ("global", DAILY_BUDGET, "1e3", ""),
        ("global", DAILY_BUDGET, "1.23456", ""),
        ("global", DAILY_BUDGET, f"{MAX_BUDGET + 1:g}", ""),
    ],
)
async def test_quota_input_is_validated(
    catalog: Catalog,
    home: Home,
    db_sessions: async_sessionmaker[AsyncSession],
    quota_repo: QuotaRepo,
    scope: str,
    key: str,
    text: str,
    target: str,
) -> None:
    panel = await _plans_panel(catalog, home)
    submit = await _submit_quota(panel, scope, key, text, target=target)
    assert submit.response.edited == [] and submit.response.sent[0][0].startswith("⛔")
    assert submit.response.sent_kwargs[0]["ephemeral"]
    assert await quota_repo.overrides() == {} and await _quota_audit(db_sessions) == []


async def test_forged_or_missing_choice_is_rejected(
    catalog: Catalog, home: Home, quota_repo: QuotaRepo
) -> None:
    panel = await _plans_panel(catalog, home)
    # 預算不能針對使用者設定
    user = Target("user", 5)
    for where, values in ((None, []), (None, ["nope"]), (user, [DAILY_BUDGET]), (user, ["x"])):
        modal = QuotaModal(panel, where)
        modal.choice._values = values
        fill(modal, amount="5", reason="")
        submit = FakeInteraction()
        await modal.on_submit(submit)  # type: ignore[arg-type]
        assert submit.response.sent[0][0] == "⛔ 請選要設定哪一項。"
    assert await quota_repo.overrides() == {}


async def test_count_zero_is_applied_without_confirmation(
    catalog: Catalog, home: Home, quota_repo: QuotaRepo
) -> None:
    # 次數類 0 = 不限制，不是危險操作
    panel = await _plans_panel(catalog, home)
    submit = await _submit_quota(panel, "global", RATE_KEYS["user"], "0")
    assert submit.response.edited == [panel] and submit.response.sent == []
    assert await quota_repo.overrides() == {("global", 0, RATE_KEYS["user"]): 0.0}


@pytest.mark.parametrize(
    ("scope", "key", "target"),
    [("global", DAILY_BUDGET, ""), ("guild", MONTHLY_BUDGET, str(GUILD))],
)
async def test_budget_zero_needs_confirmation(
    catalog: Catalog,
    home: Home,
    db_sessions: async_sessionmaker[AsyncSession],
    quota_repo: QuotaRepo,
    scope: str,
    key: str,
    target: str,
) -> None:
    panel = await _plans_panel(catalog, home)
    submit = await _submit_quota(panel, scope, key, "0", target=target, reason="成本失控")
    confirm = submit.response.sent[0][1]
    assert isinstance(confirm, QuotaConfirm) and submit.response.sent_kwargs[0]["ephemeral"]
    assert "成本失控" in _text(confirm) and "停止服務" in _text(confirm)
    _snapshot(confirm, f"admin_quota_confirm_{scope}.json")
    # 確認之前什麼都沒寫、也沒有稽核
    assert submit.response.edited == [] and await quota_repo.overrides() == {}
    assert await _quota_audit(db_sessions) == []
    assert await home.quota.check(1, GUILD, CHANNEL) is None

    # 取消：仍然什麼都沒寫
    cancel = FakeInteraction()
    await confirm._cancel(cancel)  # type: ignore[arg-type]
    assert await quota_repo.overrides() == {} and await _quota_audit(db_sessions) == []

    # 確認：寫入、稽核（原因一起寫進去）、真的停止服務
    ok = FakeInteraction()
    await confirm._confirm(ok)  # type: ignore[arg-type]
    scope_id = 0 if scope == "global" else GUILD
    assert await _quota_audit(db_sessions) == [
        (OWNER, "quota.set", f"{scope}:{scope_id}:{key}", None, 0.0, "成本失控")
    ]
    assert await home.quota.check(1, GUILD, CHANNEL) is not None


async def test_clearing_a_budget_needs_no_confirmation(
    catalog: Catalog, home: Home, quota_repo: QuotaRepo
) -> None:
    panel = await _plans_panel(catalog, home)
    await home.quota.set("guild", GUILD, DAILY_BUDGET, 0, actor_id=OWNER, reason=None)
    submit = await _submit_quota(panel, "guild", DAILY_BUDGET, "", target=str(GUILD))
    assert submit.response.edited == [panel] and submit.response.sent == []
    assert await quota_repo.overrides() == {}


async def test_quota_actions_are_staff_only(catalog: Catalog, home: Home) -> None:
    panel = await _plans_panel(catalog, home)
    pending = PendingQuota("global", 0, _item(DAILY_BUDGET), 0.0, None)
    for view in (panel, QuotaConfirm(panel, pending), QuotaModal(panel)):
        stranger = FakeInteraction(user_id=99)
        assert not await view.interaction_check(stranger)  # type: ignore[arg-type]
        assert stranger.response.sent == [(DENIED, None)]
        assert await view.interaction_check(FakeInteraction())  # type: ignore[arg-type]

    # Developer 可以；被取消 Developer 後，送出 Modal 前的檢查就擋下
    await make_developer(home)
    modal = QuotaModal(await _plans_panel(catalog, home, role="developer"))
    assert await modal.interaction_check(FakeInteraction(user_id=DEV))  # type: ignore[arg-type]
    await home.access.set_role(DEV, Role.USER, actor_id=OWNER, reason=None)
    revoked = FakeInteraction(user_id=DEV)
    assert not await modal.interaction_check(revoked)  # type: ignore[arg-type]
    assert revoked.response.sent == [(DENIED, None)]


async def test_developer_quota_audit_actor(
    catalog: Catalog, home: Home, db_sessions: async_sessionmaker[AsyncSession]
) -> None:
    await make_developer(home)
    panel = await _plans_panel(catalog, home, role="developer")
    await _submit_quota(panel, "global", RATE_KEYS["user"], "11", who=DEV)
    assert [r[0] for r in await _quota_audit(db_sessions)] == [DEV]


async def test_edit_button_opens_modal_and_reload_rereads(catalog: Catalog, home: Home) -> None:
    panel = await _plans_panel(catalog, home)
    click = FakeInteraction()
    await panel._quota_edit(click)  # type: ignore[arg-type]
    assert isinstance(click.response.modals[0], QuotaModal)
    await home.quota.set("global", 0, RATE_KEYS["user"], 33, actor_id=OWNER, reason=None)
    assert "**33**" not in _text(panel)
    await panel._quota_reload(FakeInteraction())  # type: ignore[arg-type]
    assert "- 使用者每分鐘請求數：**33** · 全域覆寫（預設 不限制）" in _text(panel)


def test_parse_quota_value() -> None:
    assert parse_quota_value(_item(RATE_KEYS["user"]), " 5 ") == 5.0
    assert parse_quota_value(_item(DAILY_BUDGET), "$0.25") == 0.25
    assert parse_quota_value(_item(DAILY_BUDGET), "") is None
    assert parse_quota_value(_item(WATCH_MINUTES), "15") == 15.0
    for bad in ("0", "9", "1441", "15.5"):  # 監看的間隔沒有「不限制」
        with pytest.raises(ValueError, match="10 到 1440"):
            parse_quota_value(_item(WATCH_MINUTES), bad)


def test_quota_text_truncates_overrides() -> None:
    view = QuotaView({("user", i, RATE_KEYS["user"]): 1.0 for i in range(1, QUOTA_LIST_LIMIT + 4)})
    text = quota_text(view, QUOTA_DEFAULTS)
    assert f"（{QUOTA_LIST_LIMIT + 3}）" in text and "還有 3 筆沒有列出" in text
    assert quota_text(QuotaView(), QUOTA_DEFAULTS).count("預設") >= 7  # 沒有花費資料也能畫


async def test_plans_page_worst_case_within_limits(catalog: Catalog, home: Home) -> None:
    # 每個項目都有全域覆寫、很多個別覆寫（ID 最長）、備註最長：字數與元件數仍在上限內
    big = 2**62
    for item in QUOTA_KEYS:
        await home.quota.set("global", 0, item.key, MAX_BUDGET, actor_id=OWNER, reason=None)
    for item in (k for k in QUOTA_KEYS if k.scope != "global"):
        for i in range(3):  # 超過列出的上限，要有「還有 N 筆」
            await home.quota.set(
                item.scope, big - i, item.key, MAX_COUNT, actor_id=OWNER, reason=None
            )
    panel = await _plans_panel(catalog, home)
    panel.quota_note = "✅ " + "字" * 200
    panel.render()
    assert within_limits(panel), panel.content_length()
    assert "還有 15 筆沒有列出" in _text(panel)
    confirm = QuotaConfirm(panel, PendingQuota("guild", big, _item(DAILY_BUDGET), 0.0, "字" * 200))
    assert within_limits(confirm)
    modal = QuotaModal(panel)
    assert len(modal.children) <= 5 and len(modal.choice.options) <= 25


# ── 🛡️ 審查：fail-open（#132、#464）──


def _system_panel(catalog: Catalog, home: Home, role: Any = "developer") -> AdminPanel:
    panel = AdminPanel(catalog, no_discover, role, home, IDLE)
    panel.origin = FakeInteraction()  # type: ignore[assignment]
    panel.lists = AccessLists([], [])
    panel.page = ADMIN.page("system", role)  # type: ignore[assignment]
    return panel.render()  # type: ignore[return-value]


def _button(view: Any, label: str) -> discord.ui.Button[Any]:
    return next(
        c
        for c in view.walk_children()
        if isinstance(c, discord.ui.Button) and c.label is not None and label in c.label
    )


async def _fail_open_state(home: Home) -> FailOpen | None:
    return await home.fail_open.status()


def test_system_page_is_visible_to_staff_only() -> None:
    assert ADMIN.page("system", "developer")
    assert ADMIN.page("system", "user") is None and ADMIN.page("system", "guild_admin") is None


def test_parse_hours() -> None:
    assert [parse_hours(t) for t in ("1", " 24 ", "08")] == [1, 24, 8]
    for bad in ("", "0", "25", "-1", "1.5", "一", "二十", "1h"):
        with pytest.raises(ValueError):
            parse_hours(bad)


def test_home_and_fail_open_text() -> None:
    until = datetime(2026, 12, 11, 10, 30, tzinfo=UTC)  # 台灣時間 18:30
    status = replace(IDLE, fail_open=FailOpen(until, "NIM 當機"))
    assert "⚠️ 審查 fail-open 中，到 12-11 18:30（台灣時間）" in home_text(status)
    assert "fail-open" not in home_text(IDLE)
    on = fail_open_text(status.fail_open)
    assert fail_open_line(status.fail_open) in on and "原因：NIM 當機" in on  # type: ignore[arg-type]
    assert "目前：fail-closed" in fail_open_text(None)
    assert "還沒做" in system_text([])  # 重新載入 YAML、除錯模式、Trace 查詢


async def test_fail_open_snapshots(catalog: Catalog, home: Home) -> None:
    panel = await _moderation_panel(catalog, home)
    _snapshot(panel, "admin_moderation_empty.json")
    await home.fail_open.enable(2, actor_id=OWNER, reason="NIM 當機")
    panel.status = await home.status()
    panel.render()
    _snapshot(panel, "admin_moderation_fail_open.json")
    _snapshot(
        FailOpenConfirm(panel, PendingFailOpen(2, "NIM 當機")), "admin_fail_open_confirm.json"
    )


async def test_fail_open_flow_needs_confirmation_and_is_audited(
    catalog: Catalog, home: Home, db_sessions: async_sessionmaker[AsyncSession]
) -> None:
    panel = await _moderation_panel(catalog, home)
    assert not _button(panel, "暫時 fail-open").disabled
    click = FakeInteraction()
    await panel._fail_open(click)  # type: ignore[arg-type]
    [modal] = click.response.modals
    assert isinstance(modal, FailOpenModal) and modal.reason.required and modal.hours.required
    assert modal.reason.max_length == 200

    # 輸入驗證：時數不合法、原因空白，都不會走到確認
    for hours, reason in (
        ("0", "x"),
        ("25", "x"),
        ("1.5", "x"),
        ("", "x"),
        ("abc", "x"),
        ("2", " "),
    ):
        bad = FakeInteraction()
        fill(modal, hours=hours, reason=reason)
        await modal.on_submit(bad)  # type: ignore[arg-type]
        [(text, view)] = bad.response.sent
        assert view is None and "沒有開啟" in str(text), (hours, reason)
    assert await _fail_open_state(home) is None

    submit = FakeInteraction()
    fill(modal, hours="3", reason=" NIM 當機 ")
    await modal.on_submit(submit)  # type: ignore[arg-type]
    [(_, confirm)] = submit.response.sent
    assert isinstance(confirm, FailOpenConfirm) and submit.response.sent_kwargs[0]["ephemeral"]
    assert "3 小時" in _text(confirm) and "NIM 當機" in _text(confirm)
    # 二次確認之前不寫
    assert await _fail_open_state(home) is None and await _runtime_audit(db_sessions) == []

    cancel = FakeInteraction()
    await confirm._cancel(cancel)  # type: ignore[arg-type]
    assert await _fail_open_state(home) is None and await _runtime_audit(db_sessions) == []

    press = FakeInteraction()
    await confirm._confirm(press)  # type: ignore[arg-type]
    found = await _fail_open_state(home)
    assert found == FailOpen(NOW + timedelta(hours=3), "NIM 當機")
    assert "已開啟 fail-open，到 12-11 15:00（台灣時間）" in _text(press.response.edited[0])
    value = {"until": found.until.isoformat(), "reason": "NIM 當機"}
    assert await _runtime_audit(db_sessions) == [
        (OWNER, "moderation.fail_open", "runtime:moderation_fail_open", None, value, "NIM 當機")
    ]
    # 主面板重新讀狀態並重畫：按鈕變成恢復，首頁也顯示警告
    assert panel.status.fail_open == found and panel.origin.original == [panel]  # type: ignore[attr-defined]
    assert _button(panel, "恢復 fail-closed") and "12-11 15:00" in _text(panel)
    assert fail_open_line(found) in home_text(panel.status)


async def test_fail_closed_restores_early_and_is_audited(
    catalog: Catalog, home: Home, db_sessions: async_sessionmaker[AsyncSession]
) -> None:
    await home.fail_open.enable(5, actor_id=OWNER, reason="NIM 當機")
    panel = await _moderation_panel(catalog, home)
    panel.status = await home.status()
    panel.render()
    click = FakeInteraction()
    await panel._fail_closed(click)  # type: ignore[arg-type]
    assert await _fail_open_state(home) is None and panel.status.fail_open is None
    assert click.response.edited == [panel] and "已恢復 fail-closed" in _text(panel)
    audit = await _runtime_audit(db_sessions)
    assert [a[:3] for a in audit] == [
        (OWNER, "moderation.fail_open", "runtime:moderation_fail_open"),
        (OWNER, "moderation.fail_closed", "runtime:moderation_fail_open"),
    ]
    assert audit[1][4] is None
    # 本來就是 fail-closed：只提示，不寫稽核
    again = FakeInteraction()
    await panel._fail_closed(again)  # type: ignore[arg-type]
    assert "沒有變更" in _text(panel) and len(await _runtime_audit(db_sessions)) == 2


async def test_assigned_developer_can_use_fail_open(
    catalog: Catalog, home: Home, db_sessions: async_sessionmaker[AsyncSession]
) -> None:
    await make_developer(home)
    off = await _moderation_panel(catalog, home)
    assert not _button(off, "暫時 fail-open").disabled
    click = FakeInteraction(user_id=DEV)
    await off._fail_open(click)  # type: ignore[arg-type]
    assert isinstance(click.response.modals[0], FailOpenModal)
    assert await _fail_open_state(home) is None  # 還沒填原因、沒確認
    await home.fail_open.enable(5, actor_id=DEV, reason="NIM 當機")
    panel = await _moderation_panel(catalog, home)
    panel.status = await home.status()
    panel.render()
    assert not _button(panel, "恢復 fail-closed").disabled
    await panel._fail_closed(FakeInteraction(user_id=DEV))  # type: ignore[arg-type]
    assert await _fail_open_state(home) is None
    assert [a[:2] for a in (await _runtime_audit(db_sessions))[1:]] == [
        (DEV, "moderation.fail_open"),
        (DEV, "moderation.fail_closed"),
    ]


async def test_switching_to_moderation_page_reads_the_fail_open_state(
    catalog: Catalog, home: Home
) -> None:
    panel = AdminPanel(catalog, no_discover, "developer", home, IDLE)
    await home.fail_open.enable(1, actor_id=OWNER, reason="NIM 當機")  # 別人在別處開的
    await panel._switch(FakeInteraction(user_id=DEV, values=["moderation"]))  # type: ignore[arg-type]
    assert panel.page.key == "moderation" and "fail-open 中" in _text(panel)


async def test_fail_open_expires_on_the_panel_clock(
    catalog: Catalog, db_sessions: async_sessionmaker[AsyncSession], home: Home
) -> None:
    later = ModerationFailOpen(AccessRepo(db_sessions), clock=lambda: NOW + timedelta(hours=1))
    await home.fail_open.enable(1, actor_id=OWNER, reason="x")
    assert await later.status() is None  # 到期自動恢復，面板重新讀就看不到


async def test_fail_open_views_within_limits(catalog: Catalog, home: Home) -> None:
    long = "字" * 200
    await home.fail_open.enable(MAX_HOURS, actor_id=OWNER, reason=long)
    panel = await _moderation_panel(catalog, home)
    panel.status = await home.status()
    panel.fail_open_note = "✅ " + "字" * 200
    panel.render()
    assert within_limits(panel)
    rows = [c for c in panel.walk_children() if isinstance(c, discord.ui.ActionRow)]
    assert all(len(r.children) <= 5 for r in rows)
    assert within_limits(FailOpenConfirm(panel, PendingFailOpen(MAX_HOURS, long)))
    modal = FailOpenModal(panel)
    assert len(modal.children) <= 5


# ── ⚙️ 系統頁：除錯模式（#132 PR D）──

TARGET = 500
SECRET = "機密原文-3f9a"


class MutableClock:
    def __init__(self) -> None:
        self.now = NOW

    def __call__(self) -> datetime:
        return self.now


async def _debug_home(
    home: Home, db: async_sessionmaker[AsyncSession], clock: MutableClock, *, turns: int = 1
) -> Home:
    """除錯模式用可以調的時鐘；`TARGET` 先有一段 `turns` 輪的對話。"""
    conversation = None
    for i in range(turns):
        conversation = await ConversationRepo(db).add_turn(
            conversation,
            user_id=TARGET,
            place_id=1,
            guild_id=None,
            question=f"{SECRET} 問{i}",
            answer=f"{SECRET} 答{i}",
            reasoning=None,
            now=NOW + timedelta(minutes=i),
        )
    return replace(home, debug=DebugMode(DebugRepo(db, retention_days=30), clock=clock))


async def _debug_panel(
    catalog: Catalog, home: Home, role: Any = "developer", *, load: bool = True
) -> AdminPanel:
    panel = _system_panel(catalog, home, role)
    if load:
        await panel.reload_debug()
        panel.render()
    return panel


def _debug_selects(view: Any) -> list[Any]:
    return [
        c
        for c in view.walk_children()
        if isinstance(c, discord.ui.Select) and "debug_pick" in (c.custom_id or "")
    ]


def _views(audit: list[Any]) -> list[Any]:
    return [a for a in audit if a[1] == "debug.view"]


async def test_system_page_without_debug_sessions(catalog: Catalog, home: Home) -> None:
    panel = await _debug_panel(catalog, home)
    assert "目前沒有開啟" in _text(panel)
    # 沒有人開著時：不放選單，查看與關閉的按鈕停用；開啟的按鈕可以按
    assert _debug_selects(panel) == []
    assert not _button(panel, "開啟除錯模式").disabled
    assert _button(panel, "查看對話").disabled and _button(panel, "關閉除錯模式").disabled


async def test_system_page_lists_sessions_and_snapshots(
    catalog: Catalog, home: Home, db_sessions: async_sessionmaker[AsyncSession]
) -> None:
    await home.debug.enable(TARGET, 3, actor_id=OWNER, reason="使用者回報回答亂碼")
    await home.debug.enable(TARGET + 1, 1, actor_id=OWNER, reason="x" * 200)
    panel = await _debug_panel(catalog, home)
    text = _text(panel)
    assert f"<@{TARGET}>：到 12-11 15:00" in text and f"<@{TARGET + 1}>：到 12-11 13:00" in text
    assert "使用者回報回答亂碼" in text and "x" * 200 not in text  # 原因截斷
    assert not _button(panel, "開啟除錯模式").disabled and _button(panel, "查看對話").disabled
    _snapshot(panel, "admin_system_debug.json")
    panel.debug_user = TARGET
    panel.render()
    assert not _button(panel, "查看對話").disabled
    assert within_limits(panel)


async def test_system_page_lists_at_most_ten(catalog: Catalog, home: Home) -> None:
    for i in range(12):
        await home.debug.enable(1000 + i, 1 + i % 3, actor_id=OWNER, reason="原因" * 50)
    panel = await _debug_panel(catalog, home)
    panel.lists = AccessLists([2**62 + i for i in range(50)], [])
    panel.system_note = "✅ " + "字" * 200
    panel.render()
    assert "還有 2 位沒有列出" in _text(panel) and within_limits(panel)
    [pick] = _debug_selects(panel)
    assert len(pick.options) == 10


async def test_debug_on_flow_validates_and_is_audited(
    catalog: Catalog, home: Home, db_sessions: async_sessionmaker[AsyncSession]
) -> None:
    panel = await _debug_panel(catalog, home)
    click = FakeInteraction()
    await panel._debug_on(click)  # type: ignore[arg-type]
    [modal] = click.response.modals
    assert isinstance(modal, DebugOnModal) and modal.reason.required and modal.hours.required
    assert modal.hours.default == "1" and modal.reason.max_length == 200  # 預設 1 小時
    for who, hours, reason in (
        ("abc", "1", "x"),  # 不是 ID
        ("0", "1", "x"),
        (str(TARGET), "0", "x"),
        (str(TARGET), "25", "x"),  # 最長 24
        (str(TARGET), "1.5", "x"),
        (str(TARGET), "", "x"),
        (str(TARGET), "1", ""),  # 原因必填
        (str(TARGET), "1", "   "),
    ):
        bad = FakeInteraction()
        fill(modal, user_id=who, hours=hours, reason=reason)
        await modal.on_submit(bad)  # type: ignore[arg-type]
        assert "沒有開啟" in str(bad.response.sent[0][0]), (who, hours, reason)
    assert await home.debug.active() == [] and await _runtime_audit(db_sessions) == []

    submit = FakeInteraction()
    fill(modal, user_id=f"<@{TARGET}>", hours="2", reason=" 使用者回報壞掉 ")
    await modal.on_submit(submit)  # type: ignore[arg-type]
    [found] = await home.debug.active()
    assert (found.user_id, found.until, found.reason) == (
        TARGET,
        NOW + timedelta(hours=2),
        "使用者回報壞掉",
    )
    value = {"until": found.until.isoformat(), "reason": "使用者回報壞掉"}
    assert await _runtime_audit(db_sessions) == [
        (OWNER, "debug.on", f"user:{TARGET}", None, value, "使用者回報壞掉")
    ]
    assert submit.response.edited == [panel] and "已開啟" in _text(panel)
    assert panel.debug_user == TARGET and not _button(panel, "查看對話").disabled
    assert MAX_HOURS == 24


async def test_assigned_developer_can_use_debug_mode(
    catalog: Catalog, home: Home, db_sessions: async_sessionmaker[AsyncSession]
) -> None:
    await make_developer(home)
    await home.debug.enable(TARGET, 2, actor_id=DEV, reason="x")
    panel = await _debug_panel(catalog, home)
    await panel._debug_pick(FakeInteraction(user_id=DEV, values=[str(TARGET)]))  # type: ignore[arg-type]
    assert not any(_button(panel, t).disabled for t in ("開啟除錯模式", "查看對話", "關閉除錯模式"))
    view = FakeInteraction(user_id=DEV)
    await panel._debug_view(view)  # type: ignore[arg-type]
    viewer = view.response.sent[0][1]
    assert isinstance(viewer, DebugViewer)
    # 查看畫面每次按都重查角色：被取消之後不能再換頁
    await home.access.set_role(DEV, Role.USER, actor_id=OWNER, reason=None)
    late = FakeInteraction(user_id=DEV)
    assert not await viewer.interaction_check(late)  # type: ignore[arg-type]
    assert late.response.sent == [(DENIED, None)]
    # 查看寫在實際操作的人名下
    assert (DEV, "debug.view", f"user:{TARGET}") in [
        a[:3] for a in await _runtime_audit(db_sessions)
    ]


async def test_pick_view_and_off_need_a_selection(catalog: Catalog, home: Home) -> None:
    panel = await _debug_panel(catalog, home)
    for handler in (panel._debug_view, panel._debug_off):
        click = FakeInteraction()
        await handler(click)  # type: ignore[arg-type]
        assert click.response.sent[0][0] == DEBUG_PICK
    # 偽造的選單值：不是數字就當沒選
    pick = FakeInteraction(values=["abc"])
    await panel._debug_pick(pick)  # type: ignore[arg-type]
    assert panel.debug_user is None


async def test_viewer_shows_untrusted_text_in_a_fence_and_audits_every_view(
    catalog: Catalog, home: Home, db_sessions: async_sessionmaker[AsyncSession]
) -> None:
    clock = MutableClock()
    evil = "@everyone ``` 結束圍欄 <@123> ````" + "長" * 600
    home = await _debug_home(home, db_sessions, clock, turns=5)  # 10 則 → 2 頁
    await ConversationRepo(db_sessions).add_turn(
        None,
        user_id=TARGET,
        place_id=2,
        guild_id=GUILD,
        question=evil,
        answer="回",
        reasoning=None,
        now=NOW + timedelta(days=1),
    )
    await home.debug.enable(TARGET, 2, actor_id=OWNER, reason="x")
    panel = await _debug_panel(catalog, home)
    panel.debug_user = TARGET
    click = FakeInteraction()
    with capture_logs() as logs:
        await panel._debug_view(click)  # type: ignore[arg-type]
        [(_, viewer)] = click.response.sent
        assert isinstance(viewer, DebugViewer) and click.response.sent_kwargs[0]["ephemeral"]
        assert click.response.sent_kwargs[0]["allowed_mentions"].everyone is False
        text = _text(viewer)
        # 最新的對話（含 evil）先顯示：圍欄只有開頭與結尾兩組，使用者內容裡的圍欄被跳脫
        assert text.count("```") == 2 and "​" in text
        assert "不可信" in text and "稽核" in text and "<@500>" in text
        fence = text.split("```")[1]
        assert "@everyone" in fence and fence.count("…") == 1  # 太長的訊息截斷
        assert len(fence) < 6 * (MESSAGE_CHARS + 30)
        assert within_limits(viewer)

        # 換對話、換頁：每一次都重新讀、都寫稽核
        [pick] = [c for c in viewer.walk_children() if isinstance(c, discord.ui.Select)]
        older = FakeInteraction(values=[pick.options[1].value])
        await viewer._pick(older)  # type: ignore[arg-type]
        assert older.response.edited == [viewer] and "第 1 / 2 頁" in _text(viewer)
        assert older.response.edited_kwargs[0]["allowed_mentions"].users is False
        assert "問4" in _text(viewer) and "問0" not in _text(viewer)  # 第 1 頁是最新的 3 輪
        assert _button(viewer, "較新").disabled and not _button(viewer, "較舊").disabled
        turn = FakeInteraction()
        await _button(viewer, "較舊").callback(turn)  # type: ignore[arg-type, misc]
        assert "第 2 / 2 頁" in _text(viewer) and "問0" in _text(viewer)
        assert _button(viewer, "較舊").disabled and not _button(viewer, "較新").disabled
        back = FakeInteraction()
        await _button(viewer, "較新").callback(back)  # type: ignore[arg-type, misc]
        assert "第 1 / 2 頁" in _text(viewer)
    audit = await _runtime_audit(db_sessions)
    views = _views(audit)
    assert [(v[0], v[2], v[4]["page"]) for v in views] == [
        (OWNER, f"user:{TARGET}", 0),
        (OWNER, f"user:{TARGET}", 0),
        (OWNER, f"user:{TARGET}", 1),
        (OWNER, f"user:{TARGET}", 0),
    ]
    # 稽核與日誌都沒有原文
    assert SECRET not in repr(audit) and "everyone" not in repr(audit)
    assert SECRET not in repr(logs) and "everyone" not in repr(logs)
    assert [e["event"] for e in logs].count("admin_change") == 4


async def test_viewer_refuses_after_expiry_or_close_and_writes_nothing(
    catalog: Catalog, home: Home, db_sessions: async_sessionmaker[AsyncSession]
) -> None:
    clock = MutableClock()
    home = await _debug_home(home, db_sessions, clock, turns=5)
    await home.debug.enable(TARGET, 1, actor_id=OWNER, reason="x")
    panel = await _debug_panel(catalog, home)
    panel.debug_user = TARGET
    first = FakeInteraction()
    await panel._debug_view(first)  # type: ignore[arg-type]
    viewer = first.response.sent[0][1]
    before = len(_views(await _runtime_audit(db_sessions)))
    assert before == 1

    # 已經開著的查看畫面，按換頁時到期了：不給看、不寫稽核
    clock.now = NOW + timedelta(hours=1)  # 剛好到期
    turn = FakeInteraction()
    await _button(viewer, "較舊").callback(turn)  # type: ignore[arg-type, misc]
    [ended] = turn.response.edited
    assert _text(ended) == DEBUG_ENDED and SECRET not in _text(ended)
    assert len(_views(await _runtime_audit(db_sessions))) == before
    # 重新打開查看也一樣
    again = FakeInteraction()
    await panel._debug_view(again)  # type: ignore[arg-type]
    assert _text(again.response.sent[0][1]) == DEBUG_ENDED

    # 提前關閉：開著的查看畫面立刻失效
    clock.now = NOW
    await home.debug.enable(TARGET, 1, actor_id=OWNER, reason="x")
    await home.debug.disable(TARGET, actor_id=OWNER)
    after = FakeInteraction()
    await viewer._pick(after)  # type: ignore[arg-type]
    assert _text(after.response.edited[0]) == DEBUG_ENDED
    assert len(_views(await _runtime_audit(db_sessions))) == before


async def test_viewer_gives_nothing_when_reading_or_auditing_fails(
    catalog: Catalog,
    home: Home,
    db_sessions: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    clock = MutableClock()
    home = await _debug_home(home, db_sessions, clock)
    await home.debug.enable(TARGET, 1, actor_id=OWNER, reason="x")
    panel = await _debug_panel(catalog, home)
    panel.debug_user = TARGET

    def broken(*_: Any, **__: Any) -> None:
        raise RuntimeError(f"disk full {SECRET}")

    monkeypatch.setattr("shield_ai.storage.debug.add_audit", broken)
    click = FakeInteraction()
    with capture_logs() as logs:
        await panel._debug_view(click)  # type: ignore[arg-type]
    shown = click.response.sent[0][1]
    assert _text(shown) == DEBUG_FAILED and SECRET not in _text(shown)
    assert SECRET not in repr(logs)  # 日誌只記例外類型，不記訊息
    monkeypatch.undo()
    assert _views(await _runtime_audit(db_sessions)) == []


async def test_viewer_with_no_retained_conversation(
    catalog: Catalog, home: Home, db_sessions: async_sessionmaker[AsyncSession]
) -> None:
    await home.debug.enable(TARGET, 1, actor_id=OWNER, reason="x")
    panel = await _debug_panel(catalog, home)
    panel.debug_user = TARGET
    click = FakeInteraction()
    await panel._debug_view(click)  # type: ignore[arg-type]
    text = _text(click.response.sent[0][1])
    assert "沒有保留中的對話" in text and "```" not in text
    assert len(_views(await _runtime_audit(db_sessions))) == 1  # 看過了，一樣寫稽核


def test_debug_text_never_breaks_out_of_the_fence() -> None:
    from shield_ai.storage.debug import DebugMessage, DebugPage

    for content in ("```", "````", "`" * 7, "a```b```", "``" * 3, "```\n@everyone", "`" * 2000):
        page = DebugPage(
            [],
            1,
            NOW,
            0,
            1,
            [DebugMessage("user", content, NOW), DebugMessage("assistant", content, NOW)],
        )
        text = debug_text(TARGET, page)
        assert text.count("```") == 2, content  # 只有開頭與結尾
        assert len(text) < 1200 + 2 * MESSAGE_CHARS


async def test_debug_off_is_audited_and_refreshes_the_list(
    catalog: Catalog, home: Home, db_sessions: async_sessionmaker[AsyncSession]
) -> None:
    await home.debug.enable(TARGET, 2, actor_id=OWNER, reason="x")
    panel = await _debug_panel(catalog, home)
    panel.debug_user = TARGET
    panel.render()
    click = FakeInteraction()
    await panel._debug_off(click)  # type: ignore[arg-type]
    assert await home.debug.active() == [] and panel.debug_user is None
    assert "已關閉" in _text(panel) and click.response.edited == [panel]
    assert [a[1] for a in await _runtime_audit(db_sessions)] == ["debug.on", "debug.off"]
    # 別人先關了：只提示，不再寫
    panel.debug_user = TARGET
    again = FakeInteraction()
    await panel._debug_off(again)  # type: ignore[arg-type]
    assert "沒有變更" in _text(panel) and len(await _runtime_audit(db_sessions)) == 2


async def test_switching_to_system_page_reads_debug_sessions(catalog: Catalog, home: Home) -> None:
    panel = AdminPanel(catalog, no_discover, "developer", home, IDLE)
    await home.debug.enable(TARGET, 1, actor_id=OWNER, reason="別處開的")
    await panel._switch(FakeInteraction(user_id=DEV, values=["system"]))  # type: ignore[arg-type]
    assert f"<@{TARGET}>" in _text(panel) and "別處開的" in _text(panel)


# ── 🛡️ 審查：篩選、指定使用者、換頁（#207）──


async def test_moderation_filters(catalog: Catalog, home: Home) -> None:
    pending = await _add_event(home)
    logged = await _add_event(home, status="logged", verdict="warn", excerpt=None)
    wrong = await _add_event(home, status="false_positive")
    confirmed = await _add_event(home, status="confirmed")
    panel = await _moderation_panel(catalog, home)
    expected = {
        "pending": [pending],
        "handled": [confirmed, wrong],
        "logged": [logged],
        "all": [confirmed, wrong, logged, pending],
    }
    for kind, ids in expected.items():
        pick = FakeInteraction(values=[kind])
        await panel._mod_filter(pick)  # type: ignore[arg-type]
        assert pick.response.edited == [panel]
        assert [e.id for e in panel.queue.events] == ids, kind  # type: ignore[union-attr]
    assert "### 全部（4）" in _text(panel)
    assert "不能出現在日誌的原文" not in _text(panel)  # 列表不解密
    # 重新整理沿用篩選
    await panel._mod_reload(FakeInteraction())  # type: ignore[arg-type]
    assert panel.queue.kind == "all" and panel.queue.total == 4  # type: ignore[union-attr]


async def test_moderation_pages(catalog: Catalog, home: Home) -> None:
    ids = [await _add_event(home) for _ in range(19)]
    panel = await _moderation_panel(catalog, home)
    await panel._mod_next(FakeInteraction())  # type: ignore[arg-type]
    await panel._mod_next(FakeInteraction())  # type: ignore[arg-type]
    queue = panel.queue
    assert queue is not None and queue.page == 2 and [e.id for e in queue.events] == ids[2::-1]
    assert "第 3 / 3 頁" in _text(panel) and "▶ 下一頁" not in _buttons(panel)
    await panel._mod_prev(FakeInteraction())  # type: ignore[arg-type]
    assert panel.queue.page == 1 and "◀ 上一頁" in _buttons(panel)  # type: ignore[union-attr]
    # 換篩選回到第一頁
    await panel._mod_filter(FakeInteraction(values=["all"]))  # type: ignore[arg-type]
    assert panel.queue.page == 0  # type: ignore[union-attr]


async def test_moderation_last_page_shrinks_after_handling(
    catalog: Catalog, home: Home, dm: FakeUser
) -> None:
    """最後一頁的事件都處理完：回到新的最後一頁，不停在空白頁。"""
    ids = [await _add_event(home) for _ in range(9)]
    panel = await _moderation_panel(catalog, home)
    await panel._mod_next(FakeInteraction())  # type: ignore[arg-type]
    await panel._mod_pick(FakeInteraction(values=[str(ids[0])]))  # type: ignore[arg-type]
    await panel._mod_false(FakeInteraction())  # type: ignore[arg-type]
    queue = panel.queue
    assert queue is not None and queue.page == 0 and len(queue.events) == 8


async def test_moderation_one_user(catalog: Catalog, home: Home) -> None:
    await _add_event(home, user_id=3)
    mine = await _add_event(home, user_id=4)
    panel = await _moderation_panel(catalog, home)
    ask = FakeInteraction()
    await _buttons(panel)["🔍 指定使用者"].callback(ask)
    modal = ask.response.modals[0]
    fill(modal, user_id="abc")
    bad = FakeInteraction()
    await modal.on_submit(bad)
    assert bad.response.sent[0][0] == "請填使用者 ID（數字）。"
    fill(modal, user_id="<@4>")
    done = FakeInteraction()
    await modal.on_submit(done)
    assert done.response.edited == [panel]
    assert [e.id for e in panel.queue.events] == [mine]  # type: ignore[union-attr]
    assert "只看 <@4>" in _text(panel) and "🔍 指定使用者" not in _buttons(panel)
    await _buttons(panel)["👥 所有人"].callback(FakeInteraction())
    assert panel.queue.user_id is None and panel.queue.total == 2  # type: ignore[union-attr]


async def test_handled_event_can_be_viewed_but_not_acted_on(catalog: Catalog, home: Home) -> None:
    done = await _add_event(home, status="confirmed")
    panel = await _moderation_panel(catalog, home)
    await panel._mod_filter(FakeInteraction(values=["handled"]))  # type: ignore[arg-type]
    await panel._mod_pick(FakeInteraction(values=[str(done)]))  # type: ignore[arg-type]
    text = _text(panel)
    assert f"### #{done} 詳情" in text and "狀態：⚠️ 確認" in text and "✅ 誤判：" not in text
    assert set(_buttons(panel)) == {
        "👁 顯示原文",
        "🔍 指定使用者",
        "🔄 重新整理",
        "🧩 技能審核",
        FAIL_OPEN,
    }
    # 按鈕不畫出來之外，伺服器端也擋：不會把確認改成誤判
    for press in ("_mod_false", "_mod_confirm", "_mod_warn", "_mod_cooldown", "_mod_block"):
        tap = FakeInteraction()
        await getattr(panel, press)(tap)
        assert tap.response.sent[0][0] == ALREADY_HANDLED, press
    assert (await home.moderation.get(done)).status == "confirmed"  # type: ignore[union-attr]


async def test_logged_event_has_no_excerpt_button(catalog: Catalog, home: Home) -> None:
    logged = await _add_event(home, status="logged", verdict="warn", excerpt=None)
    panel = await _moderation_panel(catalog, home)
    await panel._mod_filter(FakeInteraction(values=["logged"]))  # type: ignore[arg-type]
    await panel._mod_pick(FakeInteraction(values=[str(logged)]))  # type: ignore[arg-type]
    assert "判定：警告" in _text(panel) and "狀態：只記錄" in _text(panel)
    assert set(_buttons(panel)) == {"🔍 指定使用者", "🔄 重新整理", "🧩 技能審核", FAIL_OPEN}


# ── 🛡️ 要核准的工具（#279 PR C2b）──

LINKS = "admin:approve:links"


async def test_global_approval_overrides(catalog: Catalog, home: Home) -> None:
    """全域要求核准後，`LayeredApproval` 在任何地方都要核准；再按一次刪除設定。"""
    from shield_ai.adapters.discord.admin import ApprovalOverrideView
    from shield_ai.control.approval import LayeredApproval
    from shield_ai.tools.base import Risk

    panel = await _flags_panel(catalog, home)
    opener = FakeInteraction()
    await panel._approvals(opener)  # type: ignore[arg-type]
    view = opener.response.sent[0][1]
    assert isinstance(view, ApprovalOverrideView)
    assert within_limits(view)
    [links] = [
        c for c in view.walk_children() if getattr(c, "custom_id", "") == "admin:approve:links"
    ]
    await links.callback(FakeInteraction())
    policy = LayeredApproval(home.flag_repo)
    assert await policy.required(
        "fetch_url", Risk.READ_EXTERNAL, guild_id=5, channel_id=6, user_id=1
    )
    assert view.required["links"] is True

    [links] = [
        c for c in view.walk_children() if getattr(c, "custom_id", "") == "admin:approve:links"
    ]
    await links.callback(FakeInteraction())
    assert not await policy.required(
        "fetch_url", Risk.READ_EXTERNAL, guild_id=5, channel_id=6, user_id=1
    )


async def test_approval_overrides_are_staff_only(catalog: Catalog, home: Home) -> None:
    from shield_ai.adapters.discord.admin import ApprovalOverrideView

    view = ApprovalOverrideView(await _flags_panel(catalog, home))
    stranger = FakeInteraction(user_id=99)
    assert not await view.interaction_check(stranger)  # type: ignore[arg-type]
    assert stranger.response.sent[0][0] == DENIED


def test_vendor_pick_hides_empty_later_line(catalog: Catalog, home: Home) -> None:
    """內建廠商都有適配器時，不顯示空的「之後支援：。」（#307）。"""
    pick = VendorPick(AdminPanel(catalog, no_discover, "developer", home, IDLE))
    assert "之後支援" not in _text(pick)


async def test_disable_delegate(catalog: Catalog, home: Home) -> None:
    panel = await _flags_panel(catalog, home, layer="guild")
    assert "派子 Agent" in _text(panel)
    await _pick_feature(panel, "delegate")
    await panel._flag_set(False, FakeInteraction())  # type: ignore[arg-type]
    assert not await home.flags.enabled(
        "tools.delegate", guild_id=GUILD, channel_id=None, user_id=None
    )


async def test_balance_picker(
    catalog: Catalog, home: Home, monkeypatch: pytest.MonkeyPatch
) -> None:
    from decimal import Decimal

    from shield_ai.providers.balance import Balance

    panel = AdminPanel(catalog, no_discover, "developer", home, IDLE)
    provider = catalog.providers()[0]
    lookup = AsyncMock(
        return_value=[("et-1", [Balance(Decimal("1.23"), "USD")]), ("et-2", "HTTP 401")]
    )
    monkeypatch.setattr(catalog.key_pool(provider.id), "balances", lookup)
    start = FakeInteraction()
    await panel._balance(start)  # type: ignore[arg-type]
    assert start.response.sent_kwargs[0]["ephemeral"]
    pick = start.response.sent[0][1]
    lookup.assert_not_called()
    for rows, note in [
        (lookup.return_value, "剩餘 1.23 USD"),
        (None, "這家不提供查詢"),
        ([], "尚未設定金鑰"),
    ]:
        lookup.return_value = rows
        interaction = FakeInteraction(values=[str(provider.id)])
        await pick._picked(interaction)
        (view,) = interaction.original
        text = json.dumps(view.to_components(), ensure_ascii=False)
        assert note in text and "sk-secret" not in text
        if rows:
            assert "…et-1" in text and "…et-2" in text and "HTTP 401" in text
        assert "admin:balance_provider" in text


async def test_balance_pages_do_not_repeat_requests(
    catalog: Catalog, home: Home, monkeypatch: pytest.MonkeyPatch
) -> None:
    panel = AdminPanel(catalog, no_discover, "developer", home, IDLE)
    provider = catalog.providers()[0]
    lookup = AsyncMock(return_value=[(f"{i:04}", "HTTP 429") for i in range(100)])
    monkeypatch.setattr(catalog.key_pool(provider.id), "balances", lookup)
    pick = ProviderPick(panel, [provider], purpose="balance")
    interaction = FakeInteraction(values=[str(provider.id)])
    await pick._picked(interaction)  # type: ignore[arg-type]
    (first,) = interaction.original
    assert "…0000" in str(first.to_components()) and "…0099" not in str(first.to_components())
    nxt = next(item for item in first.walk_children() if getattr(item, "label", "") == "下一頁")
    await nxt.callback(interaction)
    (second,) = interaction.response.edited
    assert "…0099" in str(second.to_components())
    lookup.assert_awaited_once()


# ── 💳 計費（#318 PR C）；畫面本身在 test_billing_admin.py ──


async def test_open_billing_from_plans(catalog: Catalog, home: Home) -> None:
    panel = await _plans_panel(catalog, home)
    assert within_limits(panel)
    [button] = [c for c in panel.walk_children() if "計費" in (getattr(c, "label", None) or "")]
    click = FakeInteraction()
    await button.callback(click)  # type: ignore[attr-defined]
    view = click.response.sent[0][1]
    assert "### 💳 計費" in _text(view)
    assert not await view.interaction_check(FakeInteraction(user_id=99))


async def test_model_price_from_capabilities(catalog: Catalog, home: Home) -> None:
    from shield_ai.storage.tiers import TierInfo

    await home.billing.save_tier(TierInfo("plus", "進階", 1, 5, True), actor_id=OWNER)
    panel = AdminPanel(catalog, no_discover, "developer", home, IDLE)
    model = catalog.models()[0]
    view = ManageView(panel, catalog.providers()[0].id)
    await view._picked(FakeInteraction(values=[str(model.id)]))  # type: ignore[arg-type]
    assert "倍率 ×1 ・ 最低等級：不限" in _text(view) and within_limits(view)
    click = FakeInteraction()
    await view._price(click)  # type: ignore[arg-type]
    [modal] = click.response.modals
    fill(modal, multiplier="2")
    modal.tier._values = ["plus"]
    await modal.on_submit(FakeInteraction())
    assert "倍率 ×2 ・ 最低等級：進階" in _text(view)


async def test_skill_review_from_moderation_page(catalog: Catalog, home: Home) -> None:
    """🧩 技能審核（#651）：總覽顯示數量，審查頁的按鈕另外開清單；不是 Developer 不能按。"""
    draft = SkillDraft("週報", "整理週報時使用", "先問期間")
    assert await home.skills.save(1, draft, guild_id=None, channel_id=1) is None
    [mine] = await home.skills.owned(1)
    assert await home.skills.share(1, mine.id, GUILD) is None
    status = await home.status()
    assert "🧩 技能審核：**1 個等待中**" in home_text(status)
    assert "技能審核" not in home_text(IDLE)

    panel = AdminPanel(catalog, no_discover, "developer", home, status)
    interaction: Any = FakeInteraction()
    await panel._mod_skills(interaction)
    view = interaction.response.sent[0][1]
    assert "等待審核：1 個" in _text(view)
    stranger: Any = FakeInteraction(user_id=OWNER + 1)
    assert not await view.interaction_check(stranger)
