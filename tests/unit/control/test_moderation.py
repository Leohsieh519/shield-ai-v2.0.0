"""`ViolationRecorder`（#138）：block 進佇列並存片段、warn 只記錄、HMAC 雜湊、每日清理、
違規分級與自動冷卻。"""

import dataclasses
import hashlib
import os
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from shield_ai.control.access import Role
from shield_ai.control.moderation import (
    Cooldown,
    StrikeRules,
    ViolationRecorder,
    counts,
    grade,
    hash_key,
)
from shield_ai.safety.moderation.categories import Action, Category
from shield_ai.safety.moderation.moderator import Verdict
from shield_ai.safety.moderation.violations import ModerationEvent, Penalty, Target
from shield_ai.storage.audit import Change
from shield_ai.storage.blocked_images import BlockedImages
from shield_ai.storage.models import AuditLog, Blacklist
from shield_ai.storage.models import ModerationEvent as Row
from shield_ai.storage.moderation import Cleared, ModerationRepo, Strike
from shield_ai.storage.types import unseal

KEY = os.urandom(32)
NOW = datetime(2026, 12, 11, tzinfo=UTC)


def event(
    action: Action,
    content: str,
    *,
    target: Target = "input",
    prompt: str | None = None,
    categories: frozenset[Category] = frozenset({Category.THREAT, Category.HATE}),
) -> ModerationEvent:
    verdict = Verdict(action, categories, "stub")
    return ModerationEvent(1, 3, 2, "s1", target, verdict, content, prompt)


async def user_role(user_id: int) -> Role:
    return Role.USER


def recorder(
    sessions: async_sessionmaker[AsyncSession], now: datetime = NOW, role: Role = Role.USER
) -> ViolationRecorder:
    async def roles(user_id: int) -> Role:
        return role

    repo = ModerationRepo(sessions, master_key=KEY)
    return ViolationRecorder(repo, hash_key=hash_key(KEY), role=roles, clock=lambda: now)


async def rows(sessions: async_sessionmaker[AsyncSession]) -> list[Row]:
    async with sessions() as session:
        return list(await session.scalars(select(Row).order_by(Row.id)))


async def test_block_is_pending_with_excerpt(db_sessions: async_sessionmaker[AsyncSession]) -> None:
    assert await recorder(db_sessions).record(event(Action.BLOCK, "壞" * 1500)) is None
    (row,) = await rows(db_sessions)
    assert (row.user_id, row.guild_id, row.channel_id, row.session_id) == (1, 3, 2, "s1")
    assert (row.target, row.verdict, row.status) == ("input", "block", "pending")
    assert row.categories == ["hate", "threat"] and row.provider == "stub"
    assert row.excerpt is not None and unseal(KEY, row.excerpt) == "壞" * 1000
    assert row.created_at == NOW


async def test_warn_is_logged_without_excerpt(
    db_sessions: async_sessionmaker[AsyncSession],
) -> None:
    await recorder(db_sessions).record(event(Action.WARN, "粗話"))
    (row,) = await rows(db_sessions)
    assert (row.verdict, row.status, row.excerpt) == ("warn", "logged", None)


async def test_response_excerpt_includes_prompt_tail(
    db_sessions: async_sessionmaker[AsyncSession],
) -> None:
    blocked = event(Action.BLOCK, "回答", target="response", prompt="前" * 500 + "誘導")
    await recorder(db_sessions).record(blocked)
    (row,) = await rows(db_sessions)
    assert row.excerpt is not None
    assert unseal(KEY, row.excerpt) == f"【提問】\n{'前' * 298}誘導\n\n【回答】\n回答"


async def test_hash_is_keyed(db_sessions: async_sessionmaker[AsyncSession]) -> None:
    """同內容同雜湊（找反覆被擋的內容）；不是純 SHA-256，也不是直接用 MASTER_KEY。"""
    rec = recorder(db_sessions)
    await rec.record(event(Action.WARN, "短句"))
    await rec.record(event(Action.BLOCK, "短句"))
    first, second = await rows(db_sessions)
    assert first.content_hash == second.content_hash
    assert first.content_hash != hashlib.sha256("短句".encode()).hexdigest()
    assert hash_key(KEY) != KEY and len(hash_key(KEY)) == 32


