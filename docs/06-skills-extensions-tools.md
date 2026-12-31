# 工具、Skills、擴充功能、連接器

> 決策（2026-12-04 與維護者確認）：權限**分層開放**。
> - 開發者：安裝程式型擴充、MCP 連接器。
> - 伺服器管理員：只能從已審核的市集裡啟用。
> - 一般使用者：可以建立純文字 Skill（要經過審查）。

## 1. 四個概念，先分清楚

| 概念 | 一句話 | 內容物 | 有沒有程式碼 | 誰能新增 |
|---|---|---|---|---|
| **Tool（工具）** | Agent 能呼叫的單一動作 | 名稱、參數 schema、實作 | 有 | 開發者（PR 或擴充） |
| **Skill（技能）** | 「遇到某類任務時該怎麼做」的說明書 | Markdown 指示、範例、可用工具清單、參考檔 | 使用者建立的**沒有**；開發者內建的可以附腳本（經 PR review，例如 `pdf`、`video-maker`） | 開發者、伺服器管理員、使用者（經審查） |
| **Extension（擴充）** | 打包好的功能組合 | 一組 Tools + Skills + 指令 + Hooks + 設定 | 有 | 開發者安裝，伺服器管理員可啟用 |
| **Connector（連接器）** | 外部服務的接入，例如 GitHub、Notion、Google 日曆 | 一個 MCP server，或 OAuth + 一組工具 | 在外部 | 開發者新增，使用者授權自己的帳號 |

這個分法參考的是 Claude（Skills、外掛市集、Connectors）、ChatGPT（Apps / Connectors）、Claude Code（plugins = 指令 + 子 Agent + hooks + MCP）。關鍵原則是：

> **Skill 是文字、Extension 是程式。** 文字可以開放給使用者寫，經過審查就好；程式只有開發者能裝。內建 Skill 附的腳本也算程式，所以只能由開發者透過 PR 加入。

## 2. Tools

### 2.1 工具目錄（規劃）

| 類別 | 工具 | 風險 | 階段 |
|---|---|---|---|
| **核心** | `plan`（待辦清單） | NONE | P1 |
| | `calculate`（AST 運算器） | NONE | P1 |
| | `current_time` | NONE | P1 |
| | `delegate`（派子 Agent） | NONE | P3 |
| | `ask_user`（向使用者提問 / 給選項按鈕，見 07 文件 §6） | NONE | P1（基本題型）/ P3（完整） |
| **資訊** | `web_search`（SearXNG 或 Exa） | READ_EXTERNAL | P1 |
| | `fetch_url` | READ_EXTERNAL | P1 |
| | `read_attachment`（讀附件、連結、Google 雲端檔案，可分頁，見 12 文件） | READ_EXTERNAL | P2 |
| **台灣在地** | `cwa_forecast`、`cwa_observation`、`ncdr_alerts` | READ_EXTERNAL | P2（從 v1 移植；`ncdr_suspensions` 無限期延後，見 03 Phase 2） |
| **創作** | `image_gen`、`image_edit`（`image` 角色的模型；提示詞先審查，圖片網址直接交給 Discord） | WRITE | P2 |
| | `create_file`（產出檔案附件：md / csv / py / html…，使用者要求時也能給 Word、Excel、PowerPoint，見 12 文件 §4.1–§4.3；長檔案用 `append` 分段接著寫，用 `replace` 只改其中一段） | WRITE | P2 |
| | `chart`（資料 → 圖表 PNG；在 Colab 執行環境中繪製，主機不裝 matplotlib） | WRITE | P4 |
| **Discord** | `discord_lookup`（用 ID 查使用者 / 伺服器 / 頻道的公開資訊；伺服器與頻道只限目前伺服器裡、提問者看得到的，#215） | READ_EXTERNAL | P2 |
| | `discord_read_history`（讀目前頻道近期訊息做摘要） | READ_EXTERNAL | P3 |
| | `discord_send` / `discord_poll`（不提供開討論串的工具，D4） | WRITE | P3 |
| | `discord_moderate`（禁言、刪訊息） | DANGEROUS | P4 |
| **記憶** | `remember`、`recall`、`forget` | WRITE | P2（F6） |
| **工作區** | `workspace_write` / `workspace_read` / `workspace_list` | WRITE | P3 |
| **執行** | `code_exec`（在 InstaBox exec 容器中執行 Python；只有 `code_exec` 使用名單中的人能用，F12） | DANGEROUS | P4 |
| | `render_video`（分鏡 JSON → MP4，在 Colab 執行環境中算繪，見 12 文件 §5） | WRITE | P4 |
| **瀏覽器** | `browser_navigate` / `snapshot` / `screenshot` / `extract`（個人雲端瀏覽器，見 08 文件） | READ_EXTERNAL | P4 |
| | `browser_click` / `type` / `select` / `scroll` | WRITE | P4 |
| | `browser_submit`（送出、購買、刪除、發布） | DANGEROUS | P4 |
| | `browser_login`（鑰匙圈登入，模型看不到密碼，見 08 文件 §4.2） | WRITE | P4 |
| **排程** | `schedule_task`（提醒、排程、監看；建立前一定要本人確認）、`list_tasks`（NONE）、`cancel_task` | WRITE | P4（主動型功能，旗標 `proactive`，#586） |

