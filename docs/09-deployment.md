# 部署與資源預算

> 決策（2026-12-04 與維護者確認）：
> - **測試主機**：開發期間 v2 跑在另一台規格相同的託管主機（H10），之後當 staging。
> - **bot 本身**放在託管主機（NyankoHost，Pterodactyl 面板，H9）上，規格是 **512 MiB RAM / 512 MiB 儲存 / CPU 上限 50%（半顆核心）**，24 小時運作。512 MiB 儲存是完整額度，程式、相依、資料全部算在裡面（2026-12-04 維護者確認）。
> - **個人瀏覽器**直接跑在主機上：agent-browser + **Obscura**（每個 session 約 30–40 MB，H5）。
> - **批次運算**（影片算繪、OCR、圖表）交給 **Colab Pro API**（H6）。
> - **InstaBox 免費版**（1 台 4 vCPU / 8 GiB 的 Firecracker VM，閒置 30 分鐘自動暫停）**目前只負責 `code_exec`**（H8）。
> - 主機**不能對外開網址或連接埠**，只能對外連線（H7）。需要給使用者開網頁的地方（加密輸入帳密）放在 **Cloudflare Workers 免費版**（§5.5）。
> - **AI 模型**一律透過 API 呼叫，本機不跑任何模型。

## 1. 部署拓撲

```
┌──────────── 託管主機（512 MB，24h，只能對外連線）────────────┐
│  shield-ai（Python 行程）                                      │      ┌─ DeepSeek / Gemini / Claude … API
│   ├─ Discord gateway / 互動                                    │──────┼─ Exa / CWA / NCDR / Google Drive API
│   ├─ Agent 主迴圈（純 I/O，等 API 回應）                        │      └─ TypeSafe（Jev）
│   ├─ SQLite（data/shield.db）+ 加密的 profile 與鑰匙圈          │
│   ├─ ComputeBackend ── Colab API ─────────────────────────────┼──▶ Colab Pro（影片、OCR、圖表）
│   ├─ 備份 ─────────────────────────────────────────────────────┼──▶ Cloudflare R2（每日快照）
│   └─ InstaBoxClient ── code_exec 佇列 ─────────────────────────┼──┐
│  agent-browser + Obscura（子行程，需要時才啟動，1 個 session）  │  │
└────────────────────────────────────────────────────────────────┘  │ 需要時喚醒
                                                                     ▼
┌──────────── InstaBox VM（免費版：1 台，用完自動睡）────────────┐
│  └─ exec 容器：code_exec（使用名單），無網路、每次新建           │
└──────────────────────────────────────────────────────────────────┘
```

**原則：bot 主機只做「等待」，不做「運算」。** Agent 主迴圈大部分的時間都在等 API 回應，記憶體用量主要取決於「同時有幾個回合在跑」，以及「每個回合的 context 有多大」。

## 2. 512 MB 記憶體預算

> 下表是**估計值**。Phase 0 的實測結果在表格下方的「v2 實測」。
>
> **主機現況（2026-12-04，面板數據，v1 已連續運作 36 天）**：記憶體 96.5 MiB、磁碟 80.6 MiB、CPU 0.06%（上限 50%）。v1 有開 members intent 和預設訊息快取，v2 關掉這些後，基本用量應該不會比 v1 高。
>
> **CPU 只有半顆核心**：Agent 主迴圈幾乎都在等 API，不受影響；但 Obscura 執行網頁 JavaScript 會吃 CPU，開較重的網站時，bot 回應可能變慢。所以瀏覽器維持同時 1 個 session，並在 P4 實測時一起觀察 CPU。

| 項目 | 預估 | 控制方式 |
|---|---|---|
| Python 3.12 直譯器 + 標準函式庫 | ~30 MB | — |
| discord.py + aiohttp | ~30–50 MB | 見 §3.1 的快取設定 |
| pydantic、SQLAlchemy、aiohttp 等相依 | ~40–60 MB | 不引入大型套件（§3.2） |
| 每個進行中的回合（context、串流緩衝） | ~1–5 MB | 同時回合數上限 |
| 附件處理緩衝 | 最多 ~15 MB | 附件大小上限 + 串流轉送 |
| 瀏覽器（Obscura 子行程，1 個 session） | ~30–40 MB，硬上限 120 MB | `--worker-max-rss`；超過就結束 session 並回報（08 文件 §4.1） |
| **穩態目標** | **≤ 250 MB** | — |
| **警戒線** | **400 MB** | 超過就拒絕新任務並私訊 Developer |
| **硬上限** | **512 MB** | 超過會被主機強制終止（OOM） |

**v2 實測**（Phase 0，#18）：

