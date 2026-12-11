"""回答卡（docs/07-interaction-ui.md §3、§4.4、§5）。

純函式：`AnswerState` → `LayoutView`，不做 I/O。長答案由 Renderer 切成多段，
每一段各自呼叫一次 `render_answer`，只有最後一段帶狀態行 / 頁尾。
"""

from dataclasses import dataclass

import discord
from discord import ui

from shield_ai.adapters.discord.ui import theme
from shield_ai.adapters.discord.ui.cards.question import render_questions
from shield_ai.adapters.discord.ui.cards.welcome import render_welcome
from shield_ai.agent.events import FileProduced, PlanItem, QuestionAsked

MAX_PLAN_ITEMS = 10
"""計畫最多顯示 10 步，其餘摺疊（07 §1 限制 3）。"""
MAX_PLAN_ITEM_CHARS = 24
"""每一步的字數上限：計畫 + 3500 字的答案 + 頁尾才放得進 4000 字。"""
MAX_FILES = 10
"""一則訊息最多 10 個附件、MediaGallery 最多 10 張（07 §5.2），超過的不附上。"""

ANSWER_TEXT_ID = 100
"""答案本文 `TextDisplay` 的元件 id：接續別人的卡片時靠它從卡片讀回答案（11 §2.2）。

比一則訊息的元件上限（40）大，不會和 Discord 自動編的 id 重複。
"""

_PLAN_ICONS = {"done": "✅", "in_progress": "⏳", "pending": "⬜"}


@dataclass(frozen=True, slots=True)
class Asking:
    """等待使用者回答 `ask_user`：卡片下面加上提問區塊（07 §6.3）。"""

    event: QuestionAsked
    session_id: str
    owner_id: int


@dataclass(slots=True)
class AnswerState:
    text: str = ""
    status: str | None = theme.THINKING
    """答案還沒開始或工具執行中時的狀態行；開始輸出答案後清掉。"""
    plan: tuple[PlanItem, ...] = ()
    done: bool = False
    error: str | None = None
    model: str | None = None
    fallback_from: str | None = None
    thinking: str | None = None
    """這回合有思考時的強度標籤，例如「高」；頁尾顯示「💭 高」（#115）。"""
    elapsed_s: float | None = None
    stop_id: str | None = None
    """停止按鈕的 `custom_id`；有值時，進行中的卡片顯示「⏹ 停止」。"""
    follow_id: str | None = None
    """「💬 接著問」的 `custom_id`；有值時，完成的卡片顯示這顆按鈕（11 §2.2）。"""
    asking: Asking | None = None
    answered: str | None = None
    """回答完提問後的一行紀錄，例如「✔ 期間：今年」。"""
    new_conversation: bool = False
    """這次回答開始了新的對話；頁尾加上「🆕 新對話」（11 §2.1）。"""
    incognito: bool = False
    """提問者開著無痕模式；頁尾加上「🕶 無痕模式」（11 §3.9）。"""
    files: tuple[FileProduced, ...] = ()
    """工具產生的檔案與圖片；回答完成時才附上（07 §5.2）。"""
    unprocessed: tuple[str, ...] = ()
    """沒處理的附件與原因，例如「附件 6 未處理：每次最多處理 5 個附件…」；頁尾列出（12 §2.1）。"""
    remembered: int = 0
    """這回合記住了幾件事；有 `undo_id` 時，結束的卡片顯示「🧠 已記住 ・ [復原]」（10 §4.1）。"""
    undo_id: str | None = None
    learned: int = 0
    """上一輪在這裡自動記住幾件事；有 `forget_id` 時顯示「🧠 我記住了 ・ [不要記]」（10 §4.2）。"""
    forget_id: str | None = None
    welcome_owner: int | None = None
    """第一次使用：完成的卡片最下面附上提問者的引導區塊（11 §3.1）。"""
    deleted: bool = False
    """卡片訊息已被刪除；Renderer 停止更新，呼叫端應取消 Agent。"""


def _clip(text: str, limit: int) -> str:
    return text if len(text) <= limit else text[: limit - 1] + "…"


def _plan_text(plan: tuple[PlanItem, ...]) -> str:
    lines = []
    for item in plan[:MAX_PLAN_ITEMS]:
        line = f"{_PLAN_ICONS[item.status]} {_clip(item.text, MAX_PLAN_ITEM_CHARS)}"
        lines.append(f"**{line}**" if item.status == "in_progress" else line)
    if len(plan) > MAX_PLAN_ITEMS:
        lines.append(f"-# …還有 {len(plan) - MAX_PLAN_ITEMS} 步")
    done = sum(item.status == "done" for item in plan)
    return f"計畫  {done} / {len(plan)}\n" + "\n".join(lines)


def attached(state: AnswerState) -> tuple[FileProduced, ...]:
    """這次要附上的檔案：回答完成才附，最多 `MAX_FILES` 個。"""
    return state.files[:MAX_FILES] if state.done else ()