**子 Agent（#288）**：至少有一份有效宣告才提供 `delegate(agent, task)`。工具說明列出可選的 `name: description`。在 `/admin` →「🧰 功能與工具」→「🔀 派子 Agent」可關閉 `tools.delegate`，預設開啟。每步並行上限由 `max_delegates` 設定（預設 3，見 01 §5.6）。

研究員宣告 `web_search` 與 `fetch_url`。子 Agent 只能使用宣告與主 Agent 當步實際可用工具的交集，仍受功能旗標與核准規則限制。子任務不能暫停，不提供 `ask_user`、`delegate`、`plan`、`tool_search`、`use_skill`、`DANGEROUS` 或其他需要核准的工具。

### 2.2 工具的設計規則

1. **單一職責**：一個工具只做一件事，回傳精簡、給模型讀的文字。大型內容寫進工作區，只回傳路徑和摘要（Manus 原則：壓縮要可還原）。
2. **錯誤要能讓模型修正**：例如回傳「參數 region 必須是縣市名稱，可用值：…」，而不是丟 exception。
3. **工具清單順序固定**：停用的工具不從清單移除，而是在執行時拒絕，以保住 DeepSeek / Anthropic 的前綴快取。但如果停用是因為權限（例如使用者沒有該等級），就要從清單移除，避免模型一直嘗試。
4. **每個工具都有**：`risk`、`flag`、`timeout_s`、`parallel_safe`，以及 `tests/unit/tools/` 下的測試。

### 2.3 資訊取得策略：API 優先，瀏覽器最後

**決定：查資料沿用 API**（SearXNG / Exa 搜尋、CWA、NCDR 等），**瀏覽器只當最後手段。**

| 層級 | 工具 | 速度 | 成本 | 什麼時候用 |
|---|---|---|---|---|
| 1. 專用 API | `cwa_forecast`、`ncdr_alerts`… | < 1 秒 | 免費 / 極低 | 有專用 API 的資料（天氣、警特報） |
| 2. 搜尋 API | `web_search`（SearXNG，備用 Exa）＋打開前幾頁 | 2–10 秒 | SearXNG 免費，Exa 每次計費 | 一般查資料、找來源 |
| 3. 抓網頁 | `fetch_url`（aiohttp + netguard，在 bot 主機上） | 1–5 秒 | 幾乎免費 | 已經知道網址，且頁面是靜態 HTML |
| 4. 瀏覽器 | `browser_*`（主機上的 Obscura） | 數秒到數分鐘（要排隊） | 大量 token | 需要登入、需要互動、頁面靠 JavaScript 才能顯示內容 |

為什麼不全部改用瀏覽器：

- **慢**：主機同時只跑 1 個瀏覽器 session，要排隊。API 1–3 秒就回來了。
- **貴**：讀一個網頁的無障礙樹動輒數千 token，搜尋 API 回傳的是精簡摘要。
- **不穩**：CAPTCHA、版面改版、彈出視窗都會讓瀏覽器任務失敗。
- **占用名額**：瀏覽器是要排隊的共用資源，應該留給「只有瀏覽器做得到」的任務。

**自動升級規則**（寫在工具與 system prompt 中）：

