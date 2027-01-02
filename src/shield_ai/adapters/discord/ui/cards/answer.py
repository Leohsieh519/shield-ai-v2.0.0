"""回答卡與任務卡（docs/07-interaction-ui.md §3、§4、§5）。

有計畫的卡片就是任務卡（07 §4.4 原地升級）：標題列狀態、最近的工具活動、控制鈕。

純函式：`AnswerState` → `LayoutView`，不做 I/O。長答案由 Renderer 切成多段，
每一段各自呼叫一次 `render_answer`，只有最後一段帶狀態行 / 頁尾。
"""

from dataclasses import dataclass, replace
from urllib.parse import quote, unquote, urlsplit

import discord
from discord import ui

from shield_ai.adapters.discord.ui import theme
from shield_ai.adapters.discord.ui.budget import within_limits
from shield_ai.adapters.discord.ui.cards.approval import render_approval
from shield_ai.adapters.discord.ui.cards.question import render_questions
from shield_ai.adapters.discord.ui.cards.queue import Queueing, switch_items
from shield_ai.adapters.discord.ui.cards.task_controls import (
    paused_controls,
    running_controls,
    stop_button,
)
from shield_ai.adapters.discord.ui.cards.welcome import render_welcome
from shield_ai.agent.events import ApprovalRequested, FileProduced, PlanItem, QuestionAsked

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

MAX_SOURCES = 5
"""來源最多列幾個網站，其餘只寫網頁數。"""
MAX_SOURCE_URL = 200
"""網址太長時只寫網站名稱、不附連結：卡片總共只有 4000 字。"""

MAX_LISTED_URL = 1500
"""「全部來源」裡的網址上限；更長的只寫網址開頭，不附連結。"""
MAX_LIST_CHARS = 3900
_PLAIN = str.maketrans("[]<>", "()()")

_PLAN_ICONS = {"done": "✅", "in_progress": "⏳", "pending": "⬜"}
MAX_ACTIVITY = 3
"""任務卡列出最近幾筆工具活動（07 §4.1）。"""


@dataclass(frozen=True, slots=True)
class Asking:
    """等待使用者回答 `ask_user`：卡片下面加上提問區塊（07 §6.3）。"""

    event: QuestionAsked
    session_id: str
    owner_id: int


@dataclass(frozen=True, slots=True)
class Approving:
    """等待使用者核准 `DANGEROUS` 工具：卡片下面加上核准區塊（07 §7，#269）。"""

    event: ApprovalRequested
    session_id: str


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
    """回合開始到現在的秒數：進行中每次更新卡片時刷新，結束時是總用時。"""
    tool_calls: int = 0
    """這回合呼叫過幾次工具；任務卡進行中顯示（#259）。事件裡沒有步數的邊界
    （同一步不能並行的工具會依序執行），所以顯示工具次數，不猜步數。"""
    stop_id: str | None = None
    """停止按鈕的 `custom_id`；有值時，進行中的卡片顯示「⏹ 停止」。"""
    follow_id: str | None = None
    """「💬 接著問」的 `custom_id`；有值時，完成的卡片顯示這顆按鈕（11 §2.2）。"""
    asking: Asking | None = None
    approving: Approving | None = None
    queue: Queueing | None = None
    """正在排隊、可以改用別家的模型（#617）；輪到就清掉。"""
    answered: str | None = None
    """回答完提問後的一行紀錄，例如「✔ 期間：今年」。"""
    new_conversation: bool = False
    """這次回答開始了新的對話；頁尾加上「🆕 新對話」（11 §2.1）。"""
    notice: str | None = None
    """計費說明與活動公告（`TurnCompleted.notice`，每行自己帶圖示），頁尾每行各一列（#318）。"""
    sources: tuple[str, ...] = ()
    """這回合讀過的網址；完成的卡片在頁尾上面列出網站（#597）。"""
    sources_id: str | None = None
    """「🔗 全部來源」按鈕的 `custom_id`；None 是沒有存下來（#660）。"""
    memories_id: str | None = None
    """「🧠 參考的記憶」按鈕的 `custom_id`；None 是這次沒有帶入記憶（#734）。"""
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
    assistant: str | None = None
    """自訂助理的圖示與名稱（`Persona.title`），放在卡片最上面（#724）。"""
    deleted: bool = False
    """卡片訊息已被刪除；Renderer 停止更新，呼叫端應取消 Agent。"""
    task_id: str | None = None
    """任務卡控制鈕用的 session_id；None 時不顯示暫停 / 補充指示（例如寫在 interaction
    回覆上的卡片，15 分鐘後就改不了，#255）。"""
    activity: tuple[str, ...] = ()
    """最近的工具活動，例如「🔎 使用 web_search…」，最多 `MAX_ACTIVITY` 筆。"""
    paused: bool = False
    """任務已暫停（`StateChanged("paused")` 或 bot 重啟）；`status` 是要顯示的說明。"""
    limit: bool = False
    """步數用完、強制直接回答（`StateChanged("limit")`）；頁尾標「⚠️ 已達步數上限」。"""

    @property
    def waiting(self) -> bool:
        """停下來等使用者回答或核准：回合還沒結束，附件、記憶的暫存都要留著。"""
        return self.asking is not None or self.approving is not None


