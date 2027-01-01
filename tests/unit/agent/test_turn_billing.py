"""正式計費套用到回合：等級限制、扣點、點數不夠時降級（05 §4、P3-7 PR B、#318）。"""

import asyncio
from collections.abc import AsyncIterator, Sequence
from dataclasses import replace
from datetime import UTC, datetime
from typing import Any
from unittest.mock import AsyncMock

import pytest
from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from shield_ai.agent import model_call
from shield_ai.agent.billing import (
    CHEAPEST,
    HAS_CARDS,
    LOCKED_OUT,
    NO_ALLOWED_MODEL,
    NO_POINTS_FOR_TOOL,
    OUT_OF_POINTS,
    RECOVERS,
    Charge,
    TurnBilling,
)
from shield_ai.agent.delegate import AgentSpec
from shield_ai.agent.events import AgentEvent, ModelOption, Queued, TurnCompleted, TurnFailed
from shield_ai.agent.inbound import InboundMessage, Persona, Scope, UserRef
from shield_ai.agent.loop import AgentLoop
from shield_ai.agent.turn import Turn, dump, load
from shield_ai.control.billing import Billing, BillingMode, Explanation, points_for
from shield_ai.control.quotas import IMAGE_POINTS, SEARCH_POINTS, TrialQuota
from shield_ai.observability.cost import Price, UsageRecorder
from shield_ai.providers.base import (
    ChatChunk,
    ChatProvider,
    ChatRequest,
    ProviderError,
    ToolCallDelta,
    Usage,
)
from shield_ai.providers.keypool import KeyPool, PooledProvider
from shield_ai.providers.router import Choice, Router
from shield_ai.storage.access import AccessRepo
from shield_ai.storage.campaigns import CampaignInfo, CampaignRepo
from shield_ai.storage.models import Campaign, UsageEvent
from shield_ai.storage.quotas import QuotaRepo
from shield_ai.storage.resets import ResetRepo
from shield_ai.storage.tiers import TierInfo, TierRepo
from shield_ai.storage.usage import UsageRecord, UsageRepo
from shield_ai.tools.base import Risk, ToolContext, ToolResult, ToolSpec

NOW = datetime(2026, 12, 22, 4, tzinfo=UTC)
USER, GUILD, ROLE = 1, 20, 30
INBOUND = InboundMessage("discord", UserRef(USER, "Leo", (ROLE,)), Scope(2, GUILD), "嗨")
Sessions = async_sessionmaker[AsyncSession]
MIDNIGHT = RECOVERS.format("12/23 00:00")


class Fake:
    """回答自己被呼叫時的模型 ID；`steps` 有東西時先照它回應。"""

    def __init__(self, *steps: Exception | ChatChunk) -> None:
        self.steps = list(steps)
        self.models: list[str] = []

    async def stream(self, request: ChatRequest) -> AsyncIterator[ChatChunk]:
        self.models.append(request.model)
        if self.steps:
            step = self.steps.pop(0)
            if isinstance(step, Exception):
                raise step
            yield step
        else:
            yield ChatChunk(text_delta="好")
        yield ChatChunk(usage=Usage(10, 5), finish_reason="stop")


def choice(
    name: str, provider: ChatProvider, multiplier: float = 1.0, min_tier: str | None = None
) -> Choice:
    return Choice(name, name, name, provider, multiplier=multiplier, min_tier=min_tier)


@pytest.fixture
async def billing(db_sessions: Sessions) -> Billing:
    b = Billing(
        AccessRepo(db_sessions),
        TierRepo(db_sessions),
        UsageRepo(db_sessions),
        CampaignRepo(db_sessions),
        ResetRepo(db_sessions),
        clock=lambda: NOW,
    )
    await b.save_tier(TierInfo("free", "免費", 0, 3, True), actor_id=1)
    await b.save_tier(TierInfo("plus", "進階", 10, 100, False), actor_id=1)
    await b.switch(BillingMode.PAID, actor_id=1, reason=None)
    await b.explained(USER, NOW)  # 告知一次另外測
    return b


