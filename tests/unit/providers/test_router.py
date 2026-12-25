from collections.abc import AsyncIterator

import pytest
from sqlalchemy import update

from shield_ai.observability.cost import Price, always_peak, is_deepseek_peak
from shield_ai.providers.base import ChatChunk, ChatRequest, GenParams, Message, ProviderError
from shield_ai.providers.catalog import Catalog
from shield_ai.providers.router import (
    BACKGROUND,
    OPEN_S,
    Choice,
    CircuitBreaker,
    Router,
    catalog_source,
    effort_for,
    vision_source,
)
from shield_ai.storage.catalog import CatalogRepo, NewModel, NewProvider, ProviderRecord
from shield_ai.storage.models import Model

REQUEST = ChatRequest(model="", messages=(Message("user", "hi"),))


class Scripted:
    """依序回應：`int` 丟出該狀態碼的錯誤，`str` 吐出這段文字。

    `fail_after` 時先吐一段再失敗。
    """

    def __init__(self, *script: int | str, fail_after: bool = False) -> None:
        self.script = list(script)
        self.fail_after = fail_after
        self.models: list[str] = []

    async def stream(self, request: ChatRequest) -> AsyncIterator[ChatChunk]:
        self.models.append(request.model)
        step = self.script.pop(0) if self.script else "ok"
        if isinstance(step, str):
            yield ChatChunk(text_delta=step)
            return
        if self.fail_after:
            yield ChatChunk(text_delta="一半")
        raise ProviderError("x", status=step, retryable=step == 429 or step >= 500)


class Clock:
    def __init__(self) -> None:
        self.now = 0.0

    def __call__(self) -> float:
        return self.now


def router(*choices: Choice, clock: Clock | None = None) -> Router:
    async def source(user_id: int) -> tuple[Choice, ...]:
        return choices

    return Router(source, breaker=CircuitBreaker(clock=clock or Clock()))


async def run(r: Router) -> list[tuple[str, str | None]]:
    return [(c.name, chunk.text_delta) async for c, chunk in r.stream(await r.choices(1), REQUEST)]


async def test_falls_back_before_any_content() -> None:
    primary, backup = Scripted(503), Scripted("備援的回答")
    r = router(Choice("1", "p", "主要", primary), Choice("2", "b", "備援", backup))
    assert await run(r) == [("備援", "備援的回答")]
    assert (primary.models, backup.models) == (["p"], ["b"])  # 換成各自的模型 ID


async def test_no_fallback_after_content_started() -> None:
    backup = Scripted("不該被呼叫")
    r = router(
        Choice("1", "p", "主要", Scripted(503, fail_after=True)), Choice("2", "b", "備援", backup)
    )
    with pytest.raises(ProviderError):
        await run(r)
    assert backup.models == []


async def test_non_retryable_errors_do_not_fall_back() -> None:
    backup = Scripted("不該被呼叫")
    r = router(Choice("1", "p", "主要", Scripted(400)), Choice("2", "b", "備援", backup))
    with pytest.raises(ProviderError) as exc:
        await run(r)
    assert exc.value.status == 400 and backup.models == []


@pytest.mark.parametrize("status", [402, 404])
async def test_unpaid_or_removed_model_falls_back(status: int) -> None:
    """供應商餘額不足、模型下架：重試沒用，但備援模型可以回答。"""
    primary, backup = Scripted(*[status] * 3), Scripted(*["備援"] * 4)
    r = router(Choice("1", "p", "主要", primary), Choice("2", "b", "備援", backup))
    for _ in range(4):
        assert await run(r) == [("備援", "備援")]
    assert len(primary.models) == 3  # 連續失敗後熔斷，不再每次先試一次


async def test_all_failed_raises_last_error() -> None:
    r = router(Choice("1", "p", "主要", Scripted(503)), Choice("2", "b", "備援", Scripted(429)))
    with pytest.raises(ProviderError) as exc:
        await run(r)
    assert exc.value.status == 429


async def test_no_models_is_not_retryable() -> None:
    with pytest.raises(ProviderError) as exc:
        await run(router())
    assert not exc.value.retryable


