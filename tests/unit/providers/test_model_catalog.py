import os
from collections.abc import AsyncIterator
from dataclasses import replace
from datetime import UTC, datetime
from typing import Any

import pytest
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from shield_ai.providers.base import ChatChunk, ChatRequest, Message
from shield_ai.providers.catalog import Catalog, UnknownAdapter
from shield_ai.providers.router import chat_choices
from shield_ai.storage.audit import AuditRepo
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


REQUEST = ChatRequest(model="", messages=(Message("user", "hi"),))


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
    new_id = await catalog.add_model(deepseek, NewModel("chat-v4", "V4", "chat"), actor_id=1)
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
    await catalog.set_model_enabled(ids(catalog)["flash"], False, actor_id=1)
    assert [m.model_id for m in catalog.role("default")] == ["pro"]
    assert not catalog.model(ids(catalog)["flash"]).enabled  # type: ignore[union-attr]
    await catalog.set_provider_enabled(catalog.providers()[0].id, False, actor_id=1)
    assert catalog.role("default") == ()
    await catalog.set_provider_enabled(catalog.providers()[0].id, True, actor_id=1)
    await catalog.set_model_enabled(ids(catalog)["flash"], True, actor_id=1)
    assert [m.model_id for m in catalog.role("default")] == ["flash", "pro"]


async def test_set_role(catalog_repo: CatalogRepo) -> None:
    catalog = await make(catalog_repo)
    flash, pro = ids(catalog)["flash"], ids(catalog)["pro"]
    await catalog.set_role("default", [pro, flash], actor_id=1)
    await catalog.set_role("fast", [flash], actor_id=1)
    assert [m.model_id for m in catalog.role("default")] == ["pro", "flash"]
    assert [m.model_id for m in catalog.role("fast")] == ["flash"]
    # 只有 `fast` 可以清掉（跟著 `default`，#464）；審查清掉會擋下所有訊息
    for role in ("default", "moderation", "image"):
        with pytest.raises(ValueError):
            await catalog.set_role(role, [], actor_id=1)
    assert await catalog.set_role("fast", [], actor_id=1)
    assert catalog.role_ids("fast") == ()
    assert not await catalog.set_role("fast", [], actor_id=1)  # 本來就是空的


async def test_add_provider(catalog_repo: CatalogRepo) -> None:
    catalog = await make(catalog_repo)
    qwen = NewProvider("qwen", "openai_chat", "https://qwen.example", "QWEN_KEYS", ())
    provider_id = await catalog.add_provider(qwen, actor_id=1)
    assert catalog.provider(provider_id) is not None
    assert len(catalog.key_pool(provider_id)) == 0  # 環境變數還沒設
    with pytest.raises(IntegrityError):
        await catalog.add_provider(qwen, actor_id=1)  # 名稱重複


async def test_unknown_adapter_is_rejected(catalog_repo: CatalogRepo) -> None:
    catalog = await make(catalog_repo)
    with pytest.raises(UnknownAdapter):
        await catalog.add_provider(NewProvider("claude", "nope", "https://x", "K", ()), actor_id=1)
    assert [p.name for p in catalog.providers()] == ["deepseek", "nim"]


async def test_reload_keeps_key_state(catalog_repo: CatalogRepo) -> None:
    # 401 停用的金鑰不會因為 /admin 改了別的東西、重新載入就又被拿來用
    catalog = await make(catalog_repo)
    deepseek = catalog.providers()[0].id
    catalog.key_pool(deepseek).report("sk-ds-1", 401)
    await catalog.set_model_enabled(ids(catalog)["pro"], False, actor_id=1)
    assert {catalog.key_pool(deepseek).acquire() for _ in range(3)} == {"sk-ds-2"}
    assert {catalog.review_pool(deepseek).acquire() for _ in range(3)} == {"sk-ds-2"}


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
        NewProvider("g", "gemini", "https://g", "G_KEY", models=(NewModel("i", "i", "image"),)),
        actor_id=1,
    )
    with pytest.raises(UnknownAdapter):
        catalog.image_provider(catalog.models(gemini)[0])


# ── 稽核（#205）：每種寫入和稽核同一個交易；沒變更不寫、不重新載入 ──

NOW = datetime(2026, 12, 12, tzinfo=UTC)


