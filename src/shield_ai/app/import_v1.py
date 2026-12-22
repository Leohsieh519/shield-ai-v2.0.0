"""一次性：把 v1 的名單與功能開關匯入 v2 的 DB（docs/03 遷移策略、#323）。

用法：`uv run python -m shield_ai.app.import_v1 <v1 的 data 資料夾> --database <DB 檔>`

正式主機沒有 shell，所以在自己的電腦執行，再把 DB 檔上傳到主機。先讀完四個 JSON 才開始寫，
格式有問題時 DB 不會寫到一半。可以重複執行：v2 已經有的設定不覆蓋
（只有冷卻中的對象會換成 v1 的永久封鎖）。
"""

import argparse
import asyncio
import json
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, cast

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from shield_ai.control.access import BETA_MODE
from shield_ai.storage.access import AccessRepo
from shield_ai.storage.audit import Change
from shield_ai.storage.db import create_engine
from shield_ai.storage.flags import FlagRepo
from shield_ai.storage.migrate import upgrade_to_head

SYSTEM = 0
"""稽核的 `actor_id`：0 代表系統（02 §4.4）。"""
REASON = "從 v1 匯入"

FLAGS = {
    "search_enabled": "tools.web_search",
    "image_enabled": "tools.image_gen",
    "edit_image_enabled": "tools.image_edit",
    "crawler_enabled": "tools.fetch_url",
    "calculate_enabled": "tools.calculate",
    "discord_info_enabled": "tools.discord_lookup",
    "weather_alerts_enabled": "tools.ncdr_alerts",
    "forecast_enabled": "tools.cwa_forecast",
    "observation_enabled": "tools.cwa_observation",
}
"""v1 `features.json` 的開關 → v2 的工具旗標。"""
OFF_BY_DEFAULT = "edit_image_enabled"
"""v1 只有這個開關在 `features.json` 沒寫時是關閉，其他都是開啟。"""


@dataclass(frozen=True, slots=True)
class V1Data:
    beta: list[tuple[str, int]]
    """`(user | guild, id)`。"""
    blocks: list[tuple[str, int]]
    """`(user | channel, id)`，v1 只有永久封鎖。"""
    beta_mode: bool
    closed_flags: list[str]
    manual: list[str]
    """v2 沒有對應、要由人判斷的項目。"""


def read_v1(folder: Path) -> V1Data:
    def load(name: str) -> dict[str, Any]:
        return cast(dict[str, Any], json.loads((folder / name).read_text(encoding="utf-8")))

    whitelist, blacklist = load("whitelist.json"), load("blacklist.json")
    features, limits = load("features.json"), load("limits.json")

    def ids(data: dict[str, Any], key: str, kind: str) -> list[tuple[str, int]]:
        return [(kind, int(value)) for value in data.get(key, [])]

    beta = [*ids(whitelist, "users", "user"), *ids(whitelist, "guilds", "guild")]
    manual = [
        f"白名單的頻道 {value}：內測名單只有使用者與伺服器"
        for value in whitelist.get("channels", [])
    ]
    manual += [
        f"關閉的功能 {key}：v2 沒有對應的開關"
        for key, on in features.items()
        if not on and key not in FLAGS and key != "access_control_enabled"
    ]
    manual.append(f"全域每日搜尋上限 {limits['global_daily_limit']} 次：v2 沒有只算搜尋的上限")
    manual += [
        f"使用者 {user_id} 的每日搜尋上限 {limit} 次：v2 沒有只算搜尋的上限"
        for user_id, limit in limits["specific_limits"].items()
    ]
    return V1Data(
        beta=beta,
        blocks=[*ids(blacklist, "users", "user"), *ids(blacklist, "channels", "channel")],
        # v1 名單是空的 = 全部放行，v2 是全部擋下（02 §3.5），所以空名單時不開內測模式
        beta_mode=features.get("access_control_enabled", True) and bool(beta),
        closed_flags=[
            flag for key, flag in FLAGS.items() if not features.get(key, key != OFF_BY_DEFAULT)
        ],
        manual=manual,
    )


async def import_v1(
    data: V1Data, sessions: async_sessionmaker[AsyncSession], now: datetime
) -> list[str]:
    """寫入 v2，回傳這次實際新增的項目。每一筆都和稽核在同一個交易裡。"""
    access, flags = AccessRepo(sessions), FlagRepo(sessions)
    done: list[str] = []

    existing = {(b.kind, b.target_id) for b in await access.beta_list()}
    for kind, target_id in data.beta:
        if (kind, target_id) not in existing:
            change = Change(SYSTEM, "beta.add", f"{kind}:{target_id}", REASON)
            await access.add_beta(kind, target_id, change=change, now=now)
            done.append(f"內測名單 {kind}:{target_id}")

    permanent = {(b.kind, b.target_id) for b in await access.blocks(now) if b.until is None}
    for kind, target_id in data.blocks:
        if (kind, target_id) not in permanent:
            change = Change(SYSTEM, "blacklist.add", f"{kind}:{target_id}", REASON)
            await access.add_block(
                kind, target_id, reason=REASON, until=None, change=change, now=now
            )
            done.append(f"永久封鎖 {kind}:{target_id}")

    for flag in data.closed_flags:
        if not await flags.values(flag, [("global", 0)]):
            change = Change(SYSTEM, "flag.set", f"global:0:{flag}", REASON)
            await flags.set("global", 0, flag, False, change=change, now=now)
            done.append(f"全域關閉 {flag}")

    # 最後才開：中途失敗時不會出現內測模式開著、名單只有一半
    if data.beta_mode and await access.set_runtime(
        BETA_MODE,
        True,
        change=Change(SYSTEM, "runtime.set", f"runtime:{BETA_MODE}", REASON),
        now=now,
        only_if=lambda old: old is None,
    ):
        done.append("開啟內測模式")
    return done


def main(argv: Sequence[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description="把 v1 的名單與功能開關匯入 v2 的 DB")
    parser.add_argument("folder", type=Path, help="v1 的 data 資料夾")
    parser.add_argument("--database", type=Path, required=True, help="v2 的 SQLite 檔")
    args = parser.parse_args(argv)

    data = read_v1(args.folder)
    url = f"sqlite+aiosqlite:///{args.database.as_posix()}"
    upgrade_to_head(url)

    async def write() -> list[str]:
        engine = create_engine(url)
        try:
            sessions = async_sessionmaker(engine, expire_on_commit=False)
            return await import_v1(data, sessions, datetime.now(UTC))
        finally:
            await engine.dispose()

    done = asyncio.run(write())
    print(f"已匯入 {len(done)} 項：")
    for line in done:
        print(f"  - {line}")
    print("沒有匯入、需要人工判斷（在 /admin 設定）：")
    for line in data.manual:
        print(f"  - {line}")


if __name__ == "__main__":
    main()
