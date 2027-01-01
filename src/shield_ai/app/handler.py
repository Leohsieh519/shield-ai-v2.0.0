"""前綴指令與私訊的處理（接到 `ShieldBot` 的 `on_inbound`）。

- `&問` / 私訊 / `/問` → Agent → 回答卡。卡片回覆 `anchor`：前綴指令是使用者的訊息（並提及，#113），
  `/問` 是它的確認訊息；
  bot 不能自己發訊息的地方，卡片寫在 interaction 回覆上（`sink`），約 13 分鐘後轉私訊（D6）。
- `&新對話` → 結束這位使用者在這個地方的對話。
- `&無痕` → 開關無痕模式（`/無痕` 共用同一個 `Incognito`）。
- `&記憶`、`&設定`、`&任務` → 回一顆「🔒 開啟（只有你看得到）」，按下去開 `/記憶`、`/設定`、
  `/任務` 面板（07 §10）。
- 回覆別人的回答卡、或按卡片上的「💬 接著問」→ 先從那張卡片分支（`fork`），再照常回答（11 §2.2）。
- 回答卡的「⏹ 停止」→ `RunningAnswers.stop` → `Agent.cancel`。
- 提問區塊的回答 → `PendingQuestions.answer` → `Agent.resume`，在同一張卡片上繼續。
- 卡片送出後記下位置（`track_card`）；bot 重啟後 `app/tasks.py` 把它改成暫停（#255）。
- 前綴指令、私訊、`/問` 都先經過 `GuardedInbound` 的存取控制（#130）。
- 回合結束時，這回合記住的記憶顯示成「🧠 已記住 ・ [復原]」（`TurnWrites`，10 §4.1）。
- 回答完成後在背景自動擷取記憶（`AutoLearner`），下一次在同一個地方回答時
  顯示「🧠 我記住了 ・ [不要記]」（10 §4.2）。
"""

import asyncio
import uuid
from collections import OrderedDict
from collections.abc import AsyncGenerator, AsyncIterator, Awaitable, Callable, Iterator, Sequence
from contextlib import aclosing, contextmanager
from dataclasses import replace
from typing import Any, cast

import discord
import structlog
from discord import ui

from shield_ai.adapters.discord.ask import Waiting
from shield_ai.adapters.discord.assistants import open_prompt as assistants_prompt
from shield_ai.adapters.discord.branch import (
    BRANCH_RUNNING,
    CardBranch,
    follow_custom_id,
    is_latest,
    with_card,
)
from shield_ai.adapters.discord.commands import (
    NEW_CHAT_REPLY,
    InboundHandler,
    NewChatHandler,
    incognito_reply,
)
from shield_ai.adapters.discord.help import help_prompt
from shield_ai.adapters.discord.inbound import PrefixLookup, default_prefixes, scope_of
from shield_ai.adapters.discord.interaction_sink import InteractionSink, notice, with_files
from shield_ai.adapters.discord.interactions import stop_custom_id
from shield_ai.adapters.discord.memory import open_prompt, undo_custom_id
from shield_ai.adapters.discord.prefix import (
    ASK,
    ASSISTANTS,
    HELP,
    INCOGNITO,
    MEMORY,
    NEW_CHAT,
    SETTINGS,
    SKILLS,
    TASKS,
)
from shield_ai.adapters.discord.quote import Quote, with_quote
from shield_ai.adapters.discord.renderer import AnswerRenderer, MessageSink
from shield_ai.adapters.discord.settings import open_prompt as settings_prompt
from shield_ai.adapters.discord.skills import (
    FORM_ONLY_SLASH,
    RUN_USAGE,
    parse_run,
    skills_text,
    wants_form,
)
from shield_ai.adapters.discord.tasks_panel import open_prompt as tasks_prompt
from shield_ai.adapters.discord.ui.cards.answer import AnswerState
from shield_ai.adapters.discord.ui.cards.question import Answer, summarize
from shield_ai.agent.events import AgentEvent, Question, TurnCompleted, TurnFailed
from shield_ai.agent.inbound import AttachmentRef, InboundMessage, MessageRef, Scope
from shield_ai.agent.protocol import Agent
from shield_ai.agent.turn import assistant_of, load
from shield_ai.app.notify import Notifier
from shield_ai.assistants import UserAssistants
from shield_ai.control.access import AccessGate
from shield_ai.inputs.attachments import Inputs
from shield_ai.inputs.links import find_links
from shield_ai.memory.extract import AutoLearner
from shield_ai.memory.incognito import Incognito
from shield_ai.memory.session import place_id
from shield_ai.memory.writes import TurnWrites
from shield_ai.skills import Skill
from shield_ai.storage.sessions import SessionRepo

