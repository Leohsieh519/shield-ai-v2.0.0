"""`/設定` →「🧰 功能」：使用者逐項關閉工具類別（10 §3、02 §2）。

寫的是 `flags` 的 `user` 層（`LayeredFlags`），`AgentLoop` 依它過濾工具，下一回合就生效。
使用者**只能關、不能開**上層關掉的：上層（全域、伺服器、頻道）關掉的類別顯示成灰色並寫出原因，
不直接隱藏（10 §3）。

`/admin` 的「🧰 功能與工具」頁（#132）用同一份分類，
另外加上記憶工具、Discord 資訊與子 Agent（`ADMIN_FEATURES`），
讀寫全域 / 伺服器 / 頻道三層；使用者層不在那裡改。

「要核准的工具」（02 §3.3、10 §3、#279）也用同一份分類：`ApprovalOverrides` 讀寫 `flags` 的
`require_approval:<工具>`（`/admin` 的全域、`/伺服器設定` 的伺服器）與使用者的
`require_approval:@write`（`/設定` →「🧰 功能」）。判斷要不要核准在 `control/approval.py`。

這個模組不 import `discord`：面板在 `settings.py`、`server.py` 與 `admin.py`。
"""

from dataclasses import dataclass
from typing import Literal

from shield_ai.control.approval import PREFIX, WRITE_KEY
from shield_ai.control.flags import LayeredFlags
from shield_ai.storage.flags import FlagRepo


@dataclass(frozen=True, slots=True)
class Feature:
    key: str
    label: str
    emoji: str
    flags: tuple[str, ...]
    """這個類別包含的工具旗標（`ToolSpec.flag`）。"""


FEATURES = (
    Feature("search", "網路搜尋", "🔎", ("tools.web_search",)),
    Feature("links", "讀取連結", "🔗", ("tools.fetch_url",)),
    Feature("image", "生圖與修圖", "🎨", ("tools.image_gen", "tools.image_edit")),
    Feature("files", "產生檔案", "📄", ("tools.create_file",)),
    Feature(
        "weather",
        "天氣與災害資訊",
        "🌦️",
        ("tools.cwa_forecast", "tools.cwa_observation", "tools.ncdr_alerts"),
    ),
)
"""記憶工具在「🧠 記憶」頁管；計算、時間、讀附件是基本功能，不列。"""
MEMORY_TOOLS = Feature(
    "memory", "記憶工具", "🧠", ("tools.remember", "tools.recall", "tools.forget")
)
DISCORD_TOOLS = Feature("discord", "Discord 資訊", "ℹ️", ("tools.discord_lookup",))
DELEGATE = Feature("delegate", "派子 Agent", "🔀", ("tools.delegate",))
ADMIN_FEATURES = (*FEATURES, MEMORY_TOOLS, DISCORD_TOOLS, DELEGATE)
"""`/admin` 能管的功能：使用者的類別加上記憶工具、Discord 資訊查詢與子 Agent。"""
USER_SKILLS = Feature("user_skills", "使用者自建技能", "🧩", ("skills.user",))
PROACTIVE = Feature("proactive", "提醒與排程", "⏰", ("proactive",))
ASSISTANTS = Feature("assistants", "自訂助理", "🎭", ("assistants",))
MEMORY_SELECT = Feature("memory_select", "挑選相關記憶", "🎯", ("memory.select",))
MEMORY_CHATS = Feature("memory_chats", "查以前的對話", "💬", ("memory.chats",))
GUILD_INFO = Feature("guild_info", "伺服器資料", "🏠", ("memory.guild",))
GUILD_PERSONA = Feature("guild_persona", "伺服器人設", "🎨", ("guild.persona",))
FLAG_FEATURES = (
    *ADMIN_FEATURES,
    USER_SKILLS,
    PROACTIVE,
    ASSISTANTS,
    MEMORY_SELECT,
    MEMORY_CHATS,
    GUILD_INFO,
    GUILD_PERSONA,
)
"""`/admin` 功能旗標頁能開關的：再加上使用者自建的 Skill（#322）、提醒與排程（#586，關閉時已經建立的
也不執行）、自訂助理（#724）、回答前由小模型挑記憶、查以前的對話、伺服器資料與人設（#734）。這些沒有核准可以設。"""

