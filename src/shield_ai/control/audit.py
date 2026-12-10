"""稽核日誌的介面（02 §2，#118）。DB 實作是 `storage.audit.AuditRepo`（#130）。

存取控制的寫入（`AccessRepo`）改在同一個交易裡用 `storage.audit.add_audit` 寫稽核，
不另外呼叫這裡，避免寫入成功、稽核失敗時少一筆紀錄。
"""

from typing import Any, Protocol


class Audit(Protocol):
    async def record(
        self,
        actor_id: int,
        action: str,
        target: str,
        old: Any,
        new: Any,
        reason: str | None,
    ) -> None:
        """寫一筆 `audit_log`：誰（`actor_id`）、做了什麼、對象、舊值、新值、原因；時間由實作填入。

        所有寫入 `runtime_settings`、`flags`、`quotas`、內測名單、黑名單、Developer 指派的地方
        都要經過這裡（02 §2）。`old` / `new` 要能存成 JSON：新增時 `old` 是 None，
        刪除時 `new` 是 None。
        """
        ...