log = structlog.get_logger(__name__)

ChannelLookup = Callable[[int], discord.abc.Messageable]
FirstTime = Callable[[int], Awaitable[bool]]
"""使用者 id → 是不是第一次使用（還沒有任何對話紀錄）。"""
ForkHandler = Callable[[int, Scope, str, str], Awaitable[None]]
"""`(user_id, scope, 問題, 答案)` → 從回答卡分支出新對話（`ConversationMemory.branch`）。"""

REPLY_PING = discord.AllowedMentions(everyone=False, users=False, roles=False, replied_user=True)
"""回覆時只提及被回覆的人，模型回答裡的 @everyone、@使用者照樣不會通知。

其他三項一定要明確寫 False：`AllowedMentions` 的預設值都是 True，會蓋過 bot 全域的 `none()`。
"""


def _reference(reply_to: MessageRef) -> discord.MessageReference:
    # 使用者在卡片發出前刪掉原訊息時，照樣發卡片，只是不回覆
    return discord.MessageReference(
        message_id=reply_to.message_id, channel_id=reply_to.channel_id, fail_if_not_exists=False
    )


REFUSAL_S = 60
"""伺服器裡不能使用的提醒留多久（秒）；裡面有申請方式，要留時間點連結。"""


class ChannelSink:
    """`AnswerRenderer` 的 `MessageSink`：在頻道發卡片、之後原地編輯。"""

    def __init__(
        self, channel: discord.abc.Messageable, reply_to: MessageRef | None = None
    ) -> None:
        self._channel = channel
        self._reply_to = reply_to

    async def send(
        self, view: ui.LayoutView, *, files: Sequence[discord.File] = (), after: Any = None
    ) -> Any:
        # 長答案拆成多則時，只有第一則回覆使用者（會通知）；之後每一則回覆上一則，不再通知（#608）
        reply_to, self._reply_to = self._reply_to, None
        if after is not None:
            return await self._channel.send(
                view=view,
                reference=after.to_reference(fail_if_not_exists=False),
                allowed_mentions=discord.AllowedMentions.none(),
                **with_files(files),
            )
        if reply_to is None:
            return await self._channel.send(view=view, **with_files(files))
        return await self._channel.send(
            view=view,
            reference=_reference(reply_to),
            allowed_mentions=REPLY_PING,
            **with_files(files),
        )

    async def edit(
        self, handle: Any, view: ui.LayoutView, *, files: Sequence[discord.File] = ()
    ) -> None:
        await handle.edit(view=view, **with_files(files, editing=True))


async def run_card(
    agent: Agent, session_id: str, renderer: AnswerRenderer, events: AsyncIterator[AgentEvent]
) -> AnswerState:
    """把事件畫到卡片上。卡片寫在 interaction 回覆上時，到時間轉私訊（D6）。"""
    sink = renderer.sink
    if not isinstance(sink, InteractionSink):
        return await renderer.run(events)

    async def stop() -> None:
        # 私訊傳不出去：卡片已經改成提示，不要讓 Agent 在背景繼續花錢
        await agent.cancel(session_id)

    async def hand_off_later() -> None:
        delay = (sink.deadline - discord.utils.utcnow()).total_seconds()
        await asyncio.sleep(max(0.0, delay))
        async with renderer.locked():
            await sink.hand_off()

    sink.on_stopped = stop

    timer = asyncio.create_task(hand_off_later())
    try:
        return await renderer.run(events)
    finally:
        timer.cancel()


async def note_memories(
    events: AsyncIterator[AgentEvent],
    renderer: AnswerRenderer,
    writes: TurnWrites | None,
    session_id: str,
    owner_id: int,
) -> AsyncIterator[AgentEvent]:
    """回合結束前把這回合記住的記憶放上卡片（「🧠 已記住 ・ [復原]」）。"""
    # Agent 回傳的是 async generator；提早結束時要立刻關掉它（同 `AnswerRenderer.run`）
    async with aclosing(cast(AsyncGenerator[AgentEvent, None], events)) as stream:
        async for event in stream:
            ended = isinstance(event, TurnCompleted | TurnFailed)
            if ended and writes is not None and (remembered := writes.take(session_id)):
                renderer.state.remembered = len(remembered)
                renderer.state.undo_id = undo_custom_id(owner_id, remembered)
            yield event


