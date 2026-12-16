"""對話記憶：一位使用者在一個地方同時只有一段對話（11 §2.1、D11、01 §5.4）。

- 閒置超過 `idle`（預設 12 小時）或 `/新對話` 之後，下一次提問開始新對話。
- 送進模型的歷史是滑動視窗：最近 `max_turns` 輪，而且總字數（含思考內容）
  不超過 `max_chars`，從最新的往回取，一輪問答不拆開。更舊的仍保存在 DB，
  只是不再送進模型；滾動摘要是 Phase 3。
- 跨回合只保存使用者問題與最終回答：工具結果多半是不可信的外部內容、又大，
  需要時模型會再查一次。
"""

from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from shield_ai.agent.inbound import Scope
from shield_ai.providers.base import Message
from shield_ai.storage.conversations import (
    ActiveConversation,
    ConversationRepo,
    StoredAttachment,
    StoredMessage,
)

MAX_TURNS = 10
MAX_CHARS = 30_000
IDLE = timedelta(hours=12)


def place_id(scope: Scope) -> int:
    """對話所在的「地方」：討論串裡是 thread_id，否則是 channel_id。

    Discord 端的 `/新對話` 也要用這個函式，兩邊才會對到同一段對話。
    """
    return scope.thread_id if scope.thread_id is not None else scope.channel_id


@dataclass(frozen=True, slots=True)
class LoadedConversation:
    user_id: int
    place_id: int
    guild_id: int | None
    conversation_id: int | None
    """None 表示沒有可接續的對話，`save_turn` 時才建立（失敗的回合不會留下空對話）。"""
    history: tuple[Message, ...]

    @property
    def is_new(self) -> bool:
        return self.conversation_id is None


def _window(stored: list[StoredMessage], max_chars: int) -> tuple[Message, ...]:
    """從最新的一輪往回取，超過字數就停。`stored` 由舊到新、user / assistant 交錯。"""
    kept: list[Message] = []
    total = 0
    for i in range(len(stored) - 2, -1, -2):
        question, answer = stored[i], stored[i + 1]
        size = len(question.content) + len(answer.content) + len(answer.reasoning or "")
        if total + size > max_chars:
            break
        total += size
        kept[:0] = [
            Message("user", question.content),
            Message("assistant", answer.content, reasoning=answer.reasoning),
        ]
    return tuple(kept)


class ConversationMemory:
    def __init__(
        self,
        repo: ConversationRepo,
        *,
        max_turns: int = MAX_TURNS,
        max_chars: int = MAX_CHARS,
        idle: timedelta = IDLE,
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        self._repo = repo
        self._max_turns = max_turns
        self._max_chars = max_chars
        self._idle = idle
        self._clock = clock

    async def load(self, user_id: int, scope: Scope) -> LoadedConversation:
        place = place_id(scope)
        now = self._clock()
        active = await self._repo.active(user_id, place)
        if active is not None and now - active.last_active_at > self._idle:
            await self._repo.end_active(user_id, place, now)
            active = None
        if active is None:
            return LoadedConversation(user_id, place, scope.guild_id, None, ())
        stored = await self._repo.recent_messages(active.id, self._max_turns * 2)
        return LoadedConversation(
            user_id, place, scope.guild_id, active.id, _window(stored, self._max_chars)
        )

    async def save_turn(
        self,
        loaded: LoadedConversation,
        question: str,
        answer: str,
        reasoning: str | None,
        attachments: Sequence[StoredAttachment] = (),
    ) -> None:
        """`attachments` 是這輪讀得到文字的附件，和問答在同一個交易寫入（12 §3.1）。"""
        await self._repo.add_turn(
            loaded.conversation_id,
            user_id=loaded.user_id,
            place_id=loaded.place_id,
            guild_id=loaded.guild_id,
            question=question,
            answer=answer,
            reasoning=reasoning,
            now=self._clock(),
            attachments=attachments,
        )

    async def _current(self, user_id: int, scope: Scope) -> ActiveConversation | None:
        """還沒閒置逾時的進行中對話（和 `load` 的判斷一致，但不結束它）。"""
        active = await self._repo.active(user_id, place_id(scope))
        if active is None or self._clock() - active.last_active_at > self._idle:
            return None
        return active

    async def next_attachment_seq(self, user_id: int, scope: Scope) -> int:
        """這回合第一個附件的編號：接續目前對話的附件，新對話從 1 開始。"""
        active = await self._current(user_id, scope)
        return 1 if active is None else await self._repo.next_seq(active.id)

    async def attachment(self, user_id: int, scope: Scope, seq: int) -> StoredAttachment | None:
        """目前對話之前回合保存的附件。"""
        active = await self._current(user_id, scope)
        return None if active is None else await self._repo.attachment(active.id, seq)

    async def last_answer(self, user_id: int, scope: Scope) -> str | None:
        """目前對話最後一則回答；沒有進行中的對話回傳 `None`。"""
        active = await self._current(user_id, scope)
        if active is None:
            return None
        last = await self._repo.recent_messages(active.id, 1)
        return last[0].content if last and last[0].role == "assistant" else None

    async def branch(self, user_id: int, scope: Scope, question: str, answer: str) -> None:
        """從別人的回答卡分支（11 §2.2）：結束目前的對話，新對話以那張卡片的問答開頭。
        附件不複製（是別人上傳的檔案）。

        之後這位使用者在這裡提問就接著這段分支；卡片擁有者的對話不受影響。
        """
        place = place_id(scope)
        now = self._clock()
        await self._repo.end_active(user_id, place, now)
        await self._repo.add_turn(
            None,
            user_id=user_id,
            place_id=place,
            guild_id=scope.guild_id,
            question=question,
            answer=answer,
            reasoning=None,
            now=now,
        )

    async def first_time(self, user_id: int) -> bool:
        """還沒有任何對話紀錄 = 第一次使用（11 §3.1）。回答完就有紀錄，所以引導只出現一次。"""
        return not await self._repo.any_for_user(user_id)

    async def reset(self, user_id: int, scope: Scope) -> None:
        """`/新對話`：結束目前的對話。"""
        await self._repo.end_active(user_id, place_id(scope), self._clock())
