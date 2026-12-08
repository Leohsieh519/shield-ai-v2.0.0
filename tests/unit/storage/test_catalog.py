from shield_ai.storage.catalog import CatalogRepo, NewModel, NewProvider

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