async def track_card(
    events: AsyncIterator[AgentEvent],
    renderer: AnswerRenderer,
    sessions: SessionRepo | None,
    session_id: str,
) -> AsyncIterator[AgentEvent]:
    """記下卡片的位置（#255）：bot 重啟後要把這張卡片改成暫停。

    收到 Agent 第一個事件時才記：那時執行中的紀錄已經存進 DB。寫在 interaction 回覆上的
    卡片 15 分鐘後就改不了，不記（那種卡片重啟後不能繼續，等過期）。
    """
    async with aclosing(cast(AsyncGenerator[AgentEvent, None], events)) as stream:
        recorded = False
        async for event in stream:
            card = renderer.card
            if not recorded and sessions is not None and isinstance(renderer.sink, ChannelSink):
                recorded = True
                if card is not None:
                    try:
                        await sessions.set_card(session_id, card.channel.id, card.id)
                    except Exception as exc:
                        # 記不下來只是重啟後不能繼續，不影響這次回答
                        log.warning("card_track_failed", error=type(exc).__name__)
            yield event


MAX_HALTED = 16
"""最多記得幾個停下來的回合，超過丟最舊的。"""
CARRIED = ("files", "incognito", "unprocessed", "learned", "forget_id", "welcome_owner")
"""回答完成時才顯示、接著做的時候要還給新卡片的 `AnswerState` 欄位。"""

Learn = Callable[[str], None]
"""`(回答)` → 在背景從這一輪問答擷取記憶（`AutoLearner.schedule`）。"""


class RunningAnswers:
    """這個行程裡進行中的回答（停止按鈕用）。bot 重啟後的卡片由 `app/tasks.py` 改成暫停。

    也記得停下來等人（提問、核准、暫停）的回合要在完成時才顯示的東西（`CARRIED`）：
    已經產生的檔案（#357）、無痕標示、沒處理的附件、自動記住的事…（#557），
    接著做的時候要還給新的 renderer；還有回答完成後的自動擷取（#561）。
    只在記憶體，bot 重啟後就沒有了。
    """

    def __init__(self, agent: Agent) -> None:
        self._agent = agent
        self._sessions: dict[str, asyncio.Event] = {}
        self._halted: OrderedDict[str, dict[str, Any]] = OrderedDict()
        self._learn: OrderedDict[str, Learn] = OrderedDict()

    async def stop(self, session_id: str) -> bool:
        """停止按鈕：回答已經結束時回傳 False。"""
        if session_id not in self._sessions:
            return False
        await self._agent.cancel(session_id)
        return True

    def active(self, session_id: str) -> bool:
        """這張卡片是不是正在畫（回答中，或剛開始接著做、還在審查補充指示）。"""
        return session_id in self._sessions

    async def finished(self, session_id: str) -> None:
        """等這次回答的卡片畫完（例如補充指示要等暫停生效、卡片停下來才接著做）。"""
        if (done := self._sessions.get(session_id)) is not None:
            await done.wait()

    def keep(self, session_id: str, state: AnswerState) -> None:
        self._halted[session_id] = {name: getattr(state, name) for name in CARRIED}
        while len(self._halted) > MAX_HALTED:
            self._halted.popitem(last=False)

    def restore(self, session_id: str, state: AnswerState) -> None:
        for name, value in self._halted.pop(session_id, {}).items():
            setattr(state, name, value)

    def keep_learn(self, session_id: str, learn: Learn) -> None:
        self._learn[session_id] = learn
        while len(self._learn) > MAX_HALTED:
            self._learn.popitem(last=False)

    def take_learn(self, session_id: str) -> Learn | None:
        return self._learn.pop(session_id, None)

    @contextmanager
    def track(self, session_id: str) -> Iterator[None]:
        done = self._sessions[session_id] = asyncio.Event()
        try:
            yield
        finally:
            del self._sessions[session_id]
            done.set()


