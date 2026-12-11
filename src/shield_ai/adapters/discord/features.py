"""`/設定` →「🧰 功能」：使用者逐項關閉工具類別（10 §3、02 §2）。

寫的是 `flags` 的 `user` 層（`LayeredFlags`），`AgentLoop` 依它過濾工具，下一回合就生效。
使用者**只能關、不能開**上層關掉的：上層（全域、伺服器、頻道）關掉的類別顯示成灰色並寫出原因，
不直接隱藏（10 §3）。

這個模組不 import `discord`：面板在 `settings.py`。
"""

from dataclasses import dataclass

from shield_ai.control.flags import LayeredFlags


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


async def _blocked(
    flags: LayeredFlags, key: str, guild_id: int | None, channel_id: int | None
) -> str | None:
    if not await flags.enabled(key, guild_id=None, channel_id=None, user_id=None):
        return CLOSED_GLOBAL
    if guild_id is not None and not await flags.enabled(
        key, guild_id=guild_id, channel_id=None, user_id=None
    ):
        return CLOSED_GUILD
    if not await flags.enabled(key, guild_id=guild_id, channel_id=channel_id, user_id=None):
        return CLOSED_CHANNEL
    return None


async def load_features(
    flags: LayeredFlags, user_id: int, *, guild_id: int | None, channel_id: int | None
) -> list[FeatureState]:
    """每個類別在這個地方的狀態。類別裡的工具全部被上層關掉才算灰色。"""
    states: list[FeatureState] = []
    for feature in FEATURES:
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
