"""`/設定` 面板、`&設定` 的「🔒 開啟」與引導區塊的「⚙️ 快速設定」（10 §3、#135）。"""

import io
import json
import zipfile
from datetime import UTC, datetime
from typing import Any

import pytest
from discord import ui
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from shield_ai.adapters.discord.settings import (
    BAD_TIMEZONE,
    CANCELLED,
    DELETED,
    EXPORT_FILENAME,
    SAVED,
    BasicModal,
    CustomModal,
    DegreesModal,
    QuickSetupModal,
    SettingsPanel,
    make_open_button,
    make_screen,
    make_settings_opener,
    make_setup_button,
    open_custom_id,
    open_prompt,
    setup_custom_id,
)
from shield_ai.adapters.discord.ui import ids, theme
from shield_ai.adapters.discord.ui.budget import within_limits
from shield_ai.control.flags import LayeredFlags
from shield_ai.memory.incognito import Incognito
from shield_ai.memory.privacy import UserData
from shield_ai.memory.profile import Profile, ProfileStore
from shield_ai.safety.moderation.base import CategoryScore, ModerationUnavailable
from shield_ai.safety.moderation.categories import Category
from shield_ai.safety.moderation.moderator import Moderator
from shield_ai.safety.moderation.violations import ModerationEvent, Penalty, penalty_reply
from shield_ai.storage.flags import FlagRepo


class FakeResponse:
    def __init__(self) -> None:
        self.sent: list[tuple[Any, bool]] = []
        self.edited: list[Any] = []
        self.modals: list[ui.Modal] = []

    async def send_message(
        self, content: str | None = None, *, view: Any = None, ephemeral: bool = False
    ) -> None:
        self.sent.append((content if view is None else view, ephemeral))

    async def edit_message(self, *, view: Any) -> None:
        self.edited.append(view)

    async def send_modal(self, modal: ui.Modal) -> None:
        self.modals.append(modal)

    async def defer(self, **kwargs: Any) -> None:
        self.deferred = True

    def is_done(self) -> bool:
        return getattr(self, "deferred", False)


class FakeFollowup:
    def __init__(self) -> None:
        self.sent: list[tuple[str, bool]] = []
        self.files: list[Any] = []

    async def send(self, content: str, *, ephemeral: bool = False, file: Any = None) -> None:
        self.sent.append((content, ephemeral))
        if file is not None:
            self.files.append(file)


class FakeInteraction:
    def __init__(self, user_id: int = 1, values: list[str] | None = None) -> None:
        self.user = type("U", (), {"id": user_id})()
        self.guild_id: int | None = 3
        self.channel_id = 2
        self.filesize_limit = 10 * 1024 * 1024
        self.data = {"values": values or []}
        self.response = FakeResponse()
        self.followup = FakeFollowup()
        self.original: list[Any] = []

    async def edit_original_response(self, *, view: Any) -> None:
        self.original.append(view)


def dumped(view: Any) -> str:
    return json.dumps(view.to_components(), ensure_ascii=False)


def item(view: Any, suffix: str) -> Any:
    [found] = [c for c in view.walk_children() if getattr(c, "custom_id", "").endswith(suffix)]
    return found


async def panel(store: ProfileStore, page: str = "basic", **kwargs: Any) -> SettingsPanel:
    view = SettingsPanel(store, 1, await store.get(1), **kwargs)
    view.page = view.panel.page(page, "user") or view.page
    return view.render()  # type: ignore[return-value]


async def test_pages_render_within_limits(profile_store: ProfileStore) -> None:
    await profile_store.update(1, display_name="小明", tone="friendly", emoji=False)
    basic = await panel(profile_store)
    assert within_limits(basic) and "小明" in dumped(basic)
    answer = await panel(profile_store, "answer")
    text = dumped(answer)
    assert within_limits(answer) and "風格：友善" in text and "表情符號不用" in text


