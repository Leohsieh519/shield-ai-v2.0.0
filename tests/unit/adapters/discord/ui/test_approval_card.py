"""核准區塊（07 §7，#269）。"""

import discord

from shield_ai.adapters.discord.ui import theme
from shield_ai.adapters.discord.ui.budget import within_limits
from shield_ai.adapters.discord.ui.cards.answer import (
    AnswerState,
    Approving,
    render_answer,
    task_state,
)
from shield_ai.adapters.discord.ui.cards.approval import render_approval
from shield_ai.agent.events import ApprovalRequested, PlanItem
from shield_ai.tools.base import Risk

EVENT = ApprovalRequested(
    "c1", "code_exec", '{\n  "code": "print(1)"\n}', Risk.DANGEROUS, "分析你\n上傳的 CSV"
)


def _texts(container: discord.ui.Container[discord.ui.LayoutView]) -> list[str]:
    return [c.content for c in container.walk_children() if isinstance(c, discord.ui.TextDisplay)]


def test_block_shows_tool_preview_and_reason() -> None:
    block = render_approval(EVENT, "s1")
    texts = _texts(block)
    assert texts[0] == "### 🛡️ 需要你的允許\nAgent 想要執行：**code_exec**"
    assert texts[1] == '```json\n{\n  "code": "print(1)"\n}\n```'
    assert texts[2] == "-# 風險：DANGEROUS ・ 原因：分析你 上傳的 CSV"
    buttons = [c for c in block.walk_children() if isinstance(c, discord.ui.Button)]
    assert [(b.label, b.custom_id) for b in buttons] == [
        ("✅ 允許一次", "sa:1:approve:s1:once"),
        ("✅ 本任務都允許", "sa:1:approve:s1:session"),
        ("✖ 拒絕", "sa:1:approve:s1:deny"),
    ]
    assert block.accent_color == theme.APPROVAL_COLOR


def test_code_fence_in_preview_cannot_break_out() -> None:
    event = ApprovalRequested("c1", "t", "a```\n**粗體**", Risk.DANGEROUS, "")
    preview = _texts(render_approval(event, "s1"))[1]
    assert preview.count("```") == 2  # 只有外面的開頭與結尾
    assert _texts(render_approval(event, "s1"))[2] == "-# 風險：DANGEROUS"


def test_task_card_waits_for_approval() -> None:
    state = AnswerState(
        text="我要先執行程式。",
        plan=(PlanItem("執行", "in_progress"),),
        approving=Approving(EVENT, "s1"),
        task_id="s1",
        stop_id="stop",
    )
    assert task_state(state) == theme.TaskState.WAITING_APPROVAL
    view = render_answer(state, state.text)
    assert within_limits(view)
    ids = [c.custom_id for c in view.walk_children() if isinstance(c, discord.ui.Button)]
    # 等待核准時沒有在跑：不放暫停 / 停止，只有核准的三顆
    assert ids == ["sa:1:approve:s1:once", "sa:1:approve:s1:session", "sa:1:approve:s1:deny"]


def test_confirm_block_is_readable_and_has_no_session_button() -> None:
    event = ApprovalRequested(
        "c1",
        "schedule_task",
        '{"text": "x"}',
        Risk.WRITE,
        "好的",
        "### ⏰ 建立這個提醒嗎？\n> 繳費",
    )
    block = render_approval(event, "s1")
    texts = _texts(block)
    assert texts[0] == "### ⏰ 建立這個提醒嗎？\n> 繳費"
    assert "schedule_task" not in "".join(texts) and "只有提問的人可以按" in texts[1]
    buttons = [c for c in block.walk_children() if isinstance(c, discord.ui.Button)]
    assert [(b.label, b.custom_id) for b in buttons] == [
        ("✅ 確認", "sa:1:approve:s1:once"),
        ("✖ 取消", "sa:1:approve:s1:deny"),
    ]
