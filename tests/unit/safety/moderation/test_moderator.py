"""Moderator：備援、fail-closed、normal 等級的判定（02 §4.2、§4.3）。"""

import pytest

from shield_ai.safety.moderation.base import CategoryScore, ModerationUnavailable
from shield_ai.safety.moderation.categories import Action, Category, decide
from shield_ai.safety.moderation.moderator import Moderator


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


async def test_passes_response_through() -> None:
    provider = FakeProvider("a", (CategoryScore(Category.HATE, 1.0),))
    verdict = await Moderator([provider]).check("問題", response="回答")
    assert verdict.action is Action.BLOCK and provider.responses == ["回答"]