CLOSED_GLOBAL = "目前不開放"
CLOSED_GUILD = "此伺服器已關閉"
CLOSED_CHANNEL = "此頻道已關閉"


@dataclass(frozen=True, slots=True)
class FeatureState:
    feature: Feature
    on: bool
    """這位使用者有沒有關掉（上層關掉時沒有意義）。"""
    blocked: str | None
    """上層關掉的原因；None = 使用者可以切換。"""


FlagLayer = Literal["global", "guild", "channel"]
"""`/admin` 能設定的三層（使用者層只有使用者自己在 `/設定` 改）。"""


async def closed_layer(
    flags: LayeredFlags, key: str, *, guild_id: int | None, channel_id: int | None
) -> FlagLayer | None:
    """`key` 在這個地方是被哪一層關掉的（由上而下第一個）；開著是 None。"""
    if not await flags.enabled(key, guild_id=None, channel_id=None, user_id=None):
        return "global"
    if guild_id is not None and not await flags.enabled(
        key, guild_id=guild_id, channel_id=None, user_id=None
    ):
        return "guild"
    if not await flags.enabled(key, guild_id=guild_id, channel_id=channel_id, user_id=None):
        return "channel"
    return None


_CLOSED: dict[FlagLayer, str] = {
    "global": CLOSED_GLOBAL,
    "guild": CLOSED_GUILD,
    "channel": CLOSED_CHANNEL,
}


async def _blocked(
    flags: LayeredFlags, key: str, guild_id: int | None, channel_id: int | None
) -> str | None:
    layer = await closed_layer(flags, key, guild_id=guild_id, channel_id=channel_id)
    return None if layer is None else _CLOSED[layer]


async def load_features(
    flags: LayeredFlags,
    user_id: int,
    *,
    guild_id: int | None,
    channel_id: int | None,
    features: tuple[Feature, ...] = FEATURES,
) -> list[FeatureState]:
    """每個類別在這個地方的狀態。類別裡的工具全部被上層關掉才算灰色。"""
    states: list[FeatureState] = []
    for feature in features:
        reasons = [await _blocked(flags, k, guild_id, channel_id) for k in feature.flags]
        blocked = reasons[0] if all(reasons) else None
        # 只看使用者這一層：全域開著、而且使用者沒有關
        own = [
            await flags.enabled(k, guild_id=None, channel_id=None, user_id=user_id)
            for k, reason in zip(feature.flags, reasons, strict=True)
            if reason != CLOSED_GLOBAL
        ]
        states.append(FeatureState(feature, all(own), blocked))
    return states


async def set_feature(flags: LayeredFlags, user_id: int, feature: Feature, on: bool) -> None:
    """關閉 = 使用者層設成 False；開啟 = 刪掉使用者層的設定，沿用上層（不能打開上層關掉的）。"""
    for key in feature.flags:
        await flags.set(
            "user", user_id, key, None if on else False, actor_id=user_id, reason="/設定"
        )


@dataclass(frozen=True, slots=True)
class FlagRow:
    """`/admin` 功能旗標頁的一列：類別裡每個工具旗標在這個地方的狀態。"""

    feature: Feature
    closed_by: tuple[FlagLayer | None, ...]
    """每個旗標是哪一層關掉的；None = 開著。"""
    own: tuple[bool | None, ...]
    """每個旗標在正在編輯的那一層自己的設定；None = 沒有設定（沿用上層）。"""

    @property
    def status(self) -> Literal["on", "off", "partial"]:
        closed = [layer is not None for layer in self.closed_by]
        return "off" if all(closed) else "on" if not any(closed) else "partial"

    @property
    def layer(self) -> FlagLayer | None:
        """關掉的那一層；部分關閉時是第一個被關掉的旗標的那一層。"""
        return next((layer for layer in self.closed_by if layer is not None), None)

    @property
    def mixed(self) -> bool:
        """這一層對類別裡各個旗標的設定不一樣（例如預設只關了 `image_gen`）。"""
        return len(set(self.own)) > 1