- `fetch_url` 回傳內容太少（例如只有 `<div id="app">`，代表是 JS 渲染的頁面）或被擋（403 / 挑戰頁）時，工具結果會建議改用瀏覽器，Agent 再自己決定要不要升級。
- 使用者明確說「幫我登入 XX 看…」時，直接使用瀏覽器。
- 單回合問答**預設不用瀏覽器**；需要時，Agent 會先問「這需要開瀏覽器，可能要排隊，要繼續嗎？」

**供應商內建搜尋（選配）**：Grok、Gemini、Claude 的 API 都有內建網路搜尋。使用者選了這些模型時，開發者可以設定改用模型內建的搜尋（省下 Exa 費用），或繼續統一用 Exa（來源格式一致、方便計算配額）。預設統一用 Exa。

**`fetch_url` 在 512 MB 主機上的限制**：回應上限 8 MB（和附件相同）；用標準函式庫的 `html.parser` 串流轉成文字，不載入完整的 DOM、不新增相依（主機磁碟很小，09 §2）；每次只回傳 8000 字，結果尾端註明下一段的 `offset`，Agent 用 `offset` 再呼叫一次讀下一段。

**讀得到更多網頁**（#623）：

- **搜尋來源只給網址，內容自己讀**（#626）：來源可以替換（`tools/search.py`）。每次搜尋拿 10 筆，程式同時打開前面的網頁，打不開、和讀過的是同一篇時換下一個，直到讀到 5 頁；同一個網站最多 2 頁，每頁最多等 8 秒。每頁只給有關的段落，合計約 8000 字；其他結果列標題、網址與摘要，並標明哪些打不開。
- **先用自架的 SearXNG，Exa 當備用**（#639）：設定 `SEARXNG_URL` 才會用，沒填就只用 Exa。下列情況再問 Exa 一次，不多算搜尋次數：SearXNG 失敗、結果不到 5 筆、讀得到的網頁不到 3 頁（Exa 會附全文，補上打不開的網頁）。SearXNG 一次只送一個查詢，因為 DuckDuckGo 短時間搜太多次會要求真人驗證；擋掉的搜尋網站休息 5 分鐘，其他的照常問，連不到 SearXNG 時才全部休息、直接用 Exa。SearXNG 在私人網路裡，不對外開放；bot 主機沒有 root，由 bot 啟動 Tailscale、經過它在本機開的 proxy 連過去（`TAILSCALE_ENABLED`，09 §6）。日誌 `web_search_read` 的 `backup` 記錄為什麼用到 Exa（`failed`、`few_results`、`few_pages`），不記關鍵字。
- **SearXNG 先問 Yahoo**（#639，Leo 2026-12-26）：Yahoo 被擋或沒有結果才問 DuckDuckGo，兩個都不行才算失敗。原本每次同時問兩個，DuckDuckGo 連續搜三次就要求真人驗證。
- **搜尋語言依搜尋網站指定**（#657）：SearXNG 的 Yahoo 不分繁簡，指定 `zh-TW` 會變成只找簡體中文的網頁，所以 Yahoo 不限語言；DuckDuckGo 指定 `zh-TW`，Exa 告知使用者在台灣（`userLocation`）。
- **來源順序在 `/admin` 設定**（#657，Leo 2026-12-29）：「🧰 功能與工具」頁的「📰 來源順序…」，一行一個網域（子網域也算，同時符合時用最長的），存在 `runtime_settings` 的 `search_sites`，下一次搜尋就生效，讀不到時用上一次的。**優先**的最先讀；**往後排**的排在沒設定的後面；**最後才用**的平常只列標題，問過備用來源後還是不到 3 頁才打開；**不使用**的不讀也不列出。只有使用者明確要看時，模型才用 `web_search` 的 `all_sites` 查，或用 `fetch_url` 打開使用者給的網址，結果會附上說明。只看網址，分不出入口網站轉載的是哪一家。日誌 `web_search_read` 的 `first`、`last` 是各讀了幾頁，`dropped` 是濾掉幾筆。
- **預設用哪一個可以在 `/admin` 換**（#639）：「🧰 功能與工具」頁的「🔎 預設搜尋」選 SearXNG（預設）或 Exa，另一個當備用，補的條件一樣。存在 `runtime_settings` 的 `search_default`，下一次搜尋就生效；讀不到時先用 SearXNG。換成 Exa 時日誌的 `swapped` 是 `True`。
- **搜尋次數有上限**（#626）：一次回答最多 3 次（`max_searches`），載入 `deep-research` 時 8 次（`max_searches_research`），子 Agent 的算在一起。到上限後不執行也不扣點，還能用 `fetch_url` 打開網頁把回答寫完；每次搜尋結果後面會告訴模型還剩幾次。
- **開網頁不設上限，只提醒**（#639，Leo 2026-12-26）：一般問題用 `fetch_url` 開了 8 次之後，每一步附上一句提醒，請模型用手上的資料回答、查不到就直接說明；載入 `deep-research` 時不提醒。
- **搜尋時順便拿全文**：Exa 的搜尋價格包含前 10 筆的全文，不另外收費。先留在記憶體（`tools/pages.py`），網站擋掉自動讀取時才用它，並告訴模型可能不完整。`fetch_url` 一律先自己抓：實測 15 萬字的網頁，Exa 只給 1.8 萬字（#626）。自己抓到的不到它的一半時（驗證頁、靠 JavaScript 顯示的網頁），也改用它。
- **網頁只留正文**（#626）：不讀選單（`<nav>`、`role=navigation`）與整頁的頁尾；有 `<main>` 時只讀它；沒有 `<main>`、整頁只有一篇 `<article>` 而且佔一半以上時，只讀那一篇。剩下的太少（不到 500 字，又不到原本的一半）時多半是判斷錯了，改給範圍大一點的內容，最後是整頁。使用者訊息裡貼的連結用同一套。標題寫成 Markdown 的 `#`，和 Word 附件相同。
- **從很長的內容挑出有關的段落**（#626）：`fetch_url` 和 `read_attachment` 用 `find` 說要找什麼（`web_search` 用搜尋的關鍵字），拿到開頭、章節標題與相關的段落，合計最多 8000 字，每段附上 `offset` 可以接著讀。過半是連結的段落（延伸閱讀、熱門文章）分數打折，不會擠掉正文。用程式比對文字（`tools/passages.py`），不另外呼叫模型；找不到時給開頭，並請模型換個說法。附件挑出來的段落照樣要審查。
- **沿著連結點進去**（#626）：`fetch_url` 用 `links=true` 列出網頁上的連結（標題與網址），由模型決定要打開哪幾個；加上 `find` 只列標題相關的。連結很多的網頁（首頁、列表）會提示可以這樣用。不自動抓整個網站。
- **同一回合不重抓**：搜尋時打開過的、讀下一段、再讀一次都用同一份。下一個回合重新抓，才是最新的內容；監看每次都重新抓。全部合計最多 300 萬字，超過就丟掉最舊的。
- **PDF 與 Office 檔案**：和使用者附上的檔案用同一套讀法。
- **表明身分**：對外抓取的 `User-Agent` 寫明是 bot，並附上這個 repo 的網址；沒有聯絡方式時維基百科一律拒絕。網站用真人驗證擋下時不繞過。

