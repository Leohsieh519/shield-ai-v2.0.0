"""Utility functions for the bot."""

import os
import json
import logging
import aiohttp
import discord
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)


def load_config() -> dict:
    """Load settings.yaml."""
    import yaml
    config_path = Path(__file__).parent.parent / "config" / "settings.yaml"
    with open(config_path, encoding="utf-8") as f:
        return yaml.safe_load(f)


async def download_image(url: str) -> bytes:
    """Download image from URL."""
    try:
        async with aiohttp.ClientSession() as session:
            async with session.get(url) as resp:
                return await resp.read()
    except Exception as e:
        logger.error(f"Failed to download image from {url}: {e}")
        raise


def format_dev_alert(dev_id: str, user_id: str, username: str, message_content: str) -> dict[str, Any]:
    """Prepare data for developer alert embed."""
    return {
        "dev_id": dev_id,
        "user_id": user_id,
        "username": username,
        "message_content": message_content,
    }


def get_embed_color(violation: bool = False) -> discord.Color:
    """Get embed color based on status."""
    return discord.Color.red() if violation else discord.Color.blue()
