"""自訂助理的面板、`/設定` 的入口與 `/問` 的「助理」（01 §5.11、#724）。"""

from types import SimpleNamespace
from typing import Any

import discord
import pytest
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from shield_ai.adapters.discord.assistants import (
    EMPTY_DRAFT,
    NOT_OPEN,
    USUAL,
    USUAL_MODEL,
    AssistantModal,
    AssistantPanel,
    AssistantsEntry,
)
from shield_ai.adapters.discord.commands import AskModal, make_ask_command
from shield_ai.adapters.discord.settings import make_settings_opener
from shield_ai.agent.inbound import Scope
from shield_ai.assistants import AssistantDraft, UserAssistants
from shield_ai.assistants.custom import BAD_NAME, MAX_PER_USER, MISSING, PLAIN
from shield_ai.control.billing import Allowance
from shield_ai.memory.profile import ProfileStore
from shield_ai.storage.assistants import AssistantRepo, user_key
from shield_ai.storage.catalog import CatalogRepo, ModelRecord, NewModel, NewProvider
from shield_ai.storage.tiers import TierInfo

ME, OTHER = 1, 2
HERE = Scope(channel_id=8, guild_id=7)
Sessions = async_sessionmaker[AsyncSession]


class Flags:
    def __init__(self, on: bool = True) -> None:
        self.on = on

    async def enabled(self, key: str, **_: Any) -> bool:
        return self.on


class FakeCatalog:
    """只有面板用到的部分。"""

    def __init__(self) -> None:
        self.models = {
            1: SimpleNamespace(id=1, name="a/Flash", min_tier=None, on=True),
            2: SimpleNamespace(id=2, name="a/Pro", min_tier="plus", on=True),
            3: SimpleNamespace(id=3, name="a/Old", min_tier=None, on=False),
        }

    def chat_models(self) -> tuple[Any, ...]:
        return tuple(m for m in self.models.values() if m.on)

    def model(self, model_id: int) -> Any:
        return self.models.get(model_id)

    def usable(self, model: Any) -> bool:
        return bool(model.on)

    def label(self, model: ModelRecord | Any) -> str:
        return str(model.name)


class FakeAccount:
    def __init__(self, allowance: Allowance | None = None) -> None:
        self.now = allowance

    async def allowance(self, *_: Any) -> Allowance | None:
        return self.now


class FakeInteraction:
    """記下每次回應；`values` 是下拉選單選的。"""

    def __init__(self, user_id: int = ME, *values: str) -> None:
        self.user = SimpleNamespace(
            id=user_id, name="u", global_name=None, display_name="u", roles=[], bot=False
        )
        self.guild_id, self.channel_id = 7, 8
        self.channel = SimpleNamespace(id=8)
        self.context = SimpleNamespace(dm_channel=False)
        self.data = {"values": list(values)}
        self.calls: list[tuple[str, Any]] = []
        self.response = self

    async def send_message(self, content: str | None = None, **kwargs: Any) -> None:
        self.calls.append(("send", kwargs.get("view") or content))
        assert kwargs["ephemeral"] is True

    async def edit_message(self, *, view: Any) -> None:
        self.calls.append(("edit", text(view)))

    async def edit_original_response(self, *, view: Any) -> None:
        self.calls.append(("final", text(view)))

    async def send_modal(self, modal: Any) -> None:
        self.calls.append(("modal", modal))


def text(view: discord.ui.LayoutView) -> str:
    return "\n".join(
        i.content for i in view.walk_children() if isinstance(i, discord.ui.TextDisplay)
    )


def buttons(view: discord.ui.LayoutView) -> dict[str, discord.ui.Button[Any]]:
    return {str(i.label): i for i in view.walk_children() if isinstance(i, discord.ui.Button)}


@pytest.fixture
async def assistants(db_sessions: Sessions, catalog_repo: CatalogRepo) -> UserAssistants:
    # 助理的模型是外鍵：資料表裡要有 `FakeCatalog` 的三個編號
    models = tuple(NewModel(name, name, "chat") for name in ("Flash", "Pro", "Old"))
    provider = NewProvider("a", "openai_chat", "https://a", "A", models)
    await catalog_repo.seed_if_empty([provider], {})
    return UserAssistants(AssistantRepo(db_sessions), None, None, flags=Flags())


async def add(assistants: UserAssistants, name: str, user: int = ME, **kwargs: Any) -> int:
    draft = AssistantDraft(name, "🎓", "有耐心", **kwargs)
    assert await assistants.save(user, draft, guild_id=None, channel_id=0) is None
    return next(a.id for a in await assistants.owned(user) if a.name == name)


async def nothing() -> None:
    pass


async def opened(assistants: UserAssistants, account: FakeAccount | None = None) -> AssistantPanel:
    view = AssistantPanel(assistants, FakeCatalog(), account or FakeAccount(), HERE, nothing)  # type: ignore[arg-type]
    return await view.reload(ME)