## 3. Skills

### 3.1 格式

一個 Skill 就是一個資料夾。格式刻意跟 Claude 的 Agent Skills 相容，社群現有的 Skill 稍作調整就能用：

```
skills/
└── weekly-report/
    ├── SKILL.md            # 必要
    ├── template.md         # 選用：參考檔
    └── examples/           # 選用
```

```markdown
---
name: weekly-report
description: 當使用者要整理週報、工作摘要、進度報告時使用
tools: [discord_read_history, create_file]   # 此 Skill 用到的工具（載入時一起載入看得到的，不擴權）
model_role: default                          # 選用
version: 1.2.0
author: 123456789012345678
visibility: guild                            # private | guild | public
---

# 週報整理

1. 先問使用者要涵蓋的期間（若未提供）。
2. 用 discord_read_history 讀取指定頻道……
3. 依 template.md 格式產出，用 create_file 交付 .md 檔。
```

### 3.2 漸進式載入（Progressive disclosure）

Skill 數量多了以後，不能全部塞進 context。做法是：

1. System prompt 裡只放每個 Skill 的 `name + description`，一行一個。
2. 模型判斷需要時，呼叫 `use_skill(name)`，這時才把 `SKILL.md` 全文載入。
3. 參考檔（`template.md`）要等 Skill 指示時，才用 `use_skill(name, file="template.md")` 讀取：只能讀那個 Skill 自己資料夾裡的文字檔（擋 `..`、絕對路徑、連結）。`workspace_read` 做好之前先用這個（#280）。
   - 載入過的 Skill 在同一回合（`ask_user`、核准暫停時跟著回合狀態存）與同一段對話之後的回合保留，和 `tool_search` 載入的工具同一套；之後的回合會再帶一次全文。新對話從頭開始。
   - 內建 Skill 放 `src/shield_ai/skills/builtin/<name>/`，啟動時從檔案讀一次，不進 DB；格式不對的（frontmatter、`name` 和資料夾不同名、宣告了沒註冊的工具、超過長度上限）記 warning 並略過。
   - `model_role` 目前只讀不用（換模型要動到路由，等有需要的 Skill 再做）；`visibility`、`author` 不讀。
   - 使用者自建的 Skill 存在 `skills` 資料表，沒有參考檔、不宣告工具（§3.4，#322）。