| 情境 | RSS | 說明 |
|---|---|---|
| 載入執行期模組 + 建立 bot（不連線），CI（Linux x86_64） | **87.7 MB** | CI 的記憶體門檻檢查量的就是這個 |
| 同上，Phase 1 接上 Agent 後（#55），CI（Linux x86_64） | **100.6 MB** | 多了 Alembic（啟動時 migration）~4.5 MB、主迴圈與工具參數驗證 ~4 MB、`fetch_url` + netguard ~6 MB、回答卡 handler ~2 MB（macOS 量測的增量） |
| 同上，Phase 3 功能大致完成後（#630），CI（Linux x86_64） | **107.3 MB** | 改成只量正式套件、先編譯好；同一台機器照舊的量法是 114.5 MB |
| 同上，macOS（Apple Silicon） | 98–101 MB | 開發機參考值；macOS 的數字比 Linux 高，所以門檻檢查只在 CI（Linux）跑 |
| 測試主機：啟動後 / 連上 Discord 後 / 閒置 10 分鐘後 | （待量測） | 從 Pterodactyl 面板讀取；Phase 0 完成標準是閒置 < 150 MB |

載入時各相依的增量（macOS 量測，看的是比例）：discord.py + aiohttp ~45 MB、SQLAlchemy ~30 MB、pydantic-settings ~10 MB、Alembic ~6 MB、cryptography ~3 MB、structlog ~2 MB。

**CI 記憶體門檻：115 MB**（`scripts/check_memory.py`）。Phase 0 是 100 MB（Linux 實測 87.7 MB 再留約 14%）；Phase 1 接上 Agent 後實測 100.6 MB，同樣留約 14% 調成 115 MB（#55）。量的時候和主機一樣只裝正式套件、先編譯好（`uv run --isolated --no-dev --compile-bytecode`，#630）：開發工具帶進來的 `rich`、`pygments` 會多約 7 MB，第一次執行要編譯會多約 11 MB。新增相依讓它超過門檻時，先確認是否必要、能否延遲載入（§3.2）；確定要加，再在同一個 PR 調高門檻並更新這張表。

## 3. bot 主機的硬性規則

### 3.1 discord.py 設定

```python
intents = discord.Intents.default()
intents.message_content = True     # 需要讀取訊息內容
intents.members = False            # v1 有開，v2 不開：成員快取在大伺服器會吃掉大量記憶體
bot = Bot(
    intents=intents,
    max_messages=200,              # 訊息快取（預設 1000）
    member_cache_flags=MemberCacheFlags.none(),
    chunk_guilds_at_startup=False,
)
```

需要成員資訊時，改用 API 即時查詢（`fetch_member`），不靠快取。

### 3.2 相依套件規則

| 禁止放在 bot 主機上 | 原因 | 替代方案 |
|---|---|---|
| Playwright / Chromium | 數百 MB | 主機上的 Obscura |
| pandas / numpy / matplotlib | 光 import 就要 50–100 MB | Colab（批次）/ InstaBox exec（`code_exec`） |
| Pyodide / wasmtime | 跑 pandas 要數百 MB | 同上 |
| 本機向量資料庫、embedding 模型 | 記憶體 / 磁碟都不夠 | 長期記憶先用關鍵字 + Jev / LLM 判斷相關性；之後需要時改用託管向量服務 |
| OpenTelemetry 完整 SDK + exporter | 常駐的背景執行緒與緩衝 | 預設只用 structlog 輸出 trace id；OTel 設為選用（環境變數開啟） |

**模型 SDK 的取捨**：`openai`、`anthropic`、`google-genai` 三個官方 SDK 全部載入，會多出數十 MB。所以：
- **`openai_chat` 適配器直接用 aiohttp 實作**（discord.py 已經依賴它，不另外加 httpx）。這是 DeepSeek 等最常用的路徑，不依賴任何 SDK。
- **`anthropic` 適配器也直接用 aiohttp 實作**（#119）：Messages API 的 SSE 格式單純，不必為它載入官方 SDK。
- **`gemini` 適配器也直接用 aiohttp 實作**（`streamGenerateContent?alt=sse`），不載入 `google-genai`（#120）。
- 其他適配器**延遲載入（lazy import）**：只有開發者在 DB 啟用了該供應商，才會 import 對應的 SDK。
- CI 加一個檢查：`python -X importtime -m shield_ai --check` 的總記憶體必須低於門檻，防止有人不小心引入大型相依。

### 3.3 執行期限制

