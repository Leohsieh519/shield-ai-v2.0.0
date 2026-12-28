"""呼叫 Discord 時會遇到的錯誤。

連線中斷、連不上或逾時的時候，discord.py 直接丟出 aiohttp 的錯誤，不會包成
`discord.HTTPException`；只接 `HTTPException` 的地方會整個停下來（#454）。
"""

import re

import aiohttp
import discord

DISCORD_ERRORS = (discord.HTTPException, aiohttp.ClientError, OSError)


def reason(exc: Exception) -> int | str:
    """寫進日誌的原因：HTTP 狀態碼，或連線錯誤的類別名稱。"""
    return exc.status if isinstance(exc, discord.HTTPException) else type(exc).__name__


def rejected_fields(exc: discord.HTTPException) -> str | None:
    """Discord 不接受的欄位位置，例如 `components.0.components`（#655）。只取位置，不取內容。"""
    return ", ".join(re.findall(r"^In ([\w.]+):", exc.text, re.MULTILINE)) or None
