import json
import os
from collections.abc import AsyncIterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest

from shield_ai.adapters.discord.client import ShieldBot
from shield_ai.adapters.discord.model_command import (
    FOLLOW_DEFAULT,
    ModelPicker,
    make_model_command,
    model_options,
    page_text,
)
from shield_ai.providers.base import ChatChunk, ChatRequest
from shield_ai.providers.catalog import Catalog
from shield_ai.providers.router import Router, catalog_source
from shield_ai.storage.catalog import CatalogRepo, NewModel, NewProvider, ProviderRecord

SNAPSHOTS = Path(__file__).parent / "ui" / "snapshots"
USER = 42


class Echo:
    def __init__(self, record: ProviderRecord, key: str) -> None:
        pass

    async def stream(self, request: ChatRequest) -> AsyncIterator[ChatChunk]:
        yield ChatChunk(text_delta=request.model)


@pytest.fixture
async def catalog(catalog_repo: CatalogRepo) -> Catalog:
    await catalog_repo.seed_if_empty(
        [
            NewProvider(
                "deepseek",
                "openai_chat",
                "https://api.deepseek.com",
                "DS",
                (
                    NewModel("flash", "DeepSeek Flash", "chat"),
                    NewModel("pro", "DeepSeek Pro", "chat"),
                ),
            ),
            NewProvider(
                "nim",
                "openai_chat",
                "https://nim",
                "NIM",
                (NewModel("guard", "Guard", "moderation"),),
            ),
        ],
        {"default": [("deepseek", "flash")], "moderation": [("nim", "guard")]},
    )
    c = Catalog(catalog_repo, {"openai_chat": Echo}, environ={"DS": "k", "NIM": "k"})
    await c.reload()
    return c


def ids(c: Catalog) -> dict[str, int]:
    return {m.model_id: m.id for m in c.models()}


class FakeResponse:
    def __init__(self) -> None:
        self.sent: list[tuple[str | None, dict[str, Any]]] = []
        self.edited: list[Any] = []

    async def send_message(self, content: str | None = None, **kwargs: Any) -> None:
        self.sent.append((content, kwargs))

    async def edit_message(self, **kwargs: Any) -> None:
        self.edited.append(kwargs.get("view"))


def interaction(values: list[str] | None = None) -> Any:
    return SimpleNamespace(
        user=SimpleNamespace(id=USER), data={"values": values or []}, response=FakeResponse()
    )


def test_page_text_default(catalog: Catalog) -> None:
    text = page_text(catalog, None, (3, 20))
    assert "目前使用：**DeepSeek Flash**（預設）" in text
    assert "今天已經問了 3 / 20 次" in text


def test_page_text_unlimited(catalog: Catalog) -> None:
    # 每日回合數上限是 0 = 不限制
    text = page_text(catalog, None, (3, 0))
    assert "今天已經問了 3 次（不限次數）" in text and "/ 0" not in text


def test_page_text_chosen(catalog: Catalog) -> None:
    text = page_text(catalog, ids(catalog)["pro"], (0, 20))
    assert "**DeepSeek Pro**（你選的）" in text


async def test_disabled_pref_falls_back(catalog: Catalog) -> None:
    pro = ids(catalog)["pro"]
    await catalog.set_user_pref(USER, pro)
    await catalog.set_model_enabled(pro, False, actor_id=1)
    text = page_text(catalog, pro, (0, 20))
    assert "**DeepSeek Flash**（預設）" in text and "DeepSeek Pro 目前停用" in text
    # Router 也一樣改用 default 角色
    choices = await Router(catalog_source(catalog, preference=catalog.user_pref)).choices(USER)
    assert [c.model_id for c in choices] == ["flash"]


def test_options_only_chat_models(catalog: Catalog) -> None:
    options = model_options(catalog, ids(catalog)["pro"])
    assert [(o.label, o.value, o.default) for o in options] == [
        ("跟隨預設（目前是 DeepSeek Flash）", FOLLOW_DEFAULT, False),
        ("DeepSeek Flash", str(ids(catalog)["flash"]), False),
        ("DeepSeek Pro", str(ids(catalog)["pro"]), True),
    ]
    assert options[1].description == "倍率 ×1"


def test_snapshot(catalog: Catalog) -> None:
    view = ModelPicker(catalog, None, (3, 20))
    actual = json.dumps(view.to_components(), ensure_ascii=False, indent=2) + "\n"  # type: ignore[no-untyped-call]
    path = SNAPSHOTS / "model_picker.json"
    if os.environ.get("UPDATE_SNAPSHOTS"):
        path.write_text(actual, encoding="utf-8", newline="\n")
    assert actual == path.read_text(encoding="utf-8")


async def test_pick_then_router_uses_it(catalog: Catalog) -> None:
    picker = ModelPicker(catalog, None, (0, 20))
    pro = ids(catalog)["pro"]
    i = interaction([str(pro)])
    await picker._picked(i)
    assert await catalog.user_pref(USER) == pro
    assert i.response.edited == [picker]
    router = Router(catalog_source(catalog, preference=catalog.user_pref))
    assert [c.model_id for c in await router.choices(USER)] == ["pro", "flash"]
    # 改回跟隨預設
    await picker._picked(interaction([FOLLOW_DEFAULT]))
    assert await catalog.user_pref(USER) is None


async def test_pick_disabled_model_is_rejected(catalog: Catalog) -> None:
    picker = ModelPicker(catalog, None, (0, 20))
    pro = ids(catalog)["pro"]
    await catalog.set_model_enabled(pro, False, actor_id=1)  # 面板開著的時候被停用
    i = interaction([str(pro)])
    await picker._picked(i)
    assert await catalog.user_pref(USER) is None
    assert i.response.sent[0][1]["ephemeral"] is True


async def test_command_is_ephemeral(catalog: Catalog) -> None:
    async def turns(user_id: int) -> tuple[int, int]:
        return 1, 20

    i = interaction()
    await make_model_command(catalog, turns).callback(i)  # type: ignore[call-arg]
    _, kwargs = i.response.sent[0]
    assert kwargs["ephemeral"] is True and isinstance(kwargs["view"], ModelPicker)


async def test_registered_globally(catalog: Catalog, tmp_path: Path) -> None:
    async def turns(user_id: int) -> tuple[int, int]:
        return 0, 20

    bot = ShieldBot(
        dev_guild_id=None, sync_state_path=tmp_path / "s", model=make_model_command(catalog, turns)
    )
    bot.tree.sync = AsyncMock()  # type: ignore[method-assign]
    await bot.setup_hook()
    assert "model" in {c.name for c in bot.tree.get_commands()}
    await bot.close()