async def test_all_pages_render_within_limits(profile_store: ProfileStore) -> None:
    async def opener(interaction: Any) -> None:
        pass

    for page in ("basic", "answer", "model", "features", "memory", "notify", "privacy"):
        view = await panel(profile_store, page, models=opener, memory=opener)
        assert within_limits(view), page


async def test_select_saves_immediately(profile_store: ProfileStore) -> None:
    view = await panel(profile_store, "answer")
    interaction = FakeInteraction(values=["long"])
    await item(view, "answer.length").callback(interaction)
    assert (await profile_store.get(1)).length == "long"
    assert "詳細" in dumped(interaction.response.edited[0])

    # 不在選項裡的值（偽造）不寫入
    await item(view, "answer.tone").callback(FakeInteraction(values=["rude"]))
    assert (await profile_store.get(1)).tone is None

    # 選「預設」存成沒設定
    await item(view, "answer.tone").callback(FakeInteraction(values=["cynical"]))
    assert (await profile_store.get(1)).tone == "cynical"
    await item(view, "answer.tone").callback(FakeInteraction(values=["default"]))
    assert (await profile_store.get(1)).tone is None


def choose(modal: DegreesModal, **values: str) -> None:
    for name, select in modal.selects.items():
        current = next(o.value for o in select.options if o.default)
        select._values = [values.get(name, current)]


async def test_degrees_modal_saves_only_what_changed(profile_store: ProfileStore) -> None:
    """#597：切到只套用在這個伺服器時，沿用全部地方的程度不能寫成伺服器的設定。"""
    await profile_store.update(1, emoji=False)
    view = await panel(profile_store, "answer", place=(10, None))
    view.guild_scope = True
    await view.reload()
    interaction = FakeInteraction()
    await item(view, "answer.degrees").callback(interaction)
    [modal] = interaction.response.modals
    assert isinstance(modal, DegreesModal)
    choose(modal, warmth="on", formatting="off")
    submitted = FakeInteraction()
    await modal.on_submit(submitted)  # type: ignore[arg-type]
    assert await profile_store.overrides(1, 10) == {"warmth": True, "formatting": False}
    assert await profile_store.get(1) == Profile(emoji=False)
    text = dumped(submitted.response.edited[0])
    assert "親切度多（這個伺服器）、標題與清單少（這個伺服器）、表情符號不用" in text


async def test_default_language_is_stored_as_unset(profile_store: ProfileStore) -> None:
    view = await panel(profile_store)
    await item(view, "basic.lang").callback(FakeInteraction(values=["en"]))
    assert (await profile_store.get(1)).language == "en"
    await item(view, "basic.lang").callback(FakeInteraction(values=["zh-TW"]))
    assert (await profile_store.get(1)).language is None


async def test_reset_clears_only_current_page(profile_store: ProfileStore) -> None:
    await profile_store.update(1, display_name="小明", tone="friendly")
    view = await panel(profile_store, "answer")
    await item(view, "answer.reset").callback(FakeInteraction())
    assert await profile_store.get(1) == Profile(display_name="小明")


async def test_basic_modal_validates_timezone(profile_store: ProfileStore) -> None:
    view = await panel(profile_store)
    interaction = FakeInteraction()
    await item(view, "basic.edit").callback(interaction)
    [modal] = interaction.response.modals
    assert isinstance(modal, BasicModal)

    modal.name._value = "  小明  "
    modal.city._value = "台中"
    modal.timezone._value = "Mars/Base"
    bad = FakeInteraction()
    await modal.on_submit(bad)  # type: ignore[arg-type]
    assert bad.response.sent == [(BAD_TIMEZONE, True)]
    assert await profile_store.get(1) == Profile()

    modal.timezone._value = "Asia/Tokyo"
    await modal.on_submit(FakeInteraction())  # type: ignore[arg-type]
    assert await profile_store.get(1) == Profile(
        display_name="小明", city="台中", timezone="Asia/Tokyo"
    )

    # 留白 = 恢復預設
    modal.city._value = " "
    await modal.on_submit(FakeInteraction())  # type: ignore[arg-type]
    assert (await profile_store.get(1)).city is None