4. Skill 數量超過約 50 個時，先用 Jev / 小模型預篩相關的 Skill，再放進清單（見 `05-model-management.md` §6）。

### 3.3 使用方式

- 自動：Agent 判斷適用時自己載入。
- 手動：`/技能 執行 weekly-report`（前綴：`&技能 執行 weekly-report`）。不支援在一般訊息裡打 `#weekly-report` 觸發（D8：所有輸入都要透過指令或元件）。
- 管理：`/技能 列表`、`/技能 建立`（輸入框）、`/技能 編輯`、`/技能 分享`。

> **目前進度（#280、#288）**：已內建 `translate`、`taiwan-weather-brief`、`code-helper`、`deep-research` 與四個文件 Skill `pdf`、`docx`、`xlsx`、`pptx`（#282，12 文件 §4），並完成 `/技能 列表`（ephemeral）與 `&技能`（直接回覆在頻道）。
>
> `deep-research` 由**主 Agent 自己做**，不派研究員（#617）：一個任務同時只佔供應商的一個名額，留給其他人用；比較慢，Leo 決定沒關係。題目拆成 3～5 個部分，查完一個部分就用 `create_file` 寫進 Markdown 報告，再查下一個；工具結果之後會被壓縮，寫進檔案的內容不會不見。逐點附來源連結（不用編號：分段寫會對不上），全部完成後檢查一次，用 `replace` 修正。聊天室的回答要能單獨看懂重點，不能只說報告已附上（#597）。網頁都視為不可信資料。缺少 Exa 金鑰時無法搜尋，可讀取使用者提供的連結。研究員（`delegate`）仍然保留給其他情況。
>
> Skill 宣告的工具對照 `tools/registry.py` 的 `SKILL_TOOL_NAMES`（`TOOL_NAMES` 加上 Agent 動態提供的 `delegate`）檢查。工具當下不可用仍可載入 Skill，實際使用仍受權限與開關限制。
>
> `/技能 執行 名稱:<技能> 內容:<文字>`（前綴 `&技能 執行 <名稱> <內容>`）已完成（兩邊在 #280 確認）：和 `/問` 相同（卡片、權限、配額、審查），只是 `InboundMessage.skill` 讓 Agent 在第一步之前就載入那個 Skill，效果和模型自己呼叫 `use_skill` 相同（全文標成使用者提供的指示、只帶出看得到的工具、同一段對話之後的回合保留）。名稱不存在時回覆「沒有這個技能」，不送進模型、不計用量。Slash 的名稱是自動完成；內容不填會開可以換行的輸入框。前綴少了名稱或內容時回覆用法。`建立`、`編輯`、`分享` 見 §3.4。

### 3.4 使用者建立 Skill 的審查流程

```
使用者 /技能 建立
  → 自動檢查：格式、長度與數量上限、內容審查（違規內容）
  → 通過後只有建立者能用
  → 申請分享給伺服器 → Developer 看過全文後核准（#651）
  → 申請公開到市集 → 市集開始做時（P5）再一起做
```