async def test_circuit_breaker_skips_then_recovers() -> None:
    clock = Clock()
    primary = Scripted(503, 503, 503, "主要恢復了")
    backup = Scripted(*(["備援"] * 5))
    r = router(Choice("1", "p", "主要", primary), Choice("2", "b", "備援", backup), clock=clock)
    for _ in range(3):
        assert await run(r) == [("備援", "備援")]
    # 1 分鐘內 3 次都失敗：熔斷，直接走備援，不再打主要模型
    assert await run(r) == [("備援", "備援")]
    assert len(primary.models) == 3
    clock.now += OPEN_S + 1
    assert await run(r) == [("主要", "主要恢復了")]


async def test_single_error_does_not_open_breaker() -> None:
    breaker = CircuitBreaker(clock=Clock())
    breaker.record("m", ok=True)
    breaker.record("m", ok=False)
    assert not breaker.is_open("m")


async def test_all_open_still_tries() -> None:
    clock = Clock()
    only = Scripted(503, 503, 503, "還是要試")
    r = router(Choice("1", "p", "主要", only), clock=clock)
    for _ in range(3):
        with pytest.raises(ProviderError):
            await run(r)
    assert await run(r) == [("主要", "還是要試")]


# ── 從目錄取模型 ──

ENV = {"DS": "sk-1", "OTHER": "sk-2"}


class Echo:
    def __init__(self, record: ProviderRecord, key: str) -> None:
        self.name = record.name

    async def stream(self, request: ChatRequest) -> AsyncIterator[ChatChunk]:
        yield ChatChunk(text_delta=f"{self.name}/{request.model}")


async def catalog(repo: CatalogRepo) -> Catalog:
    await repo.seed_if_empty(
        [
            NewProvider(
                "deepseek",
                "openai_chat",
                "https://ds",
                "DS",
                (
                    NewModel("flash", "Flash", "chat", 0.3, 1.2, 0.006),
                    NewModel("pro", "Pro", "chat"),
                ),
                extra={"price_schedule": "deepseek"},
            ),
            NewProvider(
                "other", "openai_chat", "https://o", "OTHER", (NewModel("o1", "O1", "chat"),)
            ),
        ],
        {"default": [("deepseek", "flash"), ("other", "o1")]},
    )
    c = Catalog(repo, {"openai_chat": Echo}, environ=ENV)
    await c.reload()
    return c


def ids(c: Catalog) -> dict[str, int]:
    return {m.model_id: m.id for m in c.models()}


async def test_catalog_default_role_with_prices(catalog_repo: CatalogRepo) -> None:
    c = await catalog(catalog_repo)
    choices = await Router(catalog_source(c)).choices(1)
    assert [x.name for x in choices] == ["deepseek/Flash", "other/O1"]
    assert choices[0].price == Price(input=0.3, cache_hit=0.006, output=1.2)
    assert choices[0].is_peak is is_deepseek_peak and choices[1].is_peak is always_peak
    assert await run(Router(catalog_source(c))) == [("deepseek/Flash", "deepseek/flash")]


async def test_user_preference_comes_first(catalog_repo: CatalogRepo) -> None:
    c = await catalog(catalog_repo)

    async def prefers_pro(user_id: int) -> int | None:
        return ids(c)["pro"]

    choices = await Router(catalog_source(c, preference=prefers_pro)).choices(1)
    assert [x.name for x in choices] == ["deepseek/Pro", "deepseek/Flash", "other/O1"]
    await c.set_model_enabled(ids(c)["pro"], False, actor_id=1)  # 停用的偏好略過
    choices = await Router(catalog_source(c, preference=prefers_pro)).choices(1)
    assert [x.name for x in choices] == ["deepseek/Flash", "other/O1"]


async def test_preference_failure_uses_default(catalog_repo: CatalogRepo) -> None:
    c = await catalog(catalog_repo)

    async def broken(user_id: int) -> int | None:
        raise OSError("database is locked")

    choices = await Router(catalog_source(c, preference=broken)).choices(1)
    assert [x.name for x in choices] == ["deepseek/Flash", "other/O1"]


async def test_repo_user_pref_is_none_by_default(catalog_repo: CatalogRepo) -> None:
    await catalog(catalog_repo)
    assert await catalog_repo.user_pref(1) is None


async def test_vision_comes_from_capabilities(catalog_repo: CatalogRepo) -> None:
    c = await catalog(catalog_repo)
    async with catalog_repo._sessions.begin() as session:
        await session.execute(
            update(Model)
            .where(Model.model_id == "flash")
            .values(capabilities_json={"vision": True})
        )
    await c.reload()
    choices = await Router(catalog_source(c)).choices(1)
    # 能力沒寫 vision 就是 false
    assert [(x.name, x.vision) for x in choices] == [("deepseek/Flash", True), ("other/O1", False)]


