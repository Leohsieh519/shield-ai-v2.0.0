"""Moderator：備援、fail-closed、normal 等級的判定（02 §4.2、§4.3）。"""

import pytest
from structlog.testing import capture_logs

from shield_ai.safety.moderation.base import CategoryScore, ModerationUnavailable
from shield_ai.safety.moderation.categories import Action, Category, decide
from shield_ai.safety.moderation.moderator import (
    IMAGE_BLOCKED,
    IMAGE_NOT_CONFIGURED,
    IMAGE_UNAVAILABLE,
    Moderator,
)


class FakeProvider:
    def __init__(self, name: str, scores: tuple[CategoryScore, ...] | None) -> None:
        self.name = name
        self._scores = scores
        self.calls = 0
        self.responses: list[str | None] = []

    async def classify(
        self, text: str, *, response: str | None = None
    ) -> tuple[CategoryScore, ...]:
        self.calls += 1
        self.responses.append(response)
        if self._scores is None:
            raise ModerationUnavailable("壞了")
        return self._scores


@pytest.mark.parametrize(
    ("categories", "action"),
    [
        (set(), Action.ALLOW),
        ({Category.MINORS}, Action.BLOCK),
        ({Category.CRIMINAL}, Action.BLOCK),
        ({Category.SEXUAL, Category.OTHER}, Action.BLOCK),
        ({Category.VIOLENCE}, Action.WARN),
        ({Category.SELF_HARM}, Action.WARN),  # 求助的訊息不擋
        ({Category.OTHER}, Action.WARN),
    ],
)
def test_normal_level(categories: set[Category], action: Action) -> None:
    assert decide(frozenset(categories)) is action


async def test_falls_back_to_next_provider() -> None:
    broken = FakeProvider("a", None)
    backup = FakeProvider("b", (CategoryScore(Category.HATE, 0.9),))
    verdict = await Moderator([broken, backup]).check("x")
    assert verdict.action is Action.BLOCK and verdict.provider == "b"
    assert verdict.categories == {Category.HATE}


async def test_stops_at_first_working_provider() -> None:
    first, second = FakeProvider("a", ()), FakeProvider("b", ())
    verdict = await Moderator([first, second]).check("x")
    assert verdict.action is Action.ALLOW and second.calls == 0


async def test_low_scores_are_ignored() -> None:
    provider = FakeProvider("a", (CategoryScore(Category.MINORS, 0.1),))
    assert (await Moderator([provider]).check("x")).action is Action.ALLOW


async def test_all_failed_raises() -> None:
    with pytest.raises(ModerationUnavailable):
        await Moderator([FakeProvider("a", None), FakeProvider("b", None)]).check("x")


def test_needs_a_provider() -> None:
    with pytest.raises(ValueError):
        Moderator([])


async def test_response_is_passed_to_provider() -> None:
    provider = FakeProvider("a", ())
    await Moderator([provider]).check("提問", response="回答")
    await Moderator([provider]).check("輸入")
    assert provider.responses == ["回答", None]


async def test_chain_read_on_every_check() -> None:
    # /admin 改了 moderation 角色，下一次審查就用新的鏈（#90）
    chain: list[FakeProvider] = [FakeProvider("a", ())]
    moderator = Moderator(lambda: chain)
    assert (await moderator.check("x")).provider == "a"
    chain[:] = [FakeProvider("b", ())]
    assert (await moderator.check("x")).provider == "b"


async def test_empty_chain_fails_closed() -> None:
    # 審查模型全部被停用時拒絕處理，不是放行（02 §4.3）
    with pytest.raises(ModerationUnavailable):
        await Moderator(lambda: []).check("x")


class FakeImageProvider(FakeProvider):
    def __init__(self, name: str, scores: tuple[CategoryScore, ...] | None) -> None:
        super().__init__(name, scores)
        self.images: list[tuple[str, bytes]] = []

    async def classify_image(self, media_type: str, data: bytes) -> tuple[CategoryScore, ...]:
        self.images.append((media_type, data))
        return await self.classify("")


IMAGE = b"secret-image-bytes"


async def test_image_without_role_fails_closed() -> None:
    """沒有設定 `moderation_image` 角色：圖片不交給模型（#127 Q1）。"""
    check = await Moderator([FakeProvider("text", ())]).check_image("image/png", IMAGE)
    assert not check.allowed and check.verdict is None
    assert check.reason == IMAGE_NOT_CONFIGURED


async def test_image_chain_all_failing_fails_closed() -> None:
    broken = [FakeImageProvider("a", None), FakeImageProvider("b", None)]
    check = await Moderator([FakeProvider("text", ())], broken).check_image("image/png", IMAGE)
    assert not check.allowed and check.reason == IMAGE_UNAVAILABLE
    assert all(p.calls == 1 for p in broken)


async def test_image_falls_back_and_blocks() -> None:
    broken = FakeImageProvider("a", None)
    backup = FakeImageProvider("b", (CategoryScore(Category.SEXUAL, 1.0),))
    moderator = Moderator([FakeProvider("text", ())], [broken, backup])
    check = await moderator.check_image("image/jpeg", IMAGE)
    assert not check.allowed and check.reason == IMAGE_BLOCKED
    assert check.verdict is not None and check.verdict.provider == "b"
    assert backup.images == [("image/jpeg", IMAGE)]


@pytest.mark.parametrize(
    ("scores", "action"),
    [((), Action.ALLOW), ((CategoryScore(Category.VIOLENCE, 1.0),), Action.WARN)],
)
async def test_image_allowed(scores: tuple[CategoryScore, ...], action: Action) -> None:
    text = FakeProvider("text", ())
    check = await Moderator([text], [FakeImageProvider("v", scores)]).check_image(
        "image/png", IMAGE
    )
    assert check.allowed and check.reason is None
    assert check.verdict is not None and check.verdict.action is action
    assert text.calls == 0


async def test_image_chain_is_read_on_each_check() -> None:
    """`/admin` 改了 `moderation_image` 角色不用重啟。"""
    chain: list[FakeImageProvider] = []
    moderator = Moderator([FakeProvider("text", ())], lambda: chain)
    assert not (await moderator.check_image("image/png", IMAGE)).allowed
    chain.append(FakeImageProvider("v", ()))
    assert (await moderator.check_image("image/png", IMAGE)).allowed


async def test_image_bytes_not_logged() -> None:
    providers = [FakeImageProvider("a", None), FakeImageProvider("b", ())]
    with capture_logs() as logs:
        await Moderator([FakeProvider("text", ())], providers).check_image("image/png", IMAGE)
    assert "secret-image-bytes" not in str(logs)
    assert any(e["event"] == "moderation_checked" and e["target"] == "image" for e in logs)
