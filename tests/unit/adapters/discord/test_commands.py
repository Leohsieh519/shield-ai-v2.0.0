"""Slash 指令：`/問`、`/新對話`、`/無痕`（11 §1、§1.6、§3.4）。"""

from typing import Any
from unittest.mock import AsyncMock, MagicMock

import discord
import pytest
from discord import app_commands

from shield_ai.adapters.discord.branch import CardBranch, follow_custom_id
from shield_ai.adapters.discord.commands import (
    ASK_CONFIRMATION,
    INCOGNITO_OFF,
    INCOGNITO_ON,
    NEW_CHAT_REPLY,
    AskModal,
    FollowModal,
    ZhTwTranslator,
    ask_scope,
    make_ask_command,
    make_follow_button,
    make_incognito_command,
    make_newchat_command,
)
from shield_ai.adapters.discord.interaction_sink import InteractionSink, can_post
from shield_ai.adapters.discord.ui import theme
from shield_ai.adapters.discord.ui.cards.answer import AnswerState, render_answer
from shield_ai.agent.inbound import AttachmentRef, InboundMessage, Scope, UserRef


class FakeResponse:
    def __init__(self) -> None:
        self.sent: list[tuple[str, bool]] = []
        self.modals: list[Any] = []
        self.deferred: dict[str, Any] | None = None

    async def defer(self, **kwargs: Any) -> None:
        self.deferred = kwargs

    async def send_message(self, content: str, *, ephemeral: bool = False, **_: Any) -> None:
        self.sent.append((content, ephemeral))

    async def send_modal(self, modal: Any) -> None:
        self.modals.append(modal)


class FakeUser(discord.User):
    def __init__(self) -> None:
        self.id = 7
        self.global_name = None
        self.name = "小明"


class FakeInteraction:
    def __init__(
        self,
        channel: Any,
        guild_id: int | None,
        *,
        bot_in_guild: bool = True,
        can_send: bool = True,
        bot_dm: bool = True,
    ) -> None:
        self.channel = channel
        self.guild_id = guild_id
        self.user = FakeUser()
        self.response = FakeResponse()
        self.context = app_commands.AppCommandContext(
            guild=guild_id is not None, dm_channel=guild_id is None and bot_dm
        )
        self.app_permissions = discord.Permissions(
            send_messages=can_send, send_messages_in_threads=can_send
        )
        self._bot_in_guild = bot_in_guild

    def is_guild_integration(self) -> bool:
        return self.guild_id is not None and self._bot_in_guild

    async def original_response(self) -> Any:
        return type("M", (), {"id": 555})()


async def _translated_payload(command: Any) -> dict[str, Any]:
    client = discord.Client(intents=discord.Intents.none())
    payload: dict[str, Any] = await command.get_translated_payload(
        app_commands.CommandTree(client), ZhTwTranslator()
    )
    await client.close()
    return payload


@pytest.mark.parametrize(
    ("channel", "guild_id", "scope"),
    [
        (type("C", (), {"id": 10})(), 1, Scope(channel_id=10, guild_id=1)),
        (MagicMock(spec=discord.Thread, id=30, parent_id=10), 1,
         Scope(channel_id=10, guild_id=1, thread_id=30)),
        (type("DM", (), {"id": 99})(), None, Scope(channel_id=99, bot_dm=True)),
    ],
)  # fmt: skip
async def test_newchat_resets_this_place_and_replies_ephemeral(
    channel: Any, guild_id: int | None, scope: Scope
) -> None:
    resets: list[tuple[int, Scope]] = []

    async def reset(user_id: int, scope: Scope) -> None:
        resets.append((user_id, scope))

    interaction = FakeInteraction(channel, guild_id)
    await make_newchat_command(reset).callback(interaction)  # type: ignore[arg-type]
    assert resets == [(7, scope)]
    assert interaction.response.sent == [(NEW_CHAT_REPLY, True)]


