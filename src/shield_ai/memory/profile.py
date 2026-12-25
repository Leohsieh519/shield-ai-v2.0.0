"""`/設定` 的個人設定（`user_profiles`，10 §3、§9）與帶入 context 的區塊。

設定直接寫進 Profile、每回合原樣帶入，不經過模型推論（10 §3）。欄位是 None 表示沒設定，
用預設值，也不寫進 context。

記憶的三個開關在讀寫記憶的地方各自檢查（`reads_memory`、`writes_memory`、`learns`）。
稱呼與回答風格（`GUILD`）可以「只套用在這個伺服器」（`user_guild_profiles`，D21）：
在那個伺服器裡，有設定的欄位蓋過全域設定；私訊永遠用全域設定。
"""

import re
from collections.abc import Callable
from dataclasses import dataclass, fields, replace
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from shield_ai.storage.models import UserGuildProfile, UserProfile

MAX_TEXT = 32
"""稱呼、城市、時區的字數上限。"""
MAX_CUSTOM = 1500
"""自訂提示詞每一欄的字數上限（10 §3）。"""


@dataclass(frozen=True, slots=True)
class Style:
    label: str
    hint: str
    """選單上給使用者看的說明。"""
    prompt: str
    """給模型的說明：寫成具體的做法，同樣的形容詞每個模型理解不同（#597）。"""
    example: str
    """回答同一個問題的示範（`EXAMPLE_QUESTION`）：只有形容詞時，和預設幾乎沒有差別。"""


EXAMPLE_QUESTION = "煮好的白飯冰冰箱可以放多久？"
STYLES = {
    "professional": Style(
        "專業",
        "精確、正式",
        "用詞精確、語氣正式，先講結論和依據；不用口語，也不開玩笑",
        "煮熟的白飯冷藏後，建議於 3 至 4 天內食用完畢。超過這段時間細菌可能已經增生，"
        "重新加熱不一定能完全排除風險。",
    ),
    "friendly": Style(
        "友善",
        "溫暖、好聊",
        "像熟識的朋友在聊天，口語、溫暖，適時關心對方，可以用「喔」「啦」這類語助詞",
        "放冰箱的話，三、四天內吃完最安心喔！煮好早點冰起來，別在桌上放太久。"
        "如果聞起來怪怪的就不要勉強，身體比較重要，再煮一鍋就好啦。",
    ),
    "candid": Style(
        "坦率",
        "直接、會說缺點",
        "第一句就說出你的判斷，用肯定的語氣，包括對方可能不想聽的缺點和風險，不拐彎抹角；"
        "但不貶低人，也要給可行的做法",
        "三、四天，超過就丟掉。我知道會覺得浪費，但為了一碗飯拉肚子不划算。"
        "如果你每次都放到忘記，那問題是煮太多，下次少煮一點。",
    ),
    "quirky": Style(
        "怪趣",
        "俏皮、有想像力",
        "活潑、有想像力，開頭就要有趣，每一段都用俏皮的比喻或小玩笑帶出重點；事實照樣講清楚",
        "冰箱是白飯的暫停鍵，可惜不是時光機：大概幫你撐個三、四天，再久細菌就要在裡面開同樂會了。"
        "趁它還是飯的時候，炒一炒，讓它風光退場吧。",
    ),
    "efficient": Style(
        "有效率",
        "簡短、只講重點",
        "只講結論和必要的理由，句子短，不寒暄、不鋪陳、不重複；一般問題 100 字以內，複雜的也"
        "不超過 200 字，使用者要求詳細時例外。必要的條件和警告不能省",
        "3～4 天內吃完。煮好兩小時內冰起來，有異味就丟。",
    ),
    "cynical": Style(
        "厭世",
        "冷淡、愛吐槽",
        "語氣冷淡、懶洋洋，像什麼都看過的人，時不時對事情或這個世界吐槽一句；不熱情、不喊加油。"
        "不挖苦使用者，問題還是要好好回答。對方明顯難過或求助時收起吐槽",
        "三、四天吧。再久也不是不能放，只是細菌會比你先開動。反正大家都是冰進去就忘了，"
        "在盒子上寫個日期，至少丟的時候知道自己拖了多久。",
    ),
}
"""回答的風格（`tone` 欄位，#597）；沒設定時是系統提示裡的預設說話方式。"""


