"""一個回合進行到一半的狀態：每一步結束、`ask_user` 或核准暫停時存進 DB，`resume` / `proceed` 時讀回
（07 §6.1，#255）。

只在 `agent/` 內部使用；存進 DB 的是這裡的 JSON，storage 不解析。
訊息的 `provider_meta`（思考簽章等）也存進來：恢復後同一回合的工具迴圈照樣送回（#149）。
圖片不存進 DB（#127）：恢復後的請求不帶原圖，模型只看得到之前步驟自己寫的內容。
"""

import json
from collections.abc import Mapping
from dataclasses import asdict, dataclass, field, replace
from datetime import datetime
from typing import Any

from shield_ai.agent.billing import Charge
from shield_ai.agent.events import FormField, Option, PlanItem, Question
from shield_ai.agent.inbound import (
    AttachmentRef,
    InboundMessage,
    MessageRef,
    Persona,
    Scope,
    UserRef,
)
from shield_ai.control.billing import Explanation
from shield_ai.memory.session import LoadedConversation
from shield_ai.providers.base import ImagePart, Message, ProviderMeta, ToolCall, Usage
from shield_ai.skills import Skill

NO_ANSWER = "這次沒有整理出答案。可以把問題拆小一點再問一次。"
"""步數用完或模型一直回空白時給使用者的訊息。"""

VERSION = 1
"""格式版本：之後改格式時，讀到舊版可以回覆「已過期」而不是讀錯。"""


@dataclass(slots=True)
class Turn:
    inbound: InboundMessage
    messages: list[Message]
    loaded: LoadedConversation | None
    """對話記憶；None 表示這回合不保存（沒有記憶或讀取失敗）。`history` 已經在 `messages` 裡。"""
    step: int = 0
    answer: list[str] = field(default_factory=list)
    usage: Usage | None = None
    tools_loaded: list[str] = field(default_factory=list)
    """`tool_search` 載入的工具名稱，依載入的順序（#233）。"""
    skills_loaded: list[str] = field(default_factory=list)
    """`use_skill` 載入的 Skill 名稱，依載入的順序（#280）。"""
    plan: tuple[PlanItem, ...] = ()
    """存檔當下的計畫（Planner 只在記憶體），恢復時放回去。"""
    instructions: list[str] = field(default_factory=list)
    """使用者中途的補充指示，依送出的順序（#259）；回合完成時和問題一起存進對話紀錄。"""
    approved: list[str] = field(default_factory=list)
    """使用者選了「本任務都允許」的工具名稱（#269）：這個 Session 之後不再問。"""
    files: list[str] = field(default_factory=list)
    """這個任務產出的檔名，依產出的順序；任務完成時寫進回顧記憶（#281）。"""
    sources: list[str] = field(default_factory=list)
    """讀過的網址，依讀到的順序（`ToolResult.sources`，#597）；回合完成時列在卡片上。"""
    found: list[str] = field(default_factory=list)
    """只在搜尋結果看過摘要的網址；沒有讀過任何一頁時才列出。"""
    recalled: list[int] = field(default_factory=list)
    """回答前帶入的長期記憶的編號（#734）；回合完成時卡片放「🧠 參考的記憶」。"""
    searches: int = 0
    """這個回合搜尋了幾次，包含子 Agent 的（#626）。"""
    opened: int = 0
    """這個回合用 `fetch_url` 開了幾次（#639）；子 Agent 各算各的。"""
    charge: Charge | None = None
    """正式計費的決定；None 是試用期（#318）。"""
    model: str | None = None
    """排隊時改用的模型（`Choice.key`，#617），只有這個回合用；None 是照原本的選擇。"""
    # 以下只在等待回答時有值
    ask_call_id: str | None = None
    questions: tuple[Question, ...] = ()
    # 只在等待核准時有值
    approval_call_id: str | None = None
    approval_personal: bool = False
    """只有提問者本人能決定（`ToolSpec.confirm`），不看伺服器的核准者設定（#586）。"""
    # 以下只在記憶體（不存進 DB，#127）
    main: "Turn | None" = None
    """子 Agent 的回合才有：派它出去的主回合，搜尋次數算在那裡。"""
    skills: Mapping[str, Skill] | None = None
    """這位使用者能用的 Skill（內建＋自己的）；恢復的回合是 None，開始跑時重新讀（#322）。"""
    images: tuple[tuple[int, ImagePart], ...] = ()
    """這回合審查通過的圖片（附件編號, 圖片）。"""
    described: str | None = None
    """圖片轉成的文字描述；備援模型沒有 vision 時用，做過一次就重複用。"""


def assistant_of(turn: Turn | None) -> tuple[str | None, str | None]:
    """`(助理的圖示與名稱, 助理的識別)`：接著做的卡片要和原本的一樣（#724）。"""
    if turn is None or turn.inbound.persona is None:
        return None, None
    return turn.inbound.persona.title, turn.inbound.scope.assistant


