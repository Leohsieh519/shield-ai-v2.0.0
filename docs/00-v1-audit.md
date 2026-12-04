# v1 程式碼盤點：為什麼要重寫

> 盤點對象：`main` 分支 `13ef087`（V1.0.0 版）。這份文件記錄「現在壞在哪」，好讓 v2 的設計有明確的對照組。

## 結構性問題（重寫的主因）

| # | 問題 | 位置 | 影響 |
|---|------|------|------|
| S1 | **上帝物件**：`AgentCoordinator` 同時負責權限、審查、記憶、prompt 組裝、Agent 迴圈、工具執行、Embed 排版 | `core/agent.py`（679 行） | 改任何一塊都可能弄壞其他塊；無法單元測試 |
| S2 | **工具分派是一長串 `if/elif`**，新增工具要同時改 `tools.json`、`_execute_tool`、`_build_available_tools` 三處 | `core/agent.py:71-100, 343-505` | 新增功能成本高、容易漏改；名稱寫死成字串 |
| S3 | **核心層直接依賴 Discord**（`discord.File`、`discord.Embed` 出現在 Agent 迴圈裡） | `core/agent.py` | 無法換平台、無法脫離 Discord 測試 |
| S4 | **設定散落三處**：`settings.yaml`、`data/*.json`、環境變數；`settings.yaml` 在 `__init__` 被讀 3 次 | `main.py:44-60`、`core/data_manager.py` | 沒有單一真相來源；設定改了要猜哪個生效 |
| S5 | **JSON 檔當資料庫**，無鎖、無交易、無 schema 遷移 | `core/data_manager.py` | 併發寫入會互相覆蓋；資料結構難演進 |
| S6 | **只有單一供應商**（Agnes），模型名稱寫死在多處 | `config/settings.yaml`、`api_params/*.json`、`main.py` | 換模型 / 加備援要改程式 |
| S7 | **沒有測試、沒有 CI、沒有型別檢查流程** | 全專案（`test.py` 是手動腳本） | 協作時無法確保 PR 不會弄壞東西 |

## 正確性 / 可靠性問題

| # | 問題 | 位置 |
|---|------|------|
| R1 | 模型一次回傳多個 tool call 時，**只執行第一個**，其餘被丟掉 | `core/agent.py:233` `tc = tool_calls[0]` |
| R2 | **在 async 事件迴圈裡做同步阻塞 I/O**：同步 `httpx` 抓 NCDR、同步 `sqlite3` 讀寫記憶 | `core/ncdr_alerts.py:47`、`core/memory.py` |
| R3 | **每次請求都 new 一個 `AsyncOpenAI` client**，連線池無法重用 | `core/ai_client.py:32-47` |
| R4 | 重試機制**不分錯誤種類**，連 400/401 這種不會好的錯也重試 | `core/retry.py` |
| R5 | 每次啟動都 `tree.sync()`，容易撞 Discord 的指令同步速率限制 | `main.py:159` |
| R6 | 歷史訊息內容被塞入 `[時間戳]` 前綴，模型會學著在回覆裡也加時間戳 | `core/agent.py:165-171` |
| R7 | 迴圈超過 5 次就直接回一段固定文字，前面工具的結果全部丟失 | `core/agent.py:264` |
| R8 | README 與實作不符（README 寫 Tavily，實作是 Exa；`.env.example` 不存在） | `README.md` |

## 安全性問題

| # | 問題 | 位置 | 風險 |
|---|------|------|------|
| X1 | **審查失敗時直接放行（fail-open）**：NIM 逾時 / 解析失敗都回 `True` | `core/nvidia_nim.py:57,72`、`core/agent.py:138-141` | 審查服務一掛，所有內容都不審 |
| X2 | `calculate` 用 `eval()`；`9**9**9**9` 之類可以讓 bot 卡死 | `core/agent.py:368-373` | 阻斷服務 |
| X3 | `fetch_webpage` 可抓任意 URL，沒有擋內網位址 | `core/crawler.py:27-31` | SSRF：可探測主機所在內網 |
| X4 | 下載使用者附件**沒有大小上限**，整份讀進記憶體再 base64 | `core/agent.py:188-196` | 記憶體耗盡 |
| X5 | 日誌記錄使用者原文（`RAW INPUT ... content=`） | `core/agent.py:121` | 隱私外洩；日誌檔 `bot.log` 無輪替 |
| X6 | 工具回傳內容（網頁、搜尋結果）直接進 context，沒標記為不可信 | `core/agent.py:259` | Prompt injection：網頁可以指揮 bot |
| X7 | 只審查輸入、**不審查輸出** | — | 模型被誘導產出的違規內容會直接貼出 |

## 結論

S1–S7 是架構層級的問題，逐一修補的成本高於重寫。v2 採「全新架構、逐步把 v1 的工具邏輯（CWA、NCDR 等）移植進來」的策略，詳見 [`01-architecture.md`](01-architecture.md)。
