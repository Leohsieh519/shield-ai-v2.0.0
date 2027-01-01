"""模型目錄資料表的 repository（05 §8）。

讀取、「空的時候匯入一次」，以及 `/admin` 用的新增、修改、刪除、啟用 / 停用、設定角色。
執行期由 `providers.catalog.Catalog` 讀進記憶體使用（#88）。
"""

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from sqlalchemy import delete, exists, func, select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from shield_ai.storage.audit import Change, add_audit
from shield_ai.storage.models import Assistant, Model, ModelRole, Provider, Tier, UserModelPref

GLOBAL = "global"
"""P1 只有全域層級；伺服器 / 頻道層級是 P2。全域的 `scope_id` 固定為 0。"""

CHAT_ROLES = ("default", "fast")
"""只能用 `chat` 種類的角色。"""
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
    vision: bool = False
    """能不能看圖。"""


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
    """Developer 在 `/admin` 貼上的金鑰（用 `MASTER_KEY` 加密，05 §2 的選用做法，#104）。"""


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
    min_tier: str | None = None
    """正式計費時可以使用的最低等級（`tiers.id`）；None 是不限。"""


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

    async def add_provider(self, p: NewProvider, *, change: Change, now: datetime) -> int:
        """新增供應商與它的模型，回傳 `providers.id`。名稱重複時丟 `IntegrityError`。

        和稽核在同一個交易裡；稽核只記放金鑰的環境變數名稱，不記金鑰。
        """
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
            new = {
                "adapter": p.adapter,
                "base_url": p.base_url,
                "key_ref": p.key_ref,
                "models": [m.model_id for m in p.models],
            }
            add_audit(session, change, None, new, now)
            return provider.id

    async def add_model(
        self, provider_id: int, m: NewModel, *, change: Change, now: datetime
    ) -> int:
        """在供應商底下新增模型（排在最後），回傳 `models.id`；和稽核在同一個交易裡。"""
        async with self._sessions.begin() as session:
            last = await session.scalar(
                select(func.max(Model.sort_order)).where(Model.provider_id == provider_id)
            )
            model_id = await _add_model(session, provider_id, m, 0 if last is None else last + 1)
            new = {
                "display_name": m.display_name,
                "kind": m.kind,
                "price_in": m.price_in,
                "price_out": m.price_out,
                "price_cache_hit": m.price_cache_hit,
                "vision": m.vision,
            }
            add_audit(session, change, None, new, now)
            return model_id

    async def set_provider_enabled(
        self, provider_id: int, enabled: bool, *, change: Change, now: datetime
    ) -> bool:
        """啟用 / 停用供應商，回傳有沒有實際變更；和稽核在同一個交易裡，沒有變更就不寫。"""
        async with self._sessions.begin() as session:
            row = await session.get(Provider, provider_id)
            assert row is not None
            if row.enabled == enabled:
                return False
            row.enabled = enabled
            add_audit(session, change, not enabled, enabled, now)
            return True

    async def set_provider_keys(
        self, provider_id: int, sealed: bytes | None, *, change: Change, now: datetime
    ) -> bool:
        """存 `/admin` 貼上的金鑰（已加密）；None = 清掉。回傳有沒有實際變更。

        和稽核在同一個交易裡。稽核只記「有沒有設定」，不記金鑰的值（也不記密文）：
        原本沒有、也沒有要存的就是沒有變更；已經有金鑰時再存一次算更新，會寫稽核。
        """
        async with self._sessions.begin() as session:
            row = await session.get(Provider, provider_id)
            assert row is not None
            if row.key_encrypted is None and sealed is None:
                return False
            add_audit(session, change, _key_state(row.key_encrypted), _key_state(sealed), now)
            row.key_encrypted = sealed
            return True

    async def set_model_enabled(
        self, model_id: int, enabled: bool, *, change: Change, now: datetime
    ) -> bool:
        """啟用 / 停用模型，回傳有沒有實際變更。`model_id` 是 `models.id`；和稽核在同一個交易裡。"""
        async with self._sessions.begin() as session:
            row = await session.get(Model, model_id)
            assert row is not None
            if row.enabled == enabled:
                return False
            row.enabled = enabled
            add_audit(session, change, not enabled, enabled, now)
            return True

    async def edit_model(
        self,
        model_id: int,
        display_name: str,
        prices: tuple[float, float, float],
        *,
        change: Change,
        now: datetime,
    ) -> bool:
        """改顯示名稱與價格（輸入 / 輸出 / 快取命中），回傳有沒有實際變更；和稽核在同一個交易裡。"""
        async with self._sessions.begin() as session:
            row = await session.get(Model, model_id)
            assert row is not None
            old = _details(row)
            row.display_name = display_name
            row.price_in, row.price_out, row.price_cache_hit = prices
            new = _details(row)
            if old == new:
                return False
            add_audit(session, change, old, new, now)
            return True

    async def delete_model(self, model_id: int, *, change: Change, now: datetime) -> list[str]:
        """刪除模型，和稽核在同一個交易裡。還在角色裡（主要或備援）時不刪，回傳那些角色。

        選了它的使用者與自訂助理改回跟隨預設；用量紀錄存的是模型 ID 文字，不受影響。
        """
        async with self._sessions.begin() as session:
            row = await session.get(Model, model_id)
            assert row is not None
            # 備援是 JSON 陣列，沒有外鍵擋著，要自己查
            roles = (await session.scalars(select(ModelRole))).all()
            used = [r.role for r in roles if model_id in (r.model_id, *r.fallback_ids)]
            if used:
                return used
            await _unchoose(session, model_id)
            add_audit(session, change, {**_details(row), "kind": row.kind}, None, now)
            await session.delete(row)
            return []

    async def set_kind(
        self, model_id: int, kind: str, *, change: Change, now: datetime
    ) -> list[str]:
        """`chat` 與 `moderation` 互換，和稽核在同一個交易裡（#662）。

        還在當聊天或背景工作（主要或備援）的不能改成 `moderation`，回傳那些角色。
        改成 `moderation` 時，選了它的使用者與自訂助理改回跟隨預設。
        """
        async with self._sessions.begin() as session:
            row = await session.get(Model, model_id)
            assert row is not None
            if row.kind == kind:
                return []
            if kind == "moderation":
                roles = (await session.scalars(select(ModelRole))).all()
                used = [
                    r.role
                    for r in roles
                    if r.role in CHAT_ROLES and model_id in (r.model_id, *r.fallback_ids)
                ]
                if used:
                    return used
                await _unchoose(session, model_id)
            add_audit(session, change, row.kind, kind, now)
            row.kind = kind
            return []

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

    async def set_price(
        self,
        model_id: int,
        multiplier: float,
        min_tier: str | None,
        *,
        change: Change,
        now: datetime,
    ) -> bool:
        """設定倍率與最低等級，回傳有沒有實際變更；和稽核在同一個交易裡。"""
        async with self._sessions.begin() as session:
            row = await session.get(Model, model_id)
            assert row is not None
            if min_tier is not None and await session.get(Tier, min_tier) is None:
                raise ValueError("沒有這個等級，可能剛被刪除")
            old = {"multiplier": row.multiplier, "min_tier": row.min_tier}
            new = {"multiplier": multiplier, "min_tier": min_tier}
            if old == new:
                return False
            row.multiplier, row.min_tier = multiplier, min_tier
            add_audit(session, change, old, new, now)
            return True

    async def set_role(
        self, role: str, chain: Sequence[int], *, change: Change, now: datetime
    ) -> bool:
        """設定全域角色，回傳有沒有實際變更；和稽核在同一個交易裡，沒有變更就不寫。

        `chain` 是 `models.id`，第一個是主要模型，其餘依序是備援；空的是清掉設定。
        稽核的舊值 / 新值是 `供應商/模型 ID` 的清單（和稽核的對象同樣的寫法）。
        """
        async with self._sessions.begin() as session:
            row = await session.get(ModelRole, (role, GLOBAL, 0))
            old = [] if row is None else [row.model_id, *row.fallback_ids]
            if old == list(chain):
                return False
            if row is not None:
                await session.delete(row)
                await session.flush()
            if chain:
                first, *rest = chain
                session.add(
                    ModelRole(
                        role=role, scope_type=GLOBAL, scope_id=0, model_id=first, fallback_ids=rest
                    )
                )
            refs = await _model_refs(session, [*old, *chain])
            add_audit(session, change, [refs[i] for i in old], [refs[i] for i in chain], now)
            return True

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
                    r.min_tier,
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