def dump(turn: Turn) -> str:
    loaded = turn.loaded
    data = {
        "v": VERSION,
        "inbound": asdict(turn.inbound),
        "messages": [asdict(replace(m, images=())) for m in turn.messages],
        "loaded": None
        if loaded is None
        else {
            "user_id": loaded.user_id,
            "place_id": loaded.place_id,
            "guild_id": loaded.guild_id,
            "conversation_id": loaded.conversation_id,
            "assistant": loaded.assistant,
        },
        "step": turn.step,
        "answer": turn.answer,
        "usage": None if turn.usage is None else asdict(turn.usage),
        "tools_loaded": turn.tools_loaded,
        "skills_loaded": turn.skills_loaded,
        "ask_call_id": turn.ask_call_id,
        "questions": [asdict(q) for q in turn.questions],
        "plan": [asdict(p) for p in turn.plan],
        "instructions": turn.instructions,
        "approved": turn.approved,
        "approval_call_id": turn.approval_call_id,
        "approval_personal": turn.approval_personal,
        "files": turn.files,
        "sources": turn.sources,
        "found": turn.found,
        "recalled": turn.recalled,
        "searches": turn.searches,
        "opened": turn.opened,
        "model": turn.model,
        "charge": None if turn.charge is None else _dump_charge(turn.charge),
    }
    return json.dumps(data, ensure_ascii=False)


def _dump_charge(charge: Charge) -> dict[str, Any]:
    data = asdict(charge)
    if charge.explanation is not None:
        data["explanation"]["at"] = charge.explanation.at.isoformat()
    return data


def _charge(d: dict[str, Any]) -> Charge:
    # `.get`：加上告知與試用活動之前存的狀態沒有這幾項
    note = d.get("explanation")
    return Charge(
        tuple(d["tiers"]),
        d["downgrade"],
        d["points"],
        None if note is None else Explanation(note["text"], datetime.fromisoformat(note["at"])),
        d.get("discount", 0),
        d.get("banner"),
    )


def _inbound(d: dict[str, Any]) -> InboundMessage:
    reply_to = d["reply_to"]
    persona = d.get("persona")  # #724 之前存的狀態沒有這一項
    return InboundMessage(
        platform=d["platform"],
        user=UserRef(d["user"]["id"], d["user"]["display_name"], tuple(d["user"]["role_ids"])),
        scope=Scope(**d["scope"]),
        text=d["text"],
        attachments=tuple(AttachmentRef(**a) for a in d["attachments"]),
        reply_to=None if reply_to is None else MessageRef(**reply_to),
        command=d["command"],
        model=d["model"],
        assistant=d["assistant"],
        persona=None if persona is None else Persona(**persona),
        skill=d.get("skill"),
        # `.get`：#586 之前存的狀態沒有這一項
        unattended=d.get("unattended", False),
    )


def _meta(d: dict[str, Any] | None) -> ProviderMeta | None:
    return None if d is None else ProviderMeta(d["adapter"], d["data"])


def _message(d: dict[str, Any]) -> Message:
    # `.get`：#149 之前存的等待狀態沒有 provider_meta
    return Message(
        role=d["role"],
        content=d["content"],
        tool_calls=tuple(
            ToolCall(c["id"], c["name"], c["arguments"], _meta(c.get("provider_meta")))
            for c in d["tool_calls"]
        ),
        tool_call_id=d["tool_call_id"],
        reasoning=d["reasoning"],
        provider_meta=_meta(d.get("provider_meta")),
    )


def _question(d: dict[str, Any]) -> Question:
    return Question(
        d["id"],
        d["prompt"],
        d["kind"],
        tuple(Option(**o) for o in d["options"]),
        d["allow_other"],
        d.get("min_values", 1),  # #265 之前存的等待紀錄沒有這兩個欄位
        d.get("max_values", 1),
        tuple(
            FormField(
                f["id"], f["label"], f["kind"], tuple(f["options"]), f["required"], f["placeholder"]
            )
            for f in d.get("fields", [])
        ),
    )


def load(raw: str) -> Turn | None:
    """格式版本不符時回傳 None。"""
    data = json.loads(raw)
    if data.get("v") != VERSION:
        return None
    loaded = data["loaded"]
    # `.get`：#318 之前存的狀態沒有這一項，照試用期跑完
    charge = data.get("charge")
    return Turn(
        inbound=_inbound(data["inbound"]),
        messages=[_message(m) for m in data["messages"]],
        loaded=None if loaded is None else LoadedConversation(**loaded, history=()),
        step=data["step"],
        answer=list(data["answer"]),
        usage=None if data["usage"] is None else Usage(**data["usage"]),
        # `.get`：#233 之前存的等待狀態沒有這一項
        tools_loaded=list(data.get("tools_loaded", [])),
        skills_loaded=list(data.get("skills_loaded", [])),
        ask_call_id=data["ask_call_id"],
        questions=tuple(_question(q) for q in data["questions"]),
        plan=tuple(PlanItem(**p) for p in data["plan"]),
        # `.get`：#259 之前存的暫停狀態沒有這一項
        instructions=list(data.get("instructions", [])),
        # `.get`：#269 之前存的狀態沒有這兩項
        approved=list(data.get("approved", [])),
        approval_call_id=data.get("approval_call_id"),
        # `.get`：#586 之前存的狀態沒有這一項
        approval_personal=data.get("approval_personal", False),
        # `.get`：#281 之前存的狀態沒有這一項
        files=list(data.get("files", [])),
        # `.get`：#734 之前存的狀態沒有這一項
        recalled=list(data.get("recalled", [])),
        # `.get`：#597 之前存的狀態沒有這兩項，#626 之前的沒有 `searches`
        sources=list(data.get("sources", [])),
        found=list(data.get("found", [])),
        searches=data.get("searches", 0),
        # `.get`：#639 之前存的狀態沒有這一項
        opened=data.get("opened", 0),
        charge=None if charge is None else _charge(charge),
        # `.get`：#617 之前存的狀態沒有這一項
        model=data.get("model"),
    )