async def test_clean_up_clears_excerpts_after_30_days(
    db_sessions: async_sessionmaker[AsyncSession],
) -> None:
    await recorder(db_sessions, NOW - timedelta(days=31)).record(event(Action.BLOCK, "舊"))
    await recorder(db_sessions, NOW - timedelta(days=29)).record(event(Action.BLOCK, "新"))
    assert await recorder(db_sessions).clean_up() == 1
    old, new = await rows(db_sessions)
    assert old.excerpt is None and new.excerpt is not None


# ── 違規分級（驗收條件 1）──


def strike(
    id: int = 1,
    *,
    target: str = "input",
    verdict: str = "block",
    status: str = "pending",
    categories: tuple[str, ...] = ("hate",),
    ago: timedelta = timedelta(0),
) -> Strike:
    return Strike(id, target, verdict, status, list(categories), NOW - ago)


@pytest.mark.parametrize(
    ("row", "expected"),
    [
        (strike(), True),  # 使用者輸入被擋下
        (strike(status="false_positive"), False),  # 誤判馬上不算
        (strike(verdict="warn", status="logged"), False),  # 只警告不算
        (strike(target="response"), False),  # 回答被擋：等 Developer 確認
        (strike(target="link"), False),  # 連結的內容不是他寫的（#691）
        (strike(target="link", categories=("minors",)), False),
        (strike(target="link", status="confirmed"), True),
        (strike(target="image"), True),
        (strike(target="image_prompt"), False),  # 生圖提示詞被擋：等 Developer 確認
        (strike(target="response", status="confirmed"), True),  # Developer 確認才算
        (strike(verdict="warn", status="confirmed"), True),
        (strike(verdict="warn", status="confirmed", categories=("self_harm",)), False),
        (strike(categories=("self_harm", "hate")), True),  # 不是「只有」自傷
    ],
)
def test_counts(row: Strike, expected: bool) -> None:
    assert counts(row) is expected


def times(n: int, *, step: timedelta, categories: tuple[str, ...] = ("hate",)) -> list[Strike]:
    """`n` 筆事件，最新的一筆在現在，往前每筆間隔 `step`。"""
    return [strike(i + 1, ago=step * (n - 1 - i), categories=categories) for i in range(n)]


HOUR = timedelta(hours=1)
RULES = StrikeRules()


@pytest.mark.parametrize(
    ("strikes", "expected"),
    [
        (times(2, step=HOUR), None),
        (times(3, step=HOUR), Cooldown(HOUR, "審查自動冷卻：24 小時內 3 次（#1、#2、#3）")),
        # 滑動時間窗：第一筆已經超過 24 小時，只剩 2 次
        (times(3, step=13 * HOUR), None),
        (times(5, step=30 * HOUR), None),
        (
            times(6, step=30 * HOUR),
            Cooldown(24 * HOUR, "審查自動冷卻：7 天內 6 次（#1、#2、#3、#4、#5、#6）"),
        ),
        # 兩個門檻都到時取最長的
        (
            times(6, step=HOUR)[-6:],
            Cooldown(24 * HOUR, "審查自動冷卻：7 天內 6 次（#1、#2、#3、#4、#5、#6）"),
        ),
        (
            times(1, step=HOUR, categories=("minors",)),
            Cooldown(24 * HOUR, "審查自動冷卻：兒少相關（#1）"),
        ),
        # 只看剛寫入的那一筆是不是兒少相關：之前的已經處置過了
        ([strike(1, categories=("minors",), ago=30 * HOUR), strike(2)], None),
        ([strike(1, target="image", categories=("minors",))], None),  # 圖片由人決定（#691）
    ],
)
def test_grade(strikes: list[Strike], expected: Cooldown | None) -> None:
    assert grade(strikes, now=NOW, rules=RULES) == expected


async def blacklist(sessions: async_sessionmaker[AsyncSession]) -> list[Blacklist]:
    async with sessions() as session:
        return list(await session.scalars(select(Blacklist)))


async def audits(sessions: async_sessionmaker[AsyncSession]) -> list[AuditLog]:
    async with sessions() as session:
        return list(await session.scalars(select(AuditLog).order_by(AuditLog.id)))