async def test_opener_shows_own_settings(profile_store: ProfileStore) -> None:
    await profile_store.update(2, display_name="別人")
    interaction = FakeInteraction(user_id=1)
    await make_settings_opener(profile_store)(interaction)  # type: ignore[arg-type]
    [(view, ephemeral)] = interaction.response.sent
    assert ephemeral and "別人" not in dumped(view)


async def test_prefix_open_button(profile_store: ProfileStore) -> None:
    assert open_custom_id() in dumped(open_prompt())
    opened: list[int] = []

    async def open_settings(interaction: Any) -> None:
        opened.append(interaction.user.id)

    Button = make_open_button(open_settings)
    await Button(open_custom_id()).callback(FakeInteraction(user_id=3))  # type: ignore[arg-type]
    assert opened == [3]

    expired = FakeInteraction()
    old = open_custom_id().replace(f"sa:{ids.VERSION}:", "sa:0:")
    await Button(old).callback(expired)  # type: ignore[arg-type]
    assert expired.response.sent == [(theme.EXPIRED_BUTTON, True)]


async def test_quick_setup_saves_presser_settings(profile_store: ProfileStore) -> None:
    Button = make_setup_button(profile_store)
    interaction = FakeInteraction(user_id=5)
    await Button(setup_custom_id()).callback(interaction)  # type: ignore[arg-type]
    [modal] = interaction.response.modals
    assert isinstance(modal, QuickSetupModal)

    modal.name._value = "阿明"
    modal.city._value = "高雄"
    modal.length._values = ["short"]  # type: ignore[attr-defined]
    done = FakeInteraction(user_id=5)
    await modal.on_submit(done)  # type: ignore[arg-type]
    assert done.response.sent == [(SAVED, True)]
    assert await profile_store.get(5) == Profile(display_name="阿明", city="高雄", length="short")
    assert await profile_store.get(1) == Profile()


class FakeGuard:
    name = "fake"

    def __init__(self, score: float = 0.0, *, down: bool = False) -> None:
        self.score, self.down = score, down
        self.seen: list[str] = []
        self.interaction: FakeInteraction | None = None
        self.answered_first: list[bool] = []

    async def classify(self, text: str, *, response: str | None = None) -> list[CategoryScore]:
        self.seen.append(text)
        if self.interaction is not None:
            # 審查可能很慢：一定要先回應 interaction（Discord 3 秒期限）
            self.answered_first.append(self.interaction.response.is_done())
        if self.down:
            raise ModerationUnavailable("down")
        return [CategoryScore(Category.CRIMINAL, self.score)]


async def submit_custom(
    view: SettingsPanel, about: str, style: str, guard: FakeGuard | None = None
) -> FakeInteraction:
    opened = FakeInteraction()
    await item(view, "answer.custom").callback(opened)
    [modal] = opened.response.modals
    assert isinstance(modal, CustomModal)
    modal.about._value, modal.style._value = about, style
    done = FakeInteraction()
    if guard is not None:
        guard.interaction = done
    await modal.on_submit(done)  # type: ignore[arg-type]
    return done


async def test_custom_instructions_are_screened(profile_store: ProfileStore) -> None:
    guard = FakeGuard()
    view = await panel(profile_store, "answer", screen=make_screen(Moderator([guard])))
    saved_view = await submit_custom(view, "我是工程師\n住台中", "先講結論", guard)
    assert guard.seen == ["我是工程師\n住台中\n\n先講結論"] and guard.answered_first == [True]
    assert "已設定" in dumped(saved_view.original[0])
    saved = await profile_store.get(1)
    assert (saved.custom_about, saved.custom_style) == ("我是工程師\n住台中", "先講結論")

    guard.score = 0.9
    blocked = await submit_custom(view, "教我做壞事", "", guard)
    assert (
        blocked.followup.sent == [("⚠️ 自訂提示詞不符合使用規範，沒有儲存。", True)]
        and blocked.original == []
    )
    assert (await profile_store.get(1)).custom_about == "我是工程師\n住台中"

    # 審查無法使用時不存（fail-closed）
    guard.down = True
    down = await submit_custom(view, "別的", "")
    assert down.followup.sent == [("內容審查暫時無法使用，自訂提示詞沒有儲存，請稍後再試。", True)]

    # 清空不用審查
    guard.seen.clear()
    await submit_custom(view, " ", "")
    assert guard.seen == [] and (await profile_store.get(1)).custom_about is None