> **目前進度（#322，兩邊確認）**：資料表、檢查、Agent 的載入（`skills/custom.py`）與 `/技能 建立`、`編輯`、`分享` 已完成。
>
> - `/技能 建立` 開輸入框填名稱、一行說明與步驟；沒有儲存時可以按「繼續編輯」，不用重打。`/技能 編輯` 選自己的 Skill 後修改或刪除（刪除要再確認一次）。前綴 `&技能 建立`、`&技能 編輯` 回覆請改用 Slash 指令。
> - `/技能 列表` 分成內建的、自己的（含這個伺服器的審核狀態）和這個伺服器核准的（ephemeral）；`&技能` 回覆在頻道裡，只列內建的。`/技能 執行` 的名稱是自動完成，包含自己的和這個伺服器核准的。
>
> - 名稱 1～32 個字，可以用文字（含中文）、數字、`-`、`_`，不能有空白（前綴指令用空白分隔），也不能和內建 Skill 相同；說明一行、最多 100 字；內容最多 4,000 字；每人最多 10 個。
> - 建立與編輯時，名稱、說明與內容都經過內容審查，審查無法使用時不儲存（fail-open 期間也一樣）；違規照一般輸入寫入審查事件、計入違規次數。審查擋的是違規內容，不保證擋得住 prompt injection。
> - Agent 每回合開始時讀這位使用者的 Skill，和內建的一起列出；同名時自己的優先。刪除之後，下一回合就不再帶入。讀不到時只用內建的，照常回答。
> - 功能旗標 `skills.user`（`/admin` 功能旗標頁的「使用者自建技能」）關掉時，所有自建的 Skill 都不載入、不能再建立，內建的不受影響；已經有的仍可編輯與刪除。
> - 「匯出 / 刪除我的所有資料」包含自己的 Skill，以及分享到伺服器的副本。
> - **分享到伺服器**：
>   - 在輝盾所在的伺服器用 `/技能 分享` 送審；Developer 在 `/admin` →「🛡️ 審查」→「🧩 技能審核」看完整內容後核准或拒絕，每次按按鈕都再檢查權限。
>   - 送審時存一份內容副本。核准後再編輯，伺服器用的仍是核准過的那一份；要更新就重新送審，審核期間舊版照用。
>   - 核准、拒絕只限 Developer（#651：任何人都能在自己的伺服器當管理員，等於核准自己寫的）；下架 Developer 與有「管理伺服器」權限的人都可以，管理員在 `/伺服器設定` 的「🧩 技能」頁操作。都寫入稽核（只記編號，不記內容）。
>   - 同一個伺服器裡核准的名稱不能重複，每個伺服器最多 20 個。刪除自己的 Skill 時，分享的副本也一起刪。
>   - 只在那個伺服器能用，私訊與其他伺服器都用不到。同名時依序是自己的、內建的、伺服器的。
>   - **套用別人分享的 Skill 時，這回合不能寫入記憶**，和讀到外部內容相同（10 文件 §4.1）。

Skill **不能擴權**：載入 Skill 時，它宣告的 `tools` 裡**目前看得到的**工具一起載入（延遲載入的工具不用再 `tool_search`）；被功能旗標關掉、權限不足的工具不會因此出現。載入 Skill 不會拿掉其他工具（#280 第 1 點，取代 #253 第 4 點「只能縮小可用工具」的寫法）。Skill 文字在 context 中標記為「使用者提供的指示」（`<skill_instructions>`），優先順序低於 system prompt 與安全規則。

### 3.5 內建 Skills（第一批規劃）

| Skill | 用途 |
|---|---|
| `deep-research` | 多來源搜尋 → 子 Agent 平行研究 → 補查 → 聊天室放重點、附有來源的報告檔 |
| `summarize-channel` | 摘要頻道的近期討論 |
| `taiwan-weather-brief` | 整合預報、觀測、警特報的天氣簡報 |
| `code-helper` | 寫程式、解釋程式、除錯，以檔案附件交付 |
| `translate` | 翻譯並保留格式 |
| `image-studio` | 生圖提示詞優化 + 生成 + 修圖流程 |
| `event-planner` | 建立 Discord 活動、投票、提醒 |
| `pdf` / `docx` / `xlsx` / `pptx` | 閱讀文件：分頁、表格、大綱、找特定段落（12 文件 §4）；`xlsx`、`pptx` 也教怎麼做 Excel 檔與簡報（§4.2、§4.3） |
| `video-maker` | 用程式產生影片：寫分鏡 → 準備素材 → `render_video`（12 文件 §5） |

