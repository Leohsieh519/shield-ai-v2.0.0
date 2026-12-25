# 交互與介面設計（Components V2）

> 從使用者角度的完整流程見 [`11-user-flows.md`](11-user-flows.md)。
>
> 範圍：Agent 如何**問使用者問題**、如何**顯示計畫與進度**、如何**請求核准**，以及所有訊息的版面、狀態與元件規則。

## 1. 決策：全面採用 Components V2

**結論：採用。** v2 的 Renderer **只輸出 Components V2 訊息**，不再使用 Embed。

| | Embed（v1） | Components V2 |
|---|---|---|
| 版面 | 固定：標題 / 描述 / 欄位 | 自由組合：Container、Section、TextDisplay、Separator、MediaGallery、File、Thumbnail |
| 文字與按鈕 | 分開：按鈕只能排在訊息最下方 | **按鈕可以緊貼在對應的文字旁**（Section + accessory），適合「每個步驟旁邊一個按鈕」 |
| 圖片 | 每個 Embed 一張大圖 | MediaGallery 多圖排版 |
| 檔案 | 附件固定在訊息底部 | File 元件可以放在版面中任何位置 |
| 狀態色 | Embed 左邊的色條 | Container 的 `accent_color` |
| 上限 | 6000 字 / 10 個 Embed | **每則訊息 40 個元件（含巢狀）、所有 TextDisplay 合計 4000 字** |

discord.py 從 2.6 版開始提供 `discord.ui.LayoutView`、`Container`、`Section`、`TextDisplay` 等類別。

### 必須遵守的限制（設計已經考慮進去）

1. **同一則訊息不能混用**：Components V2 訊息不能帶 `content`、`embeds`、`stickers`、`poll`。一則訊息送出後就**不能在 V1 和 V2 之間切換**。所以 Renderer 只走 V2，不做混合。
2. **4000 字是整則訊息合計的上限**。長回答要拆成多則訊息，或改用檔案交付（見 §5.3）。
3. **40 個元件上限**。計畫最多顯示 10 個步驟，其餘摺疊；工具活動紀錄只顯示最近 3 筆。
4. **Interaction token 只有 15 分鐘有效**。所以在 bot 能發訊息的地方（bot 在的伺服器、私訊），Slash 指令只用 interaction 回一則簡短確認，**卡片由 bot 另外發送**，不受限制（D13）；只有 bot 不在的地方與 ephemeral 才轉私訊交付（D6）。完整對照表見 [`11-user-flows.md`](11-user-flows.md) §3.4。前綴指令的卡片是 bot 自己發的訊息，沒有這個限制。
5. **3 秒內必須回應 interaction**。所有按鈕和指令一律先 `defer`，再處理。
6. **編輯有速率限制**。同一則訊息的編輯要節流，每 1.2 秒最多一次，而且只在內容真的變了才送出。
7. **推播通知預覽**：V2 訊息沒有 `content`，手機通知和回覆引用會顯示什麼**需要實測**。如果效果不好，就讓「Agent 有問題要問你」這類訊息另外補一則純文字 ping。

## 2. 設計原則

1. **一次指令只有一張卡片**（D4）：計畫、進度、提問、核准、最終結果，都在同一張卡片上原地更新，不開討論串、不洗版。只有內容超過單則訊息上限時，才在下方補發接續訊息（§5.3）。
2. **使用者永遠知道 Agent 在做什麼**：目前步驟、正在用哪個工具、已花多久，都要看得到。
3. **使用者永遠可以插手**：隨時可以停止、暫停，或用「💬 補充指示」按鈕（Modal）補充。
4. **按鈕優先、Modal 補充**：每個問題都有選項按鈕；需要自由輸入時，用「其他…」開 Modal。不使用「直接打字就被當成回答」的設計（D8：所有輸入都要透過指令或元件）。
5. **公開與私密分清楚**：管理、設定、詳細資訊用 ephemeral（只有本人看得到）；任務卡依指令觸發的地方公開顯示。
6. **重啟也不壞**：所有按鈕在 bot 重啟後仍然可以按（見 §8）。

## 3. 卡片類型總覽

