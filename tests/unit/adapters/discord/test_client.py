from pathlib import Path
from typing import Any

from shield_ai.adapters.discord.client import ShieldBot, ping


class FakeResponse:
    def __init__(self) -> None:
        self.sent: list[str] = []

    async def send_message(self, content: str, **_: Any) -> None:
        self.sent.append(content)


class FakeInteraction:
    def __init__(self) -> None:
        self.response = FakeResponse()


async def test_ping_replies_pong() -> None:
    interaction = FakeInteraction()
    await ping.callback(interaction)  # type: ignore[arg-type]
    assert interaction.response.sent == ["pong"]


async def test_bot_memory_settings(tmp_path: Path) -> None:
    bot = ShieldBot(dev_guild_id=None, sync_state_path=tmp_path / "s")
    assert bot.intents.members is False
    assert bot.intents.message_content is False
    assert bot._connection.max_messages == 200
    await bot.close()
