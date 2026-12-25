from typing import get_args

from shield_ai.agent.events import (
    AgentEvent,
    ApprovalRequested,
    FileProduced,
    Option,
    PlanItem,
    PlanUpdated,
    Question,
    QuestionAsked,
    Queued,
    StateChanged,
    TextDelta,
    ToolCallFinished,
    ToolCallStarted,
    TurnCompleted,
    TurnFailed,
)
from shield_ai.agent.inbound import InboundMessage, Scope, UserRef
from shield_ai.providers.base import Usage
from shield_ai.tools.base import Risk


def test_every_event_can_be_created() -> None:
    events = [
        TextDelta("你好"),
        ToolCallStarted("c1", "web_search", {"query": "台中天氣"}),
        ToolCallFinished("c1", "web_search", ok=False, error="逾時"),
        FileProduced("report.md", data=b"# hi"),
        PlanUpdated((PlanItem("搜尋", "done"), PlanItem("整理", "in_progress"))),
        QuestionAsked(
            (Question("q1", "要哪一段期間？", "single", (Option("全年", recommended=True),)),),
            reason="確認範圍",
        ),
        ApprovalRequested("c2", "code_exec", '{"code": "1+1"}', Risk.DANGEROUS, "要算一下"),
        StateChanged("paused"),
        Queued(2),
        TurnCompleted("答案", model="DeepSeek", fallback_from="Claude", usage=Usage(10, 5)),
        TurnFailed("審查暫時無法使用", retryable=True),
    ]
    assert {type(e) for e in events} == set(get_args(AgentEvent))


def test_inbound_defaults_to_ask_and_keeps_text() -> None:
    msg = InboundMessage(
        platform="discord",
        user=UserRef(1, "Leo"),
        scope=Scope(channel_id=2),
        text="  第一行\n\n第二行  ",
    )
    assert msg.command == "問"
    assert msg.text == "  第一行\n\n第二行  "
    assert msg.scope.guild_id is None
    assert msg.model is None and msg.assistant is None