async def audited(repo: CatalogRepo) -> Catalog:
    await repo.seed_if_empty(
        [CHAT, GUARD],
        {"default": [("deepseek", "flash"), ("deepseek", "pro")], "moderation": [("nim", "guard")]},
    )
    catalog = Catalog(
        repo,
        {"openai_chat": EchoProvider},
        environ=ENV,
        master_key=os.urandom(32),
        clock=lambda: NOW,
    )
    await catalog.reload()
    return catalog


async def audit_rows(db: async_sessionmaker[AsyncSession]) -> list[Any]:
    rows = await AuditRepo(db).recent(50)
    return [(r.actor_id, r.action, r.target, r.old, r.new, r.reason, r.at) for r in reversed(rows)]


async def test_provider_and_model_adds_are_audited(
    catalog_repo: CatalogRepo, db_sessions: async_sessionmaker[AsyncSession]
) -> None:
    catalog = await audited(catalog_repo)
    qwen = NewProvider(
        "qwen", "openai_chat", "https://q.example", "QWEN_KEYS", (NewModel("q-max", "Q", "chat"),)
    )
    await catalog.add_provider(qwen, actor_id=7)
    deepseek = catalog.providers()[0].id
    await catalog.add_model(deepseek, NewModel("v4", "V4", "chat", 0.3, 1.2, 0.006), actor_id=8)

    assert await audit_rows(db_sessions) == [
        (
            7,
            "provider.add",
            "provider:qwen",
            None,
            {
                "adapter": "openai_chat",
                "base_url": "https://q.example",
                "key_ref": "QWEN_KEYS",
                "models": ["q-max"],
            },
            None,
            NOW,
        ),
        (
            8,
            "model.add",
            "model:deepseek/v4",
            None,
            {
                "display_name": "V4",
                "kind": "chat",
                "price_in": 0.3,
                "price_out": 1.2,
                "price_cache_hit": 0.006,
                "vision": False,
            },
            None,
            NOW,
        ),
    ]


async def test_failed_adds_are_not_audited(
    catalog_repo: CatalogRepo, db_sessions: async_sessionmaker[AsyncSession]
) -> None:
    catalog = await audited(catalog_repo)
    with pytest.raises(IntegrityError):
        await catalog.add_provider(CHAT, actor_id=7)  # 名稱重複
    with pytest.raises(IntegrityError):
        await catalog.add_model(
            catalog.providers()[0].id, NewModel("flash", "x", "chat"), actor_id=7
        )
    with pytest.raises(UnknownAdapter):
        await catalog.add_provider(NewProvider("claude", "nope", "https://x", "K", ()), actor_id=7)
    assert await audit_rows(db_sessions) == []


