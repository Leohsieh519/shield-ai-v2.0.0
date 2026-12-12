"""模型目錄資料表的 repository（05 §8）。

讀取、「空的時候匯入一次」，以及 `/admin` 用的新增、啟用 / 停用、設定角色。
執行期由 `providers.catalog.Catalog` 讀進記憶體使用（#88）。
"""

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from sqlalchemy import exists, func, select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from shield_ai.storage.audit import Change, add_audit
from shield_ai.storage.models import Model, ModelRole, Provider, UserModelPref

GLOBAL = "global"
"""P1 只有全域層級；伺服器 / 頻道層級是 P2。全域的 `scope_id` 固定為 0。"""

CAPABILITY_DEFAULTS: Mapping[str, str | bool] = {"reasoning": "none", "vision": False}
"""程式有在讀的能力與沒寫時的預設（05 §1.1）；`/admin` 只編輯這些。"""


@dataclass(frozen=True, slots=True)
class NewModel:
    model_id: str
    display_name: str
    kind: str
    """`chat`、`moderation`、`judgment` 或 `image`（生圖，#125）。"""
    price_in: float = 0.0
    price_out: float = 0.0
    price_cache_hit: float = 0.0


@dataclass(frozen=True, slots=True)
class NewProvider:
    name: str
    adapter: str
    base_url: str
    key_ref: str
    """放金鑰的環境變數名稱，不是金鑰本身。"""
    models: tuple[NewModel, ...]
    extra: Mapping[str, Any] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class ProviderRecord:
    id: int
    name: str
    adapter: str
    base_url: str
    key_ref: str | None
    enabled: bool
    extra: dict[str, Any]
    key_encrypted: bytes | None = None
    """Owner 在 `/admin` 貼上的金鑰（用 `MASTER_KEY` 加密，05 §2 的選用做法，#104）。"""


@dataclass(frozen=True, slots=True)
class ModelRecord:
    id: int
    provider_id: int
    model_id: str
    display_name: str
    kind: str
    price_in: float
    price_out: float
    price_cache_hit: float
    multiplier: float
    enabled: bool
    capabilities: Mapping[str, Any] = field(default_factory=dict)
    """`models.capabilities_json`（05 §1.1）；程式有在讀的是 `CAPABILITY_DEFAULTS` 那兩項。"""


@dataclass(frozen=True, slots=True)
class RoleRecord:
    role: str
    model_id: int
    """`models.id`。"""
    fallback_ids: tuple[int, ...]