def agent(
    db: Sessions, billing: Billing, chain: Sequence[Choice], every: Sequence[Choice] = ()
) -> AgentLoop:
    async def source(user_id: int) -> Sequence[Choice]:
        return chain

    return AgentLoop(
        Router(source),
        tools=[],
        system_prompt="s",
        billing=TurnBilling(billing, lambda: every or chain),
        recorder=UsageRecorder(UsageRepo(db), price=Price(0, 0, 0), clock=lambda: NOW),
    )


async def ask(loop: AgentLoop, session_id: str = "s") -> AgentEvent:
    return [e async for e in loop.run_turn(INBOUND, session_id=session_id)][-1]


async def points(db: Sessions) -> list[int | None]:
    async with db() as session:
        return list(await session.scalars(select(UsageEvent.points).order_by(UsageEvent.id)))


async def spend(db: Sessions, amount: int, at: datetime = NOW) -> None:
    await UsageRepo(db).add(
        UsageRecord(USER, None, "old", "m", "chat", 0, 0, 0, 0, 0.0, at, points=amount)
    )


@pytest.mark.parametrize(
    ("multiplier", "expected"), [(1, 10), (2, 20), (0.5, 5), (0.7, 7), (0.33, 4), (0, 0)]
)
def test_points_round_up_to_a_tenth(multiplier: float, expected: int) -> None:
    assert points_for(multiplier) == expected


async def test_trial_charges_nothing(db_sessions: Sessions, billing: Billing) -> None:
    await billing.switch(BillingMode.TRIAL, actor_id=1, reason=None)
    done = await ask(agent(db_sessions, billing, [choice("vip", Fake(), 5, "plus")]))
    assert isinstance(done, TurnCompleted) and done.model == "vip" and done.notice is None
    assert await points(db_sessions) == [None]


async def test_charged_once_per_turn(db_sessions: Sessions, billing: Billing) -> None:
    call = ChatChunk(tool_call_delta=ToolCallDelta(0, id="c", name="nope", arguments_delta="{}"))
    fake = Fake(call)  # 第一步呼叫工具，第二步才回答
    done = await ask(agent(db_sessions, billing, [choice("m", fake, 2)]))
    assert isinstance(done, TurnCompleted) and done.notice is None
    assert fake.models == ["m", "m"] and await points(db_sessions) == [20, 0]


async def test_failed_call_is_not_charged(db_sessions: Sessions, billing: Billing) -> None:
    fake = Fake(ProviderError("x", retryable=False))
    assert isinstance(await ask(agent(db_sessions, billing, [choice("m", fake)])), TurnFailed)
    assert await points(db_sessions) == []


async def test_cheaper_fallback_charges_less(db_sessions: Sessions, billing: Billing) -> None:
    down = Fake(ProviderError("x", retryable=True))
    chain = [choice("main", down, 2), choice("backup", Fake(), 1)]
    await ask(agent(db_sessions, billing, chain))
    dear = [choice("main", Fake(ProviderError("x", retryable=True)), 1), choice("b", Fake(), 9)]
    await ask(agent(db_sessions, billing, dear), "s2")
    assert await points(db_sessions) == [10, 10]


async def test_tier_limits_models(db_sessions: Sessions, billing: Billing) -> None:
    vip = Fake()
    chain = [choice("vip", vip, 1, "plus"), choice("basic", Fake(), 1, "free")]
    done = await ask(agent(db_sessions, billing, chain))
    assert isinstance(done, TurnCompleted) and done.model == "basic" and vip.models == []
    await billing.grant("role", ROLE, "plus", actor_id=1, guild_id=GUILD)
    done = await ask(agent(db_sessions, billing, chain), "s2")
    assert isinstance(done, TurnCompleted) and done.model == "vip"


@pytest.mark.parametrize("min_tier", ["plus", "deleted"])
async def test_no_allowed_model_is_refused(
    db_sessions: Sessions, billing: Billing, min_tier: str
) -> None:
    fake = Fake()
    done = await ask(agent(db_sessions, billing, [choice("vip", fake, 1, min_tier)]))
    assert done == TurnFailed(NO_ALLOWED_MODEL) and fake.models == []