async def test_vision_uses_the_first_chat_model_that_can_see(catalog_repo: CatalogRepo) -> None:
    """#464：不用另外設定看圖的模型。"""
    c = await catalog(catalog_repo)
    vision = Router(vision_source(c))
    assert await vision.choices(1) == ()  # 沒有一個能看圖
    o1 = next(m.id for m in c.models() if m.display_name == "O1")
    await c.set_capability(o1, "vision", True, actor_id=1)
    assert [x.name for x in await vision.choices(1)] == ["other/O1"]


async def test_background_role_follows_chat_when_unset(catalog_repo: CatalogRepo) -> None:
    c = await catalog(catalog_repo)
    background = Router(catalog_source(c, role=BACKGROUND))
    assert [x.name for x in await background.choices(1)] == ["deepseek/Flash", "other/O1"]
    o1 = next(m.id for m in c.models() if m.display_name == "O1")
    await c.set_role(BACKGROUND, [o1], actor_id=1)
    assert [x.name for x in await background.choices(1)] == ["other/O1"]
    # 設定的模型停用時也跟著聊天模型；其他角色沒有設定就是沒有，不能自己拿聊天模型來用
    await c.set_model_enabled(o1, False, actor_id=1)
    assert [x.name for x in await background.choices(1)] == ["deepseek/Flash"]
    assert await Router(catalog_source(c, role="moderation")).choices(1) == ()


class Seen:
    def __init__(self) -> None:
        self.efforts: list[str | None] = []

    async def stream(self, request: ChatRequest) -> AsyncIterator[ChatChunk]:
        self.efforts.append(request.params.reasoning_effort)
        yield ChatChunk(text_delta="ok")


@pytest.mark.parametrize(
    ("capability", "requested", "sent"),
    [
        ("none", "high", None),
        ("toggle", "none", "none"),
        ("toggle", "medium", "medium"),
        ("always", "none", "low"),
        ("always", "high", "high"),
        ("toggle", None, None),
    ],
)
def test_effort_follows_capability(
    capability: str, requested: str | None, sent: str | None
) -> None:
    """#115：`none` 不送、`always` 關不掉（送 low）、`toggle` 照送。"""
    choice = Choice("k", "m", "M", Seen(), reasoning=capability)
    assert effort_for(choice, requested) == sent  # type: ignore[arg-type]


async def test_stream_sends_effort_per_model() -> None:
    """備援模型的能力不同時，各自調整送出的強度。"""
    first, second = Scripted(500), Seen()
    r = router(
        Choice("a", "a", "A", first, reasoning="toggle"),
        Choice("b", "b", "B", second, reasoning="none"),
    )
    request = ChatRequest(
        model="", messages=REQUEST.messages, params=GenParams(reasoning_effort="high")
    )
    assert [c.name async for c, _ in r.stream(await r.choices(1), request)] == ["B"]
    assert second.efforts == [None]


async def test_reasoning_comes_from_capabilities(catalog_repo: CatalogRepo) -> None:
    c = await catalog(catalog_repo)
    async with catalog_repo._sessions.begin() as session:
        await session.execute(
            update(Model)
            .where(Model.model_id == "flash")
            .values(capabilities_json={"reasoning": "toggle"})
        )
    await c.reload()
    choices = await Router(catalog_source(c)).choices(1)
    assert [(x.name, x.reasoning) for x in choices] == [
        ("deepseek/Flash", "toggle"),
        ("other/O1", "none"),
    ]


async def test_queueing_is_not_the_start_of_an_answer() -> None:
    """排隊之後才失敗，照樣可以換備援（#617）。"""

    class QueuedThenDown:
        async def stream(self, request: ChatRequest) -> AsyncIterator[ChatChunk]:
            yield ChatChunk(queued=1)
            yield ChatChunk(queued=0)
            raise ProviderError("x", status=503, retryable=True)

    r = router(Choice("1", "p", "主要", QueuedThenDown()), Choice("2", "b", "備援", Scripted("好")))
    got = [(c.name, x.queued, x.text_delta) async for c, x in r.stream(await r.choices(1), REQUEST)]
    assert got == [("主要", 1, None), ("主要", 0, None), ("備援", None, "好")]