| 卡片 | 用途 | 可見度 | 狀態色 |
|---|---|---|---|
| **回答卡** | `/問`、`&問` 的回覆；簡單問題就停在這個型態 | 公開 | 無色 / 灰 |
| **任務卡** | 同一張回答卡在 Agent 判斷為長任務時**原地升級**：計畫 + 進度 + 控制鈕 | 公開 | 依狀態變化（§4.2） |
| 提問區塊 | `ask_user` 的問題，**嵌在同一張卡片中** | 公開（只有下指令的人能回答） | 紫 |
| 核准區塊 | 危險工具執行前請求允許，**嵌在同一張卡片中** | 公開（可設定改成私訊） | 橘 |
| 結果區塊 | 任務完成：摘要 + 產出檔案 + 後續建議，**取代進度區塊** | 公開 | 綠 |
| 錯誤狀態 | 失敗、被拒、配額用完 | 同一張卡片 | 紅 |
| **詳情面板** | 工具紀錄、token、費用、模型 | Ephemeral | — |
| **選擇器** | `/模型`、`/助理`、`/技能` | Ephemeral | — |
| **管理面板** | `/admin`、`/伺服器設定`、`/設定`（多頁） | Ephemeral | — |

## 4. 任務卡：計畫與進度

### 4.1 版面

```
┃ 🧭 研究台灣 2026 年 AI 政策並整理成報告           （Container，accent = 執行中的藍）
┃ ───────────────────────────────────────────
┃ 計畫  2 / 5
┃ ✅ 確認研究範圍與時間區間
┃ ✅ 搜尋官方政策文件
┃ ⏳ 平行研究：產業補助 / 人才 / 法規    ← 目前步驟（粗體）
┃    └ 🔎 web_search「數位發展部 AI 補助 2026」
┃    └ 🤖 子任務「法規」由 researcher 處理中
┃ ⬜ 交叉比對來源
┃ ⬜ 產出報告檔案
┃ ───────────────────────────────────────────
┃ -# ⏱ 1 分 42 秒 ・ deepseek-flash ・ 步數 6/12 ・ 約 NT$0.8
┃ [⏸ 暫停] [⏹ 停止] [💬 補充指示] [📋 詳情]
```

| 區塊 | 使用的元件 |
|---|---|
| 標題 | `TextDisplay`（`### 標題`） |
| 計畫清單 | 一個 `TextDisplay`（markdown 列表），所有步驟合在一個元件，節省元件數 |
| 目前活動 | `TextDisplay`，最近 3 筆工具活動 |
| 頁尾 | `TextDisplay`（`-#` 小字）；模型寫成 `供應商/模型`，例如 `aither/Nova`（#617） |
| 控制鈕 | `ActionRow` + 4 個 `Button` |
| 狀態色 | `Container(accent_color=...)` |

整張卡片大約用 10 個元件，遠低於 40 的上限，還有空間放提問或核准區塊。

### 4.2 任務狀態機

```
          ┌──────────── 補充指示 ─────────────┐
          ▼                                   │
 [規劃中] → [執行中] ⇄ [等待回答] / [等待核准]  │
             │  ▲          │                   │
          暫停│  │繼續       │逾時 → 依設定      │
             ▼  │          ▼                   │
           [已暫停]      [已取消] ←── 停止 ────┘
             │
 [執行中] → [完成] / [失敗] / [已達上限]
```

| 狀態 | 圖示 | accent 顏色 | 控制鈕 |
|---|---|---|---|
| 規劃中 | 🧭 | 灰藍 | 停止 |
| 執行中 | ⏳ | 藍 | 暫停、停止、補充指示、詳情 |
| 等待回答 | ❓ | 紫 | 停止（問題區塊另有自己的按鈕） |
| 等待核准 | 🛡️ | 橘 | 停止 |
| 已暫停 | ⏸ | 灰 | 繼續、停止 |
| 完成 | ✅ | 綠 | 詳情、再做一次、存成 Skill |
| 失敗 | ❌ | 紅 | 重試、詳情 |
| 已達上限 | ⚠️ | 黃 | 繼續（再給 N 步）、總結目前結果 |

> 顏色只是輔助，每個狀態一定也有圖示和文字，這樣色盲使用者或通知預覽中也看得懂。