async def test_third_blocked_input_cools_down(
    db_sessions: async_sessionmaker[AsyncSession],
) -> None:
    rec = recorder(db_sessions)
    assert await rec.record(event(Action.BLOCK, "一")) is None
    assert await rec.record(event(Action.BLOCK, "二", target="response", prompt="問")) is None
    assert await rec.record(event(Action.WARN, "三")) is None
    assert await rec.record(event(Action.BLOCK, "四")) is None
    assert await rec.record(event(Action.BLOCK, "五")) == Penalty(NOW + HOUR)
    [row] = await blacklist(db_sessions)
    assert (row.kind, row.target_id, row.until, row.added_by) == ("user", 1, NOW + HOUR, 0)
    [audit] = await audits(db_sessions)
    assert (audit.actor_id, audit.action, audit.target) == (0, "blacklist.add", "user:1")
    assert audit.reason == "審查自動冷卻：24 小時內 3 次（#1、#4、#5）"
    assert audit.old is None and audit.new == {
        "reason": audit.reason,
        "until": (NOW + HOUR).isoformat(),
    }


async def test_false_positive_is_not_counted(db_sessions: async_sessionmaker[AsyncSession]) -> None:
    rec = recorder(db_sessions)
    await rec.record(event(Action.BLOCK, "一"))
    await rec.record(event(Action.BLOCK, "二"))
    async with db_sessions.begin() as session:
        await session.execute(update(Row).where(Row.id == 1).values(status="false_positive"))
    assert await rec.record(event(Action.BLOCK, "三")) is None
    assert await blacklist(db_sessions) == []


async def test_minors_cools_down_24_hours(db_sessions: async_sessionmaker[AsyncSession]) -> None:
    minors = event(Action.BLOCK, "x", categories=frozenset({Category.MINORS}))
    assert await recorder(db_sessions).record(minors) == Penalty(NOW + 24 * HOUR)


async def test_staff_is_recorded_but_not_cooled(
    db_sessions: async_sessionmaker[AsyncSession],
) -> None:
    minors = event(Action.BLOCK, "x", categories=frozenset({Category.MINORS}))
    assert await recorder(db_sessions, role=Role.DEVELOPER).record(minors) is None
    assert len(await rows(db_sessions)) == 1
    assert await blacklist(db_sessions) == []


@pytest.mark.parametrize(
    ("existing", "kept"),
    [
        (None, True),  # 已經是永久封鎖：不能被冷卻蓋掉
        (NOW + 48 * HOUR, True),  # 現有冷卻比較晚結束：不能縮短
        (NOW + HOUR, False),  # 現有冷卻比較早結束：延長
        (NOW - HOUR, False),  # 已經結束的冷卻
    ],
)
async def test_cooldown_never_shortens_existing_block(
    db_sessions: async_sessionmaker[AsyncSession], existing: datetime | None, kept: bool
) -> None:
    async with db_sessions.begin() as session:
        session.add(
            Blacklist(
                kind="user", target_id=1, reason="人工", until=existing, added_by=9, added_at=NOW
            )
        )
    minors = event(Action.BLOCK, "x", categories=frozenset({Category.MINORS}))
    penalty = await recorder(db_sessions).record(minors)
    [row] = await blacklist(db_sessions)
    if kept:
        assert penalty is None and (row.until, row.reason) == (existing, "人工")
        assert await audits(db_sessions) == []
    else:
        assert penalty == Penalty(NOW + 24 * HOUR) and row.until == NOW + 24 * HOUR
        [audit] = await audits(db_sessions)
        assert audit.old == {"reason": "人工", "until": existing.isoformat()}  # type: ignore[union-attr]


# ── 標成誤判之後（#598）──

MINORS = frozenset({Category.MINORS})


async def clear(
    sessions: async_sessionmaker[AsyncSession], event_id: int, now: datetime = NOW
) -> Cleared | None:
    return await recorder(sessions, now).false_positive(event_id, actor_id=9)


async def test_cleared_input_passes_for_seven_days(
    db_sessions: async_sessionmaker[AsyncSession],
) -> None:
    rec = recorder(db_sessions)
    await rec.record(event(Action.BLOCK, "正常的話", categories=MINORS))
    assert not await rec.cleared(1, "正常的話")  # 還沒審核
    assert await clear(db_sessions, 1) == Cleared("正常的話", lifted=True, blocked=False)
    assert await rec.cleared(1, "正常的話")
    assert not await rec.cleared(1, "正常的話。")  # 改一個字
    assert not await rec.cleared(2, "正常的話")  # 別人
    assert await recorder(db_sessions, NOW + timedelta(days=6)).cleared(1, "正常的話")
    assert not await recorder(db_sessions, NOW + timedelta(days=7)).cleared(1, "正常的話")
    assert await clear(db_sessions, 1) is None  # 已經處理過