async def test_newchat_registered_as_english_with_zh_tw_name() -> None:
    async def reset(user_id: int, scope: Scope) -> None:
        pass

    payload = await _translated_payload(make_newchat_command(reset))
    assert payload["name"] == "newchat"
    assert payload["name_localizations"] == {"zh-TW": "新對話"}


async def test_incognito_toggles_for_user_and_replies_ephemeral() -> None:
    state = {7: False}

    def toggle(user_id: int) -> bool:
        state[user_id] = not state[user_id]
        return state[user_id]

    command = make_incognito_command(toggle)
    first, second = FakeInteraction(None, 1), FakeInteraction(None, 1)
    await command.callback(first)  # type: ignore[arg-type]
    await command.callback(second)  # type: ignore[arg-type]
    assert first.response.sent == [(INCOGNITO_ON, True)]
    assert second.response.sent == [(INCOGNITO_OFF, True)]

    payload = await _translated_payload(command)
    assert payload["name"] == "incognito"
    assert payload["name_localizations"] == {"zh-TW": "無痕"}


class Recorder:
    def __init__(self) -> None:
        self.calls: list[tuple[InboundMessage, int | None]] = []
        self.sinks: list[Any] = []
        self.branches: list[Any] = []
        self.refused: str | None = None

    async def refusal(self, inbound: InboundMessage) -> str | None:
        return self.refused

    async def __call__(
        self,
        inbound: InboundMessage,
        *,
        anchor: int | None = None,
        sink: Any = None,
        branch: Any = None,
        quote: Any = None,
    ) -> None:
        self.calls.append((inbound, anchor))
        self.sinks.append(sink)
        self.branches.append(branch)


@pytest.mark.parametrize("can_post", [True, False])
async def test_refusal_is_only_shown_to_the_asker(can_post: bool) -> None:
    """不在內測名單等情況：不公開確認、不交給 Agent（#645）。"""
    handle = Recorder()
    handle.refused = "還在內測"
    interaction = MagicMock(user=FakeUser(), guild_id=1)
    interaction.channel = MagicMock(spec=discord.TextChannel, id=10)
    interaction.is_guild_integration.return_value = can_post
    interaction.response.send_message = AsyncMock()
    interaction.response.defer = AsyncMock()
    await make_ask_command(handle).callback(interaction, "你好")  # type: ignore[arg-type]
    interaction.response.send_message.assert_awaited_once()
    sent = interaction.response.send_message.await_args.kwargs
    assert sent["ephemeral"] is True
    assert "還在內測" in str(sent["view"].to_components())
    interaction.response.defer.assert_not_awaited()
    assert handle.calls == []


async def test_ask_confirms_publicly_then_hands_off_with_anchor() -> None:
    handle = Recorder()
    channel = MagicMock(spec=discord.Thread, id=30, parent_id=10)
    interaction = FakeInteraction(channel, 1)
    await make_ask_command(handle).callback(interaction, "明天台中\n會下雨嗎？")  # type: ignore[arg-type]
    assert interaction.response.sent == [(ASK_CONFIRMATION, False)]
    ((inbound, anchor),) = handle.calls
    assert anchor == 555
    assert inbound.text == "明天台中\n會下雨嗎？"  # 內容原樣交給 Agent
    assert inbound.user == UserRef(7, "小明")
    assert inbound.scope == Scope(channel_id=10, guild_id=1, thread_id=30)
    assert inbound.command == "問"


@pytest.mark.parametrize("content", [None, "   "])
async def test_ask_without_content_opens_modal(content: str | None) -> None:
    handle = Recorder()
    interaction = FakeInteraction(type("DM", (), {"id": 99})(), None)
    await make_ask_command(handle).callback(interaction, content)  # type: ignore[arg-type]
    (modal,) = interaction.response.modals
    assert isinstance(modal, AskModal) and handle.calls == []

    code = "看這段\n```python\nprint(1)\n```"
    modal.content._value = code
    submit = FakeInteraction(type("DM", (), {"id": 99})(), None)
    await modal.on_submit(submit)  # type: ignore[arg-type]
    ((inbound, anchor),) = handle.calls
    assert inbound.text == code and anchor == 555  # 換行原樣保留
    assert inbound.scope == Scope(channel_id=99, bot_dm=True)
    assert submit.response.sent[0][1] is False


