"""每個回合寫了哪些記憶、有沒有讀過外部內容（#137）。

- **記憶投毒防護**：讀過外部內容（`READ_EXTERNAL` 工具、`<untrusted_content>` 結果）的回合
  不能寫入記憶。模型可能被網頁、搜尋結果誘導去呼叫 `remember`，留下持久的記憶。
  核准流程（`ApprovalRequested`）是 Phase 3，在那之前一律不寫，請使用者下一則訊息再說一次。
- 不是這個行程開始的回合（例如 bot 重啟後才回答提問、繼續下去的回合）不知道之前讀過什麼，
  也當成讀過外部內容。
- 回答完成時取出這回合記住的記憶編號，回答卡顯示「🧠 已記住 ・ [復原]」（10 §4.1）。

狀態只在記憶體，以 `session_id` 為鍵；回合結束時 `end` 清掉。
"""


class TurnWrites:
    def __init__(self) -> None:
        self._external: dict[str, bool] = {}
        self._added: dict[str, list[int]] = {}

    def begin(self, session_id: str) -> None:
        """新的回合開始（還沒讀過外部內容）。"""
        self._external[session_id] = False

    def mark_external(self, session_id: str) -> None:
        self._external[session_id] = True

    def external(self, session_id: str) -> bool:
        """這回合讀過外部內容，或不是這個行程開始的回合。"""
        return self._external.get(session_id, True)

    def add(self, session_id: str, memory_id: int) -> None:
        self._added.setdefault(session_id, []).append(memory_id)

    def take(self, session_id: str) -> list[int]:
        """取出（並清掉）這回合目前為止記住的記憶編號。"""
        return self._added.pop(session_id, [])

    def end(self, session_id: str) -> None:
        self._external.pop(session_id, None)
        self._added.pop(session_id, None)
