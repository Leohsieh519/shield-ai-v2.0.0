"""Slash 指令同步：只在指令定義有變更時才同步（docs/09-deployment.md §6）。

v1 每次啟動都同步，容易撞到 Discord 的速率限制。這裡把要同步的指令定義
算成雜湊值存在檔案裡，下次啟動時一樣就略過。
"""

import asyncio
import hashlib
import json
from pathlib import Path
from typing import Any

import discord
import structlog
from discord import app_commands

log = structlog.get_logger(__name__)


def commands_digest(target: str, payload: list[dict[str, Any]]) -> str:
    data = json.dumps({"target": target, "commands": payload}, sort_keys=True, ensure_ascii=False)
    return hashlib.sha256(data.encode("utf-8")).hexdigest()


def _read_state(path: Path) -> str | None:
    return path.read_text(encoding="utf-8").strip() if path.exists() else None


def _write_state(path: Path, digest: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(digest, encoding="utf-8")


async def sync_if_changed(
    tree: app_commands.CommandTree[Any], guild_id: int | None, state_path: Path
) -> bool:
    """有變更才同步。`guild_id` 有值時只同步到該測試伺服器。回傳是否有同步。"""
    guild = discord.Object(id=guild_id) if guild_id is not None else None
    if guild is not None:
        tree.copy_global_to(guild=guild)
    # 和 `tree.sync` 送出的內容一致：有 translator 時包含在地化名稱，改了繁中名稱也會重新同步。
    commands = tree.get_commands(guild=guild)
    translator = tree.translator
    if translator is not None:
        payload = [await cmd.get_translated_payload(tree, translator) for cmd in commands]
    else:
        payload = [cmd.to_dict(tree) for cmd in commands]
    target = f"guild:{guild_id}" if guild_id is not None else "global"
    digest = commands_digest(target, payload)

    if await asyncio.to_thread(_read_state, state_path) == digest:
        log.info("指令定義沒有變更，略過同步", target=target)
        return False

    await tree.sync(guild=guild)
    await asyncio.to_thread(_write_state, state_path, digest)
    log.info("已同步指令", target=target, count=len(payload))
    return True