async def finish_turn(
    session_id: str,
    owner_id: int,
    renderer: AnswerRenderer,
    running: RunningAnswers,
    *,
    place: int,
    inputs: Inputs | None,
    writes: TurnWrites | None,
    notifier: Notifier | None,
    learn: Learn | None = None,
) -> None:
    """卡片停下來之後的收尾；新的回合和接著做的回合（回答、核准、繼續）都要呼叫。

    `learn` 只有新的回合要給；接著做的回合用停下來時記住的那一個。
    """
    state = renderer.state
    learn = learn or running.take_learn(session_id)
    if state.waiting or state.paused:
        running.keep(session_id, state)
        if learn is not None:
            running.keep_learn(session_id, learn)
        return
    # 這回合已經明確記住了就不再擷取，避免同一件事記兩次。要在下面清掉
    # 「讀過外部內容」的標記之前
    if learn is not None and state.done and not state.remembered:
        learn(state.text)
    if inputs is not None:
        inputs.drop(session_id)
    if writes is not None:
        writes.end(session_id)
    if notifier is not None and state.done and state.plan:
        await notifier.task_done(owner_id, place, renderer.card)


def make_inbound_handler(
    agent: Agent,
    reset: NewChatHandler,
    channel: ChannelLookup,
    running: RunningAnswers,
    inputs: Inputs | None = None,
    *,
    incognito: Incognito | None = None,
    fork: ForkHandler | None = None,
    keeps: Callable[[int, int | None], Awaitable[bool]] | None = None,
    last_answer: Callable[[int, Scope], Awaitable[str | None]] | None = None,
    writes: TurnWrites | None = None,
    learner: AutoLearner | None = None,
    first_time: FirstTime | None = None,
    prefixes: PrefixLookup = default_prefixes,
    notifier: Notifier | None = None,
    sessions: SessionRepo | None = None,
    skills: Sequence[Skill] = (),
    assistants: UserAssistants | None = None,
) -> InboundHandler:
    """`channel(id)` 回傳可以發訊息的頻道；正式環境用 `bot.get_partial_messageable`。

    `reset` 是 `ConversationMemory.reset`，和 Slash `/新對話` 共用；
    `running` 的 `stop` 接到 bot 的停止按鈕。
    `inputs` 有值時，先下載附件與連結、在內容後面接上附件清單再交給 Agent（12 §2），
    沒處理的附件列在回答卡頁尾。
    `fork` 是 `ConversationMemory.branch`，
    None 時（沒有對話記憶）不分支。
    `keeps(user_id, guild_id)`：這位使用者有沒有保存對話；「不保存」時不分支。
    `last_answer` 是 `ConversationMemory.last_answer`：回覆自己的卡片時判斷是不是最後一則回答。
    `writes` 記錄每個回合記住的記憶與讀過的外部內容（`remember` 共用同一個）。
    `learner` 有值時，回答完成後在背景自動擷取記憶。
    `first_time` 是 `ConversationMemory.first_time`：第一次使用時回答卡附上引導區塊（11 §3.1）。
    `notifier` 有值時遵守 `/設定` 的通知設定：長任務完成時 @ 或私訊、不允許私訊時不轉私訊。
    `prefixes` 是伺服器可用的前綴（`&說明` 顯示用，D10）。
    `sessions` 有值時記下卡片位置，bot 重啟後把卡片改成暫停（#255）。
    `skills` 是 `&技能` 列出的可用 Skill（#280）。
    `assistants` 決定這次用哪個自訂助理（#724）；None 時不支援。
    """

    async def notify(
        inbound: InboundMessage, anchor: int | None, text: str | None, view: Any = None
    ) -> None:
        # 前綴指令沒辦法回 ephemeral，回覆原訊息標出是誰的
        place = place_id(inbound.scope)
        extra = {} if view is None else {"view": view}
        if anchor is None:
            await channel(place).send(text, **extra)
        else:
            await channel(place).send(
                text,
                reference=_reference(MessageRef(place, anchor)),
                allowed_mentions=REPLY_PING,
                **extra,
            )

    async def handle(
        inbound: InboundMessage,
        *,
        anchor: int | None = None,
        sink: MessageSink | None = None,
        branch: CardBranch | None = None,
        quote: Quote | None = None,
    ) -> None:
        if inbound.command == NEW_CHAT:
            # 不送進模型、不計用量
            await reset(inbound.user.id, inbound.scope)
            await notify(inbound, anchor, NEW_CHAT_REPLY)
            return
        if inbound.command == INCOGNITO and incognito is not None:
            await notify(inbound, anchor, incognito_reply(incognito.toggle(inbound.user.id)))
            return
        if inbound.command == MEMORY:
            await notify(inbound, anchor, None, open_prompt())
            return
        if inbound.command == SETTINGS:
            await notify(inbound, anchor, None, settings_prompt())
            return
        if inbound.command == TASKS:
            await notify(inbound, anchor, None, tasks_prompt())
            return
        if inbound.command == ASSISTANTS:
            await notify(inbound, anchor, None, assistants_prompt())
            return
        if inbound.command == SKILLS:
            if wants_form(inbound.text):
                await notify(inbound, anchor, FORM_ONLY_SLASH)
                return
            run = parse_run(inbound.text)
            if run is None:
                await notify(inbound, anchor, skills_text(skills))
                return
            name, content = run
            if not name or not content:
                await notify(inbound, anchor, RUN_USAGE)
                return
            # `&技能 執行`：和 `&問` 相同，只是這回合先載入指定的 Skill（#280）
            inbound = replace(inbound, command=ASK, text=content, skill=name)
        if inbound.command == HELP:
            await notify(inbound, anchor, None, help_prompt(await prefixes(inbound.scope.guild_id)))
            return
        if inbound.command != ASK:
            # 其他指令還沒實作：不要當成空白問題送進 Agent 花 token。
            return
        if assistants is not None and not (branch is not None and branch.running):
            # 要在讀寫對話、附件編號之前決定：每個助理各有自己的對話
            mine = branch is not None and branch.owner_id == inbound.user.id
            picked = await assistants.pick(
                inbound, own_card=mine, card=branch.assistant if branch is not None else None
            )
            if isinstance(picked, str):
                if sink is not None:
                    await sink.send(notice(picked))
                else:
                    await notify(inbound, anchor, picked)
                return
            inbound = picked
        hidden = incognito is not None and inbound.user.id in incognito
        # 分支會先寫對話紀錄，所以在那之前判斷；無痕期間不寫紀錄，延到第一次非無痕的回答
        welcome = first_time is not None and not hidden and await first_time(inbound.user.id)
        # 使用者自己打的字：自動記憶只從這裡擷取，不含之後接上的舊卡片（#231）、
        # 引用的訊息、附件內容（#221）
        own_text = link_text = inbound.text
        others_card = False
        if branch is not None:
            if branch.running:
                await notify(inbound, anchor, BRANCH_RUNNING)
                return
            mine = branch.owner_id == inbound.user.id
            saved = not hidden and (
                keeps is None or await keeps(inbound.user.id, inbound.scope.guild_id)
            )
            if not saved:
                # 這回合不讀也不寫對話紀錄：不分支，自己最新的那張也不在上下文裡，一律帶入（#547）
                inbound, link_text = with_card(inbound, branch), f"{own_text}\n{branch.question}"
                others_card = not mine
            elif not mine:
                # 別人的卡片：只帶卡片上公開的問答分支（10 §6.1）；自己的：接著自己目前的對話
                if fork is not None:
                    await fork(inbound.user.id, inbound.scope, branch.question, branch.answer)
            elif last_answer is not None and not is_latest(
                branch, await last_answer(inbound.user.id, inbound.scope)
            ):
                # 自己較舊的卡片：帶入那張卡的問答，模型才知道在問哪一則（#227）
                inbound, link_text = with_card(inbound, branch), f"{own_text}\n{branch.question}"
        session_id = uuid.uuid4().hex
        if writes is not None:
            writes.begin(session_id)
            if others_card:
                writes.mark_external(session_id)  # 和引用別人的訊息一樣（#162）
        if quote is not None and quote.notice is None:
            # 引用不分支，接在自己目前的對話裡（11 §2.3）；別人寫的內容是外部內容，
            # 這回合 `remember` 不執行，自動記憶只看使用者自己打的字（#162、#221）
            inbound, link_text = with_quote(inbound, quote), f"{own_text}\n{quote.text}"
            if writes is not None:
                writes.mark_external(session_id)
        if inputs is not None:
            linked = bool(find_links(link_text))
            inbound = await inputs.prepare(
                session_id, inbound, incognito=hidden, link_text=link_text
            )
            if linked and writes is not None:
                # 附件清單裡有第三方控制的文字（例如雲端檔名），沒有不可信標記：
                # 有連結的回合一律當成讀過外部內容，不悄悄寫入記憶（#162）
                writes.mark_external(session_id)
        place = place_id(inbound.scope)
        reply_to = MessageRef(place, anchor) if anchor is not None else None
        renderer = AnswerRenderer(
            sink or ChannelSink(channel(place), reply_to),
            stop_id=stop_custom_id(session_id, inbound.user.id),
            follow_id=follow_custom_id(session_id, inbound.user.id, inbound.scope.assistant),
            asker=(session_id, inbound.user.id),
            assistant=inbound.persona.title if inbound.persona is not None else None,
        )
        renderer.state.incognito = hidden
        if welcome:
            renderer.state.welcome_owner = inbound.user.id
        if inputs is not None:
            renderer.state.unprocessed = inputs.unprocessed(session_id)
        if quote is not None and quote.notice is not None:
            renderer.state.unprocessed = (quote.notice, *renderer.state.unprocessed)
        if learner is not None and (learned := learner.take(inbound.user.id, inbound.scope)):
            renderer.state.learned = len(learned)
            renderer.state.forget_id = undo_custom_id(inbound.user.id, learned)
        if notifier is not None and isinstance(renderer.sink, InteractionSink):
            renderer.sink.allow_dm = await notifier.allows_dm(inbound.user.id)
        if sessions is not None and isinstance(renderer.sink, ChannelSink):
            # 任務卡的暫停 / 補充指示：卡片要能在之後原地編輯（#259）
            renderer.state.task_id = session_id
        events = track_card(
            agent.run_turn(inbound, session_id=session_id), renderer, sessions, session_id
        )
        with running.track(session_id):
            state = await run_card(
                agent,
                session_id,
                renderer,
                note_memories(events, renderer, writes, session_id, inbound.user.id),
            )
        if state.deleted:
            # 使用者刪掉了卡片：不要讓 Agent 在背景繼續花錢。
            await agent.cancel(session_id)

        def learn(answer: str) -> None:
            if learner is not None and not hidden:
                learner.schedule(session_id, inbound.user.id, inbound.scope, own_text, answer)

        await finish_turn(
            session_id,
            inbound.user.id,
            renderer,
            running,
            place=place,
            inputs=inputs,
            writes=writes,
            notifier=notifier,
            learn=learn,
        )

    return handle


