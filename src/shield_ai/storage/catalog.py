"""模型目錄資料表的 repository（05 §8）。

P1 只有讀取與「空的時候匯入一次」；新增、啟用 / 停用等寫入介面在 `/admin`（#90）需要時加。
"""

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

from sqlalchemy import exists, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from shield_ai.storage.models import Model, ModelRole, Provider

GLOBAL = "global"
"""P1 只有全域層級；伺服器 / 頻道層級是 P2。全域的 `scope_id` 固定為 0。"""


@dataclass(frozen=True, slots=True)
class NewModel:
    model_id: str
    display_name: str
    kind: str
    """`chat`、`moderation` 或 `judgment`。"""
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
                    model = Model(
                        provider_id=provider.id,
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
                    ids[(p.name, m.model_id)] = model.id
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

    async def providers(self) -> list[ProviderRecord]:
        async with self._sessions() as session:
            rows = await session.scalars(select(Provider).order_by(Provider.id))
            return [
                ProviderRecord(
                    r.id, r.name, r.adapter, r.base_url, r.key_ref, r.enabled, dict(r.extra_json)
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