**目前做到的（#259）**：有計畫的卡片顯示標題列狀態（圖示＋顏色）、執行中的「用了 N 次工具 ・ 已 X 秒」（跟著卡片更新刷新，不為了時間另外編輯訊息；事件沒有步數的邊界，所以顯示工具次數）、計畫、最近 3 筆工具活動；執行中有「⏸ 暫停」「⏹ 停止」「💬 補充指示」（寫在 interaction 回覆上的卡片沒有暫停與補充指示，因為 15 分鐘後就改不了）。暫停在這一步做完後生效，卡片變成「⏸ 已暫停」＋「▶ 繼續」「⏹ 停止」。補充指示用 Modal 輸入：執行中的先暫停、等卡片停下，再帶著指示繼續；暫停中的直接帶著指示繼續。完成時計畫收成「✅ 已完成 N / M 個步驟」。步數用完時維持自動總結，頁尾標「⚠️ 已達上限」（「再給 N 步」先不做）。規劃中、等待核准、詳情、再做一次、存成 Skill、重試還沒做。

**bot 重啟（#255）**：重啟時還在「執行中」的任務一律改成「已暫停」，不自動重跑（有副作用的工具可能被呼叫兩次）。卡片換成計畫＋「⏸ bot 重新啟動，已暫停」＋「▶ 繼續」「⏹ 停止」（`custom_id`：`sa:1:task:{session_id}:proceed|stop`），只有提問者能按（從 DB 讀 Session 判斷）。之前串流到一半的答案文字不顯示（有輸出審查時，答案要審查通過才顯示）。暫停 24 小時後過期。寫在 interaction 回覆上的卡片（bot 不能自己發訊息的地方）15 分鐘後就改不了，重啟後不能繼續。

委派子 Agent 時，主卡片的最近活動會顯示「🔀 派子 Agent…」與「🔎 研究員 › 網路搜尋…」「🔎 研究員 › 讀取連結…」。沿用 `ToolCallStarted` / `ToolCallFinished`，工具名稱加上子 Agent 前綴（例如 `researcher › web_search`），呼叫 ID 加上委派呼叫的 ID，讓並行活動能各自配對。只顯示活動，不顯示參數、子任務中間回答或工具結果，也不另開卡片（#288）。

### 4.3 更新規則

- **事件驅動**：Agent 主迴圈吐出的 `PlanUpdated`、`ToolCallStarted`、`ToolCallFinished`、`StateChanged` 事件會進入**卡片狀態**，Renderer 依卡片狀態重新產生整張卡片。
- **節流**：同一張卡片每 1.2 秒最多編輯一次。期間累積的事件會合併，只送出最後的狀態。
- **完成後收合**：任務完成時，計畫收成一行摘要（「✅ 已完成 5 個步驟，用時 3 分 10 秒」），下方換成結果區塊（摘要、檔案、後續建議），全部在同一張卡片上。

### 4.4 簡單問答（卡片不升級的情況）

簡單問題不顯示計畫，只顯示一行輕量狀態，答案出來後就被取代：

```
-# 🔎 搜尋中：「台中明天天氣」…        ← 工具執行時
（串流中的答案文字）▌                    ← 開始輸出後
```

Agent 呼叫 `plan` 工具（判斷為長任務）的那一刻，同一張卡片就**原地升級成任務卡**，不需要詢問使用者，也不會另發訊息。

## 5. 答案的呈現

### 5.1 串流

- 收到第一個文字片段時，就把狀態行替換成答案的 `TextDisplay`，並在結尾加上 `▌` 游標。
- 每 1.2 秒編輯一次。結束時移除游標，加上頁尾（模型、用時）。
- **思考內容**（`reasoning_delta`）預設不顯示，只顯示「💭 思考中…」。開發者可以開啟「顯示思考摘要」，摘要會放在詳情面板，不放在主訊息。

### 5.2 版面元素

| 內容 | 呈現方式 |
|---|---|
| 一般文字 / markdown | `TextDisplay` |
| 來源 | 頁尾上面用 `-#` 小字列出，例如「🔗 來源：bbc.com・cna.com.tw 等 8 頁」（#597）。由程式取自 `ToolResult.sources`（含研究員讀的）：讀過網頁時只列讀過的，否則列搜尋到的。每個網站列一次、連到第一個讀過的網頁，最多 5 個；只顯示網站名稱，因為網頁標題是沒審查過的外部內容。`/設定` 選「不用附」或卡片放不下時不列 |
| 生成的圖片 | `MediaGallery`（最多 10 張） |
| 程式碼 / 報告檔案 | `File` 元件，放在說明文字的正下方 |
| 後續建議 | 最多 3 個按鈕，例如「📊 做成表格」「🌐 翻成英文」，點了等於使用者送出那句話 |

### 5.3 超過長度時