async def press(view: AssistantPanel, label: str, user_id: int = ME) -> FakeInteraction:
    interaction = FakeInteraction(user_id)
    await buttons(view)[label].callback(interaction)  # type: ignore[arg-type]
    return interaction


async def pick(view: AssistantPanel, key: str) -> None:
    await view._pick(FakeInteraction(ME, key))  # type: ignore[arg-type]


def fill(modal: AssistantModal, name: str, model: str = USUAL, icon: str = "") -> AssistantModal:
    modal.name._value, modal.icon._value, modal.persona._value = name, icon, "有耐心"
    modal.model._values = [model]
    return modal


async def test_create_then_use_here_then_reset(assistants: UserAssistants) -> None:
    view = await opened(assistants)
    assert PLAIN in text(view) and set(buttons(view)) == {"建立"}

    [(kind, modal)] = (await press(view, "建立")).calls
    assert kind == "modal" and isinstance(modal, AssistantModal)
    sent = FakeInteraction()
    await fill(modal, "英文老師", "1").on_submit(sent)  # type: ignore[arg-type]
    # 先回應（3 秒期限）再審查，最後更新同一個面板，並選好剛建立的
    assert [c[0] for c in sent.calls] == ["edit", "final"]
    assert "已儲存" in sent.calls[1][1] and "### 🤖 英文老師" in sent.calls[1][1]
    [saved] = await assistants.owned(ME)
    assert (saved.icon, saved.model_id) == ("🤖", 1)

    used = await press(view, "在這裡都用它")
    assert "這裡目前使用：**🤖 英文老師**" in used.calls[0][1]
    assert buttons(view)["在這裡都用它"].disabled
    assert await assistants.chosen(ME, HERE) == saved
    # 只影響自己、只影響這裡
    assert await assistants.chosen(OTHER, HERE) is None
    assert await assistants.chosen(ME, Scope(channel_id=9, guild_id=7)) is None

    reset = await press(view, "這裡改回一般的輝盾")
    assert PLAIN in reset.calls[0][1] and await assistants.chosen(ME, HERE) is None


async def test_rejected_form_can_be_continued(assistants: UserAssistants) -> None:
    view = await opened(assistants)
    modal = AssistantModal(view, EMPTY_DRAFT, None, await view._models(FakeInteraction(), None))  # type: ignore[arg-type]
    sent = FakeInteraction()
    await fill(modal, "有 空白").on_submit(sent)  # type: ignore[arg-type]
    assert BAD_NAME in sent.calls[-1][1] and await assistants.owned(ME) == []
    [(_, again)] = (await press(view, "繼續編輯")).calls
    assert again.name.default == "有 空白" and again.persona.default == "有耐心"
    # 停用或不存在的模型不能存
    await fill(again, "老師", "3").on_submit(sent)
    assert "這個模型目前不能使用" in sent.calls[-1][1] and await assistants.owned(ME) == []
    await fill(again, "老師").on_submit(sent)
    assert "已儲存" in sent.calls[-1][1] and "繼續編輯" not in buttons(view)


async def test_edit_and_delete(assistants: UserAssistants) -> None:
    teacher = await add(assistants, "老師", model_id=3)
    assert await assistants.choose(ME, HERE, user_key(teacher))
    view = await opened(assistants)
    await pick(view, user_key(teacher))
    assert "a/Old（目前停用" in text(view)

    [(_, modal)] = (await press(view, "修改")).calls
    await fill(modal, "教授", icon="🦉").on_submit(FakeInteraction())
    assert [(a.id, a.name, a.icon) for a in await assistants.owned(ME)] == [(teacher, "教授", "🦉")]

    await press(view, "刪除")  # 第一次只是確認
    assert len(await assistants.owned(ME)) == 1
    gone = await press(view, "確定刪除")
    assert "已刪除" in gone.calls[0][1] and PLAIN in gone.calls[0][1]
    assert await assistants.owned(ME) == []


async def test_deleted_elsewhere_and_full(assistants: UserAssistants) -> None:
    ids = [await add(assistants, f"a{i}") for i in range(MAX_PER_USER)]
    view = await opened(assistants)
    assert buttons(view)["建立"].disabled
    await pick(view, user_key(ids[0]))
    stale = buttons(view)
    await assistants.delete(ME, ids[0])
    for label in ("在這裡都用它", "修改"):
        interaction = FakeInteraction()
        await stale[label].callback(interaction)  # type: ignore[arg-type]
        assert MISSING in interaction.calls[0][1], label
    # 別人的編號當成不存在
    theirs = await add(assistants, "別人的", OTHER)
    assert not await assistants.choose(ME, HERE, user_key(theirs))


