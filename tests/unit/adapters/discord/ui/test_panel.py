import json
from types import SimpleNamespace
from typing import Any

import discord
import pytest
from discord import ui

from shield_ai.adapters.discord.ui.panel import (
    Page,
    Panel,
    PanelId,
    PanelView,
    Role,
    decode,
    encode,
)


class Demo(PanelView):
    def __init__(self, role: Role) -> None:
        super().__init__(DEMO, role)
        self.render()


def home(view: Demo) -> list[ui.Item[Any]]:
    button = ui.Button[Demo](label="按我", custom_id=view.custom_id("go"))
    return [ui.TextDisplay("首頁"), ui.ActionRow(button)]


def secret(view: Demo) -> list[ui.Item[Any]]:
    return [ui.TextDisplay("只有 Developer 看得到")]


DEMO = Panel[Demo](
    "demo",
    (
        Page("home", "首頁", "🏠", lambda role: True, home),
        Page("secret", "系統", "⚙️", lambda role: role == "developer", secret),
    ),
)


class FakeResponse:
    def __init__(self) -> None:
        self.edited: list[Any] = []

    async def edit_message(self, **kwargs: Any) -> None:
        self.edited.append(kwargs.get("view"))


def pick(value: str) -> Any:
    return SimpleNamespace(data={"values": [value]}, response=FakeResponse())


def components(view: ui.LayoutView) -> str:
    return json.dumps(view.to_components(), ensure_ascii=False)  # type: ignore[no-untyped-call]


def switch_options(view: PanelView) -> list[tuple[str, bool]]:
    (select,) = [i for i in view.walk_children() if isinstance(i, ui.Select)]
    return [(o.value, o.default) for o in select.options]


def test_encode_round_trip() -> None:
    custom_id = encode("admin", "models", "explore")
    assert custom_id == "sa:1:panel:admin:models.explore"
    assert decode(custom_id) == PanelId("admin", "models", "explore")


@pytest.mark.parametrize(
    "raw",
    [
        "sa:1:ask:7f3a9c:q1=opt2",  # 不是面板
        "sa:0:panel:admin:models.explore",  # 舊版格式
        "sa:1:panel:admin:models",  # 沒有動作
        "admin:explore",
    ],
)
def test_decode_rejects(raw: str) -> None:
    assert decode(raw) is None


def test_encode_rejects_bad_fields() -> None:
    with pytest.raises(ValueError):
        encode("admin", "a.b", "go")
    with pytest.raises(ValueError):
        encode("admin", "models", "a:b")
    with pytest.raises(ValueError):
        encode("admin", "models", "x" * 100)


def test_pages_visible_by_role() -> None:
    assert [p.key for p in DEMO.pages_for("developer")] == ["home", "secret"]
    assert [p.key for p in DEMO.pages_for("user")] == ["home"]
    assert DEMO.page("secret", "user") is None
    assert DEMO.page("nope", "developer") is None


def test_menu_lists_only_visible_pages() -> None:
    assert switch_options(Demo("developer")) == [("home", True), ("secret", False)]
    assert switch_options(Demo("user")) == [("home", True)]


def test_view_is_components_v2_with_timeout() -> None:
    view = Demo("developer")
    assert view.timeout == 14 * 60  # interaction 15 分鐘後就不能編輯
    text = components(view)
    assert "sa:1:panel:demo:home.go" in text and "sa:1:panel:demo:home.page" in text


async def test_switch_page() -> None:
    view = Demo("developer")
    interaction = pick("secret")
    await view._switch(interaction)
    assert interaction.response.edited == [view]
    assert view.page.key == "secret"
    assert "只有 Developer 看得到" in components(view)
    assert switch_options(view) == [("home", False), ("secret", True)]
    assert "sa:1:panel:demo:secret.page" in components(view)


async def test_switch_to_hidden_page_stays() -> None:
    # 選單不會列出看不到的頁；就算收到偽造的值也不切過去
    view = Demo("user")
    await view._switch(pick("secret"))
    assert view.page.key == "home"
    assert "只有 Developer 看得到" not in components(view)


async def test_refresh_edits_original_response() -> None:
    view = Demo("developer")
    edits: list[Any] = []

    async def edit_original_response(**kwargs: Any) -> None:
        edits.append(kwargs["view"])

    await view.refresh()  # 還沒有 origin：不做事
    view.origin = SimpleNamespace(edit_original_response=edit_original_response)  # type: ignore[assignment]
    await view.refresh()
    assert edits == [view]
    assert isinstance(view.children[0], discord.ui.Container)