@dataclass(frozen=True, slots=True)
class Degree:
    label: str
    less: str
    more: str
    less_label: str = "少"


DEGREES = {
    "warmth": Degree("親切度", "語氣中性，不用特別表達關心", "多表達關心和體諒"),
    "enthusiasm": Degree("熱情", "語氣平穩，少用驚嘆號", "語氣更有活力、更熱情"),
    "formatting": Degree(
        "標題與清單",
        "盡量用一般段落，少用標題、粗體和列點",
        "多用標題和列點整理，方便快速看重點",
    ),
    "emoji": Degree("表情符號", "不要使用表情符號", "多用表情符號", "不用"),
}
"""各自可以調「少、預設、多」的程度（#597）：欄位存 False、NULL、True。"""
LENGTHS = {"short": "精簡", "medium": "適中", "long": "詳細"}
LANGUAGES = {"zh-TW": "繁體中文", "zh-CN": "简体中文", "en": "English", "ja": "日本語"}
DEFAULT_LANGUAGE = "zh-TW"

BASIC = ("display_name", "language", "timezone", "city")
"""👤 基本分頁的欄位（↺ 恢復預設的範圍）。"""
ANSWER = ("tone", "length", *DEGREES, "cite_sources", "custom_about", "custom_style")
"""💬 回答分頁的欄位。"""
MEMORY = ("memory_enabled", "auto_learn", "use_in_public")
"""🧠 記憶分頁的欄位。"""
PRIVACY = ("retention_days", "incognito_default", "allow_quote")
"""🔒 隱私分頁的開關。"""
GUILD = ("display_name", "tone", "length", *DEGREES, "cite_sources", "custom_style")
"""可以「只套用在這個伺服器」的欄位（10 §3 套用範圍）。"""
NOTIFY = ("notify_mode", "allow_dm", "quiet_hours")
"""🔔 通知分頁的欄位。"""
DEFAULT_NOTIFY = "dm"
"""長任務完成時，沒有設定過的人用私訊通知（#579）：編輯卡片不會跳 Discord 通知。"""
QUIET_HOURS = {"22-7": "22:00–07:00", "23-7": "23:00–07:00", "0-8": "00:00–08:00"}
"""監看的勿擾時段（#586）：`開始-結束` 的整點，照個人時區；沒設定是不使用。"""
EFFORTS = {"off": "關", "low": "低", "medium": "中", "high": "高"}
"""思考強度（#115）：上限 high，不開放 xhigh / max。"""
DEFAULT_EFFORT = "high"
"""沒設定（NULL）時的思考強度。"""
RETENTION_DAYS = 30
"""對話保留天數的系統上限與預設（09 §4）；使用者只能選更短。"""
RETENTION_CHOICES = {"7": "7 天", "30": "30 天", "0": "不保存（等於永遠無痕）"}

_TAG_RE = re.compile(r"<(\s*/?\s*user_settings)", re.IGNORECASE)

NOTICE = (
    "以下是使用者在 /設定 選的偏好，照著做；使用者在對話中另外要求時，以那次的要求為準。"
    "風格與程度只改變說話方式：事實、數字、政治中立與安全規則都不變。"
)


