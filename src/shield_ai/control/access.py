"""存取控制（02 §1、§3.1、§3.5）：介面（#118）與 DB 實作 `AccessControl`（#130）。

`runtime_settings` 的 key（值都是 bool，沒設定 = 關閉）：

- `kill_switch`：緊急停止
- `maintenance`：維護模式
- `beta_mode`：內測模式
"""

from collections.abc import Callable, Collection
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta, timezone
from enum import StrEnum
from typing import Any, Literal, Protocol

from shield_ai.storage.access import AccessRepo, Beta, Block
from shield_ai.storage.audit import Change


class Role(StrEnum):
    """角色（02 §1）。Developer 是主機設定 `OWNER_IDS` 裡的人，加上 `users` 資料表指派的人，
    權限相同（#222）。"""

    DEVELOPER = "developer"
    GUILD_ADMIN = "guild_admin"
    """Discord 伺服器的「管理伺服器」權限，只在該伺服器有效。"""
    USER = "user"


@dataclass(frozen=True, slots=True)
class Decision:
    allowed: bool
    reason: str | None = None
    """不允許時給使用者看的原因（例如「維護中」）；允許時是 None。"""


class AccessGate(Protocol):
    async def check(self, user_id: int, guild_id: int | None, channel_id: int) -> Decision:
        """這位使用者現在能不能在這個地方使用 bot。`guild_id` 在私訊是 None。

        依序判斷，第一個不允許的就回傳：

        1. **黑名單**（使用者 / 伺服器 / 頻道）：永遠優先，關閉內測模式後仍然有效；
           `until` 還沒到是冷卻，NULL 是永久封鎖（02 §3.5）。
        2. **內測模式**：開啟時只有內測名單（`beta_access`）中的使用者，或在名單中的伺服器裡，
           才能使用（F10）；Developer 不用在名單中。
        3. **緊急停止 / 維護模式**（`runtime_settings`）：緊急停止時所有人都不能用，只回「維護中」；
           維護模式時只有 Developer 能用（02 §3.1）。

        伺服器名單、使用者名單、黑名單的組合規則要有單元測試（02 §3.5）。
        """
        ...


KILL_SWITCH = "kill_switch"
MAINTENANCE = "maintenance"
BETA_MODE = "beta_mode"

# 被擋下時的回覆（11 §5）。黑名單的原因是給開發者看的，不顯示給使用者。
MAINTENANCE_REPLY = "🛠️ 輝盾 AI 維護中，請稍後再試。"
BETA_REPLY = (
    "### 🔒 輝盾 AI 還在內測\n目前只開放給內測名單中的使用者與伺服器，所以這次沒有處理你的訊息。"
)
_BLOCKED_WHO = {"user": "你", "guild": "這個伺服器", "channel": "這個頻道"}

TAIPEI = timezone(timedelta(hours=8))

BlockKind = Literal["user", "guild", "channel"]
BetaKind = Literal["user", "guild"]


def blocked_reply(block: Block) -> str:
    who = _BLOCKED_WHO[block.kind]
    if block.until is None:
        return f"⛔ {who}已被停止使用輝盾 AI。"
    until = block.until.astimezone(TAIPEI).strftime("%Y-%m-%d %H:%M")
    return f"⏳ {who}暫時不能使用輝盾 AI，{until}（台灣時間）後恢復。"


def beta_reply(invite_url: str | None, creator_name: str | None) -> str:
    """不在內測名單時的回覆；主機設了 `BETA_INVITE_URL` 時加上怎麼申請（#645）。"""
    if invite_url is None:
        return BETA_REPLY
    who = f"**{creator_name}**" if creator_name else "管理員"
    return (
        f"{BETA_REPLY}\n\n**想一起試用嗎？**\n"
        f"1. 加入我們的 Discord 伺服器：{invite_url}\n"
        f"2. 私訊{who}申請，說一下是你自己要用，還是想讓整個伺服器一起用\n\n"
        "通過後就能直接使用，不用另外設定。\n"
        "-# 伺服器通過後，成員在那個伺服器裡都能用；想私訊輝盾 AI，要另外申請個人使用。"
    )