async def test_locked_default_uses_cheapest_allowed(
    db_sessions: Sessions, billing: Billing
) -> None:
    """管理員只把預設模型設成高等級時，低等級的人改用目錄裡其他能用的模型。"""
    vip = choice("vip", Fake(), 0.1, "plus")
    every = [vip, choice("mid", Fake(), 2), choice("low", Fake(), 1)]
    loop = agent(db_sessions, billing, [vip], every)
    done = await ask(loop)
    assert isinstance(done, TurnCompleted) and (done.model, done.notice) == (
        "low",
        f"🪙 {LOCKED_OUT}",
    )
    await spend(db_sessions, 15)  # 剩 0.5 點，不夠再扣一次
    assert await ask(loop, "s2") == TurnFailed(OUT_OF_POINTS + MIDNIGHT)
    assert await points(db_sessions) == [10, 15]


async def test_not_enough_points_uses_cheapest(db_sessions: Sessions, billing: Billing) -> None:
    await spend(db_sessions, 999, datetime(2026, 12, 21, 15, tzinfo=UTC))  # 昨天（台灣時間）的不算
    await spend(db_sessions, 15)
    big = choice("big", Fake(), 2)
    every = [big, choice("mid", Fake(), 1), choice("vip", Fake(), 0.1, "plus")]
    done = await ask(agent(db_sessions, billing, [big], every))
    assert isinstance(done, TurnCompleted) and (done.model, done.notice) == (
        "mid",
        f"🪙 {CHEAPEST}{MIDNIGHT}",
    )
    assert (await points(db_sessions))[-1] == 10


async def test_out_of_points_stops_until_recovery(db_sessions: Sessions, billing: Billing) -> None:
    """#464：連最便宜的都不夠時不再免費回答；有重置卡就提醒可以用。"""
    await spend(db_sessions, 25)
    main, low = Fake(), Fake()
    loop = agent(db_sessions, billing, [choice("main", main, 2), choice("low", low, 1)])
    assert await ask(loop) == TurnFailed(OUT_OF_POINTS + MIDNIGHT)
    await billing.give_cards(USER, 2, days=None, actor_id=1, reason=None)
    assert await ask(loop) == TurnFailed(OUT_OF_POINTS + MIDNIGHT + HAS_CARDS.format(2))
    assert main.models == low.models == [] and await points(db_sessions) == [25]
    # 不扣點的模型照樣能用
    free = agent(db_sessions, billing, [choice("main", main, 2), choice("free", Fake(), 0)])
    done = await ask(free, "s2")
    assert isinstance(done, TurnCompleted) and done.model == "free"
    assert done.notice == f"🪙 {CHEAPEST}{MIDNIGHT}{HAS_CARDS.format(2)}"


async def test_downgrade_mentions_reset_cards(db_sessions: Sessions, billing: Billing) -> None:
    await billing.give_cards(USER, 2, days=None, actor_id=1, reason=None)
    await spend(db_sessions, 25)
    chain = [choice("main", Fake(), 1), choice("low", Fake(), 0.5)]
    done = await ask(agent(db_sessions, billing, chain))
    assert (
        isinstance(done, TurnCompleted)
        and done.notice == f"🪙 {CHEAPEST}{MIDNIGHT}{HAS_CARDS.format(2)}"
    )


async def test_short_window_stops_with_exact_recovery(
    db_sessions: Sessions, billing: Billing
) -> None:
    """#464：短時間上限用完時說出這個視窗結束的時間，不是午夜。"""
    tier = TierInfo("free", "免費", 0, 100, True, "month", window_points=2, window_hours=5)
    await billing.save_tier(tier, actor_id=1)
    loop = agent(db_sessions, billing, [choice("m", Fake())])
    for session_id in ("a", "b"):
        assert isinstance(await ask(loop, session_id), TurnCompleted)
    assert await ask(loop, "c") == TurnFailed(OUT_OF_POINTS + RECOVERS.format("12/22 17:00"))
    assert await points(db_sessions) == [10, 10]


async def test_free_model_does_not_open_a_window(db_sessions: Sessions, billing: Billing) -> None:
    tier = TierInfo("free", "免費", 0, 0, True, window_points=2, window_hours=5)
    await billing.save_tier(tier, actor_id=1)
    await ask(agent(db_sessions, billing, [choice("m", Fake(), 0)]))
    now = await billing.allowance(USER, GUILD, ())
    assert now is not None and now.window_ends is None


