"""暫停狀態的序列化：存進 DB 再讀回要完全一樣。"""

import json

from shield_ai.agent.events import FormField, Option, PlanItem, Question
from shield_ai.agent.inbound import AttachmentRef, InboundMessage, MessageRef, Scope, UserRef
from shield_ai.agent.turn import Turn, dump, load
from shield_ai.memory.session import LoadedConversation
from shield_ai.providers.base import Message, ProviderMeta, ToolCall, Usage


def test_round_trip_keeps_every_field() -> None:
    turn = Turn(
        inbound=InboundMessage(
            "discord",
            UserRef(1, "小明", (10, 11)),
            Scope(channel_id=2, guild_id=3, thread_id=4),
            "第一行\n第二行",
            attachments=(AttachmentRef(5, "a.txt", 6, "https://cdn/a", "text/plain"),),
            reply_to=MessageRef(2, 7),
            model="m",
            skill="translate",
        ),
        messages=[
            Message("system", "s"),
            Message(
                "assistant",
                "",
                tool_calls=(
                    ToolCall("c1", "ask_user", "{}", ProviderMeta("gemini", {"sig": "s"})),
                ),
                reasoning="想",
                provider_meta=ProviderMeta("anthropic", {"content": [{"type": "thinking"}]}),
            ),
            Message("tool", "結果", tool_call_id="c0"),
        ],
        loaded=LoadedConversation(1, 4, 3, 9, ()),
        step=2,
        answer=["部分"],
        usage=Usage(10, 5, 2, 1),
        ask_call_id="c1",
        questions=(
            Question("q", "選？", "single", (Option("A", "說明", True), Option("B"))),
            Question("m", "選哪些？", "multi", (Option("A"), Option("B")), False, 1, 2),
            Question(
                "f",
                "填寫",
                "form",
                fields=(
                    FormField("a", "姓名", "text", placeholder="王小明"),
                    FormField("b", "尺寸", "select", ("S", "M"), required=False),
                ),
            ),
        ),
        plan=(PlanItem("步驟", "in_progress"),),
        tools_loaded=["air_quality", "earthquake"],
        instructions=["改查台北"],
        approved=["code_exec"],
        approval_call_id="c2",
        files=["報告.md"],
        sources=["https://a.tw/1"],
        found=["https://b.tw/2"],
        searches=2,
        recalled=[3, 12],
        opened=3,
    )
    assert load(dump(turn)) == turn


def test_state_saved_before_provider_meta_still_loads() -> None:
    """#149 之前存的等待狀態沒有 provider_meta 欄位，讀回時當成 None。"""
    turn = Turn(
        InboundMessage("discord", UserRef(1, "u"), Scope(2), "q"),
        [Message("assistant", "", tool_calls=(ToolCall("c1", "ask_user", "{}"),))],
        None,
    )
    raw = json.loads(dump(turn))
    del raw["messages"][0]["provider_meta"]
    del raw["messages"][0]["tool_calls"][0]["provider_meta"]
    assert load(json.dumps(raw)) == turn


def test_unknown_version_is_rejected() -> None:
    raw = json.loads(
        dump(Turn(InboundMessage("discord", UserRef(1, "u"), Scope(2), "q"), [], None))
    )
    raw["v"] = 999
    assert load(json.dumps(raw)) is None


def test_state_saved_before_tool_search_still_loads() -> None:
    """#233 之前存的等待狀態沒有 tools_loaded，讀回時是空的。"""
    turn = Turn(InboundMessage("discord", UserRef(1, "u"), Scope(2), "q"), [], None)
    raw = json.loads(dump(turn))
    del raw["tools_loaded"]
    assert load(json.dumps(raw)) == turn


def test_question_saved_before_multi_still_loads() -> None:
    """#265 之前存的等待狀態沒有 min_values / max_values / fields，讀回時是預設值。"""
    question = Question("q", "選？", "single", (Option("A"), Option("B")))
    turn = Turn(
        InboundMessage("discord", UserRef(1, "u"), Scope(2), "q"), [], None, questions=(question,)
    )
    raw = json.loads(dump(turn))
    del raw["questions"][0]["min_values"]
    del raw["questions"][0]["max_values"]
    del raw["questions"][0]["fields"]
    assert load(json.dumps(raw)) == turn


def test_state_saved_before_episodes_still_loads() -> None:
    """#281、#597、#626、#734 之前存的狀態沒有這幾項，讀回時是空的。"""
    turn = Turn(InboundMessage("discord", UserRef(1, "u"), Scope(2), "q"), [], None)
    raw = json.loads(dump(turn))
    del raw["files"], raw["sources"], raw["found"], raw["searches"], raw["opened"]
    del raw["recalled"]
    assert load(json.dumps(raw)) == turn
