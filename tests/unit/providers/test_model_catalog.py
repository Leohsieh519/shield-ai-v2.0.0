from collections.abc import AsyncIterator

import pytest
from sqlalchemy.exc import IntegrityError

from shield_ai.providers.base import ChatChunk, ChatRequest, Message
from shield_ai.providers.catalog import Catalog, UnknownAdapter
from shield_ai.storage.catalog import CatalogRepo, NewModel, NewProvider, ProviderRecord

ENV = {"DEEPSEEK_KEYS": "sk-ds-1,sk-ds-2", "NIM_KEY": "nvapi-1"}
CHAT = NewProvider(
    name="deepseek",
    adapter="openai_chat",
    base_url="https://api.deepseek.com",
    key_ref="DEEPSEEK_KEYS",
    models=(NewModel("flash", "DeepSeek Flash", "chat"), NewModel("pro", "DeepSeek Pro", "chat")),
)
GUARD = NewProvider(
    name="nim",
    adapter="openai_chat",
    base_url="https://integrate.api.nvidia.com/v1",
    key_ref="NIM_KEY",
    models=(NewModel("guard", "Guard", "moderation"),),
)
IMAGES = NewProvider(
    name="agnes",
    adapter="openai_chat",
    base_url="https://apihub.agnes-ai.com/v1",
    key_ref="AGNES_KEYS",
    models=(NewModel("agnes-image", "Agnes Image", "image"),),
)


class EchoProvider:
    def __init__(self, record: ProviderRecord, key: str) -> None:
        self.name, self.key = record.name, key

    async def stream(self, request: ChatRequest) -> AsyncIterator[ChatChunk]:
        yield ChatChunk(text_delta=f"{self.name}:{self.key}:{request.model}")


async def make(repo: CatalogRepo) -> Catalog:
    await repo.seed_if_empty(
        [CHAT, GUARD],
        {"default": [("deepseek", "flash"), ("deepseek", "pro")], "moderation": [("nim", "guard")]},
    )
    catalog = Catalog(repo, {"openai_chat": EchoProvider}, environ=ENV)
    await catalog.reload()
    return catalog


def ids(catalog: Catalog) -> dict[str, int]:
    return {m.model_id: m.id for m in catalog.models()}


async def test_loads_from_db(catalog_repo: CatalogRepo) -> None:
    catalog = await make(catalog_repo)
    assert [p.name for p in catalog.providers()] == ["deepseek", "nim"]
    deepseek = catalog.providers()[0].id
    assert [m.model_id for m in catalog.models(deepseek)] == ["flash", "pro"]
    assert [m.model_id for m in catalog.role("default")] == ["flash", "pro"]
    assert [m.model_id for m in catalog.role("moderation")] == ["guard"]
    assert catalog.role("vision") == ()
    assert len(catalog.key_pool(deepseek)) == 2


async def test_chat_provider_rotates_keys(catalog_repo: CatalogRepo) -> None:
    catalog = await make(catalog_repo)
    flash = catalog.role("default")[0]
    provider = catalog.chat_provider(flash)
    request = ChatRequest(model=flash.model_id, messages=(Message("user", "hi"),))
    outputs = [[c.text_delta async for c in provider.stream(request)] for _ in range(2)]
    assert outputs == [["deepseek:sk-ds-1:flash"], ["deepseek:sk-ds-2:flash"]]


async def test_reload_sees_new_model(catalog_repo: CatalogRepo) -> None:
    catalog = await make(catalog_repo)
    other = Catalog(catalog_repo, {"openai_chat": EchoProvider}, environ=ENV)
    await other.reload()
    deepseek = catalog.providers()[0].id
    new_id = await catalog.add_model(deepseek, NewModel("chat-v4", "V4", "chat"))
    assert catalog.model(new_id) is not None
    assert [m.model_id for m in catalog.models(deepseek)] == ["flash", "pro", "chat-v4"]
    # 另一個實例（例如 bot 本身）要重新載入才看得到
    assert other.model(new_id) is None
    await other.reload()
    assert other.model(new_id) is not None