async def load_flag_rows(
    flags: LayeredFlags,
    repo: FlagRepo,
    layer: FlagLayer,
    scope_id: int,
    *,
    guild_id: int | None,
    channel_id: int | None,
) -> list[FlagRow]:
    """每個功能在這個地方（`guild_id`、`channel_id`）的實際狀態，與 `layer` 那一層自己的設定。"""
    rows = []
    for feature in FLAG_FEATURES:
        closed = [
            await closed_layer(flags, k, guild_id=guild_id, channel_id=channel_id)
            for k in feature.flags
        ]
        own = [(await repo.values(k, [(layer, scope_id)])).get(layer) for k in feature.flags]
        rows.append(FlagRow(feature, tuple(closed), tuple(own)))
    return rows


async def set_flag(
    flags: LayeredFlags,
    repo: FlagRepo,
    feature: Feature,
    layer: FlagLayer,
    scope_id: int,
    enabled: bool | None,
    *,
    actor_id: int,
    reason: str | None,
) -> bool:
    """設定某一層的類別開關（`None` = 沿用上層）；回傳有沒有真的改變。

    `LayeredFlags.set` 每個旗標各自和稽核同一個交易，沒變更的不寫。
    """
    changed = False
    for key in feature.flags:
        old = (await repo.values(key, [(layer, scope_id)])).get(layer)
        changed = changed or old != enabled
        await flags.set(layer, scope_id, key, enabled, actor_id=actor_id, reason=reason)
    return changed


def approval_keys(feature: Feature) -> list[str]:
    """類別裡每個工具的 `require_approval:<工具名稱>`（工具名稱就是旗標去掉 `tools.`）。"""
    return [PREFIX + flag.removeprefix("tools.") for flag in feature.flags]


ApprovalLayer = Literal["global", "guild"]
"""工具覆寫只有全域與伺服器兩層（#279 第 3 點）。"""


class ApprovalOverrides:
    """「要核准的工具」與「寫入前先問我」的讀寫。只能設成要求（True）或刪除，不寫 False：
    False 和沒設定一樣，免得看起來像能取消上層的要求（07 §7「只能更嚴」）。"""

    def __init__(self, flags: LayeredFlags, repo: FlagRepo) -> None:
        self._flags = flags
        self._repo = repo

    async def required(self, layer: ApprovalLayer, scope_id: int) -> dict[str, bool]:
        """這一層自己設定的：類別 key → 有沒有要求核准（類別裡任何一個工具要求就算）。"""
        result: dict[str, bool] = {}
        for feature in ADMIN_FEATURES:
            values = [
                any((await self._repo.values(key, [(layer, scope_id)])).values())
                for key in approval_keys(feature)
            ]
            result[feature.key] = any(values)
        return result

    async def set(
        self, feature: Feature, layer: ApprovalLayer, scope_id: int, on: bool, *, actor_id: int
    ) -> None:
        for key in approval_keys(feature):
            await self._flags.set(
                layer, scope_id, key, True if on else None, actor_id=actor_id, reason="要核准的工具"
            )

    async def write_confirm(self, user_id: int) -> bool:
        return any((await self._repo.values(WRITE_KEY, [("user", user_id)])).values())

    async def set_write_confirm(self, user_id: int, on: bool) -> None:
        await self._flags.set(
            "user", user_id, WRITE_KEY, True if on else None, actor_id=user_id, reason="/設定"
        )