class GuardedInbound:
    """存取控制（#130）：黑名單、內測模式、緊急停止 / 維護模式擋下時，回覆原因、不呼叫模型。

    `/問`、右鍵選單等 interaction 先問 `refusal`，只回給本人看（#645）。一般訊息的回覆一定是公開的，
    所以在伺服器裡 `REFUSAL_S` 秒後刪掉。
    """

    def __init__(self, access: AccessGate, handle: InboundHandler, channel: ChannelLookup) -> None:
        self._access = access
        self._handle = handle
        self._channel = channel

    async def refusal(self, inbound: InboundMessage) -> str | None:
        scope = inbound.scope
        decision = await self._access.check(inbound.user.id, scope.guild_id, scope.channel_id)
        if decision.allowed:
            return None
        assert decision.reason is not None  # 不允許時一定有原因（Decision）
        return decision.reason

    async def __call__(
        self,
        inbound: InboundMessage,
        *,
        anchor: int | None = None,
        sink: MessageSink | None = None,
        branch: CardBranch | None = None,
        quote: Quote | None = None,
    ) -> None:
        reason = await self.refusal(inbound)
        if reason is None:
            await self._handle(inbound, anchor=anchor, sink=sink, branch=branch, quote=quote)
            return
        if sink is not None:
            await sink.send(notice(reason))
            return
        place = place_id(inbound.scope)
        reply_to = MessageRef(place, anchor) if anchor is not None else None
        here = ChannelSink(self._channel(place), reply_to)
        if inbound.scope.guild_id is None:
            await here.send(notice(reason))
            return
        sent = await here.send(notice(f"{reason}\n-# 這則訊息會在 {REFUSAL_S} 秒後自動刪除。"))
        await sent.delete(delay=REFUSAL_S)