async def test_enable_and_disable_are_audited_only_when_changed(
    catalog_repo: CatalogRepo,
    db_sessions: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    catalog = await audited(catalog_repo)
    flash, deepseek = ids(catalog)["flash"], catalog.providers()[0].id
    reloads = 0
    real = catalog.reload

    async def counting() -> None:
        nonlocal reloads
        reloads += 1
        await real()

    monkeypatch.setattr(catalog, "reload", counting)

    assert await catalog.set_model_enabled(flash, False, actor_id=9)
    assert not await catalog.set_model_enabled(flash, False, actor_id=9)
    assert await catalog.set_provider_enabled(deepseek, False, actor_id=9)
    assert not await catalog.set_provider_enabled(deepseek, False, actor_id=9)
    assert await catalog.set_provider_enabled(deepseek, True, actor_id=9)
    assert not await catalog.set_model_enabled(ids(catalog)["pro"], True, actor_id=9)  # 本來就啟用

    assert reloads == 3  # 沒變更不重新載入
    assert await audit_rows(db_sessions) == [
        (9, "model.enabled", "model:deepseek/flash", True, False, None, NOW),
        (9, "provider.enabled", "provider:deepseek", True, False, None, NOW),
        (9, "provider.enabled", "provider:deepseek", False, True, None, NOW),
    ]


async def test_role_changes_are_audited_only_when_changed(
    catalog_repo: CatalogRepo, db_sessions: async_sessionmaker[AsyncSession]
) -> None:
    catalog = await audited(catalog_repo)
    flash, pro, guard = (ids(catalog)[m] for m in ("flash", "pro", "guard"))
    assert not await catalog.set_role("default", [flash, pro], actor_id=9)  # 沒變
    assert await catalog.set_role("default", [pro, flash], actor_id=9)  # 換順序
    assert await catalog.set_role("fast", [flash], actor_id=9)  # 新角色
    assert await catalog.set_role("moderation", [guard], actor_id=9) is False
    assert await catalog.set_role("fast", [], actor_id=9)  # 清掉
    assert [m.model_id for m in catalog.role("default")] == ["pro", "flash"]

    assert await audit_rows(db_sessions) == [
        (
            9,
            "model.role",
            "role:default",
            ["deepseek/flash", "deepseek/pro"],
            ["deepseek/pro", "deepseek/flash"],
            None,
            NOW,
        ),
        (9, "model.role", "role:fast", [], ["deepseek/flash"], None, NOW),
        (9, "model.role", "role:fast", ["deepseek/flash"], [], None, NOW),
    ]


async def test_key_changes_audit_only_whether_keys_are_set(
    catalog_repo: CatalogRepo, db_sessions: async_sessionmaker[AsyncSession]
) -> None:
    catalog = await audited(catalog_repo)
    deepseek = catalog.providers()[0].id
    assert not await catalog.set_keys(deepseek, [], actor_id=7)  # 本來就沒有，清掉不算變更
    assert await catalog.set_keys(deepseek, ["sk-secret-1", "sk-secret-2"], actor_id=7)
    assert await catalog.set_keys(deepseek, ["sk-secret-3"], actor_id=8)  # 更新
    assert await catalog.set_keys(deepseek, [], actor_id=8)
    assert catalog.stored_keys(deepseek) == []

    rows = await audit_rows(db_sessions)
    unset, key = {"key": "unset"}, {"key": "set"}
    assert rows == [
        (7, "provider.key", "provider:deepseek", unset, key, None, NOW),
        (8, "provider.key", "provider:deepseek", key, key, None, NOW),
        (8, "provider.key", "provider:deepseek", key, unset, None, NOW),
    ]
    # 金鑰的值（和密文）不能進稽核
    assert "sk-secret" not in repr(rows)


async def test_changing_keys_keeps_the_queue(catalog_repo: CatalogRepo) -> None:
    # 換金鑰時，舊的請求還沒結束：留著的金鑰照樣算在它的名額裡（#617）
    aither = replace(CHAT, name="aither", key_ref="AITHER")
    await catalog_repo.seed_if_empty([aither], {"default": [("aither", "flash")]})
    catalog = Catalog(
        catalog_repo,
        {"openai_chat": EchoProvider},
        environ={"AITHER": "sk-1"},
        master_key=os.urandom(32),
    )
    await catalog.reload()
    provider = catalog.providers()[0].id
    old = catalog.key_pool(provider)
    async with old.slot("sk-1"):
        await catalog.set_keys(provider, ["sk-2"], actor_id=1)
        new = catalog.key_pool(provider)
        assert new is not old and len(new) == 2
        assert [new.acquire() for _ in range(2)] == ["sk-2"] * 2  # sk-1 還在忙
        assert catalog.review_pool(provider).acquire() == "sk-2"


async def test_choices_know_when_their_vendor_is_full(catalog_repo: CatalogRepo) -> None:
    """排隊時只建議換有空位的別家模型（#617）。"""
    aither = replace(CHAT, name="aither", key_ref="AITHER")
    await catalog_repo.seed_if_empty([aither, CHAT], {"default": [("aither", "flash")]})
    environ = {"AITHER": "sk-1", "DEEPSEEK_KEYS": "sk-ds"}
    catalog = Catalog(catalog_repo, {"openai_chat": EchoProvider}, environ=environ)
    await catalog.reload()
    choices = chat_choices(catalog)
    assert {c.vendor for c in choices} == {"aither", "deepseek"}
    pool = catalog.key_pool(next(p.id for p in catalog.providers() if p.name == "aither"))
    async with pool.slot("sk-1"), pool.slot("sk-1"):
        assert not any(c.busy() for c in choices)
        async with pool.slot("sk-1"):
            assert {c.vendor for c in choices if c.busy()} == {"aither"}
            # 換走時（不再讀這個串流）馬上讓出位置，後面的人往前
            stream = choices[0].provider.stream(REQUEST)
            assert (await anext(stream)).queued == 1
            await stream.aclose()  # type: ignore[attr-defined]
            assert len(pool._lines["sk-1"]) == 3
    assert not any(c.busy() for c in choices)