> 內建 Skill 只能透過 PR 加入。`pdf`、`docx`、`xlsx`、`pptx` 沒有附帶腳本，只教 Agent 怎麼用 `read_attachment` 讀；`video-maker` 會附帶腳本。

## 4. Extensions（擴充功能）

### 4.1 結構

```
extensions/
└── github/
    ├── extension.yaml
    ├── tools/              # Python：@tool 實作
    ├── skills/             # 附帶的 Skills
    ├── commands.py         # 選用：額外的 Slash 指令
    └── hooks.py            # 選用：事件鉤子
```

```yaml
# extension.yaml
name: github
version: 0.3.0
description: 查詢 GitHub issue / PR、產生 release note
requires:
  shield_ai: ">=2.1,<3"
permissions:                  # 必須宣告，安裝時顯示給開發者確認
  network: [api.github.com]
  tools_risk_max: WRITE
  discord: [send_messages]
  storage: own_namespace      # 只能存取自己命名空間的資料
config_schema:
  token_env: { type: string, required: true }
```

### 4.2 Hooks（事件鉤子）

參考 Claude Code 的 Hooks 設計。擴充可以掛在以下事件上：

| 事件 | 可做的事 |
|---|---|
| `before_turn` | 加入額外 context、拒絕請求 |
| `before_tool_call` | 修改參數、要求核准、拒絕 |
| `after_tool_call` | 改寫結果、記錄 |
| `after_turn` | 記錄、觸發後續動作 |
| `on_schedule` | 定時執行（主動型功能用） |

### 4.3 信任模型

- 擴充是 **in-process 的 Python 程式，等同信任它**。所以只有開發者能安裝，而且安裝 = 一個 PR（放在 `extensions/`）或者指定 git commit hash。不能裝任意網址的程式碼。
- 宣告的 `permissions` 在執行期強制執行：網路請求經過 netguard 白名單，資料存取限制在自己的命名空間。
- 伺服器管理員只能在**開發者已安裝**的擴充中，選擇自己伺服器要不要啟用：`/伺服器設定` 的「擴充」分頁。

## 5. Connectors（連接器 / MCP）

- 內建 MCP client（官方 `mcp` SDK），支援 stdio 與 Streamable HTTP 兩種傳輸。
- 開發者新增：`/admin` 的「連接器與擴充」頁 →「➕ 新增」→ Modal 填名稱、網址、驗證方式（例如 Notion、OAuth），並可只開放部分工具（tool allowlist）。
- **使用者層級授權**：需要個人帳號的連接器（Google 日曆、Notion）由使用者自己走 OAuth 連結 `/連接 新增 notion`。token 加密保存，使用者可隨時 `/連接 移除`。
- MCP 工具預設風險等級是 `READ_EXTERNAL`。MCP server 標註為寫入的工具（或開發者手動標記的）會升為 `WRITE` / `DANGEROUS`，需要核准。
- MCP 回傳內容一律視為不可信內容。

## 6. 市集（Marketplace）— 中後期

```
/伺服器設定 →「市集」分頁 → 瀏覽已審核的 Skills 與 Extensions（Extensions 僅列出已安裝者）
                          → 伺服器管理員啟用到自己伺服器
```

每個項目都顯示：作者、版本、需要的工具 / 權限、使用次數、審核狀態。版本更新如果擴大了權限，需要重新核准。

## 7. 相關資料表

```
skills(id, owner_id, name, description, body, created_at, updated_at)      # 唯一：(owner_id, name)
skill_shares(id, skill_id, guild_id, status[pending|approved|rejected], name, description, body,
             requested_at, decided_by, decided_at)      # 送審時的內容副本
extensions(name, version, source_ref, enabled)
extension_enables(extension_name, guild_id)
connectors(id, name, transport, url, auth_type, tool_allowlist[], enabled)
user_connections(user_id, connector_id, token_encrypted, scopes, expires_at)
```