def _clip(text: str, limit: int) -> str:
    return text if len(text) <= limit else text[: limit - 1] + "…"


def plan_text(plan: tuple[PlanItem, ...]) -> str:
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


def _pages(urls: tuple[str, ...]) -> list[tuple[str, str]]:
    """`(網站名稱, 可以放進 markdown 連結的網址)`；格式錯誤的網址略過。"""
    pages = []
    for url in urls:
        try:
            host = urlsplit(url).hostname
        except ValueError:  # 搜尋結果裡格式錯誤的網址
            continue
        if host:
            # 括號、空白與角括號會讓 markdown 連結提早結束
            pages.append((host.removeprefix("www."), quote(url, safe=":/?#@!$&*+,;=%~'")))
    return pages


def _sources(urls: tuple[str, ...]) -> str:
    """每個網站列一次，連到第一個讀過的網頁。

    只顯示網站名稱：網頁標題是外部內容，沒有經過輸出審查。
    """
    sites: dict[str, str] = {}
    for host, url in _pages(urls):
        sites.setdefault(host, url)
    links = [
        f"[{host}]({url})" if len(url) <= MAX_SOURCE_URL else host for host, url in sites.items()
    ]
    if not links:
        return ""
    more = f" 等 {len(urls)} 頁" if len(links) > MAX_SOURCES else ""
    return f"-# 🔗 來源：{'・'.join(links[:MAX_SOURCES])}{more}"


def _all_listed(urls: tuple[str, ...]) -> bool:
    """卡片的來源列已經連到每一頁，不用再放「全部來源」。"""
    pages = _pages(urls)
    return (
        len(pages) <= MAX_SOURCES
        and len({host for host, _ in pages}) == len(pages)
        and all(len(url) <= MAX_SOURCE_URL for _, url in pages)
    )


def render_sources(urls: tuple[str, ...]) -> list[ui.LayoutView]:
    """「🔗 全部來源」按下後的訊息：每一頁一行，一則放不下就分成幾則（#660）。

    顯示網址而不是標題，理由同 `_sources`。
    """
    texts = [f"### {theme.SOURCES_EMOJI} {theme.SOURCES_LABEL}"]
    for number, (host, url) in enumerate(_pages(urls), 1):
        parts = urlsplit(url)
        path = unquote(parts.path + (f"?{parts.query}" if parts.query else "")).strip("/")
        # 網址也是外部內容：換行、提及與連結的符號不能生效
        path = " ".join(path.translate(_PLAIN).split())
        label = discord.utils.escape_markdown(f"{host}/{_clip(path, 60)}" if path else host)
        line = f"{number}. [{label}]({url})" if len(url) <= MAX_LISTED_URL else f"{number}. {label}"
        if len(texts[-1]) + len(line) >= MAX_LIST_CHARS:
            texts.append(line)
        else:
            texts[-1] += f"\n{line}"
    views = []
    for text in texts:
        view = ui.LayoutView(timeout=None)
        view.add_item(ui.Container(ui.TextDisplay(text), accent_color=theme.ANSWER_COLOR))
        views.append(view)
    return views


def _footer(state: AnswerState) -> str:
    parts = []
    if state.model:
        model = _clip(state.model, 60)
        if state.fallback_from:
            model += f"（{_clip(state.fallback_from, 60)} 無法使用，已改用備援）"
        parts.append(model)
    if state.thinking:
        parts.append(f"💭 {state.thinking}")
    if state.elapsed_s is not None:
        parts.append(f"{state.elapsed_s:.1f} 秒")
    if state.limit:
        parts.append("⚠️ 已達步數上限")
    if state.new_conversation:
        parts.append("🆕 新對話")
    if state.incognito:
        parts.append("🕶 無痕模式")
    lines = ["-# " + " ・ ".join(parts)] if parts else []
    if state.notice:
        lines += [f"-# {_clip(line, 90)}" for line in state.notice.splitlines()]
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


def task_state(state: AnswerState) -> theme.TaskState:
    """任務卡目前的狀態（07 §4.2）。"""
    if state.error is not None:
        return theme.TaskState.FAILED
    if state.paused:
        return theme.TaskState.PAUSED
    if state.asking is not None:
        return theme.TaskState.WAITING_ANSWER
    if state.approving is not None:
        return theme.TaskState.WAITING_APPROVAL
    if state.done:
        return theme.TaskState.LIMIT_REACHED if state.limit else theme.TaskState.DONE
    return theme.TaskState.RUNNING