async def _unchoose(session: AsyncSession, model_id: int) -> None:
    """選了這個模型的使用者與自訂助理（#724）改回跟隨預設。"""
    await session.execute(delete(UserModelPref).where(UserModelPref.model_id == model_id))
    await session.execute(
        update(Assistant).where(Assistant.model_id == model_id).values(model_id=None)
    )


async def _add_model(session: AsyncSession, provider_id: int, m: NewModel, order: int) -> int:
    model = Model(
        provider_id=provider_id,
        model_id=m.model_id,
        display_name=m.display_name,
        kind=m.kind,
        price_in=m.price_in,
        price_out=m.price_out,
        price_cache_hit=m.price_cache_hit,
        capabilities_json={"vision": True} if m.vision else {},
        sort_order=order,
    )
    session.add(model)
    await session.flush()
    return model.id


def _key_state(sealed: bytes | None) -> dict[str, str]:
    """稽核只記有沒有設定金鑰，絕不記金鑰（或密文）。"""
    return {"key": "unset" if sealed is None else "set"}


def _details(row: Model) -> dict[str, Any]:
    """稽核記的名稱與價格。"""
    return {
        "display_name": row.display_name,
        "price_in": row.price_in,
        "price_out": row.price_out,
        "price_cache_hit": row.price_cache_hit,
    }


async def _model_refs(session: AsyncSession, ids: Sequence[int]) -> dict[int, str]:
    """`models.id` → `供應商/模型 ID`（稽核對象的寫法）。"""
    rows = await session.execute(
        select(Model.id, Provider.name, Model.model_id)
        .join(Provider, Provider.id == Model.provider_id)
        .where(Model.id.in_(ids))
    )
    return {i: f"{provider}/{model}" for i, provider, model in rows}