| 設定 | 預設值 | 說明 |
|---|---|---|
| 同時進行的回合數 | 8 | 超過的請求排隊，並顯示「排隊中（第 N 位）」 |
| 單一使用者同時任務數 | 長任務 1 + 簡單問答 2 | 防止單一使用者占滿資源 |
| 附件大小上限 | 8 MB（圖片 5 MB） | 超過 8 MB 的文件改交給 Colab 處理（12 文件 §2.1） |
| context 上限 | 依模型設定，另有全域上限 64k tokens | 上一步輸入超過 80% 就壓縮：較早步驟的工具結果（最近 2 步、500 字以下、使用者對 `ask_user` 的回答不動）換成一行，留網址或開頭 200 字，外部內容仍標成不可信；不另外呼叫模型（`agent/compaction.py`，#259）。目前模型目錄沒有 context 欄位，先只用全域上限 |
| 瀏覽器 session | 同時 1 個；閒置 5 分鐘關閉 | 其他人排隊 |
| 記憶體看門狗 | 每 30 秒檢查 RSS（含 Obscura 子行程） | > 400 MB 時拒絕新任務；> 470 MB 時記錄狀態，並優雅重啟 |
| 日誌 | **只輸出到 stdout** | 不寫檔案（v1 的 `bot.log` 會一直長大） |

## 4. 512 MB 儲存與資料庫

**決定（2026-12-04）：資料放在託管主機上**，使用 **SQLite（WAL 模式）**。面板的 Databases（MySQL）要付費，不使用。

| 項目 | 做法 |
|---|---|
| 資料庫檔案 | `/home/container/data/shield.db`。`data/` 列在 `.gitignore`，啟動時的 `git pull` 不會碰到它 |
| 容量控制 | 對話內容與回答的來源網址（`answer_sources`，#660）保留 30 天；審查事件的原文片段保留 30 天（每天台灣時間 04:30 清理，事件本身永久保留，#138）；統計彙總後刪除明細；每位使用者記憶上限（10 文件 §8） |
| 容量警示 | DB 超過 110 MB 警告 Developer；超過 140 MB 停止寫入非必要資料（例如工具紀錄明細）。依據見本節的儲存預算 |
| 備份 | 每天在一個讀取交易裡用 `iterdump()` 串流匯出 SQL → 壓縮 → 用 `BACKUP_KEY` 加密 → 分段上傳 **Cloudflare R2**（免費額度內），保留 7 份；只需要對外連線。**不用** online backup / `VACUUM INTO`，因為那會先在磁碟上產生一份完整副本 |
| 部署前檢查 | 已確認主機儲存會保留（H3）；第一次部署時仍實際重新部署一次驗證 DB 路徑正確 |
| 金鑰管理（H11） | 兩把金鑰分開：`MASTER_KEY` 加密鑰匙圈、profile、存 DB 的 API key；`BACKUP_KEY` 只加密 R2 備份。兩把都只存在主機的 `.env`，管理主機的人另外離線保存一份。備份裡的鑰匙圈仍是用 `MASTER_KEY` 加密的，所以**兩把都要有**才能完整還原。測試主機與正式主機用**不同**的金鑰 |
| 金鑰更換 | `MASTER_KEY` 每把加密資料都帶金鑰版本號；更換時新資料用新金鑰，背景工作把舊資料逐批重新加密，完成後才移除舊金鑰。懷疑外洩時先在 `/admin` 首頁按緊急停止，再更換 |
| 文字壓縮 | 大型文字欄位（對話內容、工具輸出、記憶原文、任務快照）用 SQLAlchemy 自訂欄位型別 `CompressedText` 存：**超過 200 bytes 才壓縮**，資料前面加 1 byte 格式標記（`0`=原文、`1`=zlib），之後要換 zstd 只要加新標記，舊資料照樣讀得到。先用標準函式庫的 zlib，不增加相依 |
| 壓縮與加密的順序 | 一律**先壓縮再加密**（`EncryptedCompressed` 型別）：鑰匙圈、瀏覽器 profile、加密保存的審查原文都適用。加密後的資料無法再壓縮 |
| 被審查擋下的圖片 | 加密檔案 `data/blocked_images`，最多 7 天、合計 30 MB，不進 DB 與備份（02 §4.4、#691） |
| 不用換編碼 | 維持 SQLite 預設的 UTF-8。實測：純中文改 UTF-16 可省 33%，但我們存的是中英混合（JSON 欄位、模型名稱、網址、程式碼），混合訊息改 UTF-16 後大小**完全沒變**；壓縮則約省一半 |
| 空間回收 | 建庫時設定 `PRAGMA auto_vacuum=INCREMENTAL`（建好後再改要整庫重建）；每天清理過期資料後執行 `PRAGMA incremental_vacuum`，否則刪掉的資料不會讓檔案變小。WAL 檔用 `journal_size_limit` 限制大小 |
| 少存 | 工具的原始輸出只保留 7 天，之後只留摘要；串流過程的中間狀態不存，只存最終回答；附件不存原檔，只存 `read_attachment` 抽出的文字（同樣壓縮） |
| 未來切換 | 容量或效能不夠時改用託管 Postgres，只改 `DATABASE_URL`（§7）；`CompressedText` 在 Postgres 上照樣可用 |

