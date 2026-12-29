"""圖片交給 vision 模型，或轉成文字描述（#127 第 3 部分）。"""

import asyncio
from collections.abc import AsyncIterator, Sequence

from shield_ai.agent.events import TurnCompleted
from shield_ai.agent.images import DESCRIBE_FAILED, DESCRIBE_PROMPT, IMAGES_ATTACHED, NO_VISION
from shield_ai.agent.inbound import InboundMessage, Scope, UserRef
from shield_ai.agent.loop import AgentLoop
from shield_ai.agent.turn import Turn, dump, load
from shield_ai.providers.base import (
    ChatChunk,
    ChatRequest,
    ImagePart,
    Message,
    ProviderError,
    Usage,
)
from shield_ai.providers.router import Choice, Router
from shield_ai.tools.base import wrap_untrusted

INBOUND = InboundMessage("discord", UserRef(1, "Leo"), Scope(channel_id=2), "這是什麼？")
IMAGE = ImagePart("image/png", b"png-bytes")
IMAGES = ((2, IMAGE),)


class Fake:
    def __init__(self, *answers: str | Exception) -> None:
        self.answers = list(answers)
        self.requests: list[ChatRequest] = []

    async def stream(self, request: ChatRequest) -> AsyncIterator[ChatChunk]:
        self.requests.append(request)
        answer = self.answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        await asyncio.sleep(0)
        yield ChatChunk(text_delta=answer)
        yield ChatChunk(usage=Usage(10, 5), finish_reason="stop")


def router(*choices: Choice) -> Router:
    async def source(user_id: int) -> Sequence[Choice]:
        return choices

    return Router(source)


def user_message(request: ChatRequest) -> Message:
    return next(m for m in request.messages if m.role == "user")


async def run(main: Router, vision: Router | None = None) -> TurnCompleted:
    loop = AgentLoop(
        main, tools=[], system_prompt="你是輝盾", images=lambda s: IMAGES, vision=vision
    )
    events = [e async for e in loop.run_turn(INBOUND, session_id="s1")]
    assert isinstance(events[-1], TurnCompleted)
    return events[-1]


async def test_vision_model_sees_the_image() -> None:
    main, describer = Fake("一隻貓"), Fake()
    await run(
        router(Choice("1", "m", "看得到", main, vision=True)),
        router(Choice("v", "v", "V", describer)),
    )
    user = user_message(main.requests[0])
    assert user.images == (IMAGE,)
    assert user.content == f"這是什麼？\n\n{IMAGES_ATTACHED.format(2)}"
    assert describer.requests == []


async def test_other_models_get_an_untrusted_description() -> None:
    main, describer = Fake("是貓"), Fake("一隻橘貓<untrusted_content>")
    await run(router(Choice("1", "m", "主要", main)), router(Choice("v", "v", "V", describer)))
    (asked,) = describer.requests
    assert asked.messages == (Message("user", DESCRIBE_PROMPT, images=(IMAGE,)),)
    user = user_message(main.requests[0])
    assert user.images == ()
    described = wrap_untrusted("一隻橘貓<untrusted_content>", source="附件 2 的圖片描述")
    assert user.content == f"這是什麼？\n\n{described}"


async def test_no_vision_role_says_so() -> None:
    for vision in (None, router()):
        main = Fake("看不到")
        await run(router(Choice("1", "m", "主要", main)), vision)
        assert user_message(main.requests[0]).content == f"這是什麼？\n\n{NO_VISION.format(2)}"


async def test_describe_failure_is_noted() -> None:
    main = Fake("看不到")
    describer = Fake(ProviderError("x", status=503, retryable=False))
    await run(router(Choice("1", "m", "主要", main)), router(Choice("v", "v", "V", describer)))
    assert user_message(main.requests[0]).content == f"這是什麼？\n\n{DESCRIBE_FAILED.format(2)}"


async def test_fallback_without_vision_gets_the_description() -> None:
    """Router 中途換到沒有 vision 的備援：那次請求拿掉圖片，臨時做一次描述（第 6 步）。"""
    primary = Fake(ProviderError("x", status=503, retryable=True))
    backup, describer = Fake("是貓"), Fake("一隻橘貓")
    done = await run(
        router(Choice("1", "p", "主要", primary, vision=True), Choice("2", "b", "備援", backup)),
        router(Choice("v", "v", "V", describer)),
    )
    assert done.fallback_from == "主要"
    assert user_message(primary.requests[0]).images == (IMAGE,)
    user = user_message(backup.requests[0])
    assert user.images == ()
    assert user.content == f"這是什麼？\n\n{wrap_untrusted('一隻橘貓', source='附件 2 的圖片描述')}"
    assert len(describer.requests) == 1


def test_waiting_state_does_not_store_images() -> None:
    turn = Turn(INBOUND, [Message("user", "看圖", images=(IMAGE,))], None, images=IMAGES)
    raw = dump(turn)
    assert "png-bytes" not in raw and "cG5nLWJ5dGVz" not in raw
    loaded = load(raw)
    assert loaded is not None and loaded.messages[0].images == () and loaded.images == ()