def _attachment() -> discord.Attachment:
    data = {"id": 9, "filename": "報告.txt", "size": 12, "url": "https://cdn.example/9",
            "proxy_url": "https://media.example/9", "content_type": "text/plain"}  # fmt: skip
    return discord.Attachment(data=data, state=MagicMock())  # type: ignore[arg-type]


async def test_ask_passes_attachment() -> None:
    handle = Recorder()
    interaction = FakeInteraction(type("DM", (), {"id": 99})(), None)
    await make_ask_command(handle).callback(interaction, "摘要", _attachment())  # type: ignore[arg-type]
    ((inbound, _),) = handle.calls
    assert inbound.text == "摘要"
    assert inbound.attachments == (
        AttachmentRef(9, "報告.txt", 12, "https://cdn.example/9", "text/plain"),
    )


async def test_ask_with_only_attachment_keeps_it_through_modal() -> None:
    handle = Recorder()
    interaction = FakeInteraction(type("DM", (), {"id": 99})(), None)
    await make_ask_command(handle).callback(interaction, None, _attachment())  # type: ignore[arg-type]
    (modal,) = interaction.response.modals
    modal.content._value = "幫我看這份"
    await modal.on_submit(FakeInteraction(type("DM", (), {"id": 99})(), None))  # type: ignore[arg-type]
    ((inbound, _),) = handle.calls
    assert inbound.text == "幫我看這份" and len(inbound.attachments) == 1


async def test_ask_registered_as_english_with_zh_tw_names() -> None:
    payload = await _translated_payload(make_ask_command(Recorder()))
    assert payload["name"] == "ask"
    assert payload["name_localizations"] == {"zh-TW": "問"}
    option, attachment, assistant = payload["options"]
    assert option["name"] == "content"
    assert option["name_localizations"] == {"zh-TW": "內容"}
    assert option["required"] is False
    assert option["max_length"] == 6000
    assert attachment["name"] == "attachment"
    assert attachment["name_localizations"] == {"zh-TW": "附件"}
    assert attachment["type"] == discord.AppCommandOptionType.attachment.value
    assert attachment["required"] is False
    assert assistant["name_localizations"] == {"zh-TW": "助理"}
    assert assistant["required"] is False and assistant["autocomplete"] is True


def test_confirmation_does_not_repeat_the_question() -> None:
    # #111：Discord 已經顯示「某某 已使用 /問」，確認訊息不再寫出問題與名稱
    assert "問：" not in ASK_CONFIRMATION and "小明" not in ASK_CONFIRMATION
    assert ASK_CONFIRMATION.startswith("-# ")


@pytest.mark.parametrize(
    ("guild_id", "kwargs", "expected"),
    [
        (1, {}, True),  # bot 在的伺服器
        (1, {"bot_in_guild": False}, False),  # 使用者安裝的 App，bot 不在
        (1, {"can_send": False}, False),  # 唯讀頻道
        (None, {}, True),  # 和 bot 的私訊
        (None, {"bot_dm": False}, False),  # 使用者之間的私訊、群組私訊
    ],
)
def test_can_post(guild_id: int | None, kwargs: dict[str, bool], expected: bool) -> None:
    interaction = FakeInteraction(type("C", (), {"id": 10})(), guild_id, **kwargs)
    assert can_post(interaction) is expected  # type: ignore[arg-type]


@pytest.mark.parametrize(
    ("permissions", "expected"),
    [
        (discord.Permissions(send_messages_in_threads=True), True),  # 論壇：只能在貼文裡回覆
        (discord.Permissions(send_messages=True), False),  # 不能在討論串發言
    ],
)
def test_can_post_in_a_thread(permissions: discord.Permissions, expected: bool) -> None:
    interaction = FakeInteraction(MagicMock(spec=discord.Thread, id=30, parent_id=10), 1)
    interaction.app_permissions = permissions
    assert can_post(interaction) is expected  # type: ignore[arg-type]