```
≤ 3500 字      → 單則訊息
3500–12000 字  → 拆成多則訊息，在段落邊界切。程式碼區塊不可以從中間切斷，必要時重新開合 ```
> 12000 字     → 回覆一段摘要，全文以 .md 檔附上
```

拆成多則時，**第一則回覆使用者，之後每一則回覆上一則**（不再通知一次），有人插話也看得出是同一份回答；接續時沿著回覆往上讀回整份（最多 8 則，#608）。卡片寫在 interaction 回覆上時（D6）沒辦法指定回覆哪一則，只依序發出。

## 6. Agent 向使用者提問（`ask_user`）

### 6.1 工具定義

```python
class Option(BaseModel):
    label: str = Field(max_length=80)
    description: str | None = Field(None, max_length=100)
    recommended: bool = False

class Question(BaseModel):
    id: str
    prompt: str = Field(max_length=300)
    kind: Literal["single", "multi", "confirm", "text", "form", "file",
                  "user", "channel", "role"]
    options: list[Option] = []          # single / multi 用
    allow_other: bool = True            # 自動附加「其他（自己輸入）」
    fields: list[FormField] = []        # form 用，最多 5 個
    min_values: int = 1
    max_values: int = 1

class AskUserArgs(BaseModel):
    questions: list[Question] = Field(min_length=1, max_length=4)
    reason: str | None                  # 為什麼要問（顯示給使用者）
    timeout_minutes: int = 30
    on_timeout: Literal["use_recommended", "cancel", "keep_waiting"] = "use_recommended"
```

Agent 呼叫 `ask_user` 之後：
1. Session 狀態變成「等待回答」並存進 DB，**主迴圈停在這裡，不占用任何資源**。
2. 使用者回答後，答案組成 `tool_result`，主迴圈從斷點繼續。
3. bot 就算在這段期間重啟，也不影響。

### 6.2 題型與對應元件

| 題型 | 情境 | 選項少（≤ 5） | 選項多（6–25） |
|---|---|---|---|
| `single` | 選一個 | 一排 **Button**，推薦項用 primary 色並標「（推薦）」 | **String Select** |
| `multi` | 選多個 | String Select（`min_values` / `max_values`），關掉選單時送出（#265：不另外放「確認」按鈕，選到一半的狀態不用存在記憶體）；選了「其他…」開 Modal 補上自己輸入的 | 同左 |
| `confirm` | 是 / 否 | 兩顆 Button：✅ 確定 / ✖ 取消 | — |
| `text` | 需要自由輸入 | 一顆「✏️ 輸入回答」Button → 開啟 **Modal**（TextInput） | — |
| `form` | 一次要好幾個欄位 | 「📝 填寫」Button → Modal，每個欄位用 **Label** 包住 TextInput / Select / Checkbox（`fields` 最多 5 個：`id`、`label`、`kind`（`text` / `select` / `checkbox`）、`options`、`required`、`placeholder`）。答案是多行文字「欄位：值」，沒填的寫「（未填）」。`form` 占滿一個 Modal，**要單獨問**（#265） | — |
| `file` | 請使用者上傳檔案 | 「📎 上傳檔案」Button → Modal 中的 **File Upload**（`min_values` / `max_values`，最多 5 個）。檔案和一般附件走同一條路（netguard 下載、圖片審查 fail-closed、文字用 `read_attachment` 讀），答案是附件清單；通過審查的圖片改成文字描述接在答案後面。**要單獨問**（#265） | — |
| `user` / `channel` / `role` | 選 Discord 對象 | **User / Channel / Role Select**（`min_values` / `max_values`），答案只放 mention（`<@id>`、`<#id>`、`<@&id>`），不放別人自己設的名稱；模型要名稱時用 `discord_lookup` 查（#265） | — |

答案一律是文字（只有 `confirm` 是布林值），多個答案用「、」連起來，所以 `Agent.resume` 的答案型別不用改（#265）。好幾題時一個 Modal 一次填完，`multi` 與對象選單也放得進去。

**Modal 的寬度**：Modal 現在可以放 Label、TextDisplay、Select、Checkbox / Checkbox Group、Radio Group、File Upload。所以「一次問好幾題」可以整個放進一個 Modal，不必一題一題問。

限制（2026-12-04 驗證，Discord 官方元件文件）：Container、Section 只能用在訊息，**不能放進 Modal**；Modal 裡的元件不能設成停用；TextInput 只有 Short / Paragraph 兩種樣式，**沒有遮蔽密碼的樣式**。

