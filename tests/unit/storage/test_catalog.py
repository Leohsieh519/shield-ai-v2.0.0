from datetime import UTC, datetime
from typing import Any

import pytest
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from shield_ai.storage import catalog as catalog_storage
from shield_ai.storage.audit import AuditRepo, Change
from shield_ai.storage.catalog import CatalogRepo, NewModel, NewProvider
from shield_ai.storage.models import AuditLog

CHAT = NewProvider(
    name="api.deepseek.com",
    adapter="openai_chat",
    base_url="https://api.deepseek.com",
    key_ref="AGENT_API_KEYS",
    models=(NewModel("deepseek-flash", "deepseek-flash", "chat", 0.3, 1.2, 0.006),),
    extra={"price_schedule": "deepseek"},
)
GUARD = NewProvider(
    name="integrate.api.nvidia.com",
    adapter="openai_chat",
    base_url="https://integrate.api.nvidia.com/v1",
    key_ref="NVIDIA_NIM_API_KEY",
    models=(
        NewModel("guard-a", "guard-a", "moderation"),
        NewModel("guard-b", "guard-b", "moderation"),
    ),
)
ROLES = {
    "default": [("api.deepseek.com", "deepseek-flash")],
    "moderation": [
        ("integrate.api.nvidia.com", "guard-a"),
        ("integrate.api.nvidia.com", "guard-b"),
    ],
}


async def test_seed_writes_providers_models_and_roles(catalog_repo: CatalogRepo) -> None:
    assert await catalog_repo.seed_if_empty([CHAT, GUARD], ROLES)

    providers = await catalog_repo.providers()
    assert [(p.name, p.key_ref, p.enabled) for p in providers] == [
        ("api.deepseek.com", "AGENT_API_KEYS", True),
        ("integrate.api.nvidia.com", "NVIDIA_NIM_API_KEY", True),
    ]
    assert providers[0].extra == {"price_schedule": "deepseek"}

    models = await catalog_repo.models()
    by_id = {m.model_id: m for m in models}
    flash = by_id["deepseek-flash"]
    assert (flash.kind, flash.price_in, flash.price_out, flash.price_cache_hit) == (
        "chat",
        0.3,
        1.2,
        0.006,
    )
    assert flash.multiplier == 1.0 and flash.enabled

    roles = {r.role: r for r in await catalog_repo.roles()}
    assert roles["default"].model_id == flash.id
    assert roles["default"].fallback_ids == ()
    assert roles["moderation"].model_id == by_id["guard-a"].id
    assert roles["moderation"].fallback_ids == (by_id["guard-b"].id,)


async def test_seed_only_once(catalog_repo: CatalogRepo) -> None:
    assert await catalog_repo.seed_if_empty([CHAT], {"default": ROLES["default"]})
    # 第二次（例如重啟、或設定改了）不覆蓋：之後以 DB 為準
    assert not await catalog_repo.seed_if_empty([CHAT, GUARD], ROLES)
    assert [p.name for p in await catalog_repo.providers()] == ["api.deepseek.com"]
    assert [r.role for r in await catalog_repo.roles()] == ["default"]


async def test_role_without_models_is_skipped(catalog_repo: CatalogRepo) -> None:
    # MODERATION_MODELS 設成空清單時，不建立 moderation 角色
    await catalog_repo.seed_if_empty([CHAT], {"default": ROLES["default"], "moderation": []})
    assert [r.role for r in await catalog_repo.roles()] == ["default"]


async def test_set_capability_writes_audit_in_same_transaction(
    catalog_repo: CatalogRepo, db_sessions: async_sessionmaker[AsyncSession]
) -> None:
    await catalog_repo.seed_if_empty([CHAT], {"default": ROLES["default"]})
    flash = (await catalog_repo.models())[0]
    change = Change(7, "model.capability", "model:x:vision", None)
    now = datetime(2026, 12, 12, tzinfo=UTC)

    # 預設值（沒寫 = false）和新值一樣：沒有變更，不寫、不稽核
    assert not await catalog_repo.set_capability(flash.id, "vision", False, change=change, now=now)
    assert (await catalog_repo.models())[0].capabilities == {}

    assert await catalog_repo.set_capability(
        flash.id, "reasoning", "toggle", change=change, now=now
    )
    assert await catalog_repo.set_capability(flash.id, "vision", True, change=change, now=now)
    assert not await catalog_repo.set_capability(flash.id, "vision", True, change=change, now=now)
    assert (await catalog_repo.models())[0].capabilities == {"reasoning": "toggle", "vision": True}

    rows = await AuditRepo(db_sessions).recent(10)
    assert [(r.actor_id, r.old, r.new, r.at) for r in reversed(rows)] == [
        (7, "none", "toggle", now),
        (7, False, True, now),
    ]


async def test_writes_roll_back_when_audit_fails(
    catalog_repo: CatalogRepo,
    db_sessions: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # 05 §2：模型頁的每次變更都要有稽核。稽核寫不進去時，變更也不能生效（#205）。
    await catalog_repo.seed_if_empty([CHAT, GUARD], ROLES)
    flash = (await catalog_repo.models())[0]
    guard = next(m for m in await catalog_repo.models() if m.kind == "moderation")
    chat = (await catalog_repo.providers())[0]
    change = Change(7, "x", "x", None)
    now = datetime(2026, 12, 12, tzinfo=UTC)
    before = (
        await catalog_repo.providers(),
        await catalog_repo.models(),
        await catalog_repo.roles(),
    )

    def broken_audit(session: AsyncSession, change: Change, old: Any, new: Any, at: Any) -> None:
        session.add(AuditLog(actor_id=None, action=change.action, target=change.target, at=at))

    monkeypatch.setattr(catalog_storage, "add_audit", broken_audit)
    new_provider = NewProvider("qwen", "openai_chat", "https://q", "QWEN_KEYS", (GUARD.models[0],))
    writes = [
        catalog_repo.add_provider(new_provider, change=change, now=now),
        catalog_repo.add_model(chat.id, NewModel("v4", "V4", "chat"), change=change, now=now),
        catalog_repo.set_provider_enabled(chat.id, False, change=change, now=now),
        catalog_repo.set_provider_keys(chat.id, b"sealed", change=change, now=now),
        catalog_repo.set_model_enabled(flash.id, False, change=change, now=now),
        catalog_repo.set_capability(flash.id, "vision", True, change=change, now=now),
        catalog_repo.set_kind(guard.id, "chat", change=change, now=now),
        catalog_repo.set_role("default", [flash.id + 1], change=change, now=now),
    ]
    for write in writes:
        with pytest.raises(IntegrityError):
            await write
    monkeypatch.undo()

    after = (
        await catalog_repo.providers(),
        await catalog_repo.models(),
        await catalog_repo.roles(),
    )
    assert after == before
    assert await AuditRepo(db_sessions).recent(10) == []