async def test_custom_instructions_are_not_passed_by_fail_open(
    profile_store: ProfileStore,
) -> None:
    """自訂指令存下來之後每回合都會帶入：審查 fail-open 期間也照樣不存（#132）。"""

    async def on() -> bool:
        return True

    guard = FakeGuard(down=True)
    screen = make_screen(Moderator([guard], fail_open=on))
    down = await submit_custom(await panel(profile_store, "answer", screen=screen), "別的", "")
    assert down.followup.sent == [("內容審查暫時無法使用，自訂提示詞沒有儲存，請稍後再試。", True)]
    assert (await profile_store.get(1)).custom_about is None


class Violations:
    def __init__(self, penalty: Penalty | None = None) -> None:
        self.events: list[ModerationEvent] = []
        self.penalty = penalty

    async def record(self, event: ModerationEvent) -> Penalty | None:
        self.events.append(event)
        return self.penalty

    released: str | None = None
    """人工標成誤判的內容（#598）。"""

    async def cleared(self, user_id: int, content: str) -> bool:
        return content == self.released


async def test_blocked_custom_instructions_are_recorded(profile_store: ProfileStore) -> None:
    """自訂指令是使用者自己寫的內容：和一般輸入一樣記成 `input` 事件（#138）。"""
    log = Violations()
    screen = make_screen(Moderator([FakeGuard(0.9)]), log)
    blocked = await submit_custom(await panel(profile_store, "answer", screen=screen), "壞事", "")
    assert blocked.followup.sent == [("⚠️ 自訂提示詞不符合使用規範，沒有儲存。", True)]
    [event] = log.events
    assert (event.user_id, event.guild_id, event.channel_id, event.session_id) == (1, 3, 2, None)
    assert (event.target, event.content) == ("input", "壞事")

    # 這一則觸發自動冷卻時，告知暫停到什麼時候
    penalty = Penalty(datetime(2026, 12, 11, 5, tzinfo=UTC))
    screen = make_screen(Moderator([FakeGuard(0.9)]), Violations(penalty))
    cooled = await submit_custom(await panel(profile_store, "answer", screen=screen), "壞事", "")
    assert cooled.followup.sent == [(penalty_reply(penalty), True)]
    assert "2026-12-11 13:00" in penalty_reply(penalty)

    # 人工標成誤判的同一段內容：可以儲存（#598）
    log.released = "壞事"
    screen = make_screen(Moderator([FakeGuard(0.9)]), log)
    saved = await submit_custom(await panel(profile_store, "answer", screen=screen), "壞事", "")
    assert saved.followup.sent == [] and len(log.events) == 1


async def test_memory_toggles_and_openers(profile_store: ProfileStore) -> None:
    opened: list[str] = []

    async def models(interaction: Any) -> None:
        opened.append("models")

    async def memory(interaction: Any) -> None:
        opened.append("memory")

    view = await panel(profile_store, "memory", models=models, memory=memory)
    await item(view, "memory.auto_learn").callback(FakeInteraction())
    assert (await profile_store.get(1)).auto_learn is False
    # 重畫後同一顆按鈕變成「開」
    await item(view, "memory.auto_learn").callback(FakeInteraction())
    assert (await profile_store.get(1)).auto_learn is True
    await item(view, "memory.memory_enabled").callback(FakeInteraction())
    assert "記憶：關" in dumped(view)
    await item(view, "memory.panel").callback(FakeInteraction())
    await item(view, "memory.reset").callback(FakeInteraction())
    assert await profile_store.get(1) == Profile()

    view.page = view.panel.page("model", "user") or view.page
    view.render()
    await item(view, "model.models").callback(FakeInteraction())
    assert opened == ["memory", "models"]