class CatalogRepo:
    def __init__(self, sessions: async_sessionmaker[AsyncSession]) -> None:
        self._sessions = sessions

    async def seed_if_empty(
        self,
        providers: Sequence[NewProvider],
        roles: Mapping[str, Sequence[tuple[str, str]]],
    ) -> bool:
        """目錄是空的才寫入，回傳有沒有寫入。之後以 DB 為準，不會再從設定覆蓋。

        `roles` 是「角色 → [(供應商名稱, 模型 ID), …]」，第一個是主要模型，其餘依序是備援。
        全部在同一個 transaction：中途失敗不會留下一半的目錄。
        """
        async with self._sessions.begin() as session:
            if await session.scalar(select(exists().select_from(Provider))):
                return False
            ids: dict[tuple[str, str], int] = {}
            for p in providers:
                provider = Provider(
                    name=p.name,
                    adapter=p.adapter,
                    base_url=p.base_url,
                    key_ref=p.key_ref,
                    extra_json=dict(p.extra),
                )
                session.add(provider)
                await session.flush()
                for order, m in enumerate(p.models):
                    ids[(p.name, m.model_id)] = await _add_model(session, provider.id, m, order)
            for role, chain in roles.items():
                if not chain:
                    continue
                first, *rest = (ids[ref] for ref in chain)
                session.add(
                    ModelRole(
                        role=role,
                        scope_type=GLOBAL,
                        scope_id=0,
                        model_id=first,
                        fallback_ids=rest,
                    )
                )
        return True

    async def add_provider(self, p: NewProvider) -> int:
        """新增供應商與它的模型，回傳 `providers.id`。名稱重複時丟 `IntegrityError`。"""
        async with self._sessions.begin() as session:
            provider = Provider(
                name=p.name,
                adapter=p.adapter,
                base_url=p.base_url,
                key_ref=p.key_ref,
                extra_json=dict(p.extra),
            )
            session.add(provider)
            await session.flush()
            for order, m in enumerate(p.models):
                await _add_model(session, provider.id, m, order)
            return provider.id

    async def add_model(self, provider_id: int, m: NewModel) -> int:
        """在供應商底下新增模型（排在最後），回傳 `models.id`。"""
        async with self._sessions.begin() as session:
            last = await session.scalar(
                select(func.max(Model.sort_order)).where(Model.provider_id == provider_id)
            )
            return await _add_model(session, provider_id, m, 0 if last is None else last + 1)

    async def set_provider_enabled(self, provider_id: int, enabled: bool) -> None:
        async with self._sessions.begin() as session:
            await session.execute(
                update(Provider).where(Provider.id == provider_id).values(enabled=enabled)
            )

    async def set_provider_keys(self, provider_id: int, sealed: bytes | None) -> None:
        """存 `/admin` 貼上的金鑰（已加密）；None = 清掉。"""
        async with self._sessions.begin() as session:
            await session.execute(
                update(Provider).where(Provider.id == provider_id).values(key_encrypted=sealed)
            )

    async def set_model_enabled(self, model_id: int, enabled: bool) -> None:
        """`model_id` 是 `models.id`。"""
        async with self._sessions.begin() as session:
            await session.execute(update(Model).where(Model.id == model_id).values(enabled=enabled))

    async def set_capability(
        self, model_id: int, key: str, value: str | bool, *, change: Change, now: datetime
    ) -> bool:
        """設定模型的一項能力，回傳有沒有實際變更。

        和稽核在同一個交易裡；沒寫的能力用 `CAPABILITY_DEFAULTS` 比較，沒有變更就不寫、不稽核。
        """
        async with self._sessions.begin() as session:
            row = await session.get(Model, model_id)
            assert row is not None
            old = row.capabilities_json.get(key, CAPABILITY_DEFAULTS[key])
            if old == value:
                return False
            # 整個換成新的 dict：JSON 欄位不會偵測到就地修改
            row.capabilities_json = {**row.capabilities_json, key: value}
            add_audit(session, change, old, value, now)
            return True

    async def set_role(self, role: str, chain: Sequence[int]) -> None:
        """設定全域角色：`chain` 是 `models.id`，第一個是主要模型，其餘依序是備援。"""
        first, *rest = chain
        async with self._sessions.begin() as session:
            row = await session.get(ModelRole, (role, GLOBAL, 0))
            if row is None:
                session.add(
                    ModelRole(
                        role=role, scope_type=GLOBAL, scope_id=0, model_id=first, fallback_ids=rest
                    )
                )
            else:
                row.model_id, row.fallback_ids = first, rest

    async def user_pref(self, user_id: int) -> int | None:
        """使用者在全域選的模型（`models.id`）；設定介面是 `/模型`（#91）。"""
        async with self._sessions() as session:
            row = await session.get(UserModelPref, (user_id, GLOBAL, 0))
            return row.model_id if row is not None else None

    async def set_user_pref(self, user_id: int, model_id: int | None) -> None:
        """設定使用者在全域選的模型；`None` 是清掉，改回跟隨預設。"""
        async with self._sessions.begin() as session:
            row = await session.get(UserModelPref, (user_id, GLOBAL, 0))
            if model_id is None:
                if row is not None:
                    await session.delete(row)
            elif row is None:
                session.add(
                    UserModelPref(user_id=user_id, scope_type=GLOBAL, scope_id=0, model_id=model_id)
                )
            else:
                row.model_id = model_id

    async def providers(self) -> list[ProviderRecord]:
        async with self._sessions() as session:
            rows = await session.scalars(select(Provider).order_by(Provider.id))
            return [
                ProviderRecord(
                    r.id,
                    r.name,
                    r.adapter,
                    r.base_url,
                    r.key_ref,
                    r.enabled,
                    dict(r.extra_json),
                    r.key_encrypted,
                )
                for r in rows
            ]

    async def models(self) -> list[ModelRecord]:
        async with self._sessions() as session:
            rows = await session.scalars(
                select(Model).order_by(Model.provider_id, Model.sort_order, Model.id)
            )
            return [
                ModelRecord(
                    r.id,
                    r.provider_id,
                    r.model_id,
                    r.display_name,
                    r.kind,
                    r.price_in,
                    r.price_out,
                    r.price_cache_hit,
                    r.multiplier,
                    r.enabled,
                    dict(r.capabilities_json),
                )
                for r in rows
            ]

    async def roles(self) -> list[RoleRecord]:
        """全域層級的角色。"""
        async with self._sessions() as session:
            rows = await session.scalars(
                select(ModelRole).where(ModelRole.scope_type == GLOBAL).order_by(ModelRole.role)
            )
            return [RoleRecord(r.role, r.model_id, tuple(r.fallback_ids)) for r in rows]


async def _add_model(session: AsyncSession, provider_id: int, m: NewModel, order: int) -> int:
    model = Model(
        provider_id=provider_id,
        model_id=m.model_id,
        display_name=m.display_name,
        kind=m.kind,
        price_in=m.price_in,
        price_out=m.price_out,
        price_cache_hit=m.price_cache_hit,
        sort_order=order,
    )
    session.add(model)
    await session.flush()
    return model.id
