"""使用者要存下來、之後會一直帶入的文字（自訂提示詞、自建 Skill、自訂助理）的審查。

- fail-open 期間也不放行（02 §4.3）：存下來就不會再審查一次。
- 只要求注意（WARN）的照樣記錄，但可以儲存。
"""

from shield_ai.safety.moderation.base import ModerationUnavailable
from shield_ai.safety.moderation.categories import Action
from shield_ai.safety.moderation.moderator import Moderator
from shield_ai.safety.moderation.violations import (
    ModerationEvent,
    ViolationLog,
    cleared,
    penalty_reply,
    report,
)


async def screen_saved_text(
    moderator: Moderator | None,
    violations: ViolationLog | None,
    text: str,
    *,
    user_id: int,
    guild_id: int | None,
    channel_id: int,
    blocked: str,
    unavailable: str,
) -> str | None:
    """可以儲存時回傳 None，否則是要給使用者看的原因（`blocked`、`unavailable` 或處罰的說明）。

    `moderator` 是 None（只限本機開發）時不審查。
    """
    if moderator is None:
        return None
    try:
        verdict = await moderator.check(text, allow_fail_open=False)
    except ModerationUnavailable:
        return unavailable
    if verdict.action is Action.ALLOW:
        return None
    if verdict.action is Action.BLOCK and await cleared(violations, user_id, text):
        return None  # 人工標成誤判的同一段內容（#598）
    penalty = await report(
        violations,
        ModerationEvent(
            user_id=user_id,
            guild_id=guild_id,
            channel_id=channel_id,
            session_id=None,
            target="input",
            verdict=verdict,
            content=text,
        ),
    )
    if verdict.action is not Action.BLOCK:
        return None
    return blocked if penalty is None else penalty_reply(penalty)