async def test_unlimited_tier_never_downgrades(db_sessions: Sessions, billing: Billing) -> None:
    await billing.save_tier(TierInfo("free", "免費", 0, 0, True), actor_id=1)
    await spend(db_sessions, 10_000)
    done = await ask(agent(db_sessions, billing, [choice("big", Fake(), 9)]))
    assert isinstance(done, TurnCompleted) and done.notice is None


async def test_unreadable_billing_is_refused(
    db_sessions: Sessions, billing: Billing, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def broken(*args: Any) -> None:
        raise OSError("locked")

    monkeypatch.setattr(billing, "allowance", broken)
    fake = Fake()
    done = await ask(agent(db_sessions, billing, [choice("m", fake)]))
    assert isinstance(done, TurnFailed) and done.retryable and fake.models == []


async def test_switch_is_explained_once(db_sessions: Sessions, billing: Billing) -> None:
    loop = agent(db_sessions, billing, [choice("m", Fake())])
    await billing.switch(BillingMode.TRIAL, actor_id=1, reason=None)
    done = await ask(loop)  # 試用期用過，之後切換要重新說明
    assert isinstance(done, TurnCompleted) and done.notice is None
    await billing.switch(BillingMode.PAID, actor_id=1, reason=None)

    failing = [choice("m", Fake(ProviderError("x", retryable=False)))]
    assert isinstance(await ask(agent(db_sessions, billing, failing)), TurnFailed)
    done = await ask(loop, "s2")  # 上一次失敗，使用者沒看到，所以這次才說明
    assert isinstance(done, TurnCompleted) and done.notice is not None
    assert done.notice.startswith("🪙 現在是正式計費：你的等級是「免費」，每天 3 點\n")
    done = await ask(loop, "s3")
    assert isinstance(done, TurnCompleted) and done.notice is None


async def test_explanation_follows_downgrade(db_sessions: Sessions, billing: Billing) -> None:
    await billing.forget_explained(USER)
    await spend(db_sessions, 25)
    chain = [choice("m", Fake()), choice("low", Fake(), 0.5)]
    done = await ask(agent(db_sessions, billing, chain))
    assert isinstance(done, TurnCompleted) and done.notice is not None
    assert done.notice.startswith(f"🪙 {CHEAPEST}{MIDNIGHT}\n🪙 現在是正式計費")


async def test_discount_applies_to_the_model_used(db_sessions: Sessions, billing: Billing) -> None:
    async with db_sessions.begin() as session:
        session.add(
            Campaign(
                name="八折",
                scope="all",
                benefit="multiplier_discount",
                amount=20,
                starts_at=NOW,
                ends_at=datetime(2027, 1, 1, tzinfo=UTC),
                max_users=0,
                enabled=True,
            )
        )
    await ask(agent(db_sessions, billing, [choice("m", Fake(), 2)]))
    down = Fake(ProviderError("x", retryable=True))
    chain = [choice("main", down, 1), choice("backup", Fake(), 0.5)]
    await ask(agent(db_sessions, billing, chain), "s2")
    assert await points(db_sessions) == [16, 4]


async def test_banner_is_shown_on_every_answer(db_sessions: Sessions, billing: Billing) -> None:
    ends = datetime(2027, 1, 1, tzinfo=UTC)
    info = CampaignInfo(
        "歲末", NOW, ends, benefit="points_bonus", amount=1, banner_text="🎉 試用中"
    )
    await billing.save_campaign(info, actor_id=1)
    for session_id in ("a", "b"):
        done = await ask(agent(db_sessions, billing, [choice("m", Fake(), 1)]), session_id)
        assert isinstance(done, TurnCompleted) and done.notice == "🎉 試用中"


async def test_unsaved_explanation_still_answers(
    db_sessions: Sessions, billing: Billing, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def broken(*args: Any) -> None:
        raise OSError("locked")

    await billing.forget_explained(USER)
    monkeypatch.setattr(billing, "explained", broken)
    done = await ask(agent(db_sessions, billing, [choice("m", Fake())]))
    assert isinstance(done, TurnCompleted) and done.notice is not None


def test_charge_survives_pause() -> None:
    """暫停、提問、核准之後照原本的決定跑完，不會再扣一次；舊的存檔照試用期。"""
    turn = Turn(
        INBOUND,
        [],
        None,
        charge=Charge(("free",), CHEAPEST, 0, Explanation("說明", NOW), 20, "公告"),
    )
    loaded = load(dump(turn))
    assert loaded is not None and loaded.charge == turn.charge
    before = dump(Turn(INBOUND, [], None, charge=Charge(("free",), None, 5)))
    loaded = load(
        before.replace(', "explanation": null, "discount": 0, "banner": null', "")
    )  # 加上告知與活動之前的存檔
    assert loaded is not None and loaded.charge == Charge(("free",), None, 5)
    old = load(dump(Turn(INBOUND, [], None)).replace(', "charge": null', ""))
    assert old is not None and old.charge is None


# ── 搜尋與生圖另外扣點（#584）──


class SearchArgs(BaseModel):
    query: str = ""


def tool(name: str, ran: list[str]) -> ToolSpec:
    async def func(args: SearchArgs, ctx: ToolContext) -> ToolResult:
        ran.append(name)
        return ToolResult("結果")

    return ToolSpec(name, name, SearchArgs, func, Risk.NONE)


def tool_calls(*names: str) -> list[ChatChunk]:
    return [
        ChatChunk(tool_call_delta=ToolCallDelta(i, id=f"c{i}", name=n, arguments_delta="{}"))
        for i, n in enumerate(names)
    ]


class Script:
    """每次請求依序照一個腳本回應；記下請求。"""

    def __init__(self, *turns: list[ChatChunk]) -> None:
        self.turns = list(turns)
        self.requests: list[ChatRequest] = []

    async def stream(self, request: ChatRequest) -> AsyncIterator[ChatChunk]:
        self.requests.append(request)
        for chunk in self.turns.pop(0) if self.turns else [ChatChunk(text_delta="好")]:
            yield chunk

    def results(self) -> list[str]:
        return [m.content for m in self.requests[-1].messages if m.role == "tool"]


class Unreadable(TrialQuota):
    async def tool_points(self) -> dict[str, float]:
        raise OSError("database is locked")


def paid_agent(
    db: Sessions,
    billing: Billing,
    script: Script,
    ran: list[str],
    *,
    quota: type[TrialQuota] = TrialQuota,
    child: Script | None = None,
) -> AgentLoop:
    async def source(user_id: int) -> Sequence[Choice]:
        return [choice("m", script)]

    return AgentLoop(
        Router(source),
        tools=[tool(n, ran) for n in ("web_search", "image_gen", "fetch_url")],
        system_prompt="s",
        billing=TurnBilling(billing, lambda: [choice("m", script)]),
        recorder=UsageRecorder(UsageRepo(db), price=Price(0, 0, 0), clock=lambda: NOW),
        quota=quota(
            UsageRepo(db),
            QuotaRepo(db),
            daily_budget_usd=1,
            monthly_budget_usd=1,
            rate_per_minute={"user": 0, "channel": 0, "guild": 0},
            tool_points={SEARCH_POINTS: 0.1, IMAGE_POINTS: 1.0},
            task_limits={},
            clock=lambda: NOW,
        ),
        agents=[
            AgentSpec(
                name="researcher", description="x", model="fast", tools=["web_search"], max_steps=3
            )
        ],
        agent_router=lambda role: Router.fixed(child or Script(), role, role),
    )


async def used(db: Sessions) -> int:
    return await UsageRepo(db).points_since(USER, datetime(2026, 12, 1, tzinfo=UTC))


async def test_search_and_images_cost_points(db_sessions: Sessions, billing: Billing) -> None:
    ran: list[str] = []
    script = Script(tool_calls("web_search", "web_search", "image_gen", "fetch_url"))
    await ask(paid_agent(db_sessions, billing, script, ran))
    assert len(ran) == 4
    # 使用量沒有回報（腳本沒有 usage），所以只有工具：0.1 + 0.1 + 1 點；讀網頁不扣
    assert await used(db_sessions) == 12


async def test_searches_over_the_limit_cost_nothing(
    db_sessions: Sessions, billing: Billing
) -> None:
    ran: list[str] = []
    await ask(paid_agent(db_sessions, billing, Script(tool_calls(*["web_search"] * 5)), ran))
    assert len(ran) == 3 and await used(db_sessions) == 3


async def test_tools_are_free_during_trial(db_sessions: Sessions, billing: Billing) -> None:
    await billing.switch(BillingMode.TRIAL, actor_id=1, reason=None)
    ran: list[str] = []
    await ask(paid_agent(db_sessions, billing, Script(tool_calls("web_search", "image_gen")), ran))
    assert len(ran) == 2 and await used(db_sessions) == 0


async def test_tool_without_enough_points_is_not_run(
    db_sessions: Sessions, billing: Billing
) -> None:
    await spend(db_sessions, 19)  # 剩 1.1 點：第一次搜尋後剩 1 點
    ran: list[str] = []
    script = Script(tool_calls("web_search", "image_gen", "web_search", "fetch_url"))
    done = await ask(paid_agent(db_sessions, billing, script, ran))
    assert isinstance(done, TurnCompleted) and done.text == "好"  # 任務不中斷
    assert sorted(ran) == ["fetch_url", "image_gen", "web_search"]
    assert script.results().count(NO_POINTS_FOR_TOOL) == 1
    assert await used(db_sessions) == 30


async def test_tool_is_not_run_when_points_are_unreadable(
    db_sessions: Sessions, billing: Billing
) -> None:
    ran: list[str] = []
    script = Script(tool_calls("web_search", "fetch_url"))
    done = await ask(paid_agent(db_sessions, billing, script, ran, quota=Unreadable))
    assert isinstance(done, TurnCompleted) and ran == ["fetch_url"]
    assert any("暫時無法確認點數" in r for r in script.results())


async def test_parallel_children_do_not_overspend(db_sessions: Sessions, billing: Billing) -> None:
    """子 Agent 的搜尋扣在原使用者身上；同時派出的不會重複花掉最後 0.1 點。"""
    await spend(db_sessions, 19)
    ran: list[str] = []

    class Child(Script):
        async def stream(self, request: ChatRequest) -> AsyncIterator[ChatChunk]:
            searched = any(m.role == "tool" for m in request.messages)
            for chunk in [ChatChunk(text_delta="結論")] if searched else tool_calls("web_search"):
                yield chunk

    delegates = [
        ChatChunk(
            tool_call_delta=ToolCallDelta(
                i, id=f"d{i}", name="delegate", arguments_delta='{"agent":"researcher","task":"t"}'
            )
        )
        for i in range(2)
    ]
    script = Script([*delegates, ChatChunk(usage=Usage(10, 5))])  # 提問扣 1 點，剩 0.1 點
    await ask(paid_agent(db_sessions, billing, script, ran, child=Child()))
    assert ran == ["web_search"] and await used(db_sessions) == 30
    assert all("結論" in r for r in script.results())


# ── 排隊時換成別家的模型（#617）──


class Line:
    """先排隊幾次才回答；`sent` 是真的送出的次數。"""

    def __init__(self, *places: int) -> None:
        self.places, self.sent = places, 0

    async def stream(self, request: ChatRequest) -> AsyncIterator[ChatChunk]:
        for place in self.places:
            yield ChatChunk(queued=place)
        self.sent += 1
        yield ChatChunk(text_delta="排到了", usage=Usage(10, 5), finish_reason="stop")


def vendor(c: Choice, name: str, *, busy: bool = False) -> Choice:
    return replace(c, name=f"{name}/{c.name}", vendor=name, busy=lambda: busy)


@pytest.fixture
def at_once(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(model_call, "QUEUE_NOTICE_S", 0)


async def play(loop: AgentLoop, pick: str | None, *, at: int = 2) -> list[AgentEvent]:
    """排到第 `at` 位時改用 `pick`。"""
    events = []
    async for e in loop.run_turn(INBOUND, session_id="s"):
        events.append(e)
        if pick is not None and isinstance(e, Queued) and e.position == at:
            assert await loop.switch_model("s", pick)
    return events


@pytest.mark.usefixtures("at_once")
async def test_offers_only_models_that_can_answer_now(
    db_sessions: Sessions, billing: Billing
) -> None:
    line, fast = Line(2, 0), Fake()
    current = vendor(choice("nova", line, 1), "aither")
    every = [
        current,
        vendor(choice("titan", Fake(), 1), "aither"),  # 同一家一樣要排
        vendor(choice("flash", fast, 2), "deepseek"),
        vendor(choice("full", fast, 1), "nim", busy=True),
        vendor(choice("big", fast, 1, "plus"), "openai"),  # 等級不夠
        vendor(choice("huge", fast, 9), "xai"),  # 點數不夠
    ]
    events = await play(agent(db_sessions, billing, [current], every), None)
    assert events[0] == Queued(
        2,
        "不想等的話，可以換一家的模型回答這一次。點數照新的模型扣一次（原本 1 點）。",
        (ModelOption("flash", "deepseek/flash", "這次扣 2 點"),),
    )
    assert line.sent == 1 and await points(db_sessions) == [10]


@pytest.mark.usefixtures("at_once")
@pytest.mark.parametrize(("multiplier", "charged"), [(2, 20), (0.5, 5), (0, 0)])
async def test_switching_charges_the_new_model_once(
    db_sessions: Sessions, billing: Billing, multiplier: float, charged: int
) -> None:
    line, other = Line(2, 1, 0), Fake()
    current = vendor(choice("nova", line, 1), "aither")
    picked = vendor(choice("flash", other, multiplier), "deepseek")
    events = await play(agent(db_sessions, billing, [current], [current, picked]), "flash")
    done = events[-1]
    assert isinstance(done, TurnCompleted)
    # 選單消失、照新的模型回答，也不算改用備援；原本的請求沒有送出去
    assert events[1] == Queued(0) and done.text == "好"
    assert (done.model, done.fallback_from) == ("deepseek/flash", None)
    assert line.sent == 0 and await points(db_sessions) == [charged]


@pytest.mark.usefixtures("at_once")
async def test_switching_is_free_during_trial(db_sessions: Sessions, billing: Billing) -> None:
    await billing.switch(BillingMode.TRIAL, actor_id=1, reason=None)
    current = vendor(choice("nova", Line(2, 0), 1), "aither")
    picked = vendor(choice("flash", Fake(), 5), "deepseek")
    events = await play(agent(db_sessions, billing, [current], [current, picked]), "flash")
    queued = events[0]
    assert isinstance(queued, Queued) and "現在是試用期，不用點數" in queued.note
    assert queued.options == (ModelOption("flash", "deepseek/flash", "不用點數"),)
    assert await points(db_sessions) == [None]


@pytest.mark.usefixtures("at_once")
async def test_unlimited_tier_is_told_so(db_sessions: Sessions, billing: Billing) -> None:
    await billing.save_tier(TierInfo("free", "免費", 0, 0, True), actor_id=1)
    current = vendor(choice("nova", Line(2, 0), 1), "aither")
    picked = vendor(choice("flash", Fake(), 5), "deepseek")
    events = await play(agent(db_sessions, billing, [current], [current, picked]), None)
    queued = events[0]
    assert isinstance(queued, Queued) and "你的等級不限點數" in queued.note
    assert queued.options[0].detail == "不限點數"


@pytest.mark.usefixtures("at_once")
async def test_cannot_switch_to_a_model_not_offered_or_too_late(
    db_sessions: Sessions, billing: Billing
) -> None:
    current = vendor(choice("nova", Line(2, 0), 1), "aither")
    big = vendor(choice("big", Fake(), 1, "plus"), "openai")
    flash = vendor(choice("flash", Fake(), 1), "deepseek")
    loop = agent(db_sessions, billing, [current], [current, big, flash])
    async for e in loop.run_turn(INBOUND, session_id="s"):
        if isinstance(e, Queued) and e.position:
            assert not await loop.switch_model("s", "big")
            assert not await loop.switch_model("other", "flash")
        else:  # 輪到了：選單清掉，不能再換
            assert not await loop.switch_model("s", "flash")
    assert not await loop.switch_model("s", "flash")


@pytest.mark.usefixtures("at_once")
async def test_no_switch_after_the_answer_was_charged(
    db_sessions: Sessions, billing: Billing
) -> None:
    """第二步才排隊：已經扣過點，只顯示排隊，不能換。"""
    current = vendor(choice("nova", Line(2, 0), 1), "aither")
    flash = vendor(choice("flash", Fake(), 1), "deepseek")
    billed = TurnBilling(billing, lambda: [current, flash])
    loop = agent(db_sessions, billing, [current], [current, flash])
    charge = await billed.start(INBOUND, [current])
    assert isinstance(charge, Charge)
    turn = Turn(INBOUND, [], None, step=1, charge=charge)
    assert await loop._model._queued(turn, "s", 2, current) == Queued(2)


@pytest.mark.usefixtures("at_once")
@pytest.mark.parametrize("why", ["no_offers", "error"])
async def test_queue_goes_on_when_there_is_nothing_to_switch_to(
    db_sessions: Sessions, billing: Billing, monkeypatch: pytest.MonkeyPatch, why: str
) -> None:
    """沒有別家可以換、或讀不到點數：只是沒有選單，照樣排到回答為止。"""
    current = vendor(choice("nova", Line(2, 0), 1), "aither")
    flash = vendor(choice("flash", Fake(), 1), "deepseek")
    if why == "error":
        monkeypatch.setattr(TurnBilling, "offers", AsyncMock(side_effect=RuntimeError("讀不到")))
    every = [current, flash] if why == "error" else [current]
    events = await play(agent(db_sessions, billing, [current], every), None)
    assert events[:2] == [Queued(2), Queued(0)]
    assert isinstance(events[-1], TurnCompleted) and events[-1].text == "排到了"


@pytest.mark.usefixtures("at_once")
async def test_cannot_switch_after_stopping_in_the_queue(
    db_sessions: Sessions, billing: Billing
) -> None:
    current = vendor(choice("nova", Line(2, 1, 0), 1), "aither")
    flash = vendor(choice("flash", Fake(), 1), "deepseek")
    loop = agent(db_sessions, billing, [current], [current, flash])
    events = []
    async for e in loop.run_turn(INBOUND, session_id="s"):
        events.append(e)
        if isinstance(e, Queued):
            assert e.options
            await loop.cancel("s")
    assert events[-1] == TurnFailed("已停止")
    assert not await loop.switch_model("s", "flash")


def test_switched_model_survives_a_pause() -> None:
    turn = load(dump(Turn(INBOUND, [], None, model="7")))
    assert turn is not None and turn.model == "7"


@pytest.mark.usefixtures("at_once")
async def test_switching_leaves_the_real_queue(db_sessions: Sessions, billing: Billing) -> None:
    pool = KeyPool(["k"], parallel=1)
    nova = replace(choice("nova", PooledProvider(pool, lambda key: Fake())), vendor="aither")
    flash = vendor(choice("flash", Fake(), 1), "deepseek")
    async with pool.slot("k"):
        events = await play(agent(db_sessions, billing, [nova], [nova, flash]), "flash", at=1)
        assert isinstance(events[-1], TurnCompleted) and events[-1].model == "deepseek/flash"
        await asyncio.sleep(0.01)
        assert len(pool._lines["k"]) == 1  # 只剩測試自己佔的


async def test_assistant_model_comes_first_but_keeps_tier_limits(
    db_sessions: Sessions, billing: Billing
) -> None:
    """自訂助理指定的模型（#724）：照它扣點；等級不能用的不會因為助理就能用。"""
    script = Fake()
    usual, picked = choice("usual", script), choice("picked", script, 0.5)
    locked = choice("locked", script, min_tier="plus")
    loop = agent(db_sessions, billing, [usual], [usual, picked, locked])
    for model in ("picked", "locked", "gone"):
        asked = replace(INBOUND, persona=Persona("老師", "🎓", "有耐心", model))
        events = [e async for e in loop.run_turn(asked, session_id=model)]
        assert isinstance(events[-1], TurnCompleted)
    assert script.models == ["picked", "usual", "usual"]
    assert await points(db_sessions) == [5, 10, 10]