async def test_disabled_models_and_providers_drop_out_of_roles(
    catalog_repo: CatalogRepo,
) -> None:
    catalog = await make(catalog_repo)
    await catalog.set_model_enabled(ids(catalog)["flash"], False)
    assert [m.model_id for m in catalog.role("default")] == ["pro"]
    assert not catalog.model(ids(catalog)["flash"]).enabled  # type: ignore[union-attr]
    await catalog.set_provider_enabled(catalog.providers()[0].id, False)
    assert catalog.role("default") == ()
    await catalog.set_provider_enabled(catalog.providers()[0].id, True)
    await catalog.set_model_enabled(ids(catalog)["flash"], True)
    assert [m.model_id for m in catalog.role("default")] == ["flash", "pro"]


async def test_set_role(catalog_repo: CatalogRepo) -> None:
    catalog = await make(catalog_repo)
    flash, pro = ids(catalog)["flash"], ids(catalog)["pro"]
    await catalog.set_role("default", [pro, flash])
    await catalog.set_role("fast", [flash])
    assert [m.model_id for m in catalog.role("default")] == ["pro", "flash"]
    assert [m.model_id for m in catalog.role("fast")] == ["flash"]
    with pytest.raises(ValueError):
        await catalog.set_role("fast", [])


async def test_add_provider(catalog_repo: CatalogRepo) -> None:
    catalog = await make(catalog_repo)
    qwen = NewProvider("qwen", "openai_chat", "https://qwen.example", "QWEN_KEYS", ())
    provider_id = await catalog.add_provider(qwen)
    assert catalog.provider(provider_id) is not None
    assert len(catalog.key_pool(provider_id)) == 0  # 環境變數還沒設
    with pytest.raises(IntegrityError):
        await catalog.add_provider(qwen)  # 名稱重複


async def test_unknown_adapter_is_rejected(catalog_repo: CatalogRepo) -> None:
    catalog = await make(catalog_repo)
    with pytest.raises(UnknownAdapter):
        await catalog.add_provider(NewProvider("claude", "nope", "https://x", "K", ()))
    assert [p.name for p in catalog.providers()] == ["deepseek", "nim"]


async def test_reload_keeps_key_state(catalog_repo: CatalogRepo) -> None:
    # 401 停用的金鑰不會因為 /admin 改了別的東西、重新載入就又被拿來用
    catalog = await make(catalog_repo)
    deepseek = catalog.providers()[0].id
    catalog.key_pool(deepseek).report("sk-ds-1", 401)
    await catalog.set_model_enabled(ids(catalog)["pro"], False)
    assert {catalog.key_pool(deepseek).acquire() for _ in range(3)} == {"sk-ds-2"}


class FakeImages:
    def __init__(self, record: ProviderRecord, key: str, model: str) -> None:
        self.name, self.key, self.model = record.name, key, model

    async def generate(self, prompt: str, *, image: str | None = None) -> str:
        return f"https://img/{self.name}/{self.key}/{self.model}"


async def test_image_provider(catalog_repo: CatalogRepo) -> None:
    # #125：kind=image 的模型走生圖適配器，金鑰一樣輪替；沒有生圖適配器的供應商丟 UnknownAdapter
    await catalog_repo.seed_if_empty([CHAT, IMAGES], {"image": [("agnes", "agnes-image")]})
    catalog = Catalog(
        catalog_repo,
        {"openai_chat": EchoProvider, "gemini": EchoProvider},
        environ={**ENV, "AGNES_KEYS": "ag-1,ag-2"},
        image_adapters={"openai_chat": FakeImages},
    )
    await catalog.reload()
    provider = catalog.image_provider(catalog.role("image")[0])
    urls = [await provider.generate("貓") for _ in range(2)]
    assert urls == ["https://img/agnes/ag-1/agnes-image", "https://img/agnes/ag-2/agnes-image"]
    assert [m.model_id for m in catalog.chat_models()] == ["flash", "pro"]
    gemini = await catalog.add_provider(
        NewProvider("g", "gemini", "https://g", "G_KEY", models=(NewModel("i", "i", "image"),))
    )
    with pytest.raises(UnknownAdapter):
        catalog.image_provider(catalog.models(gemini)[0])