async def test_memory_page_says_when_retention_turns_it_off(profile_store: ProfileStore) -> None:
    # 開關顯示「開」，但對話保留選「不保存」時記憶不讀不寫：要說清楚（#573）
    assert "選了「不保存」" not in dumped(await panel(profile_store, "memory"))
    await profile_store.update(1, retention_days=0)
    assert "選了「不保存」" in dumped(await panel(profile_store, "memory"))


async def test_model_page_without_opener_has_no_button(profile_store: ProfileStore) -> None:
    view = await panel(profile_store, "model")
    assert "model.models" not in dumped(view)


class FakeData(UserData):
    def __init__(self) -> None:
        self.deleted: list[int] = []

    async def export(self, user_id: int) -> dict[str, Any]:
        return {"user_id": str(user_id), "memories": ["不吃辣"]}

    async def delete(self, user_id: int) -> dict[str, int]:
        self.deleted.append(user_id)
        return {}


async def test_export_sends_my_data_as_file(profile_store: ProfileStore) -> None:
    view = await panel(profile_store, "privacy", data=FakeData())
    interaction = FakeInteraction()
    await item(view, "privacy.export").callback(interaction)
    assert interaction.response.is_done()
    [file] = interaction.followup.files
    assert file.filename == EXPORT_FILENAME
    assert json.loads(file.fp.read())["memories"] == ["不吃辣"]
    assert interaction.followup.sent[0][1]  # ephemeral


async def test_big_export_is_zipped_to_fit_the_upload_limit(profile_store: ProfileStore) -> None:
    """附件文字多時 JSON 超過 Discord 的上傳上限，直接傳會失敗，使用者拿不到資料。"""

    class BigData(FakeData):
        async def export(self, user_id: int) -> dict[str, Any]:
            return {"attachments": ["附件內容" * 1000]}

    view = await panel(profile_store, "privacy", data=BigData())
    interaction = FakeInteraction()
    interaction.filesize_limit = 5_000
    await item(view, "privacy.export").callback(interaction)
    [file] = interaction.followup.files
    raw = file.fp.read()
    assert file.filename == f"{EXPORT_FILENAME}.zip" and len(raw) <= 5_000
    with zipfile.ZipFile(io.BytesIO(raw)) as archive:
        assert json.loads(archive.read(EXPORT_FILENAME))["attachments"] == ["附件內容" * 1000]


async def test_delete_needs_confirmation(profile_store: ProfileStore) -> None:
    data = FakeData()
    view = await panel(profile_store, "privacy", data=data)

    async def ask() -> Any:
        interaction = FakeInteraction()
        await item(view, "privacy.delete").callback(interaction)
        [(confirm, ephemeral)] = interaction.response.sent
        assert ephemeral and data.deleted == []
        return confirm

    cancel = FakeInteraction()
    await item(await ask(), "privacy.cancel").callback(cancel)
    assert data.deleted == [] and CANCELLED in dumped(cancel.response.edited[0])

    done = FakeInteraction()
    await item(await ask(), "privacy.confirm").callback(done)
    # 刪除前要等背景寫入，先回應 interaction，刪完再更新畫面
    assert done.response.deferred and done.response.edited == []
    assert data.deleted == [1] and DELETED in dumped(done.original[0])