### 6.3 提問卡版面

```
┃ ❓ 需要你決定幾件事                                  （accent = 紫）
┃ -# 為了讓報告符合你的需求
┃ ───────────────────────────────────────────
┃ **1. 報告要涵蓋哪段期間？**
┃ [2026 全年（推薦）] [只看下半年] [2024–2026] [其他…]
┃
┃ **2. 輸出格式？**
┃ [▼ 選擇格式：Markdown（推薦）/ PDF / 簡報大綱 / 表格 ]
┃ ───────────────────────────────────────────
┃ [✅ 送出]  [⏭ 用推薦值]
┃ -# 選「其他…」可以自己輸入 ・ 30 分鐘內未回覆將使用推薦值
```

- 選擇後，按鈕馬上變成已選樣式（例如 ✔ 加 success 色），讓使用者看到自己的選擇。全部回答完畢才啟用「送出」。只有一題時，選了就直接送出。
- 「其他…」會開 Modal 讓使用者自己輸入。
- **只有任務擁有者能回答**。其他人按下去會收到 ephemeral 提示：「這是 @某人 的任務」。
- **自由輸入走 Modal**：選「其他…」會開 Modal。不把使用者在頻道裡的下一則訊息當成回答，避免誤觸、也避免浪費 token。
- 回答完成後，提問區塊收成一行紀錄：「✔ 期間：2026 全年 ・ 格式：Markdown」。

### 6.4 什麼時候該問、什麼時候不該問

寫進 system prompt 的規則：
- **該問**：需求有多種合理解讀、而且會大幅改變結果；要做不可逆的動作；缺少必要資訊（例如期間、對象）。
- **不該問**：可以從上下文推斷的事；有合理預設值的事（直接用預設，並在結果中說明）；同一個任務已經問過的事。
- 單回合問答**盡量不問**，直接給出最合理的答案，最後再提供調整選項按鈕。

## 7. 核准卡

```
┃ 🛡️ 需要你的允許                                       （accent = 橘）
┃ Agent 想要執行：**code_exec**（在隔離容器中執行 Python）
┃ ```python
┃ import pandas as pd ...（前 15 行）
┃ ```
┃ -# 風險：DANGEROUS ・ 原因：分析你上傳的 CSV
┃ [✅ 允許一次] [✅ 本任務都允許] [✖ 拒絕] [👀 看完整內容]
```

- 「本任務都允許」只對**同一個工具 + 同一個 Session** 有效。
- 拒絕時，Agent 會收到「使用者拒絕了」的工具結果，可以改用其他做法。
- 核准者規則（觸發者本人 / 指定角色 / 開發者）依 `02-developer-controls-and-review.md` §3.3。
- 哪些操作要核准：`DANGEROUS` 一律要；開發者 / 伺服器可以把其他工具提升為要核准（02 文件 §3.3）；使用者可以在 `/設定` →「功能」選擇讓 `WRITE` 操作也先問自己（10 文件 §3）。使用者**不能**取消上層要求的核准。
- **目前的實作（#269）**：只有 `DANGEROUS` 要核准，核准者只限觸發者本人；同一步的其他工具照常執行，需要核准的一次只問一個（其餘交回模型等之後再呼叫）。參數預覽截斷到約 1,000 字、名稱像金鑰的欄位遮掉；預覽和理由是模型寫的，顯示前先經過輸出審查。等待狀態存在 `sessions`（`waiting_approval`），30 分鐘內沒有決定就過期，操作不執行（逾時視為拒絕）。每個決定寫進 `audit_log`（`action=tool_approval`）。要求核准時也寫一筆 `action=tool_approval_requested`，逾時的就是「有要求、沒有決定」。哪些呼叫要核准改由 `ApprovalPolicy` 決定（#279 PR C1，規則見 01 §6.2）；核准者（觸發者本人 / 指定角色 / 只限 Developer）在 `/伺服器設定` →「🛡️ 核准」設定，按下時在伺服器端檢查，不是核准者按的回 ephemeral 提示（#279 PR C2a）；工具覆寫在 `/admin` →「🧰 功能與工具」→「🛡️ 要核准的工具…」（全域）與 `/伺服器設定` →「🛡️ 核准」（伺服器），使用者在 `/設定` →「🧰 功能」開「✍️ 寫入前先問我」（#279 PR C2b）。「👀 看完整內容」等有實際的 `DANGEROUS` 工具再做。
- 核准區塊接在回答卡 / 任務卡下面（和提問區塊一樣），任務卡標題列是「🛡️ 等待核准」。按下後先回應 interaction，再在同一張卡片上接著畫，最上面留一行「✔ 允許一次」「✔ 本任務都允許」「✖ 已拒絕」。不是提問者本人按的回覆 ephemeral 提示，伺服器端從 DB 的等待狀態檢查；按鈕的 `custom_id` 不含提問者與工具呼叫，bot 重啟後照樣能按。
- **要本人確認的工具（`ToolSpec.confirm`，#586）**：目前只有 `schedule_task`。不管風險等級與核准設定，每次都要確認，而且只有提問者本人能按（伺服器的核准者設定不適用）。卡片顯示工具寫給人看的說明（內容、時間、下一次），不顯示工具名稱與參數；按鈕是「✅ 確認」「✖ 取消」，沒有「本任務都允許」。確認前就知道不能做的（例如時間已經過了）不出卡片，原因交回模型。