def _plan_block(state: AnswerState, streaming: bool) -> list[ui.Item[ui.LayoutView]]:
    """任務卡的標題列與計畫；完成時計畫收成一行（07 §4.3）。"""
    style = theme.STATE_STYLES[task_state(state)]
    items: list[ui.Item[ui.LayoutView]] = [ui.TextDisplay(f"### {style.icon} {style.label}")]
    if streaming:
        progress = [f"用了 {state.tool_calls} 次工具"] if state.tool_calls else []
        if state.elapsed_s is not None:
            progress.append(f"已 {state.elapsed_s:.0f} 秒")
        if progress:
            items.append(ui.TextDisplay("-# " + " ・ ".join(progress)))
    if state.done and state.error is None:
        done = sum(item.status == "done" for item in state.plan)
        items.append(ui.TextDisplay(f"-# ✅ 已完成 {done} / {len(state.plan)} 個步驟"))
    else:
        items.append(ui.TextDisplay(plan_text(state.plan)))
    if streaming and state.activity:
        items.append(ui.TextDisplay("\n".join(f"-# └ {a}" for a in state.activity)))
    items.append(ui.Separator())
    return items


def render_answer(
    state: AnswerState, part: str, *, first: bool = True, last: bool = True
) -> ui.LayoutView:
    """`part` 是這則訊息要顯示的答案段落（Renderer 用 `split_text` 切好）。"""
    items: list[ui.Item[ui.LayoutView]] = []
    if first and state.assistant:
        items.append(ui.TextDisplay(f"### {state.assistant}"))
    if first and state.answered:
        items.append(ui.TextDisplay(f"-# {state.answered}"))
    halted = state.done or state.error is not None or state.waiting or state.paused
    streaming = last and not halted
    if first and state.plan:
        items.extend(_plan_block(state, streaming))
    body = part + (theme.CURSOR if streaming and part else "")
    if body.strip():
        items.append(ui.TextDisplay(body, id=ANSWER_TEXT_ID))
    if last:
        items.extend(_file_items(attached(state)))
        if len(state.files) > MAX_FILES and state.done:
            items.append(ui.TextDisplay(f"-# 還有 {len(state.files) - MAX_FILES} 個檔案沒有附上"))
        if state.error is not None:
            items.append(ui.TextDisplay(f"❌ {state.error}"))
        elif state.paused and state.status:
            items.append(ui.TextDisplay(state.status))
        elif (
            state.status and not state.done and not (state.plan and state.status in state.activity)
        ):
            # 任務卡的工具狀態已經列在計畫下面的活動裡，不重複
            items.append(ui.TextDisplay(f"-# {state.status}"))
        ended = state.done or state.error is not None
        if ended and state.remembered and state.undo_id is not None:
            items.append(_memory_note("已記住", state.remembered, theme.UNDO_LABEL, state.undo_id))
        if ended and state.learned and state.forget_id is not None:
            items.append(
                _memory_note("我記住了", state.learned, theme.FORGET_LABEL, state.forget_id)
            )
        if state.done and (sources := _sources(state.sources)):
            items.append(ui.TextDisplay(sources))
        footer = _footer(state) if ended else ""
        if footer:
            items.append(ui.TextDisplay(footer))
        if streaming and state.queue is not None:
            items.extend(switch_items(state.queue))
        if state.paused and state.task_id is not None:
            items.append(paused_controls(state.task_id))
        elif streaming and state.plan and state.task_id is not None and state.stop_id:
            items.append(running_controls(state.task_id, state.stop_id))
        elif streaming and state.stop_id is not None:
            items.append(ui.ActionRow(stop_button(state.stop_id)))
        elif state.done and state.error is None:
            buttons = []
            if state.follow_id is not None:
                buttons.append((theme.FOLLOW_LABEL, theme.FOLLOW_EMOJI, state.follow_id))
            # 放不下來源列時 `sources` 是空的，這時更需要按鈕
            if state.sources_id is not None and not (state.sources and _all_listed(state.sources)):
                buttons.append((theme.SOURCES_LABEL, theme.SOURCES_EMOJI, state.sources_id))
            if state.memories_id is not None:
                buttons.append((theme.MEMORIES_LABEL, theme.MEMORIES_EMOJI, state.memories_id))
            if buttons:
                row = ui.ActionRow[ui.LayoutView]()
                for label, emoji, custom_id in buttons:
                    row.add_item(
                        ui.Button(
                            style=discord.ButtonStyle.secondary,
                            label=label,
                            emoji=emoji,
                            custom_id=custom_id,
                        )
                    )
                items.append(row)

    if state.plan or state.paused:
        accent: int | None = theme.STATE_STYLES[task_state(state)].color
    else:
        accent = theme.RED if state.error is not None else theme.ANSWER_COLOR
    view = ui.LayoutView(timeout=None)
    if items:
        # 直接反問、還沒有本文時是空的：Discord 不接受空的 Container（#655）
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
    if last and state.approving is not None:
        view.add_item(render_approval(state.approving.event, state.approving.session_id))
    if state.sources and not within_limits(view):  # 答案很長、放不下時不列來源
        return render_answer(replace(state, sources=()), part, first=first, last=last)
    return view


def tool_status(name: str) -> str:
    """工具執行中的狀態行。只放工具名稱：參數可能含不可信內容（#30）。"""
    if name == "delegate":
        return "🔀 派子 Agent…"
    agent, separator, tool = name.partition(" › ")
    if separator:
        label = "研究員" if agent == "researcher" else agent
        action = {"web_search": "網路搜尋", "fetch_url": "讀取連結"}.get(tool, tool)
        return f"🔎 {label} › {action}…"
    return f"🔎 使用 {name}…"