class AccessControl:
    """`AccessGate` 的 DB 實作，加上 `/admin`「使用者與伺服器」頁要用的寫入 API（#132）。

    所有寫入都和稽核日誌在同一個交易裡（`storage.audit.add_audit`），一起成功、一起失敗，
    不會有沒留下稽核的變更（02 §2）。是不是 Developer 由呼叫端檢查。
    """

    def __init__(
        self,
        repo: AccessRepo,
        *,
        owner_ids: Collection[int],
        beta_reply: str = BETA_REPLY,
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        self._repo = repo
        self._owner_ids = frozenset(owner_ids)
        self._beta_reply = beta_reply
        self._clock = clock

    def is_builtin(self, user_id: int) -> bool:
        """主機設定 `OWNER_IDS` 裡的 Developer：不能取消，免得所有人都進不了 `/admin`。"""
        return user_id in self._owner_ids

    async def role(self, user_id: int) -> Role:
        """Developer / User；Guild Admin 要看 Discord 權限，不在這裡判斷。"""
        if self.is_builtin(user_id) or await self._repo.role(user_id) == Role.DEVELOPER:
            return Role.DEVELOPER
        return Role.USER

    async def check(self, user_id: int, guild_id: int | None, channel_id: int) -> Decision:
        now = self._clock()
        targets = [("user", user_id), ("channel", channel_id)]
        if guild_id is not None:
            targets.append(("guild", guild_id))
        blocks = await self._repo.active_blocks(targets, now)
        if blocks:
            # 同時有好幾筆時：永久封鎖優先，其次是最晚結束的冷卻
            block = max(
                blocks, key=lambda b: (b.until is None, b.until.timestamp() if b.until else 0)
            )
            return Decision(False, blocked_reply(block))

        modes = await self._repo.runtime([KILL_SWITCH, MAINTENANCE, BETA_MODE])
        if (
            modes.get(BETA_MODE)
            and not await self._repo.in_beta(user_id, guild_id)
            # Developer 不用在名單中（Leo 2026-12-11 決定）
            and await self.role(user_id) == Role.USER
        ):
            return Decision(False, self._beta_reply)
        if modes.get(KILL_SWITCH):
            return Decision(False, MAINTENANCE_REPLY)
        if modes.get(MAINTENANCE) and await self.role(user_id) == Role.USER:
            return Decision(False, MAINTENANCE_REPLY)
        return Decision(True)

    def now(self) -> datetime:
        """計算冷卻結束時間用，和判斷冷卻有沒有結束用同一個時鐘。"""
        return self._clock()

    async def blocks(self) -> list[Block]:
        """目前有效的黑名單（永久封鎖在前，冷卻依到期時間排序）。"""
        return await self._repo.blocks(self._clock())

    async def developers(self) -> list[int]:
        return await self._repo.developers()

    async def beta_list(self) -> list[Beta]:
        """內測名單（使用者與伺服器），同類型新加的在前。"""
        return await self._repo.beta_list()

    async def modes(self) -> dict[str, bool]:
        """緊急停止、維護模式、內測模式現在有沒有開（`/admin` 總覽顯示用）。"""
        keys = [KILL_SWITCH, MAINTENANCE, BETA_MODE]
        values = await self._repo.runtime(keys)
        return {key: bool(values.get(key)) for key in keys}

    # ── 寫入：每一項都在同一個交易裡寫稽核日誌（02 §2） ──

    async def set_runtime(self, key: str, value: Any, *, actor_id: int, reason: str | None) -> None:
        change = Change(actor_id, "runtime.set", f"runtime:{key}", reason)
        await self._repo.set_runtime(key, value, change=change, now=self._clock())

    async def add_beta(
        self, kind: BetaKind, target_id: int, *, actor_id: int, note: str | None
    ) -> None:
        """已經在名單上時不變，也不寫稽核。`note` 同時是稽核的原因。"""
        change = Change(actor_id, "beta.add", f"{kind}:{target_id}", note)
        await self._repo.add_beta(kind, target_id, change=change, now=self._clock())

    async def remove_beta(
        self, kind: BetaKind, target_id: int, *, actor_id: int, reason: str | None
    ) -> None:
        change = Change(actor_id, "beta.remove", f"{kind}:{target_id}", reason)
        await self._repo.remove_beta(kind, target_id, change=change, now=self._clock())

    async def add_blacklist(
        self,
        kind: BlockKind,
        target_id: int,
        *,
        actor_id: int,
        reason: str | None,
        until: datetime | None,
    ) -> None:
        """`until` 是冷卻結束的時間，None 是永久封鎖；已經在黑名單上時覆蓋。"""
        change = Change(actor_id, "blacklist.add", f"{kind}:{target_id}", reason)
        await self._repo.add_block(
            kind, target_id, reason=reason, until=until, change=change, now=self._clock()
        )

    async def remove_blacklist(
        self, kind: BlockKind, target_id: int, *, actor_id: int, reason: str | None
    ) -> None:
        change = Change(actor_id, "blacklist.remove", f"{kind}:{target_id}", reason)
        await self._repo.remove_block(kind, target_id, change=change, now=self._clock())

    async def set_role(
        self,
        user_id: int,
        role: Literal[Role.DEVELOPER, Role.USER],
        *,
        actor_id: int,
        reason: str | None,
    ) -> None:
        """指派或取消 Developer（02 §1）。"""
        change = Change(actor_id, "role.set", f"user:{user_id}", reason)
        await self._repo.set_role(user_id, str(role), change=change, now=self._clock())