## 8. 按鈕在重啟後仍然有效

所有互動元件的 `custom_id` 都採固定格式，並用 discord.py 的 `DynamicItem` 依樣式比對註冊：

```
sa:{版本}:{動作}:{session_id}:{參數}      # 上限 100 字元
例：sa:1:ask:7f3a9c:q1=opt2
    sa:1:approve:7f3a9c:once
    sa:1:task:7f3a9c:pause
```

- Handler 是**無狀態**的：從 `custom_id` 解析出 session，再從 DB 讀狀態，所以 bot 重啟後舊按鈕還是能按。
- 每次處理都檢查：session 是否還存在、按的人是否有權限、目前狀態是否允許這個動作（例如已完成的任務不能再暫停）。如果不符合，回覆 ephemeral 說明。
- 格式帶版本號：之後改格式時，舊版按鈕可以回覆「這個按鈕已過期」。
- **管理面板例外**（`/admin`、`/設定`、`/伺服器設定`、`/記憶`）：面板是 ephemeral，只能靠 interaction 編輯，15 分鐘後就改不了，所以用一般的（非持久）view，不走 `DynamicItem`；14 分鐘後按鈕失效，重新下指令即可。`custom_id` 仍用同一個編碼：`sa:1:panel:{面板}:{頁}.{動作}`，例如 `sa:1:panel:admin:models.explore`；頁面選單的動作固定是 `page`。

### 8.1 多頁面板框架（`ui/panel.py`）

- `Page(key, label, emoji, visible(role) -> bool, render(view) -> 元件)`、`Panel(name, pages)`；`PanelView` 是面板本身，各面板繼承它，加上自己的資料與按鈕 callback。
- 面板是一個 Container：上面是目前這一頁的元件，下面是頁面選單。選單只列出這個角色看得到的頁；收到看不到的頁（偽造的值）時留在原本那頁。
- 子步驟（例如「🎭 角色」「➕ 新增模型」）另外開 ephemeral 訊息或 Modal，改完用 `PanelView.refresh()` 透過開面板的 interaction 重畫面板。
- 角色型別目前是 `panel.py` 裡的暫時 `Literal`，`control/access.py` 的 `Role` 定好後換掉（#118）。

## 9. 程式結構

```
src/shield_ai/adapters/discord/
├── ui/
│   ├── theme.py            # 顏色、圖示、文字常數（集中管理，方便改風格）
│   ├── cards/              # 純函式：卡片狀態 → LayoutView
│   │   ├── answer.py
│   │   ├── task.py
│   │   ├── question.py
│   │   ├── approval.py
│   │   ├── result.py
│   │   └── error.py
│   ├── panel.py            # 多頁 ephemeral 面板框架（§8.1）
│   ├── panels/             # 管理面板、設定、模型選擇器（多頁）
│   ├── budget.py           # 元件數 / 字數預算檢查，超過時自動摺疊或拆分
│   └── ids.py              # custom_id 編碼 / 解碼
├── renderer.py             # 訂閱 AgentEvent → 更新卡片狀態 → 節流編輯
└── interactions.py         # DynamicItem handlers → 呼叫 agent 的 resume / cancel / approve
```

