# 開發路線圖

- 每個 Phase 對應一個 GitHub Milestone，每個項目拆成一或多個 Issue。
- **Phase 之內的模組可以平行開發**（模組邊界見架構文件 §10）。標記 🔀 的項目彼此獨立，適合分給不同協作者。

## Phase 0：基礎建設（協作前置）

- [ ] 專案骨架：`src/shield_ai/`、uv、pyproject、ruff / mypy / pytest 設定；**同一個 PR 把 v2 的高風險目錄加入 `.github/CODEOWNERS`**（04 文件 §1）
- [ ] CI：lint、型別、測試、import-linter
- [ ] `app/settings.py`：env + YAML 合併驗證，設定有錯就在啟動時立即報錯
- [ ] `storage/`：SQLAlchemy async + Alembic 設定與空的初始 migration（業務資料表由各 Phase 需要時再加）；`CompressedText` / `EncryptedCompressed` 欄位型別、`auto_vacuum=INCREMENTAL`（09 文件 §4）
- [ ] `observability/logging.py`：structlog，敏感欄位遮罩
- [ ] 部署到 Pterodactyl 主機（09 文件 §6）：根目錄 `main.py`、`uv export` 產生 `requirements.txt` + CI 一致性檢查、`deploy` 分支（人工發布）、`.gitignore`（`data/`、`.env`、`.local/`、`bin/`）、磁碟大小檢查
- [ ] 每日 DB 備份到 Cloudflare R2（`iterdump` 串流、壓縮、用 `BACKUP_KEY` 加密、保留 7 份）+ 還原演練：在一台全新主機上，只用 `MASTER_KEY`、`BACKUP_KEY` 與 R2 備份還原，確認鑰匙圈解得開（H11）
- [ ] **記憶體實測**：骨架 + discord.py 連線後的 RSS，更新 `09-deployment.md` §2；CI 加入記憶體門檻檢查
- [ ] GitHub：分支保護、CODEOWNERS、Labels、Milestones（見 `04-github-setup.md`）

**完成標準**：`uv run pytest` 綠燈；部署到**測試主機**（規格與正式主機相同，H10）後能回「pong」，閒置時 RSS 低於 150 MB。

## Phase 1：最小可用 Agent（DeepSeek 先行）

- 🔀 `providers/`：統一格式、`openai_chat` 適配器（**DeepSeek 為第一個驗證對象**，含思考內容拆分）、KeyPool、Router、熔斷
- 🔀 `providers/catalog`：DB 模型目錄（含 05 文件 §8 資料表的 migration）+ 開發者面板 `/admin` 的「模型」頁（新增 / 測試供應商與模型、啟用停用、角色預設，D19）
- 🔀 `tools/`：`@tool` 裝飾器、Registry、`calculate`、`current_time`、`web_search`、`fetch_url`（含 netguard）、`plan`
- 🔀 `safety/moderation`：`ModerationProvider`、第一個審查模型（NIM safety guard）+ 備援、`moderation` 角色可在 `/admin` 切換、fail-closed、繁中審查評測集
- [ ] `agent/loop.py`：主迴圈、並行工具、步數上限、事件串流
- [ ] Components V2 技術驗證（`07-interaction-ui.md` §11）
- [ ] `adapters/discord/ui`：theme、budget、custom_id 編碼、DynamicItem、卡片快照測試
- [ ] `adapters/discord`：hybrid 指令（`/問`、`&問`、`/新對話`）、前綴解析（`&` / `＆`、NFKC、無指令名時視為 `問`、內容完整保留，附 11 文件 §1.5 的測試表）、私訊直接說話、Slash「確認 + bot 發卡片」、對話管理、回答卡串流與原地升級（P1 只有計畫清單 + 停止鈕的簡易版，完整任務卡在 P3）、15 分鐘處理與轉私訊（11 文件 §3.4）、**`/模型` 使用者選模型**、指令繁中在地化
- [ ] `ask_user` 工具 + 提問卡（single / confirm / text 三種題型先做），Agent 可以暫停與恢復（等待狀態存進 DB，重啟後仍可回答；其餘進行中卡片的恢復在 P3）
- [ ] `memory/session`：對話上下文（使用者 × 地方）
- [ ] 成本記錄（每次呼叫寫入 `usage_events`，含 `cost_usd`）+ 試用期模式的總量上限
- [ ] FakeProvider + 主迴圈整合測試