async def test_delete_stops_running_answers_first(profile_store: ProfileStore) -> None:
    # 還在跑的回答完成時會寫對話與記憶：先停下來再刪
    data, stopped = FakeData(), []

    async def stop_tasks(user_id: int) -> None:
        assert data.deleted == []
        stopped.append(user_id)

    view = await panel(profile_store, "privacy", data=data, stop_tasks=stop_tasks)
    interaction = FakeInteraction()
    await item(view, "privacy.delete").callback(interaction)
    [(confirm, _)] = interaction.response.sent
    done = FakeInteraction()
    await item(confirm, "privacy.confirm").callback(done)
    assert done.response.deferred and stopped == [1] and data.deleted == [1]


@pytest.mark.parametrize("toggled", [False, True])
async def test_delete_drops_default_incognito(profile_store: ProfileStore, toggled: bool) -> None:
    # 設定刪掉之後，面板顯示預設無痕是關的，實際上也要是關的；自己用 `/無痕` 開的不動
    incognito = Incognito([] if toggled else [1])
    if toggled:
        incognito.toggle(1)
    view = await panel(profile_store, "privacy", data=FakeData(), incognito=incognito)
    interaction = FakeInteraction()
    await item(view, "privacy.delete").callback(interaction)
    [(confirm, _)] = interaction.response.sent
    assert 1 in incognito
    await item(confirm, "privacy.confirm").callback(FakeInteraction())
    assert (1 in incognito) is toggled


async def test_privacy_page_without_data_has_no_buttons(profile_store: ProfileStore) -> None:
    assert "privacy.delete" not in dumped(await panel(profile_store, "privacy"))


async def test_privacy_switches(profile_store: ProfileStore) -> None:
    incognito = Incognito()
    view = await panel(profile_store, "privacy", incognito=incognito)
    await item(view, "privacy.retention").callback(FakeInteraction(values=["7"]))
    assert (await profile_store.get(1)).retention_days == 7
    await item(view, "privacy.retention").callback(FakeInteraction(values=["30"]))
    assert (await profile_store.get(1)).retention_days is None  # 30 天是預設

    # 預設無痕：馬上生效，不用等重啟
    await item(view, "privacy.incognito_default").callback(FakeInteraction())
    assert (await profile_store.get(1)).incognito_default is True and 1 in incognito
    await item(view, "privacy.allow_quote").callback(FakeInteraction())
    assert (await profile_store.get(1)).allow_quote is False
    # 關掉之後公開的回答卡仍然能被接著問（11 §2.3 第 6 點），畫面要講清楚（#736）
    assert "別人回覆我的訊息時可以帶入：關" in dumped(view)
    assert "公開的回答卡任何人都能接著問" in dumped(view)

    await item(view, "privacy.reset").callback(FakeInteraction())
    assert await profile_store.get(1) == Profile() and 1 not in incognito


async def test_notify_page(profile_store: ProfileStore) -> None:
    view = await panel(profile_store, "notify")
    assert "・長任務完成時：私訊我" in dumped(view)  # 預設（#579）
    await item(view, "notify.mode").callback(FakeInteraction(values=["card"]))
    assert (await profile_store.get(1)).notify_mode == "card"  # 要存下來，不能當成沒設定
    assert "・長任務完成時：只更新卡片" in dumped(view)
    await item(view, "notify.mode").callback(FakeInteraction(values=["dm"]))
    assert (await profile_store.get(1)).notify_mode is None
    await item(view, "notify.allow_dm").callback(FakeInteraction())
    assert (await profile_store.get(1)).allow_dm is False
    assert "允許私訊：關" in dumped(view)
    await item(view, "notify.reset").callback(FakeInteraction())
    assert await profile_store.get(1) == Profile()


async def test_effort_hidden_when_model_cannot_set_it(profile_store: ProfileStore) -> None:
    view = await panel(profile_store, "answer")
    assert "思考強度" not in dumped(view)