@dataclass(frozen=True, slots=True)
class Profile:
    display_name: str | None = None
    language: str | None = None
    timezone: str | None = None
    city: str | None = None
    tone: str | None = None
    length: str | None = None
    warmth: bool | None = None
    enthusiasm: bool | None = None
    formatting: bool | None = None
    emoji: bool | None = None
    cite_sources: bool | None = None
    custom_about: str | None = None
    custom_style: str | None = None
    memory_enabled: bool | None = None
    auto_learn: bool | None = None
    use_in_public: bool | None = None
    retention_days: int | None = None
    incognito_default: bool | None = None
    allow_quote: bool | None = None
    notify_mode: str | None = None
    allow_dm: bool | None = None
    quiet_hours: str | None = None
    reasoning_effort: str | None = None


FIELDS = tuple(f.name for f in fields(Profile))


def _text(value: str) -> str:
    # 使用者自己輸入的文字：壓成一行、跳脫假標記，不能提早結束區塊
    return _TAG_RE.sub(r"&lt;\1", " ".join(value.split()))


def _custom(value: str) -> str:
    # 自訂提示詞可以多行；只跳脫假標記
    return _TAG_RE.sub(r"&lt;\1", value.strip())


def reads_memory(profile: Profile, *, bot_dm: bool) -> bool:
    """這個地方能不能讀長期記憶：記憶總開關、對話保留，以及公開頻道是否使用記憶（10 §3、§6.1）。"""
    if not writes_memory(profile):
        return False
    return bot_dm or profile.use_in_public is not False


def writes_memory(profile: Profile) -> bool:
    """能不能寫入記憶（「記住…」）；忘記照樣可以。

    對話保留選「不保存（等於永遠無痕）」時和無痕一樣，記憶也不讀不寫（#573）。
    """
    return profile.memory_enabled is not False and keeps_history(profile)


def learns(profile: Profile) -> bool:
    """回答後要不要自動擷取記憶（10 §4.2）。"""
    return writes_memory(profile) and profile.auto_learn is not False


def keeps_history(profile: Profile) -> bool:
    """對話保留選「不保存」時，不讀也不寫對話歷史（10 §3）。"""
    return profile.retention_days != 0


def allows_quote(profile: Profile) -> bool:
    """別人回覆我的訊息時可以帶入（預設開，D16、11 §2.3 第 6 點）。"""
    return profile.allow_quote is not False


def effort(profile: Profile) -> str:
    """這位使用者的思考強度（`EFFORTS` 的鍵）；沒設定時是「高」。"""
    value = profile.reasoning_effort
    return value if value in EFFORTS else DEFAULT_EFFORT


def profile_block(profile: Profile) -> str | None:
    """包在 `<user_settings>` 裡；什麼都沒設定時回傳 None（不佔 context）。"""
    lines: list[str] = []
    if profile.display_name:
        lines.append(f"- 稱呼使用者：{_text(profile.display_name)}")
    if profile.language and profile.language != DEFAULT_LANGUAGE:
        lines.append(f"- 預設回答語言：{LANGUAGES.get(profile.language, profile.language)}")
    if profile.city:
        lines.append(f"- 所在城市：{_text(profile.city)}（查天氣等需要地點、沒有指定時的預設值）")
    if profile.timezone:
        lines.append(f"- 時區：{_text(profile.timezone)}")
    if profile.tone in STYLES:
        style = STYLES[profile.tone]
        lines.append(
            f"- 風格：{style.label}。{style.prompt}。這個風格取代預設的說話方式，"
            "從第一句到最後一句都要聽得出來。例如有人問"
            f"「{EXAMPLE_QUESTION}」時這樣回答（只示範語氣，不要照抄）：「{style.example}」"
        )
    if profile.length in LENGTHS:
        lines.append(f"- 回答長度：{LENGTHS[profile.length]}")
    for name, degree in DEGREES.items():
        if (value := getattr(profile, name)) is not None:
            lines.append(f"- {degree.more if value else degree.less}")
    if profile.cite_sources is False:  # 要附的時候由程式列在卡片上（#597）
        lines.append("- 不用附上來源")
    if profile.custom_about:
        lines.append("- 使用者希望你知道的關於他的事：\n" + _custom(profile.custom_about))
    if profile.custom_style:
        lines.append("- 使用者希望你怎麼回答：\n" + _custom(profile.custom_style))
    if not lines:
        return None
    return "<user_settings>\n" + NOTICE + "\n" + "\n".join(lines) + "\n</user_settings>"