**大型資料不放在 bot 主機**：
- 使用者瀏覽器設定檔 → 主機 `data/profiles/`（加密，每人上限 2 MB，08 文件 §6）
- Obscura 執行檔 → 主機，**解壓後 150 MB**（2026-12-04 實測，見下方）

**Obscura 大小實測（v0.2.8，`obscura-x86_64-linux.tar.gz`，SHA256 與官方 `SHA256SUMS` 相符）**：

| 項目 | 結果 |
|---|---|
| 壓縮檔 | 72 MB |
| 解壓後 | **150 MB**：`obscura` 78 MB + `obscura-worker` 73 MB，兩個都要 |
| 系統需求 | x86_64 Linux，glibc **2.35** 以上；只依賴 libc、libm、libgcc_s（不需要另外裝套件） |
| 不含繪製的版本 | 壓縮檔 44 MB，解壓後估計約 90 MB（未實測）；但**不能截圖**，`browser_screenshot` 會無法使用 |

**儲存預算（512 MiB 包含程式、相依與資料，已確認）**：

v1 現在整個目錄只佔 80.6 MiB（程式 + 相依 + 資料）。主機是 Pterodactyl，Python 3.12 直譯器在面板選的 Docker 映像裡，**不佔**這 512 MiB；`pip install --prefix .local` 裝的相依在 `/home/container/.local`，**有算進去**。

| 項目 | 估計 |
|---|---|
| v2 程式 + Python 相依 | ~100 MB（v1 約 80 MiB；v2 多了 pydantic、SQLAlchemy、cryptography、pypdf） |
| Obscura（含繪製） | 150 MB |
| agent-browser（Rust 原生執行檔，linux-x64 v0.45.0） | 23 MB |
| 瀏覽器 profile（每人 2 MB） | 內測 20 人約 40 MB |
| 暫存、日誌、備份暫存檔 | ~30 MB |
| **留給 DB** | **約 165 MB** |

→ DB 容量警示：**超過 110 MB 警告 Developer、超過 140 MB 停止寫入非必要資料**。P0 部署後依實際磁碟用量再調。
→ **pip 快取**：主機的 HOME 就是 `/home/container`，pip 預設會把下載快取留在 `.cache/pip`，每次重啟都會累積。repo 放 `pip.conf` 不夠（pip 不讀目前目錄），所以 `main.py` 第一次啟動時寫入 `/home/container/.config/pip/pip.conf`（`no-cache-dir = true`），並刪掉既有的 `.cache/pip`。
→ **Obscura / agent-browser 升級**：舊版 150 MB + 新版 150 MB 同時存在會超過預算。所以升級時**先刪舊版再下載**（下載直接串流解壓到 `bin/.staging/`，邊下載邊算 SHA256，不留壓縮檔；比對不符就刪掉），升級期間瀏覽器暫停。
→ 每日備份用串流（匯出、壓縮、加密、上傳一路接著做），不在磁碟上留一份完整副本（見上表「備份」）。

**備份工具與還原演練**（#17）：
- bot 有設定 `BACKUP_R2_*` 時，每天台灣時間 04:00 自動備份，R2 上保留最新 7 份（`backups/shield-<UTC 時間>.sql.z.enc`）。
- 指令列（只需要 `.env` 裡的 `MASTER_KEY`、`BACKUP_KEY`、`BACKUP_R2_*`，不需要 Discord token）：
  - `python -m shield_ai.app.backup now`：立刻備份一次
  - `python -m shield_ai.app.backup list`：列出 R2 上的備份
  - `python -m shield_ai.app.backup restore <名稱> <新的 .db 路徑>`：還原成新的 SQLite 檔（不會覆蓋既有檔案）
- 還原演練（H11）：在一台沒有任何資料的電腦，只放 `MASTER_KEY`、`BACKUP_KEY` 與 R2 連線資訊，執行 `restore`，確認資料表內容一致、加密欄位解得開。演練結果記錄在下面。
  - 演練紀錄：（尚未執行）
→ 空間真的不夠時的順序：先縮短對話保留 → 改用不含繪製的 Obscura（省約 60 MB，但不能截圖）→ DB 改用託管 Postgres。