**完成標準**：
- 在測試伺服器用 `&問` 和 `/問` 提問，DeepSeek 能串流回答，會自己決定要不要搜尋，並附上來源；`&問` 接續上下文、`/新對話` 能重置。
- 開發者能用指令再加一個模型，使用者能切換過去使用。

## Phase 2：多家供應商 + 功能對齊 v1 + 管控

- 🔀 適配器：`anthropic`、`gemini`、`openai_responses`、`xai`（每個都要通過同一套 provider 合約測試）
- 🔀 移植台灣工具：CWA 預報 / 觀測、NCDR 警特報（改為全 async；連 NCDR 經過 proxy）。停班停課無限期延後：NCDR 的停班停課資料已改成要申請會員，v1 的寫法也已經拿不到資料（Leo，2026-12-10，#124），不算在 Phase 2 完成標準的「v1 功能」裡
- 🔀 生圖 / 修圖、`create_file`
- 🔀 **輸入管線**：上傳附件、`/問` 的附件參數、連結、Google 雲端公開連結、`read_attachment`、圖片交給 vision 模型、文字型 PDF 抽字（12 文件 §2–§3）
- 🔀 **引用回覆**：回覆別人的一般訊息並下指令時，把那則訊息帶入（D16，11 文件 §2.3）
- 🔀 **記憶基礎（從 P3 提前，F6）**：`remember` / `recall` / `forget`、自動擷取（含敏感過濾、衝突處理、10 文件 §8.1 指標）、FTS5 檢索、`/記憶` 面板、可見範圍、`/無痕`、記憶隱私評測
- 🔀 `control/`：分層旗標、配額、內測模式與內測名單、黑名單、稽核日誌；內測 / 計費模式開關與排程（M7）
- 🔀 新手引導、`/說明` 互動說明、`/伺服器設定`：自訂前綴、@回覆頻道、未開放頻道的 @ 提示（D17）（11 文件 §1、§3.1）
- 🔀 對話分支：回覆卡片接續、「💬 接著問」按鈕（11 文件 §2.2）
- 🔀 `/admin` 多頁面板的框架與首頁、存取、功能與配額、系統頁（02 文件 §3.0）、`/設定` 七個分頁（基本、回答、模型與助理、功能、記憶、通知、隱私；含匯出 / 刪除我的所有資料、拒絕被引用，D21，10 文件 §3）
- [ ] 輸出審查、違規分級、審查佇列
- [ ] `/admin`「狀態」頁：各模型延遲、錯誤率、今日費用

**完成標準**：v1 的所有功能都能在 v2 使用；五種適配器都可用；可以下線 v1。

## Phase 3：Agent 能力 + Skills

- [ ] Session 持久化：重啟後恢復進行中的卡片
- [ ] 任務卡（計畫、進度、狀態機、暫停 / 停止 / 補充指示）、結果卡、Context 壓縮
- [ ] 子 Agent（`delegate` + YAML 宣告）
- [ ] `ask_user` 補齊其他題型：multi / form / file / user / channel / role，以及 Modal 多題表單
- [ ] 右鍵選單指令、`/任務`
- [ ] 記憶：回顧記憶（episodes）與 `recall` 查詢過去的 Session（基礎記憶已在 P2，見 10 文件 §11）
- [x] **文件 Skills**：`pdf`、`docx`、`xlsx`、`pptx`（主機上用輕量解析器，12 文件 §4）
- [ ] 人工核准流程（按鈕）
- [ ] **Skills**：格式、漸進式載入、`use_skill`、`/技能` 指令、內建第一批 Skills
- [ ] 使用者自建 Skill + 審查流程
- [ ] 正式計費模式：等級 + 點數倍率、試用活動（`campaigns`、公告、到期告知、成效統計），可在 `/admin` 切換（M7）
- [x] Evals 基準集（工具選擇、injection 防禦、各模型比較）

**完成標準**：給 Agent 一個「研究 X 並整理成報告」的任務，它會套用 `deep-research` Skill，研究並產出檔案（#617 起由主 Agent 自己研究，不派子 Agent），全程可以在同一張卡片上看到進度。

## Phase 4：擴充生態 + 主動型（中期）