class ProfileStore:
    def __init__(
        self,
        sessions: async_sessionmaker[AsyncSession],
        *,
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        self._sessions = sessions
        self._clock = clock

    async def get(self, user_id: int, guild_id: int | None = None) -> Profile:
        """`guild_id` 有值時，套上只套用在那個伺服器的設定（私訊傳 None）。"""
        async with self._sessions() as session:
            row = await session.get(UserProfile, user_id)
        profile = Profile() if row is None else Profile(**{n: getattr(row, n) for n in FIELDS})
        if guild_id is None:
            return profile
        return replace(profile, **await self.overrides(user_id, guild_id))

    async def overrides(self, user_id: int, guild_id: int) -> dict[str, Any]:
        """只套用在這個伺服器、有設定的欄位。"""
        async with self._sessions() as session:
            row = await session.get(UserGuildProfile, (user_id, guild_id))
        if row is None:
            return {}
        return {n: v for n in GUILD if (v := getattr(row, n)) is not None}

    async def update_guild(self, user_id: int, guild_id: int, **values: Any) -> Profile:
        """改只套用在這個伺服器的欄位（None = 沿用全域）；都沒設定時刪掉這一列。

        回傳套上覆寫後的設定。
        """
        unknown = set(values) - set(GUILD)
        if unknown:
            raise ValueError(f"這些設定不能只套用在伺服器：{sorted(unknown)}")
        async with self._sessions.begin() as session:
            row = await session.get(UserGuildProfile, (user_id, guild_id))
            if row is None:
                row = UserGuildProfile(user_id=user_id, guild_id=guild_id)
            for name, value in values.items():
                setattr(row, name, value)
            row.updated_at = self._clock()
            if any(getattr(row, n) is not None for n in GUILD):
                session.add(row)
            elif row in session:
                await session.delete(row)
        return await self.get(user_id, guild_id)

    async def exists(self, user_id: int) -> bool:
        """有沒有存過任何設定，或看過計費說明（第一次使用的判斷要一起看，11 §3.1）。"""
        async with self._sessions() as session:
            return await session.get(UserProfile, user_id) is not None

    async def retention(self) -> dict[int, int]:
        """有設定比系統上限短的保留天數的使用者（每日清理用）：`user_id` → 天數。"""
        async with self._sessions() as session:
            rows = await session.execute(
                select(UserProfile.user_id, UserProfile.retention_days).where(
                    UserProfile.retention_days.is_not(None),
                    UserProfile.retention_days < RETENTION_DAYS,
                )
            )
        return {user_id: days for user_id, days in rows if days is not None}

    async def incognito_defaults(self) -> list[int]:
        """預設開啟無痕的使用者（啟動時給 `Incognito`）。"""
        async with self._sessions() as session:
            rows = await session.scalars(
                select(UserProfile.user_id).where(UserProfile.incognito_default.is_(True))
            )
        return list(rows)

    async def update(self, user_id: int, **values: Any) -> Profile:
        """改這些欄位（值是 None = 恢復預設），其他欄位不變；回傳改完的設定。"""
        unknown = set(values) - set(FIELDS)
        if unknown:
            raise ValueError(f"沒有這些設定：{sorted(unknown)}")
        async with self._sessions.begin() as session:
            row = await session.get(UserProfile, user_id)
            if row is None:
                row = UserProfile(user_id=user_id)
                session.add(row)
            for name, value in values.items():
                setattr(row, name, value)
            row.updated_at = self._clock()
        return await self.get(user_id)

    async def reset(self, user_id: int, names: tuple[str, ...]) -> Profile:
        """↺ 恢復預設：這一頁的欄位都清成 None。"""
        return await self.update(user_id, **dict.fromkeys(names))