- **卡片是純函式**：輸入卡片狀態（dataclass，和 `AgentEvent` 一樣只在程式內部傳遞、更新頻繁），輸出 `LayoutView`，不做任何 I/O。
- **快照測試**：把 `to_components()` 產生的元件 JSON 存在 `tests/unit/adapters/discord/ui/snapshots/`，用 `UPDATE_SNAPSHOTS=1 uv run pytest` 更新（不另外加 pytest-snapshot，主機磁碟很小）。改版時 PR 可以看到 JSON 差異；另外測試元件數 ≤ 40、字數 ≤ 4000。
- **`budget.py`** 在送出前檢查限制。超過時依序：把工具紀錄減到 1 筆 → 計畫只留前後各 3 步 → 拆訊息。永遠不會因為超過上限而送出失敗。
- `agent/` 對 UI 一無所知，只吐事件、只接收 `resume(answer)`、`cancel()`、`approve()`。換平台（例如 Telegram）時只要重寫 `ui/`。

## 10. 指令一覽（UI 入口）

**完整清單以 [`11-user-flows.md`](11-user-flows.md) §1.6 的指令總表為準**，這裡只列 UI 的回應形式。一般指令都有 `/` 與 `&` 兩種寫法（D2）；`/admin` 只有 Slash。

| 指令 | 說明 | 回應 |
|---|---|---|
| `/問`、`&問` | 唯一的提問與交辦入口 | 公開回答卡（可能原地升級成任務卡） |
| `/新對話`、`&新對話` | 開始新對話 | Ephemeral 確認 |
| `/無痕`、`&無痕` | 臨時模式開關 | Ephemeral 確認 |
| `/模型` | 選模型、查看用量 | Ephemeral 選擇器 |
| `/助理` | 自訂助理 | Ephemeral 面板 + Modal |
| `/技能` | Skills | Ephemeral 面板 |
| `/記憶` | 查看 / 刪除記憶 | Ephemeral 面板 |
| `/設定` | 個人化設定 | Ephemeral 多頁面板 |
| `/任務` | 我的進行中 / 排程任務 | Ephemeral 清單，每列附「跳到卡片」「停止」按鈕；「🗓 提醒與排程」頁可以暫停、繼續、刪除（#586） |
| `/伺服器設定` | 伺服器管理員設定 | Ephemeral 多頁面板 |
| `/admin` | 開發者面板（只在開發伺服器，沒有子指令，D20） | Ephemeral 多頁面板 |
| `/助理`、`/瀏覽器`、`/連接` | 見 11 文件 §1.6 | Ephemeral 面板 |

前綴指令無法回 ephemeral，所以私密面板會先回一顆「🔒 開啟（只有你看得到）」按鈕。

**右鍵選單指令**（Message Context Menu）：在任何訊息上按右鍵 →「用 Shield AI 摘要」「翻譯」「交給 Agent 處理」。英文註冊名 `Summarize with Shield AI`、`Translate`、`Send to Agent`，在地化成繁中（#290）。三個都是公開卡片（#610）；細節見 11 §1.6。

## 11. 待驗證事項（Phase 1 開工前要做一次技術驗證）

- [x] discord.py 對 Components V2 與新 Modal 元件的支援（2026-12-04 查官方文件）：
  - 最新版 2.7.1（2026-03-03）。
  - 2.6.0（2025-08）：`LayoutView`、`Container`、`Section`、`TextDisplay`、`Separator`、`MediaGallery`、`File`、`Thumbnail`；Modal 可放 `Label` 與 `Select`。
  - 2.7.0（2026-02）：Modal 可放 `FileUpload`、`Checkbox`、`CheckboxGroup`、`RadioGroup`。
  - `DynamicItem` 放在 `Section` 與其 accessory 的問題已在 2.6.1 修正；放在 `Container` / `ActionRow` 裡要在 P1 實測。
  - 用了 V2 旗標的訊息不能再用 `content` / `embeds`，而且旗標設了就拿不掉；一個 View 最多 4000 個顯示字元，一則訊息最多 40 個元件。
  - 結論：**都已正式支援，不需要自己組 payload**；`pyproject.toml` 鎖 `discord.py>=2.7,<3`。
- [ ] `DynamicItem` 放在 `Container` / `ActionRow` 裡，重啟後按鈕仍然有效
- [ ] V2 訊息在手機推播通知和回覆引用中的顯示效果
- [ ] 實測同一則訊息的編輯速率上限，調整節流間隔
- [ ] 使用者安裝的 App 能不能主動私訊使用者（D6 的前提）
