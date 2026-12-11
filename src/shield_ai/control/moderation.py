"""審查事件的記錄（02 §4.4、#138）：`ViolationLog` 的實作。

- `block`：狀態 `pending`（進審查佇列），存加密的原文片段。
- `warn`：狀態 `logged`，只存中繼資料與雜湊（粗話這類量大，進佇列會淹掉真正要處理的事件）。
- `content_hash` 用 HMAC-SHA256：純 SHA-256 的短句可以用字典比對猜出原文。
- 原文片段 30 天後清空；事件本身永久保留。

違規分級（#138 的決定）：

- **算一次**：使用者輸入（含附件、自訂指令）被擋下，或 Developer 標成「確認」的事件。
  回答 / 生圖提示詞被擋下不自動算（輸入已經通過審查，可能是模型自己失控），等 Developer 確認；
  標成「誤判」的事件馬上不算；只有 `self_harm` 的事件永遠不算。
- **自動冷卻**（取最長的一個）：24 小時內 3 次 → 60 分鐘；7 天內 6 次 → 24 小時；
  任何一次 `minors` → 24 小時。用滑動時間窗，不另外存計數。永久封鎖只能由人決定。
- Owner / Developer 照樣記錄，但不自動冷卻（測試審查時會一直觸發）。
"""

import hashlib
import hmac
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

from shield_ai.control.access import Role
from shield_ai.safety.moderation.categories import Action, Category
from shield_ai.safety.moderation.violations import ModerationEvent, Penalty
from shield_ai.storage.moderation import ModerationRepo, NewModerationEvent, Strike

EXCERPT_CHARS = 1000
PROMPT_TAIL_CHARS = 300
"""回答被擋時另外存提問的最後幾個字：只看回答判斷不了是不是使用者故意誘導。"""
DAY = timedelta(hours=24)
WEEK = timedelta(days=7)


@dataclass(frozen=True, slots=True)
class StrikeRules:
    """門檻與冷卻長度（設定 `moderation_*`）。"""

    limit_24h: int = 3
    cooldown: timedelta = timedelta(minutes=60)
    limit_7d: int = 6
    long_cooldown: timedelta = timedelta(hours=24)


@dataclass(frozen=True, slots=True)
class Cooldown:
    length: timedelta
    reason: str
    """寫進黑名單與稽核，帶事件編號，例如「審查自動冷卻：24 小時內 3 次（#12、#15、#18）」。"""


def counts(strike: Strike) -> bool:
    """這筆事件算不算一次違規。"""
    if set(strike.categories) <= {Category.SELF_HARM.value} or strike.status == "false_positive":
        return False
    return strike.status == "confirmed" or (strike.target == "input" and strike.verdict == "block")


def grade(strikes: Sequence[Strike], *, now: datetime, rules: StrikeRules) -> Cooldown | None:
    """`strikes` 是這個人 7 天內算次數的事件，舊的在前，最後一筆是剛寫入的那筆。"""

    def cooldown(length: timedelta, what: str, events: Sequence[Strike]) -> Cooldown:
        ids = "、".join(f"#{s.id}" for s in events)
        return Cooldown(length, f"審查自動冷卻：{what}（{ids}）")

    week = [s for s in strikes if s.created_at > now - WEEK]
    day = [s for s in week if s.created_at > now - DAY]
    found = []
    if len(week) >= rules.limit_7d:
        found.append(cooldown(rules.long_cooldown, f"7 天內 {len(week)} 次", week))
    if strikes and Category.MINORS.value in strikes[-1].categories:
        found.append(cooldown(rules.long_cooldown, "兒少相關", strikes[-1:]))
    if len(day) >= rules.limit_24h:
        found.append(cooldown(rules.cooldown, f"24 小時內 {len(day)} 次", day))
    return max(found, key=lambda c: c.length, default=None)


def hash_key(master_key: bytes) -> bytes:
    """從 `MASTER_KEY` 衍生雜湊用的金鑰，不和加密共用同一把。"""
    hkdf = HKDF(algorithm=hashes.SHA256(), length=32, salt=None, info=b"moderation_hash")
    return hkdf.derive(master_key)


def excerpt(event: ModerationEvent) -> str | None:
    if event.verdict.action is not Action.BLOCK:
        return None
    body = event.content[:EXCERPT_CHARS]
    if event.prompt is None:
        return body
    return f"【提問】\n{event.prompt[-PROMPT_TAIL_CHARS:]}\n\n【回答】\n{body}"


class ViolationRecorder:
    def __init__(
        self,
        repo: ModerationRepo,
        *,
        hash_key: bytes,
        role: Callable[[int], Awaitable[Role]],
        rules: StrikeRules = StrikeRules(),
        excerpt_days: int = 30,
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        """`role` 是 `AccessControl.role`（Owner / Developer 不自動冷卻）。"""
        self._repo = repo
        self._hash_key = hash_key
        self._role = role
        self._rules = rules
        self._excerpt_days = excerpt_days
        self._clock = clock

    async def record(self, event: ModerationEvent) -> Penalty | None:
        verdict = event.verdict
        digest = hmac.new(self._hash_key, event.content.encode("utf-8"), hashlib.sha256)
        now = self._clock()
        event_id = await self._repo.add(
            NewModerationEvent(
                user_id=event.user_id,
                guild_id=event.guild_id,
                channel_id=event.channel_id,
                session_id=event.session_id,
                target=event.target,
                verdict=verdict.action.value,
                categories=sorted(c.value for c in verdict.categories),
                provider=verdict.provider,
                content_hash=digest.hexdigest(),
                excerpt=excerpt(event),
                status="pending" if verdict.action is Action.BLOCK else "logged",
                created_at=now,
            )
        )
        return await self._penalize(event.user_id, event_id, now)

    async def _penalize(self, user_id: int, event_id: int, now: datetime) -> Penalty | None:
        """剛寫入的事件算次數時檢查門檻，到了就自動冷卻。"""
        strikes = [s for s in await self._repo.recent(user_id, since=now - WEEK) if counts(s)]
        if not strikes or strikes[-1].id != event_id:
            return None
        cooldown = grade(strikes, now=now, rules=self._rules)
        if cooldown is None or await self._role(user_id) is not Role.USER:
            return None
        until = now + cooldown.length
        if not await self._repo.cool_down(user_id, until=until, reason=cooldown.reason, now=now):
            return None
        return Penalty(until)

    async def clean_up(self) -> int:
        """每日清理：清空超過保留天數的原文片段，回傳清了幾筆。"""
        before = self._clock() - timedelta(days=self._excerpt_days)
        return await self._repo.clear_excerpts(before=before)