def _file_items(files: tuple[FileProduced, ...]) -> list[ui.Item[ui.LayoutView]]:
    """圖片用 MediaGallery，其他檔案用 File 元件，放在答案正下方（07 §5.2）。"""
    items: list[ui.Item[ui.LayoutView]] = []
    images = [discord.MediaGalleryItem(f.url) for f in files if f.url is not None]
    if images:
        items.append(ui.MediaGallery(*images))
    items.extend(ui.File(f"attachment://{f.name}") for f in files if f.data is not None)
    return items


def _footer(state: AnswerState) -> str:
    parts = []
    if state.model:
        model = _clip(state.model, 40)
        if state.fallback_from:
            model += f"（{_clip(state.fallback_from, 40)} 無法使用，已改用備援）"
        parts.append(model)
    if state.thinking:
        parts.append(f"💭 {state.thinking}")
    if state.elapsed_s is not None:
        parts.append(f"{state.elapsed_s:.1f} 秒")
    if state.new_conversation:
        parts.append("🆕 新對話")
    if state.incognito:
        parts.append("🕶 無痕模式")
    lines = ["-# " + " ・ ".join(parts)] if parts else []
    lines += [f"-# ⚠ {_clip(item, 90)}" for item in state.unprocessed]
    return "\n".join(lines)


def _memory_note(text: str, count: int, label: str, custom_id: str) -> ui.Section[ui.LayoutView]:
    """不顯示記住的內容：內容是模型寫的、沒有經過輸出審查，也可能是只在私訊使用的記憶。"""
    undo = ui.Button[ui.LayoutView](
        style=discord.ButtonStyle.secondary,
        label=label,
        emoji=theme.UNDO_EMOJI,
        custom_id=custom_id,
    )
    count_text = "" if count == 1 else f" {count} 件事"
    return ui.Section(ui.TextDisplay(f"-# 🧠 {text}{count_text}"), accessory=undo)


def render_answer(
    state: AnswerState, part: str, *, first: bool = True, last: bool = True
) -> ui.LayoutView:
    """`part` 是這則訊息要顯示的答案段落（Renderer 用 `split_text` 切好）。"""
    items: list[ui.Item[ui.LayoutView]] = []
    if first and state.answered:
        items.append(ui.TextDisplay(f"-# {state.answered}"))
    if first and state.plan:
        items.append(ui.TextDisplay(_plan_text(state.plan)))
        items.append(ui.Separator())
    streaming = last and not state.done and state.error is None and state.asking is None
    body = part + (theme.CURSOR if streaming and part else "")
    if body:
        items.append(ui.TextDisplay(body, id=ANSWER_TEXT_ID))
    if last:
        items.extend(_file_items(attached(state)))
        if len(state.files) > MAX_FILES and state.done:
            items.append(ui.TextDisplay(f"-# 還有 {len(state.files) - MAX_FILES} 個檔案沒有附上"))
        if state.error is not None:
            items.append(ui.TextDisplay(f"❌ {state.error}"))
        elif state.status and not state.done:
            items.append(ui.TextDisplay(f"-# {state.status}"))
        ended = state.done or state.error is not None
        if ended and state.remembered and state.undo_id is not None:
            items.append(_memory_note("已記住", state.remembered, theme.UNDO_LABEL, state.undo_id))
        if ended and state.learned and state.forget_id is not None:
            items.append(
                _memory_note("我記住了", state.learned, theme.FORGET_LABEL, state.forget_id)
            )
        footer = _footer(state) if ended else ""
        if footer:
            items.append(ui.TextDisplay(footer))
        if streaming and state.stop_id is not None:
            stop = ui.Button[ui.LayoutView](
                style=discord.ButtonStyle.secondary,
                label=theme.STOP_LABEL,
                emoji=theme.STOP_EMOJI,
                custom_id=state.stop_id,
            )
            items.append(ui.ActionRow(stop))
        elif state.done and state.error is None and state.follow_id is not None:
            follow = ui.Button[ui.LayoutView](
                style=discord.ButtonStyle.secondary,
                label=theme.FOLLOW_LABEL,
                emoji=theme.FOLLOW_EMOJI,
                custom_id=state.follow_id,
            )
            items.append(ui.ActionRow(follow))

    accent = theme.RED if state.error is not None else theme.ANSWER_COLOR
    view = ui.LayoutView(timeout=None)
    view.add_item(ui.Container(*items, accent_color=accent))
    if last and state.done and state.error is None and state.welcome_owner is not None:
        view.add_item(render_welcome(state.welcome_owner))
    if last and state.asking is not None:
        asking = state.asking
        view.add_item(
            render_questions(
                asking.event.questions,
                asking.event.reason,
                session_id=asking.session_id,
                owner_id=asking.owner_id,
            )
        )
    return view


def tool_status(name: str) -> str:
    """工具執行中的狀態行。只放工具名稱：參數可能含不可信內容（#30）。"""
    return f"🔎 使用 {name}…"