**記憶體峰值還沒測**：開發機是 arm64 macOS、沒有 Docker，跑不了這個 Linux 版本；要在託管主機（或 x86_64 Linux）上開常用台灣網站實測。
- 任務產出的檔案 → 直接附在 Discord 訊息中，不在主機長期保存
- 生成的圖片 → 供應商回傳的網址直接交給 Discord，不在本機落地

## 5. InstaBox 使用方式（免費版）

> 2026-12-04 起，**InstaBox 只做 `code_exec`**（H8）：瀏覽器在主機上（H5），批次運算在 Colab（H6），備份在 Cloudflare R2。下面的排隊與隔離規則只套用在 `code_exec`。

### 5.1 一台機器，多人輪流

```
InstaBoxScheduler（在 bot 主機上，很輕）
  佇列：[A 的 code_exec, B 的 code_exec, …]
  └─ 機器睡著 → 喚醒（計入每日啟動次數）
     → 依序處理佇列中的任務：每個任務都開一個全新的 exec 容器 → 執行 → 銷毀
     → 佇列清空 → 放著讓它閒置 30 分鐘後自動睡著
```

- **連續處理，減少喚醒**：免費版每天最多啟動 100 次，所以只要佇列還有任務，就讓同一次喚醒連續處理，不要每個任務都重開。
- **執行期間保持清醒**：任務執行中使用 activity lease，避免機器跑到一半被判定閒置而暫停。
- **碰到執行時間上限或冷卻**：任務卡顯示「🌙 程式執行環境休息中，約 N 分鐘後恢復」，任務保留在佇列中，恢復後自動繼續。
- **使用者看得到排隊狀態**：任務卡上會顯示「⏳ 排隊中，前面還有 2 個任務」。

### 5.2 免費版的隔離做法

所有使用者共用一台 VM，但 VM 上**沒有任何使用者資料**（瀏覽器 profile 和鑰匙圈都在主機上，備份在 R2）：

1. **時間隔離**：同一時間只處理一個任務，佇列是**序列執行**的。
2. **容器隔離**：每次執行都是全新的 exec 容器，**沒有網路**、不掛載任何資料目錄，有 CPU、記憶體、時間上限（預設 60 秒 / 1 GB），結束就銷毀。
3. **輸入輸出經過 bot**：使用者的檔案由 bot 傳進容器、結果由 bot 取回，容器不能主動連到任何地方。

> **不升級 Pro（H4）**，所以長期都是一台共用 VM，規則如下：
> - **審查過的 Skill 腳本**（例如文件解析、`render_video`）可以開放給所有使用者，在配額內使用。這些程式碼在 repo 裡、經過 code review，模型只提供資料（例如分鏡 JSON），不寫程式。一般文件解析跑在主機（12 文件 §4），影片算繪、OCR、圖表跑在 Colab（§5.4）。
> - **模型自由撰寫的程式**（`code_exec`）只有 **`code_exec` 使用名單**中的人能用（F12），而且只在 InstaBox 上跑，**不放到 Colab**（Colab 綁在維護者個人的 Google 帳號上）。
> - 使用量變大時，用配額、排隊與錯開排程來控制，而不是加機器。

### 5.3 InstaBox 帶來的功能限制

| 項目 | 免費版的影響 |
|---|---|
| 同時多人執行程式 | 需要排隊 |
| 每日啟動次數 | 最多 100 次；用完當天 `code_exec` 暫停，告訴使用者明天再試 |
| 喚醒延遲 | 第一個任務要多等機器開機的時間（**需要實測**） |

### 5.4 Colab Pro API（批次運算，H6）

2026-11 推出的 Colab API / MCP 端點可以用程式建立執行環境、執行程式碼、上傳下載檔案。我們用它跑**影片算繪、OCR、圖表**這類「批次、無狀態、程式碼是我們自己的」工作。

```
ComputeBackend（介面）
  ├─ colab（預設給 render_video / OCR / chart）
  ├─ instabox（給 code_exec）
  └─ disabled
任務：create_runtime → 上傳輸入檔 → execute_code（跑 repo 裡的固定腳本）
      → 下載結果 → delete_runtime（一定要刪，否則持續消耗運算單元）
```