- [ ] **Extensions**：manifest、載入器、權限強制、Hooks 匯流排
- [ ] **Connectors**：MCP client、`/admin`「連接器與擴充」頁、使用者 OAuth `/連接`
- [x] **主動型功能**（#586、#701、#703，2026-12-31 驗收並預設開啟，旗標 `proactive`）：`scheduler/`、提醒、排程任務、監看任務、背景長任務、每日簡報、`/設定` 的「🔔 通知」
- [x] **產生 Word 檔**（#698，`create_file` 寫 Markdown 再轉成 `.docx`，12 文件 §4.1）：2026-12-31 驗收
- [x] **產生 Excel 與 PowerPoint 檔**（#711，12 文件 §4.2、§4.3）：含版面、配色與圖表，2027-01-01 驗收
- [ ] 記憶進階：偏好學習、有時效的記憶、群組記憶、助理記憶、Jev 重排（自動擷取已在 P2，見 10 文件 §11）
- [ ] **自訂助理**（多助理設定檔、卡片顯示助理身分：第一版已完成（#724），旗標 `assistants` 驗收後才預設開啟；之後是任務內協作、工作流程 → Skill 建議）
- [ ] Jev（TypeSafe）`JudgmentProvider`：先接請求分流與 Skill 預篩，與 LLM 版本做 A/B 比較
- [ ] **InstaBox 整合**：client、InstaBoxScheduler（佇列、喚醒、activity lease、冷卻處理）、每日啟動次數統計（只給 `code_exec` 用，H8）
- [ ] **Colab 整合**：`ComputeBackend` + Colab API client、執行環境用完即刪、運算單元統計（09 文件 §5.4）
- [ ] **個人雲端瀏覽器**：BrowserService + agent-browser + Obscura（主機）、唯讀工具、`/瀏覽器` 指令 → 鑰匙圈（`browser_login`、Cloudflare Workers 加密輸入、網域綁定）、失敗網域統計 → 操作工具 + `browser_submit` 核准（見 08 文件 §7）
- [x] `/admin`「系統」頁查詢一次回答的用量（#681，從 `usage_events` 讀；OpenTelemetry exporter 為選用，見 09 文件 §3.2）
- [ ] `code_exec` + `code_exec` 使用名單（`/admin`「使用者與伺服器」頁管理，F12）：InstaBox exec 容器（無網路、每次新建、資源上限）；`chart`：Colab
- [ ] **影片製作**：`video-maker` Skill + `render_video`（程式產生，不用影片模型，12 文件 §5）；文件 OCR 與大型檔案改在 Colab 處理

## Phase 5：進階（選擇性）

- [ ] 市集（`/伺服器設定` 的「市集」分頁）
- [ ] 排程任務中的唯讀瀏覽器（見 08 文件 §7）
- [ ] 網頁版管理後台
- [ ] 跨平台適配器（Telegram / LINE），用來驗證核心真的與平台無關

## 遷移策略

1. v2 在新分支開發，程式碼放在新的 `src/` 目錄。Phase 2 完成前，v1 程式碼保留不動。
2. 另外建立一個 Discord 應用程式當測試 bot，v2 跑在**另一台規格相同的託管主機**（H10），只在測試伺服器上線；v1 留在原主機繼續服務。
3. 用一次性的腳本 `shield_ai/app/import_v1.py` 把 v1 的 JSON 匯入 v2 的 DB（#323）：
   `uv run python -m shield_ai.app.import_v1 <v1 的 data 資料夾> --database <DB 檔>`
   - `whitelist` 的使用者與伺服器 → 內測名單；v1 開著存取控制而且名單不是空的，才開啟內測模式（v1 名單是空的 = 全部放行，v2 是全部擋下）。
   - `blacklist` → 永久封鎖。v1 沒有真的檢查頻道黑名單，匯入後會生效。
   - `features` 裡關閉的工具 → 全域旗標關閉。
   - `limits` **不匯入**：v1 只算搜尋次數，v2 沒有單一工具的每日上限。腳本會列出數值與其他沒有對應的項目，由 Developer 在 `/admin` 決定。
   - 可以重複執行，不會覆蓋 v2 已經有的設定（只有冷卻中的對象會換成 v1 的永久封鎖）。
4. 切換：在原主機上把 v1 停掉、把檔案備份下來 → 在自己的電腦用備份的 `data/` 跑第 3 步的腳本，產生新的 DB 檔 → 依 09 文件 §6 設定 git、`.env`（換成正式 token），把 DB 檔上傳成 `data/shield.db`（主機沒有 shell，不能在主機上跑腳本）→ 重啟成 v2。原主機的 v1 檔案保留到 v2 穩定一週後再刪。
   - 2027-01-01：正式主機已經跑 v2（Pre 3），測試主機關閉，不再當 staging（H12）。
5. 移除 v1 程式碼與匯入腳本（git 歷史仍會保留）。
