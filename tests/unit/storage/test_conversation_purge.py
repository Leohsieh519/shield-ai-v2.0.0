"""每日清理超過保留期限的對話（09 §4、`/設定` 的保留天數，#135）。"""

from datetime import UTC, datetime, timedelta

from shield_ai.storage.conversations import ConversationRepo, StoredAttachment

NOW = datetime(2026, 12, 12, tzinfo=UTC)


async def talk(repo: ConversationRepo, user_id: int, days_ago: int) -> None:
    await repo.add_turn(
        None,
        user_id=user_id,
        place_id=100 + days_ago,
        guild_id=None,
        question="問",
        answer="答",
        reasoning=None,
        now=NOW - timedelta(days=days_ago),
        attachments=[StoredAttachment(1, "a.txt", "text", 1, "附件")],
    )


async def test_purge_respects_system_limit_and_user_choice(
    conversation_repo: ConversationRepo,
) -> None:
    for days_ago in (1, 10, 40):
        await talk(conversation_repo, 1, days_ago)  # 預設 30 天
        await talk(conversation_repo, 2, days_ago)  # 選 7 天
        await talk(conversation_repo, 3, days_ago)  # 選不保存
    purged = await conversation_repo.purge(NOW, days=30, shorter={2: 7, 3: 0})
    # 1：40 天前的；2：10、40 天前的；3：全部
    assert purged == 1 + 2 + 3
    assert await conversation_repo.active(1, 101) is not None
    assert await conversation_repo.active(1, 110) is not None
    assert await conversation_repo.active(1, 140) is None
    assert await conversation_repo.active(2, 101) is not None
    assert await conversation_repo.active(2, 110) is None
    assert not await conversation_repo.any_for_user(3)
    assert await conversation_repo.purge(NOW, days=30, shorter={}) == 0
