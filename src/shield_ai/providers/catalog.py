"""執行期的模型目錄（05 §2、§8、#65）。

從 DB 讀供應商、模型、角色存在記憶體；`/admin` 修改後重新載入，不用重啟。
每個供應商一個 `KeyPool`（金鑰從環境變數讀），重新載入時 `key_ref` 沒變就沿用，
冷卻與停用狀態不會因為重新載入而消失。

公開方法是 #89（Router）、#90（`/admin`）、#91（`/模型`）的共用介面。
"""

import functools
import os
from collections.abc import Callable, Mapping, Sequence
from datetime import UTC, datetime

import aiohttp
import structlog

from shield_ai.providers.adapters.anthropic import AnthropicProvider
from shield_ai.providers.adapters.gemini import GeminiProvider
from shield_ai.providers.adapters.openai_chat import OpenAIChatProvider, XAIChatProvider
from shield_ai.providers.adapters.openai_images import OpenAIImagesProvider
from shield_ai.providers.adapters.openai_responses import OpenAIResponsesProvider
from shield_ai.providers.base import ChatProvider, ImageProvider
from shield_ai.providers.keypool import KeyPool, PooledImageProvider, PooledProvider
from shield_ai.providers.vendors import VENDORS
from shield_ai.storage.audit import Change
from shield_ai.storage.catalog import (
    CatalogRepo,
    ModelRecord,
    NewModel,
    NewProvider,
    ProviderRecord,
)
from shield_ai.storage.types import seal, unseal

log = structlog.get_logger(__name__)


def _key_rpm(provider_name: str) -> int | None:
    """內建廠商的每把金鑰限速；自訂供應商不限（#116）。"""
    vendor = next((v for v in VENDORS if v.name == provider_name), None)
    return vendor.key_rpm if vendor is not None else None


def _key_parallel(provider_name: str) -> int | None:
    """內建廠商每把金鑰同時請求的上限；自訂供應商不限（#617）。"""
    vendor = next((v for v in VENDORS if v.name == provider_name), None)
    return vendor.key_parallel if vendor is not None else None


def _max_output(provider_name: str) -> int | None:
    """內建廠商每次請求要的輸出上限；自訂供應商不送（#581）。"""
    vendor = next((v for v in VENDORS if v.name == provider_name), None)
    return vendor.max_output if vendor is not None else None


ProviderFactory = Callable[[ProviderRecord, str], ChatProvider]
"""`(供應商, 金鑰)` → 這把金鑰的 `ChatProvider`。"""

ImageFactory = Callable[[ProviderRecord, str, str], ImageProvider]
"""`(供應商, 金鑰, 模型 ID)` → 這把金鑰、這個生圖模型的 `ImageProvider`（#125）。"""


class UnknownAdapter(ValueError):
    """還沒實作的適配器（P1 只有 `openai_chat`）。"""


def default_adapters(http: aiohttp.ClientSession) -> dict[str, ProviderFactory]:
    def openai_chat(record: ProviderRecord, key: str) -> ChatProvider:
        return OpenAIChatProvider(
            http,
            base_url=record.base_url,
            api_key=key,
            max_output=_max_output(record.name),
        )

    def xai(record: ProviderRecord, key: str) -> ChatProvider:
        return XAIChatProvider(http, base_url=record.base_url, api_key=key)

    def openai_responses(record: ProviderRecord, key: str) -> ChatProvider:
        return OpenAIResponsesProvider(http, base_url=record.base_url, api_key=key)

    def anthropic(record: ProviderRecord, key: str) -> ChatProvider:
        return AnthropicProvider(http, base_url=record.base_url, api_key=key)

    def gemini(record: ProviderRecord, key: str) -> ChatProvider:
        return GeminiProvider(http, base_url=record.base_url, api_key=key)

    return {
        "openai_chat": openai_chat,
        "openai_responses": openai_responses,
        "anthropic": anthropic,
        "xai": xai,
        "gemini": gemini,
    }


def default_image_adapters(http: aiohttp.ClientSession) -> dict[str, ImageFactory]:
    """有生圖端點的適配器（依供應商的 `adapter`）；目前只有 OpenAI 相容（Agnes）。"""

    def openai_images(record: ProviderRecord, key: str, model: str) -> ImageProvider:
        return OpenAIImagesProvider(http, base_url=record.base_url, api_key=key, model=model)

    return {"openai_chat": openai_images}