| 規則 | 說明 |
|---|---|
| 只跑我們自己的程式 | 執行的是 repo 裡審查過的腳本；模型只提供資料（例如分鏡 JSON）。**不讓 Discord 使用者直接操作執行環境**，也不在上面提供任何網頁服務（Colab 條款禁止） |
| 600 秒切斷 | 單次 `execute_code` 超過 600 秒會回 `DEADLINE_EXCEEDED`，但程式繼續跑；用同一個 `executionId` 重新呼叫接回 |
| 檔案傳輸 | 經由執行環境的 contents API，每次請求上限 50 MB，更大就分塊；token 約 1 小時過期 |
| 授權 | 維護者 Google 帳號的 OAuth refresh token，scope 只開 `colaboratory`，加上一個 GCP quota 專案。token 加密存放，只有 Developer 能更新 |
| 用完就刪 | 每個任務結束一定 `delete_runtime`；另有排程每 10 分鐘檢查一次，清掉沒被刪的執行環境 |
| 額度 | 每月運算單元有限：每個任務記錄消耗量，接近月額度時只保留給開發者，並私訊 Developer |
| 不能用時 | Colab 失敗或額度用完 → 回覆「影片 / OCR 功能暫時無法使用」，**不自動改用 InstaBox**（避免把 InstaBox 每日啟動次數耗光） |

**文件驗證結果（2026-12-04，查 Colab MCP reference、Google Cloud MCP 驗證文件、Colab FAQ、付費服務條款）**：

| 項目 | 結果 |
|---|---|
| 600 秒切斷與接回 | ✅ 文件明載：用同一個 session + `executionId` 重送就會接回；**沒帶 `executionId` 重送可能讓程式跑兩次**，所以一定要帶 |
| 同一 session 的呼叫 | 一次只跑一個，平行呼叫只會排隊、可能逾時 → 一個任務一個 session |
| 檔案傳輸 | ✅ 每次請求 50 MB，用 `chunk` 參數分塊；傳輸 token 約 1 小時過期 |
| 建立執行環境 | 文件只說「慢而且有配額」，同時能開幾個沒有數字；開太多會回 `FAILED_PRECONDITION` → **同時只開 1 個**，任務排隊 |
| 執行環境壽命 | Pro 沒寫明確上限（FAQ 說「不公開」；Pro+ 最長 24 小時）；閒置會被收掉 → 用完就刪本來就是我們的做法 |
| Service account / API key | **文件沒寫 Colab 是否接受**；工具都是操作「使用者的」執行環境 → 先照原計畫用維護者 OAuth refresh token |
| OAuth scope | Colab 的 reference 沒列出 → 要實測 |
| 運算單元消耗 | 官方沒公開 CPU / T4 每小時的費率 → 要實測 |
| 安裝 ffmpeg 等套件、對外網路 | 文件沒寫 → 要實測 |
| **條款** | ⚠️ **有風險**，見下方 |

**條款風險**：付費服務條款禁止「把付費服務轉售、出租或再授權給第三方」、「做和 Colab 互動式運算無關的檔案代管、媒體服務或其他網頁服務」，以及「用 Google 未授權的方式存取」；FAQ 也說 Colab 優先服務「正在 notebook 裡寫程式的使用者」。官方 API 本身是授權的存取方式，但**幫其他 Discord 使用者算影片、做 OCR 是否算「媒體服務 / 給第三方使用」，文件沒有定義**。因此：

1. Colab 只當作**可以隨時拿掉的加速後端**，`ComputeBackend` 必須能設成 `disabled`，影片 / OCR 停用時 bot 其他功能完全不受影響（目前設計已符合）。
2. 內測模式開啟時（F10）只開給內測名單；公開前由維護者再判斷一次，必要時改用其他付費運算或關閉影片功能。
3. 不把 Colab 產出的檔案放在 Colab 上給人下載（不做「檔案代管」），一律傳回 bot 再上傳 Discord。

**還要實測**（需要維護者本人登入 Google 完成 OAuth）：scope、建立執行環境的等待時間、CPU 執行環境的運算單元消耗、安裝 ffmpeg / MoviePy / Noto Sans TC 的時間。

### 5.5 Cloudflare Workers：一次性加密輸入網頁（F11）

主機不能對外開網址，所以「使用者在網頁上輸入密碼」這件事放在 Cloudflare Workers：

```
bot 產生一次性 token + 自己的公鑰 → 卡片給連結 https://<worker>/s/<token>（10 分鐘有效）
使用者打開網頁 → 輸入帳密（欄位有遮蔽）→ 瀏覽器用 bot 的公鑰加密（WebCrypto）
  → Worker 只暫存「密文」（KV / Durable Object，取回或逾時即刪）
bot 每幾秒主動向 Worker 取回密文（主機只需要對外連線）→ 用私鑰解密 → 存入鑰匙圈或直接使用
```

- Worker **看不到明文**：加密在使用者的瀏覽器中完成，私鑰只在 bot 主機上。
- token 只能用一次，取回後立即作廢；網頁顯示要登入的網域，讓使用者確認。
- 程式放在 repo 的 `workers/secure-input/`，用 `wrangler` 部署；CI 同樣要跑測試。

