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


# ── fail-open（#132）：只放行「審查服務無法使用」 ──


class Switch:
    """`FailOpenCheck` 的替身：`on` 開著就放行。"""

    def __init__(self, on: bool = True) -> None:
        self.on = on
        self.asked = 0

    async def __call__(self) -> bool:
        self.asked += 1
        return self.on


FAIL_OPEN = "fail_open"


async def test_fail_open_passes_when_all_models_unavailable() -> None:
    moderator = Moderator([FakeProvider("a", None)], fail_open=Switch())
    verdict = await moderator.check("x")
    assert verdict.action is Action.ALLOW and verdict.provider == FAIL_OPEN
    assert verdict.categories == frozenset()
    # 回答也一樣
    assert (await moderator.check("提問", response="回答")).provider == FAIL_OPEN


async def test_fail_open_does_not_cover_missing_models() -> None:
    """沒有設定（或停用了全部）審查模型不是服務無法使用：照樣 fail-closed，也不問狀態。"""
    switch = Switch()
    moderator = Moderator(lambda: [], lambda: [], switch)
    for response in (None, "回答"):
        with pytest.raises(ModerationUnavailable):
            await moderator.check("x", response=response)
    assert (await moderator.check_image("image/png", b"x")).verdict is None
    assert switch.asked == 0


async def test_fail_open_off_or_missing_still_fails_closed() -> None:
    with pytest.raises(ModerationUnavailable):
        await Moderator([FakeProvider("a", None)], fail_open=Switch(on=False)).check("x")
    with pytest.raises(ModerationUnavailable):
        await Moderator([FakeProvider("a", None)]).check("x")


async def test_fail_open_does_not_override_a_block() -> None:
    switch = Switch()
    blocked = FakeProvider("a", (CategoryScore(Category.MINORS, 1.0),))
    verdict = await Moderator([blocked], fail_open=switch).check("x")
    assert verdict.action is Action.BLOCK and verdict.provider == "a"
    # 審查正常運作時根本不會去問狀態
    assert switch.asked == 0


async def test_fail_open_uses_backup_before_passing() -> None:
    backup = FakeProvider("b", (CategoryScore(Category.HATE, 0.9),))
    verdict = await Moderator([FakeProvider("a", None), backup], fail_open=Switch()).check("x")
    assert verdict.action is Action.BLOCK and verdict.provider == "b"


async def test_fail_open_can_be_refused_per_call() -> None:
    # `/設定` 的自訂指令存下來之後每回合都會帶入，fail-open 期間也不放行
    switch = Switch()
    with pytest.raises(ModerationUnavailable):
        await Moderator([FakeProvider("a", None)], fail_open=switch).check(
            "x", allow_fail_open=False
        )
    assert switch.asked == 0


async def test_fail_open_logs_each_pass_without_content() -> None:
    moderator = Moderator([FakeProvider("a", None)], fail_open=Switch())
    with capture_logs() as logs:
        await moderator.check("秘密的使用者輸入")
        await moderator.check("秘密提問", response="秘密回答")
    passed = [e for e in logs if e["event"] == "moderation_fail_open_passed"]
    assert [e["target"] for e in passed] == ["input", "response"]
    assert "秘密" not in str(logs)


async def test_fail_open_passes_image_when_models_unavailable() -> None:
    broken = [FakeImageProvider("a", None)]
    moderator = Moderator([FakeProvider("text", ())], broken, Switch())
    with capture_logs() as logs:
        check = await moderator.check_image("image/png", IMAGE)
    assert check.allowed and check.reason is None
    assert check.verdict is not None and check.verdict.provider == FAIL_OPEN
    assert check.verdict.action is Action.ALLOW
    assert any(e["event"] == "moderation_fail_open_passed" and e["target"] == "image" for e in logs)
    assert "secret-image-bytes" not in str(logs)


async def test_fail_open_image_block_still_blocks() -> None:
    blocked = FakeImageProvider("b", (CategoryScore(Category.SEXUAL, 1.0),))
    switch = Switch()
    check = await Moderator([FakeProvider("text", ())], [blocked], switch).check_image(
        "image/png", IMAGE
    )
    assert not check.allowed and check.reason == IMAGE_BLOCKED and switch.asked == 0


async def test_fail_open_does_not_pass_unconfigured_image_moderation() -> None:
    # 沒有設定圖片審查模型是沒設定，不是服務無法使用：照樣不放行
    switch = Switch()
    check = await Moderator([FakeProvider("text", ())], (), switch).check_image("image/png", IMAGE)
    assert not check.allowed and check.reason == IMAGE_NOT_CONFIGURED and switch.asked == 0


async def test_fail_open_image_off_fails_closed() -> None:
    moderator = Moderator([FakeProvider("t", ())], [FakeImageProvider("a", None)], Switch(False))
    check = await moderator.check_image("image/png", IMAGE)
    assert not check.allowed and check.reason == IMAGE_UNAVAILABLE