async def test_only_fully_reviewed_input_passes(
    db_sessions: async_sessionmaker[AsyncSession],
) -> None:
    """片段只存前 1000 字：後面的內容審核的人看不到，不能放行。回答與生圖提示詞也不放行。"""
    rec = recorder(db_sessions)
    await rec.record(event(Action.BLOCK, "字" * 1000))
    await rec.record(event(Action.BLOCK, "字" * 999))
    await rec.record(event(Action.BLOCK, "回答", target="response", prompt="問"))
    await rec.record(event(Action.BLOCK, "提示詞", target="image_prompt"))
    for event_id in (1, 2, 3, 4):
        await clear(db_sessions, event_id)
    assert not await rec.cleared(1, "字" * 1000)
    assert await rec.cleared(1, "字" * 999)
    assert not await rec.cleared(1, "回答") and not await rec.cleared(1, "提示詞")


async def test_minors_image_is_left_to_people(
    db_sessions: async_sessionmaker[AsyncSession],
) -> None:
    """#691：照樣算一次，但不一次就冷卻；不保存圖片，不用看過就能標成誤判，也不放行。"""
    rec = recorder(db_sessions)
    blocked = event(Action.BLOCK, "a1b2", categories=MINORS, target="image", prompt="看圖")
    assert await rec.record(blocked) is None and await blacklist(db_sessions) == []
    (row,) = await rows(db_sessions)
    assert row.excerpt is not None
    assert unseal(KEY, row.excerpt) == "（圖片）\n\n【一起送出的文字】\n看圖"
    [queued] = (await ModerationRepo(db_sessions, master_key=KEY).events(statuses=None, limit=9))[0]
    assert not await rec.needs_view(queued, 9)
    # 三次照樣冷卻
    assert await rec.record(event(Action.BLOCK, "c3", categories=MINORS, target="image")) is None
    third = event(Action.BLOCK, "d4", categories=MINORS, target="image")
    assert await rec.record(third) == Penalty(NOW + HOUR)
    cleared = await clear(db_sessions, 1)
    assert cleared is not None and cleared.lifted
    assert not await rec.cleared(1, "a1b2")


async def test_image_is_released_only_after_someone_saw_it(
    db_sessions: async_sessionmaker[AsyncSession], tmp_path: Path
) -> None:
    """#691：圖片保存給審核的人看；看過才能標誤判，標了之後刪掉圖片、放行同一張。"""
    images = BlockedImages(tmp_path / "blocked", master_key=KEY, clock=lambda: NOW)
    repo = ModerationRepo(db_sessions, master_key=KEY, images=images)

    def at(now: datetime) -> ViolationRecorder:
        return ViolationRecorder(repo, hash_key=hash_key(KEY), role=user_role, clock=lambda: now)

    rec, png = at(NOW), ("image/png", b"png")
    seen = dataclasses.replace(event(Action.BLOCK, "a1", target="image"), image=png)
    kept_out = dataclasses.replace(
        event(Action.BLOCK, "b2", target="image", categories=MINORS), image=png
    )
    for blocked in (seen, kept_out, dataclasses.replace(seen, content="c3")):
        await rec.record(blocked)
    assert [repo.has_image(n) for n in (1, 2, 3)] == [True, False, True]
    first = await repo.get(1)
    assert first is not None and await rec.needs_view(first, 9)
    view = Change(9, "moderation.view_image", "moderation_event:1", None)
    assert await repo.view_image(1, change=view, now=NOW) == png
    assert not await rec.needs_view(first, 9) and await rec.needs_view(first, 8)

    cleared = await rec.false_positive(1, actor_id=9)
    assert cleared is not None and cleared.released and not repo.has_image(1)
    assert await rec.image_cleared(1, "a1") and not await rec.cleared(1, "a1")
    assert not await rec.image_cleared(2, "a1")  # 別人
    assert not await at(NOW + timedelta(days=7)).image_cleared(1, "a1")
    # 沒有人看過內容的（兒少、圖片已經刪除）：可以標誤判，但不放行
    images.delete(3)
    for event_id, digest in ((2, "b2"), (3, "c3")):
        unseen = await rec.false_positive(event_id, actor_id=9)
        assert unseen is not None and not unseen.released
        assert not await rec.image_cleared(1, digest)