class ButtonAccess:
    """卡片上會讓 Agent 接著做的按鈕（回答、核准、繼續）也要過存取控制，和新的訊息一樣（#360）。"""

    def __init__(self, access: AccessGate) -> None:
        self._access = access

    async def refusal(self, interaction: discord.Interaction, owner_id: int) -> str | None:
        """不能接著做的原因。按的人與提問的人都要能使用（核准的人不一定是提問的人）。"""
        channel = interaction.channel
        assert channel is not None  # 按鈕一定在某個頻道或私訊的訊息上
        scope = scope_of(channel, interaction.guild_id)
        for user_id in dict.fromkeys((interaction.user.id, owner_id)):
            decision = await self._access.check(user_id, scope.guild_id, scope.channel_id)
            if not decision.allowed:
                return decision.reason
        return None


class PendingQuestions:
    """提問區塊的 `AskHandler`：題目從 DB 的等待狀態讀，回答後在同一張卡片上繼續（07 §6）。"""

    def __init__(
        self,
        agent: Agent,
        sessions: SessionRepo,
        running: RunningAnswers,
        writes: TurnWrites | None = None,
        notifier: Notifier | None = None,
        inputs: Inputs | None = None,
        access: ButtonAccess | None = None,
    ) -> None:
        self._access = access
        self._agent = agent
        self._sessions = sessions
        self._running = running
        self._writes = writes
        self._notifier = notifier
        self._inputs = inputs
        self._answering: set[str] = set()

    async def waiting(self, session_id: str) -> Waiting | None:
        waiting = await self._sessions.peek_waiting(session_id)
        turn = load(waiting.state) if waiting is not None else None
        if waiting is None or turn is None:
            return None
        return Waiting(waiting.user_id, turn.questions)

    async def refusal(self, interaction: discord.Interaction, owner_id: int) -> str | None:
        return None if self._access is None else await self._access.refusal(interaction, owner_id)

    async def answer(
        self,
        session_id: str,
        owner_id: int,
        questions: tuple[Question, ...],
        answers: dict[str, Answer],
        message: discord.Message | None,
        sink: MessageSink | None = None,
        files: tuple[AttachmentRef, ...] = (),
    ) -> bool:
        # 連點兩下、或「送出」和「用推薦值」同時按：只處理第一次
        if session_id in self._answering or message is None:
            return False
        # 檢查和加入之間不能有 await，否則幾乎同時的兩次點擊會都通過
        self._answering.add(session_id)
        try:
            # 已經回答完才送到的答案（例如另一個裝置先按了）：不要把寫好的回答蓋成錯誤
            waiting = await self._sessions.peek_waiting(session_id)
            turn = load(waiting.state) if waiting is not None else None
            if turn is None:
                return False
            answered = summarize(questions, answers)  # 卡片上寫「上傳了 N 個檔案」，不放清單
            unprocessed: tuple[str, ...] = ()
            if files and self._inputs is not None:
                # `file` 題型：和一般附件一樣下載、審查圖片（#265），附件清單當成那一題的答案
                upload = replace(turn.inbound, text="", attachments=files)
                prepared = await self._inputs.prepare(session_id, upload)
                answers = {
                    **answers,
                    **{q.id: prepared.text for q in questions if q.kind == "file"},
                }
                unprocessed = self._inputs.unprocessed(session_id)
            title, assistant = assistant_of(turn)
            renderer = AnswerRenderer(
                sink or ChannelSink(message.channel),
                stop_id=stop_custom_id(session_id, owner_id),
                follow_id=follow_custom_id(session_id, owner_id, assistant),
                assistant=title,
                asker=(session_id, owner_id),
                handles=[message],
                answered=answered,
            )
            if self._notifier is not None and isinstance(renderer.sink, InteractionSink):
                renderer.sink.allow_dm = await self._notifier.allows_dm(owner_id)
            if isinstance(renderer.sink, ChannelSink):
                renderer.state.task_id = session_id
            renderer.state.plan = turn.plan
            self._running.restore(session_id, renderer.state)
            # `unprocessed` 也包含提問之前就有的附件，不要列兩次
            shown = (*renderer.state.unprocessed, *unprocessed)
            renderer.state.unprocessed = tuple(dict.fromkeys(shown))
            resumed = track_card(
                self._agent.resume(session_id, answers), renderer, self._sessions, session_id
            )
            events = note_memories(resumed, renderer, self._writes, session_id, owner_id)
            with self._running.track(session_id):
                state = await run_card(self._agent, session_id, renderer, events)
            if state.deleted:
                await self._agent.cancel(session_id)
            await finish_turn(
                session_id,
                owner_id,
                renderer,
                self._running,
                place=message.channel.id,
                inputs=self._inputs,
                writes=self._writes,
                notifier=self._notifier,
            )
        finally:
            self._answering.discard(session_id)
        return True