async def test_copy_a_builtin_assistant(assistants: UserAssistants) -> None:
    view = await opened(assistants)
    await pick(view, "builtin.english")
    # 內建的不能修改、刪除
    assert set(buttons(view)) == {"在這裡都用它", "複製一份來改", "建立"}
    assert "有耐心的英文老師" in text(view)

    [(_, modal)] = (await press(view, "複製一份來改")).calls
    assert modal.name.default == "英文老師" and modal.icon.default == "🎓"
    await fill(modal, "英文老師").on_submit(FakeInteraction())
    [mine] = await assistants.owned(ME)
    assert mine.persona == "有耐心" and "修改" in buttons(view)  # 換成自己的那一個


async def test_models_follow_tier(assistants: UserAssistants) -> None:
    free = TierInfo("free", "免費", 0, 3, True)
    allowance = Allowance(free, ("free",), 0)
    view = await opened(assistants, FakeAccount(allowance))

    async def listed(current: int | None) -> list[tuple[str, bool]]:
        options = await view._models(FakeInteraction(), current)  # type: ignore[arg-type]
        return [(o.label, o.default) for o in options]

    assert await listed(None) == [(USUAL_MODEL, True), ("a/Flash", False)]
    # 原本選的就算等級不夠也列出來，改別的欄位時才不會被換掉
    assert await listed(2) == [(USUAL_MODEL, False), ("a/Pro", True), ("a/Flash", False)]


async def test_closed_flag(db_sessions: Sessions) -> None:
    closed = UserAssistants(AssistantRepo(db_sessions), None, None, flags=Flags(False))
    await add(closed, "老師")
    interaction = FakeInteraction()
    entry = AssistantsEntry(closed, FakeCatalog(), FakeAccount())  # type: ignore[arg-type]
    assert await entry.using(interaction) is None  # type: ignore[arg-type]
    await entry.open(interaction, nothing)  # type: ignore[arg-type]
    assert interaction.calls == [("send", NOT_OPEN)]
    assert await closed.names(ME, HERE) == []


async def test_ask_option_lists_mine_and_survives_the_modal(assistants: UserAssistants) -> None:
    for name in ("英文老師", "程式助教"):
        await add(assistants, name)
    await add(assistants, "別人的", OTHER)
    ask = make_ask_command(lambda *a, **k: None, assistants)  # type: ignore[arg-type,return-value]
    complete = ask._params["assistant"].autocomplete
    found = await complete(FakeInteraction(), "老師")  # type: ignore[misc,operator,arg-type]
    assert [c.value for c in found] == ["英文老師"]  # 自己的蓋過內建的
    interaction = FakeInteraction()
    await ask.callback(interaction, None, None, "英文老師")  # type: ignore[call-arg,arg-type]
    [(_, modal)] = interaction.calls
    assert isinstance(modal, AskModal) and modal._assistant == "英文老師"


async def test_ask_modal_has_assistant_menu(assistants: UserAssistants) -> None:
    """`/問` 不填內容：輸入框裡可以選助理，預設照這裡的設定。"""
    asked: list[str | None] = []

    class Handle:
        async def refusal(self, inbound: Any) -> str:
            asked.append(inbound.assistant)
            return "停在這裡"

    assert await assistants.choose(ME, HERE, "builtin.english")
    ask = make_ask_command(Handle(), assistants)  # type: ignore[arg-type]
    interaction = FakeInteraction()
    await ask.callback(interaction, None, None, None)  # type: ignore[call-arg,arg-type]
    [(_, modal)] = interaction.calls
    menu = modal.assistants
    assert [o.label for o in menu.options][:2] == ["照這裡的設定（🎓 英文老師）", "🎓 英文老師"]
    modal.content._value = "你好"
    for value in (menu.options[0].value, "程式助教"):
        menu._values = [value]
        await modal.on_submit(FakeInteraction())
    assert asked == [None, "程式助教"]


async def test_settings_page_shows_and_opens_assistants(
    assistants: UserAssistants, db_sessions: Sessions
) -> None:
    entry = AssistantsEntry(assistants, FakeCatalog(), FakeAccount())  # type: ignore[arg-type]
    origin = FakeInteraction()
    await make_settings_opener(ProfileStore(db_sessions), assistants=entry)(origin)  # type: ignore[arg-type]
    settings = origin.calls[0][1]
    settings.page = settings.panel.page("model", "user")
    assert f"助理：**{PLAIN}**" in text(settings.render())

    pressed = FakeInteraction()
    await buttons(settings)["選擇與管理助理"].callback(pressed)
    panel = pressed.calls[0][1]
    await pick(panel, "builtin.english")
    await press(panel, "在這裡都用它")
    # 設定頁也跟著更新
    assert origin.calls[-1][0] == "final" and "助理：**🎓 英文老師**" in origin.calls[-1][1]