async def test_image_is_deleted_when_handled_or_forgotten(
    db_sessions: async_sessionmaker[AsyncSession], tmp_path: Path
) -> None:
    images = BlockedImages(tmp_path / "blocked", master_key=KEY, clock=lambda: NOW)
    repo = ModerationRepo(db_sessions, master_key=KEY, images=images)
    rec = ViolationRecorder(repo, hash_key=hash_key(KEY), role=user_role, clock=lambda: NOW)
    for n in range(4):
        blocked = event(Action.BLOCK, str(n), target="image")
        await rec.record(dataclasses.replace(blocked, image=("image/png", b"x")))
    change = Change(9, "moderation.resolve", "moderation_event:1", None)
    assert await repo.resolve(1, expected="pending", status="confirmed", change=change, now=NOW)
    assert await repo.warn(2, expected="pending", delivered=True, actor_id=9, now=NOW)
    assert await repo.sanction(3, expected="pending", until=None, reason="x", actor_id=9, now=NOW)
    assert [repo.has_image(n) for n in (1, 2, 3, 4)] == [False, False, False, True]
    await repo.forget_user(1)
    assert not repo.has_image(4)


async def test_link_content_waits_for_review_without_cooldown(
    db_sessions: async_sessionmaker[AsyncSession],
) -> None:
    """#691：網頁不是貼的人寫的，`minors` 也不自動冷卻；照樣進審查佇列，標成誤判後放行。"""
    rec = recorder(db_sessions)
    assert await rec.record(event(Action.BLOCK, "新聞", categories=MINORS, target="link")) is None
    assert await blacklist(db_sessions) == []
    assert await clear(db_sessions, 1) == Cleared("新聞", lifted=False, blocked=False)
    assert await rec.cleared(1, "新聞")


async def test_false_positive_lifts_cooldown_and_audits(
    db_sessions: async_sessionmaker[AsyncSession],
) -> None:
    rec = recorder(db_sessions)
    for content in ("一", "二", "三"):
        await rec.record(event(Action.BLOCK, content))
    later = NOW + timedelta(minutes=30)
    assert await clear(db_sessions, 2, later) == Cleared("二", lifted=True, blocked=False)
    assert await blacklist(db_sessions) == []
    _, resolved, removed = await audits(db_sessions)
    assert (resolved.actor_id, resolved.action) == (9, "moderation.resolve")
    assert (removed.actor_id, removed.action, removed.target) == (9, "blacklist.remove", "user:1")
    assert removed.reason == "審查事件 #2 標成誤判" and removed.new is None
    assert removed.old["until"] == (NOW + HOUR).isoformat()


async def test_false_positive_keeps_cooldown_still_due(
    db_sessions: async_sessionmaker[AsyncSession],
) -> None:
    """扣掉這筆之後，其他違規仍然達到門檻：不解除。"""
    rec = recorder(db_sessions)
    for content in ("一", "二", "三", "四"):
        await rec.record(event(Action.BLOCK, content))
    assert await clear(db_sessions, 1) == Cleared("一", lifted=False, blocked=True)
    assert len(await blacklist(db_sessions)) == 1


@pytest.mark.parametrize("until", [None, NOW + HOUR])
async def test_false_positive_never_lifts_manual_block(
    db_sessions: async_sessionmaker[AsyncSession], until: datetime | None
) -> None:
    await recorder(db_sessions).record(event(Action.BLOCK, "一"))
    async with db_sessions.begin() as session:
        session.add(
            Blacklist(
                kind="user", target_id=1, reason="人工", until=until, added_by=9, added_at=NOW
            )
        )
    assert await clear(db_sessions, 1) == Cleared("一", lifted=False, blocked=True)
    assert len(await blacklist(db_sessions)) == 1


async def test_minors_needs_own_view(db_sessions: async_sessionmaker[AsyncSession]) -> None:
    rec = recorder(db_sessions)
    await rec.record(event(Action.BLOCK, "一", categories=MINORS))
    await rec.record(event(Action.BLOCK, "二"))
    repo = ModerationRepo(db_sessions, master_key=KEY)
    [other, minors] = (await repo.events(statuses=None, limit=9))[0]
    assert await rec.needs_view(minors, 9) and not await rec.needs_view(other, 9)
    await repo.view_excerpt(
        1, change=Change(9, "moderation.view", "moderation_event:1", None), now=NOW
    )
    assert not await rec.needs_view(minors, 9)
    assert await rec.needs_view(minors, 8)  # 別人看過不算