async def test_ask_where_bot_cannot_post_replies_in_interaction() -> None:
    handle = Recorder()
    interaction = FakeInteraction(type("C", (), {"id": 10})(), 1, bot_in_guild=False)
    await make_ask_command(handle).callback(interaction, "你好")  # type: ignore[arg-type]
    assert interaction.response.sent == []  # 沒有公開確認訊息：卡片本身就是回覆
    assert interaction.response.deferred == {"thinking": True}
    ((inbound, anchor),) = handle.calls
    assert anchor is None and isinstance(handle.sinks[0], InteractionSink)
    assert inbound.scope == Scope(channel_id=10, guild_id=1)


async def test_commands_allow_user_install() -> None:
    async def reset(user_id: int, scope: Scope) -> None:
        pass

    for command in (make_ask_command(Recorder()), make_newchat_command(reset)):
        payload = await _translated_payload(command)
        assert payload["integration_types"] == [0, 1]  # 伺服器安裝、使用者安裝
        assert payload["contexts"] == [0, 1, 2]  # 伺服器、和 bot 的私訊、其他私訊


class FakeCard:
    """按了「💬 接著問」的回答卡（`interaction.message`）。"""

    def __init__(self, owner_id: int) -> None:
        from discord.components import _component_factory

        state = AnswerState(
            text="星巴克、路易莎", done=True, follow_id=follow_custom_id("s1", owner_id)
        )
        payload = render_answer(state, state.text).to_components()  # type: ignore[no-untyped-call]
        self.components = [_component_factory(d) for d in payload]
        self.author = type("A", (), {"id": 999, "bot": True})()
        self.reference = None


async def test_follow_button_opens_modal_and_branches_from_card() -> None:
    handle = Recorder()
    card = FakeCard(owner_id=8)
    button_cls = make_follow_button(handle)
    button = button_cls(follow_custom_id("s1", 8))

    press = FakeInteraction(type("C", (), {"id": 10})(), 1)
    press.message = card  # type: ignore[attr-defined]
    await button.callback(press)  # type: ignore[arg-type]
    (modal,) = press.response.modals
    assert isinstance(modal, FollowModal) and handle.calls == []

    modal.content._value = "哪一家有插座？"
    submit = FakeInteraction(type("C", (), {"id": 10})(), 1)
    submit.client = type("B", (), {"user": type("U", (), {"id": 999})()})()  # type: ignore[attr-defined]
    await modal.on_submit(submit)  # type: ignore[arg-type]
    assert submit.response.sent == [(ASK_CONFIRMATION, False)]
    ((inbound, anchor),) = handle.calls
    assert inbound.text == "哪一家有插座？" and inbound.user == UserRef(7, "小明")
    assert anchor == 555
    (branch,) = handle.branches
    assert isinstance(branch, CardBranch)
    assert (branch.owner_id, branch.answer) == (8, "星巴克、路易莎")


async def test_expired_follow_button() -> None:
    button = make_follow_button(Recorder())("sa:0:follow:s1:8")
    press = FakeInteraction(type("C", (), {"id": 10})(), 1)
    await button.callback(press)  # type: ignore[arg-type]
    assert press.response.sent == [(theme.EXPIRED_BUTTON, True)]
    assert press.response.modals == []


@pytest.mark.parametrize(
    ("guild_id", "bot_dm", "expected"),
    [
        (1, True, False),  # 伺服器
        (None, True, True),  # 和 bot 的私訊
        (None, False, False),  # 群組私訊、使用者之間的私訊（user-install）
    ],
)
def test_scope_marks_only_bot_dm(guild_id: int | None, bot_dm: bool, expected: bool) -> None:
    # dm_only 記憶只在 bot 私訊使用（10 §6.1）：群組私訊的 guild_id 也是 None，不能只看它
    interaction = FakeInteraction(type("C", (), {"id": 99})(), guild_id, bot_dm=bot_dm)
    assert ask_scope(interaction).bot_dm is expected  # type: ignore[arg-type]