class Catalog:
    def __init__(
        self,
        repo: CatalogRepo,
        adapters: Mapping[str, ProviderFactory],
        *,
        environ: Mapping[str, str] = os.environ,
        master_key: bytes | None = None,
        image_adapters: Mapping[str, ImageFactory] | None = None,
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        """`master_key`：解開 `/admin` 貼上的金鑰（`providers.key_encrypted`）。

        `image_adapters`：`kind=image` 的模型用的生圖適配器（`default_image_adapters`）。
        """
        self._repo = repo
        self._adapters = adapters
        self._image_adapters = image_adapters or {}
        self._environ = environ
        self._master_key = master_key
        self._clock = clock
        self._providers: dict[int, ProviderRecord] = {}
        self._models: dict[int, ModelRecord] = {}
        self._roles: dict[str, tuple[int, ...]] = {}
        self._pools: dict[int, KeyPool] = {}
        self._review_pools: dict[int, KeyPool] = {}
        self._chat: dict[int, ChatProvider] = {}

    async def reload(self) -> None:
        """重新從 DB 讀取。`/admin` 的修改方法會自己呼叫。"""
        providers = {p.id: p for p in await self._repo.providers()}
        models = {m.id: m for m in await self._repo.models()}
        roles = {r.role: (r.model_id, *r.fallback_ids) for r in await self._repo.roles()}
        pools: dict[int, KeyPool] = {}
        review_pools: dict[int, KeyPool] = {}
        chat: dict[int, ChatProvider] = {}
        for p in providers.values():
            old = self._providers.get(p.id)
            same_keys = old is not None and (old.key_ref, old.key_encrypted) == (
                p.key_ref,
                p.key_encrypted,
            )
            if same_keys and p.id in self._pools:
                pools[p.id] = self._pools[p.id]
                review_pools[p.id] = self._review_pools[p.id]
            else:
                # `.env` 的金鑰在前，`/admin` 貼上的接在後面，一起輪替
                pools[p.id] = KeyPool.from_env(
                    p.key_ref,
                    environ=self._environ,
                    name=p.name,
                    extra=self._stored(p),
                    rpm=_key_rpm(p.name),
                    parallel=_key_parallel(p.name),
                )
                if (before := self._pools.get(p.id)) is not None:
                    pools[p.id].keep_queues(before)
                review_pools[p.id] = pools[p.id].for_review()
            if not pools[p.id]:
                log.warning("供應商沒有金鑰", provider=p.name, env=p.key_ref)
            factory = self._adapters.get(p.adapter)
            if factory is None:
                log.warning("不支援的適配器", provider=p.name, adapter=p.adapter)
                continue
            chat[p.id] = PooledProvider(pools[p.id], functools.partial(factory, p))
        self._providers, self._models, self._roles = providers, models, roles
        self._pools, self._review_pools, self._chat = pools, review_pools, chat

    # ── 讀取 ──

    def providers(self) -> tuple[ProviderRecord, ...]:
        return tuple(self._providers.values())

    def provider(self, provider_id: int) -> ProviderRecord | None:
        return self._providers.get(provider_id)

    def models(self, provider_id: int | None = None) -> tuple[ModelRecord, ...]:
        """全部模型（含停用的），可以只列某個供應商的。"""
        return tuple(
            m for m in self._models.values() if provider_id is None or m.provider_id == provider_id
        )

    def model(self, model_id: int) -> ModelRecord | None:
        """`model_id` 是 `models.id`。"""
        return self._models.get(model_id)

    def usable(self, model: ModelRecord) -> bool:
        """模型和它的供應商都啟用。"""
        provider = self._providers.get(model.provider_id)
        return model.enabled and provider is not None and provider.enabled

    def label(self, model: ModelRecord) -> str:
        """給使用者看的名稱：`供應商/模型`，例如 `aither/Nova`（#617）。"""
        return f"{self._providers[model.provider_id].name}/{model.display_name}"

    def role(self, role: str) -> tuple[ModelRecord, ...]:
        """角色的主要模型與備援（依序），略過停用的；沒有設定時是空的。"""
        chain = (self._models.get(i) for i in self._roles.get(role, ()))
        return tuple(m for m in chain if m is not None and self.usable(m))

    def role_ids(self, role: str) -> tuple[int, ...]:
        """角色設定的 `models.id`（含停用的）；`/admin` 改角色時用，避免停用的備援被洗掉。"""
        return self._roles.get(role, ())

    def chat_provider(self, model: ModelRecord) -> ChatProvider:
        """呼叫這個模型用的 `ChatProvider`（金鑰輪替）。適配器還沒實作時丟 `UnknownAdapter`。"""
        provider = self._chat.get(model.provider_id)
        if provider is None:
            raise UnknownAdapter(f"模型 {model.model_id} 的供應商適配器還沒實作")
        return provider

    def image_provider(self, model: ModelRecord) -> ImageProvider:
        """呼叫這個生圖模型用的 `ImageProvider`（金鑰輪替）。

        供應商的適配器沒有生圖端點時丟 `UnknownAdapter`。
        """
        provider = self._providers[model.provider_id]
        factory = self._image_adapters.get(provider.adapter)
        if factory is None:
            raise UnknownAdapter(f"模型 {model.model_id} 的供應商不支援生圖")
        return PooledImageProvider(
            self._pools[provider.id], lambda key: factory(provider, key, model.model_id)
        )

    def _stored(self, provider: ProviderRecord) -> list[str]:
        if provider.key_encrypted is None or self._master_key is None:
            return []
        return unseal(self._master_key, provider.key_encrypted).split(",")

    def stored_keys(self, provider_id: int) -> list[str]:
        """Developer 在 `/admin` 貼上的金鑰（顯示末四碼用）。"""
        return self._stored(self._providers[provider_id])

    def env_keys(self, key_env: str) -> int:
        """主機上 `key_env` 有幾把金鑰（還沒建成供應商的內建廠商用）。"""
        return len(KeyPool.from_env(key_env, environ=self._environ))

    def key_pool(self, provider_id: int) -> KeyPool:
        """不走 `ChatProvider` 的呼叫用（列模型、查額度）。"""
        return self._pools[provider_id]

    def review_pool(self, provider_id: int) -> KeyPool:
        """審查模型用：同一組金鑰，但 429 的冷卻和聊天分開算（#575）。"""
        return self._review_pools[provider_id]

    # ── 使用者偏好（`/模型`，#91）──

    async def user_pref(self, user_id: int) -> int | None:
        """使用者選的模型（`models.id`）；可能已經被停用，用之前要檢查 `usable`。"""
        return await self._repo.user_pref(user_id)

    async def set_user_pref(self, user_id: int, model_id: int | None) -> None:
        await self._repo.set_user_pref(user_id, model_id)

    def chat_models(self) -> tuple[ModelRecord, ...]:
        """使用者可以選的模型：可以使用的聊天模型。"""
        return tuple(m for m in self._models.values() if m.kind == "chat" and self.usable(m))

    # ── 修改（`/admin`，#90）：寫進 DB（和稽核同一個交易）後重新載入 ──
    # 稽核的 action 與 target 見 docs/05 §2；沒有變更時不寫稽核、不重新載入。

    def _change(self, actor_id: int, action: str, target: str) -> Change:
        return Change(actor_id, action, target, None)

    def _provider_target(self, provider_id: int) -> str:
        return f"provider:{self._providers[provider_id].name}"

    def _model_target(self, model_id: int) -> str:
        model = self._models[model_id]
        return f"model:{self._providers[model.provider_id].name}/{model.model_id}"

    async def add_provider(self, provider: NewProvider, *, actor_id: int) -> int:
        if provider.adapter not in self._adapters:
            raise UnknownAdapter(f"不支援的適配器：{provider.adapter}")
        change = self._change(actor_id, "provider.add", f"provider:{provider.name}")
        provider_id = await self._repo.add_provider(provider, change=change, now=self._clock())
        await self.reload()
        return provider_id

    async def add_model(self, provider_id: int, model: NewModel, *, actor_id: int) -> int:
        target = f"model:{self._providers[provider_id].name}/{model.model_id}"
        change = self._change(actor_id, "model.add", target)
        model_id = await self._repo.add_model(provider_id, model, change=change, now=self._clock())
        await self.reload()
        return model_id

    async def set_provider_enabled(self, provider_id: int, enabled: bool, *, actor_id: int) -> bool:
        change = self._change(actor_id, "provider.enabled", self._provider_target(provider_id))
        changed = await self._repo.set_provider_enabled(
            provider_id, enabled, change=change, now=self._clock()
        )
        if changed:
            await self.reload()
        return changed

    async def set_keys(self, provider_id: int, keys: Sequence[str], *, actor_id: int) -> bool:
        """存 Developer 在 `/admin` 貼上的金鑰（`MASTER_KEY` 加密）；空的 = 清掉。改了不用重啟。

        稽核（`provider.key`）只記有沒有設定金鑰，不記金鑰；回傳有沒有實際變更。
        """
        assert self._master_key is not None
        sealed = seal(self._master_key, ",".join(keys)) if keys else None
        change = self._change(actor_id, "provider.key", self._provider_target(provider_id))
        changed = await self._repo.set_provider_keys(
            provider_id, sealed, change=change, now=self._clock()
        )
        if changed:
            await self.reload()
        return changed

    async def set_model_enabled(self, model_id: int, enabled: bool, *, actor_id: int) -> bool:
        change = self._change(actor_id, "model.enabled", self._model_target(model_id))
        changed = await self._repo.set_model_enabled(
            model_id, enabled, change=change, now=self._clock()
        )
        if changed:
            await self.reload()
        return changed

    async def edit_model(
        self,
        model_id: int,
        display_name: str,
        prices: tuple[float, float, float],
        *,
        actor_id: int,
    ) -> bool:
        """改顯示名稱與價格，寫稽核；回傳有沒有實際變更（#652）。"""
        change = self._change(actor_id, "model.edit", self._model_target(model_id))
        changed = await self._repo.edit_model(
            model_id, display_name, prices, change=change, now=self._clock()
        )
        if changed:
            await self.reload()
        return changed

    async def delete_model(self, model_id: int, *, actor_id: int) -> list[str]:
        """刪除模型，寫稽核。還在角色裡時不刪，回傳那些角色；空的 = 已經刪除（#652）。"""
        change = self._change(actor_id, "model.delete", self._model_target(model_id))
        used = await self._repo.delete_model(model_id, change=change, now=self._clock())
        if not used:
            await self.reload()
        return used

    async def set_kind(self, model_id: int, kind: str, *, actor_id: int) -> list[str]:
        """改模型的種類（`chat`、`moderation`），寫稽核。

        還在當聊天或背景工作時不能改成 `moderation`，回傳那些角色；空的 = 已經是這個種類（#662）。
        """
        change = self._change(actor_id, "model.kind", self._model_target(model_id))
        used = await self._repo.set_kind(model_id, kind, change=change, now=self._clock())
        if not used:
            await self.reload()
        return used

    async def set_capability(
        self, model_id: int, key: str, value: str | bool, *, actor_id: int
    ) -> bool:
        """設定模型的一項能力（`reasoning`、`vision`），寫稽核；回傳有沒有實際變更。

        `model_id` 是 `models.id`。沒有變更時不寫稽核、不重新載入。
        """
        change = self._change(actor_id, "model.capability", f"{self._model_target(model_id)}:{key}")
        changed = await self._repo.set_capability(
            model_id, key, value, change=change, now=self._clock()
        )
        if changed:
            await self.reload()
        return changed

    async def set_price(
        self, model_id: int, multiplier: float, min_tier: str | None, *, actor_id: int
    ) -> bool:
        """設定倍率與最低等級（正式計費用，05 §4），寫稽核；回傳有沒有實際變更。

        `min_tier` 是 `tiers.id`，沒有這個等級時丟 `ValueError`。
        """
        change = self._change(actor_id, "model.price", self._model_target(model_id))
        changed = await self._repo.set_price(
            model_id, multiplier, min_tier, change=change, now=self._clock()
        )
        if changed:
            await self.reload()
        return changed

    async def set_role(self, role: str, chain: Sequence[int], *, actor_id: int) -> bool:
        """`chain` 是 `models.id`，第一個是主要模型，其餘依序是備援。

        只有 `fast` 可以是空的：清掉設定，跟著 `default`（#464）。回傳有沒有實際變更。
        """
        if not chain and role != "fast":
            raise ValueError("角色至少要有一個模型")
        change = self._change(actor_id, "model.role", f"role:{role}")
        changed = await self._repo.set_role(role, chain, change=change, now=self._clock())
        if changed:
            await self.reload()
        return changed