## 6. 建置與部署流程

**主機是 NyankoHost 的 Pterodactyl 面板**（2026-12-04 確認，H9）：
- Docker 映像只能從面板的清單選（目前是 Python 3.12），**不能用自己的映像**。
- 啟動指令是固定的：（開了 Auto Update 時）`git pull` → `pip install -U --prefix .local -r requirements.txt` → `python /home/container/main.py`。
- 面板不能自訂環境變數，只有這個 egg 的固定變數（Git 網址、分支、token、requirements 檔名、入口檔名等）。

所以部署方式是 **「主機自己 git pull」**，不是推映像。**目前沒有任何部署用的 GitHub Actions workflow**（`.github/workflows/` 只有 `ci.yml`），也不新增：發布是人工操作。

| 主機 | Git Branch | Auto Update | 什麼時候更新 |
|---|---|---|---|
| **測試主機**（H10） | `main` | 開啟 | 想測最新的 `main` 時，在面板按重啟 |
| **正式主機** | `deploy` | 開啟 | **只有人工發布時**：先把 `deploy` 快轉到要發布的 commit，再在面板按重啟 |

正式主機追的是 `deploy`，不是 `main`。所以 PR 自動合併到 `main`、或正式主機因為當機自動重啟時，都**不會**拉到沒有發布過的程式。

**人工發布**（由人類決定；AI 只在人類明確要求時代為執行，`AGENTS.md` §7）：

```bash
git fetch origin
git push origin origin/main:deploy     # 快轉 deploy 到目前的 main（也可以指定某個 main 上的 commit）
```

然後到 Pterodactyl 面板按 **Restart**：主機 `git pull` → `pip install` → 啟動。

發布新版本時（#647）：先用 PR 更新 `CHANGELOG.md` 與版本號（`pyproject.toml`、`src/shield_ai/__init__.py`、`uv.lock`），合併後先 `git fetch origin`，在合併的 commit 打標籤（`git tag -a v2.0.0-pre.1 <合併的 commit SHA>`），再推標籤。

**回滾**：主機用 `git pull` 更新，把 `deploy` 倒退它是拉不到的（`deploy` 也禁止 force push）。所以回滾是在 `main` 上 `git revert` 有問題的 PR（走一般 PR 流程），再照上面發布一次。緊急時先在面板按 **Stop**，止血後再處理。

| 項目 | 做法 |
|---|---|
| 面板設定 | Auto Update 開啟；Git Repo Address 填 repo；Git Branch 依上表；Git Access Token 用 **fine-grained PAT，只給這個 repo 的 Contents 唯讀** |
| 入口 | repo 根目錄放一個很薄的 `main.py`：檢查 Python 版本 → 準備 Obscura（見下）→ `from shield_ai.__main__ import main; main()`。開發時仍用 `uv run python -m shield_ai` |
| 相依 | 開發用 uv 管理；CI 用 `uv export --no-dev --no-hashes -o requirements.txt` 產生**鎖死版本**的 `requirements.txt` 並提交，CI 檢查它和 `uv.lock` 一致。主機的 pip 只裝這份清單 |
| 祕密設定 | 面板不能設環境變數 → 用面板的 Files（或 SFTP）在 `/home/container/.env` 放金鑰；`.env` 在 `.gitignore`，`git pull` 不會覆蓋 |
| 不能被 git 動到的東西 | `data/`（DB、profile、鑰匙圈）、`.env`、`.local/`、`bin/`（Obscura）全部列在 `.gitignore`。主機上**不要手動改任何受版控的檔案**，否則 `git pull` 會失敗、跑到舊版 |
| Obscura | 150 MB 不放進 git。`main.py` 啟動時檢查 `bin/obscura`：沒有或版本不對，就從 GitHub Release 下載指定版本，**比對寫死在程式裡的 SHA256**，對了才解壓到 `bin/`；`BROWSER_BACKEND=disabled` 時完全不下載 |
| DB migration | 必須能向後相容一個版本（Alembic 不做破壞性變更），revert 回滾時舊版程式仍能讀新的 DB |
| 每日排程 | 面板的 Schedules 可以設每天凌晨重啟一次（清記憶體碎片）；備份仍由 bot 自己傳 R2（面板 Backups 在免費節點可能有限額，不依賴它） |