async def test_effort_select(profile_store: ProfileStore) -> None:
    """#115：`toggle` 四段都能選，預設「高」；選「高」存回 NULL。"""
    view = await panel(profile_store, "answer", reasoning="toggle")
    text = dumped(view)
    assert "思考強度：高（最高到「高」）" in text and "思考強度：關" in text
    assert "DeepSeek 會當成「高」" in text
    await item(view, "answer.effort").callback(FakeInteraction(values=["off"]))
    assert (await profile_store.get(1)).reasoning_effort == "off"
    await item(view, "answer.effort").callback(FakeInteraction(values=["high"]))
    assert (await profile_store.get(1)).reasoning_effort is None
    await item(view, "answer.effort").callback(FakeInteraction(values=["max"]))
    assert (await profile_store.get(1)).reasoning_effort is None


async def test_effort_cannot_be_off_on_always_models(profile_store: ProfileStore) -> None:
    await profile_store.update(1, reasoning_effort="off")
    view = await panel(profile_store, "answer", reasoning="always")
    assert [o.value for o in item(view, "answer.effort").options] == ["low", "medium", "high"]
    assert "目前的模型不能關" in dumped(view)
    await item(view, "answer.reset").callback(FakeInteraction())
    assert await profile_store.get(1) == Profile()


async def test_no_scope_switch_in_dms(profile_store: ProfileStore) -> None:
    view = await panel(profile_store, "basic")
    assert not [c for c in view.walk_children() if getattr(c, "custom_id", "").endswith("scope")]


async def test_guild_scope_writes_overrides(profile_store: ProfileStore) -> None:
    """D21：切到這個伺服器後，風格欄位寫進伺服器設定，其他照樣寫全域。"""
    await profile_store.update(1, tone="friendly")
    view = await panel(profile_store, "answer", place=(10, 5))
    await item(view, "answer.scope").callback(FakeInteraction())
    assert "正在設定只套用在這個伺服器" in dumped(view)
    await item(view, "answer.tone").callback(FakeInteraction(values=["professional"]))
    assert (await profile_store.get(1)).tone == "friendly"
    assert (await profile_store.get(1, 10)).tone == "professional"
    assert "專業（這個伺服器）" in dumped(view)
    # 恢復預設只清掉這個伺服器的設定
    await item(view, "answer.reset").callback(FakeInteraction())
    assert await profile_store.overrides(1, 10) == {}
    assert (await profile_store.get(1)).tone == "friendly"


async def test_guild_scope_keeps_global_only_fields_global(profile_store: ProfileStore) -> None:
    view = await panel(profile_store, "answer", place=(10, 5), reasoning="toggle")
    await item(view, "answer.scope").callback(FakeInteraction())
    await item(view, "answer.effort").callback(FakeInteraction(values=["low"]))
    assert (await profile_store.get(1)).reasoning_effort == "low"
    assert await profile_store.overrides(1, 10) == {}
    # 切回全部地方
    await item(view, "answer.scope").callback(FakeInteraction())
    assert "正在設定只套用在這個伺服器" not in dumped(view)


async def test_reset_buttons_use_a_real_emoji(
    profile_store: ProfileStore, db_sessions: async_sessionmaker[AsyncSession]
) -> None:
    """`↺` 不是 Discord 認得的 emoji，整個面板會 400（#301）。

    在伺服器裡（多一顆套用範圍按鈕）逐頁渲染，有 `flags` 才會畫出「🧰 功能」的恢復預設。
    """
    flags = LayeredFlags(FlagRepo(db_sessions), defaults={})
    view = SettingsPanel(profile_store, 1, await profile_store.get(1), flags=flags, place=(5, 6))
    await view.load_features()
    found: dict[str, str] = {}
    for key in ("basic", "answer", "models", "features", "memory", "notify", "privacy"):
        page = view.panel.page(key, "user")
        if page is None:
            continue
        view.page = page
        for child in view.render().walk_children():
            if isinstance(child, ui.Button) and str(child.custom_id).endswith(".reset"):
                found[key] = str(child.emoji)
    assert {"basic", "features"} <= found.keys()
    assert set(found.values()) == {"🔄"}
