"""自動擷取用的模型（10 §8）：`fast` 角色，沒有設定時用 `default`；費用記成 `memory`。"""

from collections.abc import AsyncIterator

from shield_ai.app.container import _extraction
from shield_ai.observability.cost import Price, UsageRecorder
from shield_ai.observability.status import ModelStats
from shield_ai.providers.base import ChatChunk, ChatRequest, Message, Usage
from shield_ai.providers.catalog import Catalog
from shield_ai.storage.catalog import CatalogRepo, NewModel, NewProvider, ProviderRecord
from shield_ai.storage.usage import UsageRecord, UsageRepo


class Echo:
    def __init__(self, record: ProviderRecord, key: str) -> None:
        pass

    async def stream(self, request: ChatRequest) -> AsyncIterator[ChatChunk]:
        yield ChatChunk(text_delta=request.model)
        yield ChatChunk(usage=Usage(100, 10), finish_reason="stop")


class Recorded(UsageRepo):
    def __init__(self) -> None:
        self.records: list[UsageRecord] = []

    async def add(self, record: UsageRecord) -> None:
        self.records.append(record)


async def test_fast_role_then_default(catalog_repo: CatalogRepo) -> None:
    models = (NewModel("flash", "Flash", "chat"), NewModel("lite", "Lite", "chat"))
    await catalog_repo.seed_if_empty(
        [NewProvider("ds", "openai_chat", "https://ds", "DS", models)],
        {"default": [("ds", "flash")]},
    )
    catalog = Catalog(catalog_repo, {"openai_chat": Echo}, environ={"DS": "sk"})
    await catalog.reload()
    repo = Recorded()
    complete = _extraction(catalog, UsageRecorder(repo, price=Price(0, 0, 0)), ModelStats())
    messages = (Message("user", "我在學 Rust"),)

    # 還沒設定 fast：用 default（第一次啟動只會建 default）
    assert await complete(1, "s", messages) == "flash"
    lite = next(m.id for m in catalog.models() if m.model_id == "lite")
    await catalog.set_role("fast", [lite], actor_id=1)
    assert await complete(1, "s", messages) == "lite"
    assert [(r.purpose, r.session_id, r.model) for r in repo.records] == [
        ("memory", "s", "flash"),
        ("memory", "s", "lite"),
    ]