**測試主機第一次設定**（Phase 0，#16）：
1. Discord Developer Portal：建立測試用的應用程式，取得 bot token；邀請時勾 `bot` 與 `applications.commands`。Phase 0 **不需要**開 Message Content Intent（Phase 1 的 `&問` 才需要）。
2. 面板 Startup：Git Repo Address 填 repo、Git Branch 填 `main`、Git Access Token 填唯讀的 fine-grained PAT、入口檔名 `main.py`、requirements 檔名 `requirements.txt`、Auto Update 開啟。
3. 面板 Files：在 `/home/container/.env` 填 `DISCORD_TOKEN`、`MASTER_KEY`（`python -c "import secrets; print(secrets.token_urlsafe(32))"`）、`DEV_GUILD_ID`（測試伺服器 ID，指令會立刻出現）。
   模型的金鑰依廠商填 `<廠商>_API_KEYS`（`.env.example` 有完整清單，#104）。最少填 `DEEPSEEK_API_KEYS` 與 `NVIDIA_NIM_API_KEYS`（內容審查，02 §4.5；**測試與正式主機必填**：`APP_ENV=production` 沒有審查模型時 Agent 拒絕回答；本機開發沒填時審查關閉），要搜尋功能再填 `EXA_API_KEY`，要天氣工具再填 `CWA_API_KEY`。
4. 按 Restart → 主控台出現 `… INFO    [__main__] 啟動 …`（開頭是台灣時間，含 Python 與 glibc 版本）與「已同步指令」 → 在測試伺服器輸入 `/ping`，回「pong」。再重啟一次，日誌應該是「指令定義沒有變更，略過同步」。

**連到自架的 SearXNG**（選用，#639）：
1. `.env` 填 `SEARXNG_URL`（SearXNG 在 Tailscale 裡的位址，`http://100.x.y.z:8080`）與 `TAILSCALE_ENABLED=true`，按 Restart。
2. bot 會下載官方的 Tailscale（版本與 SHA256 寫死在 `app/tailnet.py`）放到 `bin/tailscale/`，用不需要 root 的 userspace 模式在背景啟動。第一次啟動時主控台會出現 `tailnet_login_needed` 和一個網址，由 Tailscale 的管理員打開授權；出現 `tailnet_connected` 就是連上了。
3. 身分存在 `data/tailscale/`，重啟不用再登入。**這個資料夾等同這台裝置的鑰匙，不要外流**；不用了就在 Tailscale 後台移除裝置。
4. 在 Tailscale 的存取規則只允許 `tag:shield-bot` 連 `tag:shield-search` 的那一個連接埠。bot 這邊不接受任何連入，proxy 只聽 127.0.0.1。
- 記憶體約多 34 MiB、磁碟約多 75 MiB（在搜尋主機上量的）；下載時暫時再多 40 MB。
- 連不上時只記 `tailnet_failed`，5 分鐘後再試，搜尋改用 Exa。拿掉 `TAILSCALE_ENABLED` 與 `SEARXNG_URL` 再重啟就回到只用 Exa。

- 磁碟目標：程式 + `.local` 相依 < 100 MB（§4 的預算）。CI 加一步：在乾淨的 python:3.12-slim 裡 `pip install --prefix` 後量大小，超過就失敗。
- 重啟前 bot 會收到 SIGTERM：停止接新任務，把進行中的任務狀態存進 DB，重啟後從 DB 恢復（等待回答中的任務不受影響，見 07 文件 §8）。
- Slash 指令只在需要時才同步，避免 v1 每次啟動都同步：啟動時讀取 Discord 上目前的指令，程式的定義和 Discord 上的指令都跟上次同步後一樣就略過；換過 token、或指令被別的程式蓋掉時會重新同步（#649）。
- 開發環境：每位協作者在自己的電腦上跑 `uv run python -m shield_ai`，搭配本機 SQLite。瀏覽器可以用 `BROWSER_BACKEND=local`（本機 Chrome）或 `disabled`；`code_exec` 可以不設定 InstaBox 金鑰，或使用各自的免費帳號。

## 7. 升級路線

| 觸發條件 | 升級 |
|---|---|
| 記憶體實測經常超過 300 MB | 主機升級到 1 GB，或檢查是否有洩漏 |
| 瀏覽器排隊經常超過 5 分鐘 / 使用者變多 | 調降每人瀏覽器配額、排程任務錯開時段；實測後評估同時 session 能否開到 2 個 |
| `code_exec` 用量讓 InstaBox 啟動次數不夠 | 調降每人次數；同一次喚醒連續處理佇列；常見需求改做成審查過的 Skill |
| SQLite 接近儲存上限（見 §4 的門檻）/ 需要多台 bot | 改用託管 Postgres |
| 單一行程撐不住（同時回合數經常滿） | 把 Agent worker 拆成獨立行程 + 訊息佇列（架構上 `agent/` 已經與 Discord 分離，可以直接拆） |

