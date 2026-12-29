# 多家 AI 供應商與模型管理

> 決策（2026-12-04 與維護者確認）：
> - 第一版內建的協定適配器有：OpenAI 相容家族、Anthropic、Google Gemini、OpenAI Responses、xAI，再預留 TypeSafe Jev。
> - 優先上線的是 **DeepSeek** 這類便宜模型。
> - 開發者可以用指令**在執行期新增模型**，不必改程式、不必重啟。
> - 使用者可以自己選要用的模型。
> - 費用控管有兩種模式：**試用期**（只有總配額上限）與**正式計費**（等級 + 點數倍率），在開發者面板切換，時間不固定（M7）。資料結構現在就預留好。

## 1. 三層模型：協定適配器 → 供應商 → 模型

| 層 | 是什麼 | 誰新增 | 存哪 |
|---|---|---|---|
| **協定適配器（Adapter）** | 一種 API 格式的程式實作 | 寫程式（PR） | `src/shield_ai/providers/adapters/` |
| **供應商（Provider）** | 一個端點：用哪個適配器、base URL、金鑰、速率限制 | 開發者指令 | DB `providers` 表 |
| **模型（Model）** | 某供應商上的一個模型 ID，加上能力、價格、倍率、等級 | 開發者指令 | DB `models` 表 |

所以要新增「Qwen」「Kimi」「GLM」「OpenRouter」「自架 Ollama」這類服務時，**都不用寫程式**：它們都走 OpenAI 相容協定，開發者用指令建一個 Provider，再加 Model 就能用。只有出現全新的 API 格式時才需要寫新的適配器。

### 1.1 第一版適配器

| 適配器 | 涵蓋 | 需要特別處理的地方 |
|---|---|---|
| `openai_chat` | **DeepSeek**、Qwen、Kimi、GLM、OpenRouter、Agnes、NVIDIA NIM、Ollama、vLLM… | 思考模式的 `reasoning_content` 要拆出來，不能混進回覆；各家 `tool_choice`、平行工具呼叫的支援程度不一 |
| `anthropic` | Claude | 原生 `tool_use` / `tool_result` 區塊、prompt caching 斷點、extended thinking |
| `gemini` | Google Gemini | `functionDeclarations` 格式（schema 用 `parametersJsonSchema` 原樣送）、`thought` parts 拆成思考內容、Gemini 3 起送回 `functionCall` 要帶 thought signature（存在 `ToolCall.provider_meta` 原樣送回；沒有自己的簽章時才用官方的略過驗證值）、安全設定、多模態 parts |
| `openai_responses` | OpenAI（Responses API） | 不用伺服器端狀態，每次送完整歷史；tool call / 結果轉成 `function_call` / `function_call_output`（§7.2） |
| `xai` | Grok | `openai_chat` 的薄子類 `XAIChatProvider`，只處理差異（§7.4） |
| `typesafe` | **Jev**（預留，見 §6） | 不是聊天模型，是「判斷模型」，走另一個介面 |

### 1.2 統一內部格式

所有適配器都轉換成同一套內部格式。Agent 主迴圈只認得這套格式，不認得任何一家的 API：

```python
@dataclass(frozen=True, slots=True)   # providers/base.py
class ChatRequest:
    model: str                       # 供應商端的模型 ID（models.model_id）
    messages: tuple[Message, ...]    # system / user / assistant / tool；assistant 可帶 reasoning（§7）
    tools: tuple[ToolSchema, ...]
    tool_choice: Literal["auto", "none", "required"] | str
    params: GenParams                # temperature, max_tokens, reasoning_effort
    # cache_hints: 之後有需要的適配器（Anthropic）再加

@dataclass(frozen=True, slots=True)
class ChatChunk:                     # 串流單位，沒有的欄位是 None
    text_delta: str | None
    reasoning_delta: str | None      # 思考內容：預設不顯示給使用者，只計 token
    tool_call_delta: ToolCallDelta | None   # index / id / name / arguments_delta / provider_meta
    usage: Usage | None              # input / output / cached / reasoning tokens
    finish_reason: Literal["stop", "length", "tool_calls", "content_filter"] | None
    provider_meta: ProviderMeta | None      # 這則 assistant 訊息要原樣送回的資料（見下方）
    queued: int | None               # 還沒送出、排第幾位，0 是輪到了；不算開始回答（#617）

@dataclass(frozen=True, slots=True)
class ProviderMeta:                  # Message、ToolCall 也有 provider_meta 欄位（預設 None）
    adapter: str                     # 產生它的適配器名稱
    data: Mapping[str, Any]          # 不透明資料；repr 不印出（可能含加密的推理內容）

class ChatProvider(Protocol):
    def stream(self, request: ChatRequest) -> AsyncIterator[ChatChunk]: ...
```

**`provider_meta`（#149）**：新一代思考模型要求把上一步的思考內容原樣送回（Anthropic 的 thinking 區塊與簽章、OpenAI 的加密 reasoning item、Gemini 的 `thoughtSignature`）。適配器在串流中用 `ChatChunk.provider_meta`（訊息層級）或 `ToolCallDelta.provider_meta`（工具呼叫層級）帶出，agent loop 原樣放進 `Message` / `ToolCall`，其他層不解讀。規則：

- **只認自己的**：適配器只使用 `adapter` 等於自己名稱的 meta；Router 中途換到別家備援時，別家的 meta 忽略，退回沒有 meta 的做法。`openai_chat` / `xai` 不讀 meta。
- **只在同一回合的工具迴圈內**：不存進對話記憶（`conversation_messages` 不存），跨回合不送回。`ask_user` 暫停時連同回合狀態存進 `sessions`，恢復後照樣送回。
- **不寫進日誌**：`ProviderMeta` 的 repr 不印 `data`。

這些型別用 `dataclass` 而不是 Pydantic：它們只在程式內部傳遞、不需要驗證，串流時每個 token 都會建立一個 `ChatChunk`，越輕越好。

**生圖模型**（`kind=image`、角色 `image`，#125）走另一個介面，`image_gen` / `image_edit` 工具用它：

```python
class ImageProvider(Protocol):      # providers/base.py；一個實例對應一個模型
    async def generate(self, prompt: str, *, image: str | None = None) -> str: ...
    # 回傳供應商的圖片網址，直接交給 Discord 顯示，不在本機落地（09 §2）
    # image 是修圖的原圖（data: URI）
```

- 第一個適配器 `OpenAIImagesProvider`（`providers/adapters/openai_images.py`）：`POST /images/generations`，格式照 v1 的 Agnes（`agnes-image-2.1-flash`）：`response_format=url` 與修圖的原圖放在最上層的 `extra_body` 欄位；生圖送 `size=1920x1080`（v1 的預設），修圖不送尺寸。
- `adapter` 是 `openai_chat` 的供應商（例如內建的 `agnes`）底下的 `image` 模型用它；其他適配器的供應商目前不能生圖。金鑰沿用供應商的 `KeyPool`，不另外設定。

**能力協商**：每個 Model 記錄自己的能力，主迴圈會依能力調整請求：

```yaml
capabilities:
  tools: true
  parallel_tools: true
  vision: false
  pdf_input: false        # 能不能直接吃 PDF（Claude、Gemini 可以；預設仍先抽字，比較省 token）
  streaming: true
  reasoning: toggle        # none / always / toggle
  json_mode: true
  context_window: 1000000
  max_output: 32000
```

**思考強度（#115）**：agent loop 每回合都送使用者 `/設定` 的強度（`none` / `low` / `medium` / `high`，預設 `high`，上限 `high`）。Router 依每個模型的 `reasoning` 調整（`router.effort_for`）：`none`（沒寫也是）不送、`always` 關不掉（「關」改送 `low`）、`toggle` 照送；備援模型各自調整。`none` 的送法：OpenAI 格式（Chat Completions、Responses）原樣送 `none`；Anthropic 送 `thinking: {type: "disabled"}`；Gemini 3 關不掉，送 `thinkingLevel: MINIMAL`。在 `/admin` →「🤖 模型」→「✏️ 管理模型」編輯（見 §2）。

例如使用者選了不支援 vision 的模型又傳了圖片，Router 會自動把「看圖」這一步交給聊天模型（`default` 與備援）裡第一個能看圖的（#464），或者直接告知使用者，而不是丟一個錯誤出去。

## 2. 開發者面板（`/admin` →「模型」頁）

模型管理放在**開發者專用面板** `/admin` 的「🤖 模型」頁（D19、D20）：全域指令、只有 Developer 能用（D19，2026-12-12 修改）。全部用按鈕、選單與 Modal 操作，**沒有子指令**。回覆皆為 ephemeral，每次變更都寫入稽核日誌。

| 區塊 | 操作 |
|---|---|
| 供應商 | 列表（狀態、延遲、錯誤率）；「➕ 新增」→ 選內建廠商（base URL 與 `<廠商>_API_KEYS` 自動帶入；主機上有金鑰就直接列出 `/models` 的模型，可以接著新增，#104），或「其他 OpenAI 相容」→ Modal：名稱、base_url、`key_env`；「🧪 測試」打一次最小請求；啟用 / 停用在「✏️ 管理模型」 |
| 模型 | 列表（狀態、延遲、今日用量、錯誤率，分頁）；「➕ 新增」→ 選供應商 → 列出供應商 `/models` 的模型（或手動輸入）→ Modal：模型 ID、顯示名稱、種類（選單）、價格（每百萬 token）；別名之後加；「✏️ 管理模型」修改名稱、價格、能力、倍率與最低等級，啟用 / 停用、刪除（#652，見下）；「🧪 試跑」顯示 token 與費用 |
| 角色 | 💬 聊天（`default`）、⚙️ 背景工作（`fast`，可以不選 = 跟著聊天模型）、🛡️ 文字審查（`moderation`）、🛡️ 圖片審查（`moderation_image`）、🎨 生圖（`image`）各一列，用選單選主要模型與備援順序（審查模型細節見 02 文件 §4.5）。看圖不用設定：用聊天模型裡第一個能看圖的（#464）。新增 chat 模型時會問能不能看圖。聊天模型也能選來當審查員（#662）；圖片審查只列專用審查模型與開了「看圖」的模型 |

**管理模型（#652）**：「✏️ 管理模型」→ 選供應商 → 選模型（所有種類），同一個畫面處理：

- **名稱與價格**：Modal 修改顯示名稱與價格（留空 = 沒填價格），不用重啟。使用者選過的模型與角色存的是編號，不受影響；新價格只影響之後的費用。
- **啟用 / 停用**：模型與整個供應商。停用後文字審查會沒有能用的模型時不停用（#102）。
- **種類（#662）**：chat 與 moderation 互換。moderation 只能審查，chat 兩者都能用；還在當聊天或背景工作的不能改成 moderation。專用審查模型（ID 含 `safety-guard`、`nemoguard`）不能改。
- **刪除**：在同一個畫面二次確認。還在角色裡（主要或備援）的不能刪，要先換掉；選了它的使用者改回跟隨預設，用量紀錄保留。
- 不能修改供應商名稱：每分鐘上限、同時請求上限與輸出上限依名稱對應（`providers/vendors.py`）。

角色的選單與摘要都寫「供應商/模型」，同名的模型才分得出來。

**模型能力編輯（#132）**：在「✏️ 管理模型」選 chat 模型，用兩個選單改程式有在讀的能力：`reasoning`（不思考 `none` / 一律思考 `always` / 可切換 `toggle`）與 `vision`（看圖開 / 關）。選了就存：寫進 `models.capabilities_json`、寫稽核（`model.capability`，對象是 `model:<供應商>/<模型 ID>:<能力>`，舊值 → 新值，沒寫過的能力以預設比較，沒有變更不寫）、重新載入目錄，不用重啟，下一次回答就照新的能力送請求。模型列表每個模型後面顯示能力摘要，例如「💭 可切換 · 👁 看圖」。其他能力（`tools`、`max_output` 等）程式還沒有在讀，介面不提供。

同一個畫面的「💳 倍率與等級…」設定 `multiplier`（0 到 100，最多 2 位小數，0 = 不扣點）與 `min_tier`（不限或某個等級），稽核是 `model.price`。只有正式計費時有作用（§4）。

**稽核日誌（`audit_log`，#205）**：模型頁的每一種寫入都和 `audit_log` 寫在**同一個交易**（稽核寫不進去，變更也不生效），沒有實際變更就不寫稽核、不重新載入；原本只寫結構化日誌的操作照舊也寫日誌。`actor_id` 是按按鈕的人。

| 操作 | action | target | 舊值 → 新值 |
|---|---|---|---|
| 新增供應商 | `provider.add` | `provider:<供應商>` | `null` → `{adapter, base_url, key_ref, models}`（`key_ref` 是環境變數名稱） |
| 新增模型 | `model.add` | `model:<供應商>/<模型 ID>` | `null` → `{display_name, kind, price_in, price_out, price_cache_hit}` |
| 啟用 / 停用供應商 | `provider.enabled` | `provider:<供應商>` | `true` → `false`（或相反） |
| 啟用 / 停用模型 | `model.enabled` | `model:<供應商>/<模型 ID>` | `true` → `false`（或相反） |
| 改名稱與價格 | `model.edit` | `model:<供應商>/<模型 ID>` | `{display_name, price_in, price_out, price_cache_hit}` → 同樣格式 |
| 刪除模型 | `model.delete` | `model:<供應商>/<模型 ID>` | `{display_name, kind, price_in, price_out, price_cache_hit}` → `null` |
| 改種類（#662） | `model.kind` | `model:<供應商>/<模型 ID>` | `chat` / `moderation` |
| 改角色（主要模型、備援） | `model.role` | `role:<角色>` | `["<供應商>/<模型 ID>", …]` → 同樣格式的新清單（新角色的舊值是 `[]`） |
| 貼上 / 清掉金鑰 | `provider.key` | `provider:<供應商>` | `{"key": "set" \| "unset"}` → 同樣格式；**只記有沒有設定，不記金鑰的值與密文**。已經有金鑰時再貼上一次算更新（`set` → `set`），本來就沒有時清掉不算變更 |
| 編輯能力 | `model.capability` | `model:<供應商>/<模型 ID>:<能力>` | 舊值 → 新值（見上「模型能力編輯」） |

第一次啟動時從環境變數匯入目錄（`seed_if_empty`）沒有操作者，不寫稽核。

### 金鑰存放

- **預設做法：環境變數參照**。新增供應商時只填 `key_env`（例如 `DEEPSEEK_API_KEYS`），金鑰本身放在 `.env` 或部署平台的 secrets。金鑰不會經過 Discord，也不會進 DB。
- **金鑰依廠商分開**（#104）：內建廠商清單（`providers/vendors.py`）固定每家的 base URL 和 `<廠商>_API_KEYS`，`.env.example` 依廠商列出；沒有共用的「主 key」。第一次啟動時（目錄是空的），有金鑰的廠商自動建成供應商，DeepSeek 與 NVIDIA NIM 另外帶入 `default`、`moderation` 角色的模型。
- **選用做法：加密存 DB**（#104）。`/admin` 的「🔑 金鑰」用 Modal 貼上，用 `MASTER_KEY`（環境變數）以 AES-256-GCM 加密後存進 `providers.key_encrypted`（`storage/types.py` 的 `seal`），改了不用重啟；和 `.env` 的金鑰一起輪替。任何介面都只顯示末四碼，日誌與稽核不記金鑰。`/admin` 只限 Developer 使用。
- 多把金鑰會自動輪替；遇到 429（停 5 秒）、402（餘額不足，停 60 秒）時該把金鑰進入冷卻，沒有別把可用時等 429 的冷卻結束再試，第一次失敗後最多再試 15 秒，還不行才換備援（#581、#617）；401 時自動停用並私訊 Developer。審查用同一組金鑰，但 429 的冷卻分開算（02 文件 §4.5、#575）。
- **每次輸出的上限**（#581）：內建廠商可以設定 `max_output`，請求沒有指定 `max_tokens` 時送這個值；沒設定就不送，用供應商的預設。目前只有 **Aither 送 32768**（官網寫的最大值），不送時實測只有 8192，長報告會寫到一半被切掉。
- **每把金鑰每分鐘的上限**（#116）：內建廠商可以設定 `key_rpm`，目前只有 **NVIDIA NIM 每把 40 RPM**。每個請求（審查長內容切段時是每一段）都算一次；這一分鐘滿額時換下一把，全部滿額就等名額空出來（最多 15 秒），不送出去吃 429。每次提問至少審查兩次（輸入、回答），所以一把 NIM 金鑰大約撐得住每分鐘 20 題，量大時在 `NVIDIA_NIM_API_KEYS` 多放幾把。
- **每把金鑰同時請求的上限**（#617）：內建廠商可以設定 `key_parallel`，目前只有 **Aither 每把 3 個**（超過的會等約 15 秒後被拒絕）。聊天、看圖、生圖、記憶擷取、審查、測試模型共用同一組名額，滿了就在 bot 裡排隊、先到先做，不送出去；有多把金鑰時選排隊最短的那把，名額跟著金鑰數量增加。不同廠商各排各的。評測腳本用同樣的上限，但和正式的 bot 是不同程式，彼此算不到，不要同時跑。
- **Aither**（#278）：OpenAI 相容的內建廠商（`AITHER_API_KEYS`，`price_schedule: flat`），沒有預設模型，填金鑰後在 `/admin` 從 `/models` 挑選。第三方架設的免費服務，使用前請自行確認資料政策與服務穩定性。

## 3. 使用者選模型

```
/model use            → 下拉選單：列出「你可以用的模型」，標示速度 / 能力 / 倍率
/model use scope:conversation  → 只套用在目前這段對話
/model info           → 目前使用的模型與今日用量
```

優先順序：**本次指令參數 > 目前對話 > 使用者偏好 > 頻道預設 > 伺服器預設 > 全域預設**。

每一層都只能從上層「允許的模型清單」裡挑。伺服器管理員可以限制自己伺服器能用哪些模型，例如只開放便宜的那幾個。

## 4. 費用控管（兩種模式）

### 4.0 模式切換（M7）

內測和試用期**都不綁固定日期**，由開發者在 `/admin` 切換，也可以設定排程自動開始 / 結束：

| 開關 | 決定什麼 | 在哪裡切換 |
|---|---|---|
| **內測模式** | 誰能用 bot：開啟時只有內測名單中的使用者 / 伺服器能用（F10） | 👤 使用者與伺服器 |
| **計費模式** | 怎麼計費：`試用期`（只控總量，下方模式 A）或 `正式`（等級 + 點數，模式 B） | 💳 方案與額度 |
| **試用活動** | 在正式計費下，讓**特定對象**暫時享有試用待遇（行銷用） | 💳 方案與額度 |

內測模式和計費模式彼此獨立，四種組合都合理：例如「內測中 + 試用期」（初期）、「公開 + 試用期」（公開推廣）、「公開 + 正式計費 + 新使用者試用活動」（長期）。

**試用活動**：

```
campaigns:       id, name, scope[all|new_users|guild|role], scope_id, new_user_days,
                 benefit[tier|points_bonus|multiplier_discount|reset_card], tier_id, amount, card_days,
                 starts_at, ends_at, banner_text, max_users, enabled
campaign_claims: campaign_id, user_id, claimed_at, expires_at      -- 每個活動每人一筆
reset_cards:     id, user_id, campaign_id, created_by, created_at, expires_at, used_at
usage_resets:    id, user_id（空 = 所有人）, created_by, created_at
```

- **領取**：正式計費時，符合資格的人提問、打開 `/模型` 或 `/說明` 就自動領取，不用另外操作。領了之後優惠跟著使用者，在其他伺服器和私訊也算，到領取當時的活動結束時間為止；停用活動只停止新的領取。試用期不領取。
- **優惠**（#318）：`tier` 視為有那個等級，和授予的等級取最高的；`points_bonus` 每個週期多 `amount` 點；`multiplier_discount` 扣點減少 `amount`%（20 = 打 8 折）。同一種只取最好的一個，不累加；不同種可以同時生效。點數不限的等級不受影響。想做「照模式 A 只控總量」的活動，用一個點數不限的等級就好。
- `max_users` 限制名額（0 = 不限），和領取在同一句 SQL 裡檢查，同時領取也不會超過；`new_users` 以 `usage_events` 最早一筆判斷是不是在 `new_user_days` 天內。同一個 Discord 帳號只能領一次，「刪除我的所有資料」也保留領取紀錄。
- 還沒結束的活動使用的等級不能刪除。
- **重置**（#318）：把週期與短時間的點數一起歸零，從重置的時間重新計算；`usage_events` 不動，所以預算與費用統計、速率限制都不受影響。
  - 立即重置：Developer 重置某個人或所有人，寫稽核。只有正式計費時能用：試用期不扣點數（#464）。
  - 重置卡：Developer 直接送（一次最多 100 張，寫稽核），或由 `reset_card` 活動在領取時發 `amount` 張；`card_days` 是領取後幾天內有效，空的是不會過期。卡片有自己的期限，活動結束後照樣能用。
  - 使用者自己決定什麼時候用，只有正式計費時能用。點數還是滿的時候不會扣卡；同時按很多次也只會用掉一張。點數不夠而降級時，頁尾會提到還有幾張卡。在 `/模型` 使用，按兩次才會扣，先用快到期的。
  - 「刪除我的所有資料」保留重置卡與重置紀錄。
- 公告：活動期間，**領了的人**在回答卡頁尾和 `/說明` 看到 `banner_text`（例如「🎉 限時試用中，至 1/31」，80 字以內）；沒領到（名額滿、不符合資格）的人不顯示。同時參加好幾個活動時，頁尾只放最快結束的那一個，`/說明` 全部列出。結束前 3 天提醒一次（重置卡有自己的期限，不提醒）。
- **切換時的告知**：計費模式從試用期改成正式、或某人的活動到期時，使用者下次使用會收到一次說明（現在的等級、點數、怎麼取得更多），不會在任務進行到一半突然中斷：已開始的任務照舊的規則跑完。
  - 說明放在回答卡頁尾，回答完成才算看過；回合失敗時下次再說明。Developer 手動移除授予不另外告知；到期後仍有一樣高或更高的等級（或一樣好的優惠）時也不告知。
  - `user_profiles.billing_notice` 記上次說明的**時間**，不記等級：角色與伺服器的授予只在那個伺服器有效，比較等級會把換地方誤認成到期。試用期使用時清掉，再切到正式計費會重新說明。
- 每次切換、每個活動的建立與修改都寫入稽核日誌；活動成效（參與人數、到期後留下來的人數、費用）顯示在「狀態」頁（最近 5 個有人領取的活動）。費用從領取算到優惠到期；同一個人參加兩個活動時，兩邊都算。

### 模式 A：試用期

- 開放的模型使用者都能自由選。
- **每個人的用量不限**（#464）；只控總量：全域每日 / 每月預算上限，加上每分鐘請求數。
- 達到全域預算的 80% 時私訊 Developer；達到 100% 時全部降級到最便宜的模型，或暫停服務（可設定）。

### 模式 B：正式計費（等級 + 點數倍率）

> **目前進度（#318，P3-7）**：已有等級、授予與計費模式（`control/billing.py`），以及回合的扣點、模型限制與降級（`agent/billing.py`）、`/模型` 的顯示、`/admin` 的「💳 計費」（模式、等級、授予）與模型的倍率、最低等級。沒有切換過就是試用期。切換或到期時會告知一次。試用活動也做好了（`storage/campaigns.py`），在 `/admin` 的「🎉 試用活動」建立與管理。重置與重置卡也做好了（`storage/resets.py`）：在 `/admin` 的「💳 計費」重置或送卡，使用者在 `/模型` 用卡。活動的公告、結束前提醒與成效統計都做好了。

```
tiers:        id, name, rank, points, period[day|week|month], window_points, window_hours, is_default
point_windows: user_id, started_at                              -- 每個人目前的短時間視窗
tier_grants:  id, target_type[user|role|guild], target_id, guild_id, tier_id, expires_at, created_by, created_at
models:       … multiplier（點數倍率）, min_tier
usage_events: user_id, model, input_tokens, output_tokens, cost_usd, points
```

- **等級**決定**能選哪些模型**，可以用 Discord 角色、個別使用者或整個伺服器來授予。
  - 能選哪些模型看 `models.min_tier`，用 `tiers.rank` 比高低（越大越高）；不另外存允許清單，避免兩邊互相矛盾。`points` 是 0 表示不限。
  - **點數的上限**（#464）：每個等級設定每天 / 每週（週一）/ 每月（1 日）幾點，台灣時間午夜重新計算；可以另外加「每 H 小時最多 N 點」（H 是 1 到 168）。兩個都要夠才能用。短時間的視窗從第一次扣點的回合開始，H 小時後整個重新計算，跨過午夜也不中斷；所以點數不夠時能說出確切的恢復時間。
  - 使用者的等級：本人、角色、伺服器的授予中，沒過期且 `rank` 最高的；都沒有就用預設等級。角色授予只在那個伺服器裡有效，私訊不算。
  - 第一個建立的等級是預設，之後一定剛好有一個預設。預設等級、還有授予或有模型要求的等級不能刪除。
- **計費模式**存在 `runtime_settings` 的 `billing_mode`：`{"mode": "trial" | "paid", "next": {"mode", "at"} | null}`，沒設定就是試用期。排程在讀取時比對，時間到了就算已經切換；要先有等級才能切到正式計費。設定讀不到或看不懂時不放行，不會當成試用期。
- **倍率**決定**用掉多少點數**：每回合固定扣「倍率」點，無條件進位到 0.1 點（#318 決定；不照實際花費算，免費模型才不會永遠不扣點）。`usage_events.points` 的單位是 0.1 點，提問一個回合只扣一次，在第一次呼叫模型成功時記。排隊時換成別家的模型（#617）就改扣新模型的倍率，一樣只扣一次。
  - 模型失敗、改用倍率較低的備援時扣備援的倍率；備援倍率較高時仍扣原本的，不會多扣。
  - 子 Agent、圖片描述、審查與記憶用系統設定的角色，不另外扣點，也不受使用者的等級限制。
- **搜尋與生圖另外扣點**（#584）：`web_search` 每次 0.1 點，`image_gen`、`image_edit` 每次 1 點，Developer 可以在 `/admin` 調整，試用活動的折扣也適用。讀網頁、天氣、計算等包含在提問裡。工具執行前檢查並扣點，執行失敗也算；點數不夠時不執行，請模型用已有的資料完成回答，任務不中斷。子 Agent 用的扣在原使用者身上。讀不到點數時不執行（fail-closed）。
- 點數不夠用選的模型 → 這個回合改用該等級能用的模型中倍率最低的，回答卡頁尾告知；連最低的都不夠時**停止回答**，說明什麼時候重新計算；有重置卡時提醒可以用（#464）。`/模型` 顯示目前的模型大約還能問幾次（剩下的點數 ÷ 每次扣的點數）；倍率 0 的模型不扣點，點數用完也能用。
- 等級不夠的模型（含備援）在回合開始時就排除；選的模型與備援都不能用時，同樣改用能用的模型中倍率最低的並告知，一個能用的都沒有才拒絕。讀不到等級或點數時拒絕（fail-closed）。
- 每個回合在開始時決定一次並跟著存檔：任務進行中切換模式、等級到期都不影響它。

> 為什麼現在就要記錄 `cost_usd`：試用期累積的真實用量，正好拿來決定之後點數該怎麼定價。

## 5. 路由與備援

```
決定模型 = 使用者選擇（若有權限且模型健康）
        → 否則該角色（default/fast）的預設；fast 沒設定時用 default
呼叫失敗：
  429 / 5xx / 逾時 → 換同供應商的下一把金鑰 → 換 fallback 清單的下一個模型
  402（餘額不足）→ 這把金鑰冷卻，同上；404（模型下架、改名）→ 直接換 fallback 清單的下一個模型
  400 / 401 / 內容被拒 → 不重試，直接回報
熔斷：某模型 1 分鐘內錯誤率 > 50% → 暫停 2 分鐘，期間自動走 fallback
```

切換到備援模型時，回覆的 footer 會註明「本次由 X 回答（原選擇 Y 暫時無法使用）」，讓使用者知道發生了什麼。

## 6. Jev（TypeSafe）預留整合

Jev 不是聊天模型。它回傳的是**有型別的判斷與機率**：

| 題型 | 回傳 | 用途 |
|---|---|---|
| `choice` | 從一組選項中選一個，附機率 | 分類 |
| `noul` | 是 / 否的機率 | 判斷某條件是否成立 |
| `score` | 在一個有序量表上的位置 | 程度評分 |

所以它不走 `ChatProvider`，而是另開一個 `JudgmentProvider` 介面：

```python
class JudgmentProvider(Protocol):
    async def judge(self, state: dict | str, questions: dict[str, Question]) -> Judgments: ...
```

v2 中預計可以讓 Jev 接手的「小判斷」（先用便宜的 LLM 實作同樣的介面，之後換成 Jev 時不必改呼叫端）：

| 用途 | 題型 | 為什麼適合 |
|---|---|---|
| **請求分流**：閒聊 / 需要工具 / 需要 Agent 長任務 | choice | 快、便宜。閒聊直接丟給小模型，省下大模型的成本 |
| **Skill 選擇**：哪些 Skill 跟這則訊息相關 | 每個 Skill 一題 noul | 決定要把哪些 Skill 載入 context |
| **審查預篩**：是否需要送進完整審查 | noul ×（每個分類一題） | 有機率值，可以自訂門檻 |
| **記憶相關性**：哪幾條長期記憶跟這次有關 | score | 取代向量檢索之後的重排序 |
| **主動通知判斷**（中期）：這個變化值不值得打擾使用者 | noul | 降低主動訊息的騷擾感 |
| **工具結果驗證**：搜尋結果是否真的回答了問題 | noul | 不夠的話再搜一次 |

API 重點：端點是 `POST https://api.typesafe.ai/v1/systemone`，模型名稱如 `jev-latest`；Python SDK 是 `typesafe-sdk`，提供 `AsyncTypeSafeClient`。**一個請求可以同時問多題，這些題目會平行判斷**。

> 正式整合前要先實測延遲與準確度。門檻值要用自己的資料來決定，不要直接套用範例數字。

## 7. DeepSeek 優先上線的注意事項

以下已對照官方文件（2026-12-06：create-chat-completion、thinking_mode、kv_cache 三頁）：

- 走 OpenAI 相容端點 `https://api.deepseek.com/chat/completions`，用 `openai_chat` 適配器（`providers/adapters/openai_chat.py`）。
- 模型：`deepseek-flash`、`deepseek-v4-pro`。
- **思考模式預設開啟**（effort `high`）。用 `reasoning_effort`（`none` / `low` / `high` / `max`；`medium` 會被當成 `high`）或 `thinking: {"type": "disabled"}` 控制。思考模式下 `temperature` 沒有作用。
- **思考內容**：串流的 `delta.reasoning_content` 拆到 `reasoning_delta`。思考 token 依輸出價格計費，數量在 `usage.completion_tokens_details.reasoning_tokens`。
- **帶工具時必須送回思考內容**：請求有 `tools` 時，之前每一輪 assistant 的 `reasoning_content` 都要完整送回，否則回 400（不帶工具時送了也會被忽略）。所以統一格式的 `Message` 有 `reasoning` 欄位，agent loop 要把它存進歷史。
- **思考模式不支援 `tool_choice: required` 與指定工具**（回 400）。需要強制呼叫工具時，Router 要先關閉思考。
- **串流**：一定要帶 `stream_options: {"include_usage": true}`；用量放在最後一個 chunk（和 `finish_reason` 同一個），之後是 `data: [DONE]`。
- **`finish_reason`** 除了 `stop` / `length` / `tool_calls` / `content_filter`，還有 `insufficient_system_resource` 與 `aborted`：適配器把這兩種轉成可重試的 `ProviderError`。
- **前綴快取是自動的**（存在磁碟、盡力而為），只有前綴完全相同才會命中，命中數在 `usage.prompt_cache_hit_tokens`。所以 system prompt 和工具清單的**順序必須固定**，動態內容（時間、記憶）要放在後面。這也是架構文件中「工具用遮罩停用、不從清單刪除」的另一個理由。
- **尖峰 / 離峰計價**（價格頁 2026-12-06 查證）：尖峰是 UTC 週一到週五 01:00–04:00、06:00–10:00，其他時間（含週末、中國國定假日全天）是離峰，價格是尖峰的一半。`deepseek-flash` 尖峰價（USD / 每百萬 token）：cache hit 0.006、cache miss 0.3、output 1.2；`deepseek-v4-pro`：0.044、1.32、3.96。成本記錄見 `observability/cost.py`（國定假日無法判斷，一律照尖峰計）。**離峰折扣只屬於官方端點**：透過第三方供應商使用 DeepSeek 開源模型時價格不分時段（供應商的 `price_schedule: flat`）；內建的 DeepSeek 官方供應商是 `deepseek`。
- 價格頁也列出伺服器端的 Search / Fetch API：2026-11-18 起不再另外計費，結果算成模型 token 用量。做 `web_search` 時可以評估。

### 7.1 OpenRouter 的差異

對照官方文件（2026-12-06：reasoning-tokens、usage-accounting、streaming 三頁）。填 `OPENROUTER_API_KEYS` 後在 `/admin` 新增模型就能用（內建廠商，`price_schedule: flat`）：

- **思考內容**：串流放在 `delta.reasoning_details` 陣列（`reasoning.text` 的 `text`、`reasoning.summary` 的 `summary`；`reasoning.encrypted` 是密文），適配器合併成 `reasoning_delta`。同時有 `reasoning_content` 時以它為準，不重複。送回歷史時接受 `reasoning_content`（文件寫明是 `reasoning` 的別名）。
- **用量**：預設就附在 `[DONE]` 前的最後一個 chunk；`stream_options` 已失效但不會報錯。快取命中在 `prompt_tokens_details.cached_tokens`。這個 chunk 會再帶一次 `finish_reason`，agent loop 不靠它判斷流程，不受影響。
- **錯誤**：串流中途出錯時 HTTP 仍是 200，chunk 帶 `finish_reason: "error"`，適配器轉成可重試的 `ProviderError`。
- **之後可以用**：`usage.cost` 是實際收費（單位是 credits，文件沒寫和美元的換算），catalog 做好後可以直接記錄，不必自己用價格換算。

### 7.2 OpenAI Responses 的差異

對照官方文件與 openai-python 的型別（2026-12-10）。填 `OPENAI_API_KEYS` 後在 `/admin` 新增模型就能用（`openai_responses` 適配器，`POST /v1/responses`）：

- **不用伺服器端狀態**：`store: false`、不送 `previous_response_id`，每次送完整歷史，和其他 `ChatProvider` 一樣。歷史裡的 tool call 轉成 `function_call` item（不帶 `fc_` 開頭的 item id），工具結果轉成 `function_call_output`。
- **思考內容**：只有指定 `reasoning_effort` 時才送 `reasoning: {effort, summary: "auto"}`（不是思考模型時帶了會 400）。`response.reasoning_summary_text.delta` 拆到 `reasoning_delta`；思考 token 在 `usage.output_tokens_details.reasoning_tokens`。摘要文字不送回；同時送 `include: ["reasoning.encrypted_content"]`，`response.completed` 裡有密文的 reasoning item 放進 `Message.provider_meta`，同一回合的下一步原樣放回 input（排在這則 assistant 的 message / function_call 前面）。沒有密文的 reasoning item 不送回（`store: false` 時伺服器找不到，會 400）。**已知限制**：`include` 跟著 `reasoning` 只在指定 `reasoning_effort` 時才送（不是思考模型時帶了可能 400）；模型的能力 `reasoning` 是 `none` 時不送，所以也不會送回。
- **tool call**：`response.output_item.added`（`function_call`）帶 `call_id` 與名稱，之後是 `response.function_call_arguments.delta`；`index` 用 `output_index`。
- **結束**：`response.completed` 帶用量，輸出裡有 `function_call` 時 `finish_reason` 是 `tool_calls`，否則是 `stop`。`response.incomplete` 的 `max_output_tokens` / `content_filter` 對應 `length` / `content_filter`，其他原因是不可重試的 `ProviderError`。`response.failed` 與 `error` 事件轉成 `ProviderError`，`server_error`、`rate_limit_exceeded` 可以重試。
- **`max_output_tokens` 最小是 16**：`/admin` 的 🧪 測試送 1，適配器補到 16。

### 7.3 Anthropic 的差異

`anthropic` 適配器（`providers/adapters/anthropic.py`，#119）直接用 aiohttp 打 `POST /v1/messages`（`anthropic-version: 2023-06-01`），不載入官方 SDK。填 `ANTHROPIC_API_KEYS` 後在 `/admin` 新增模型就能用（內建廠商，`price_schedule: flat`）：

- **請求**：金鑰放 `x-api-key`。開頭的 `system` 訊息合併成頂層 `system`；對話中途的 `system`（計畫提示）不是每個模型都支援，改成 user 的文字區塊。`tool` 訊息轉成 `tool_result` 區塊，同一輪的連續訊息合併成一則（同一輪的 tool_result 必須在同一則 user 訊息裡）。`max_tokens` 必填（含思考），沒給時用 32000。`tool_choice`：`required` → `any`、指定工具 → `tool`（Opus 5.5、Sonnet 5.5 起強制呼叫工具會回 400，agent loop 只用 `auto` / `none`）。
- **思考**：`reasoning_effort` 有值時送 `thinking: {type: "adaptive", display: "summarized"}` 與 `output_config.effort`；新模型預設不回思考文字，要 `summarized` 才拿得到。`thinking_delta` 拆到 `reasoning_delta`。思考 token 數在 `usage.output_tokens_details.thinking_tokens`（有回才記），已包含在 `output_tokens`。Haiku 4.5 等舊模型只接受 `budget_tokens`，不要在這些模型開 `reasoning` 能力。
- **思考內容送回（#149）**：回應裡有 `thinking` / `redacted_thinking` 區塊時，適配器把整則回應的內容區塊（thinking 含 `signature`、text、tool_use）依原順序組回，連同請求前綴（system、工具、前面的訊息）的雜湊放進 `Message.provider_meta`；同一回合的下一步原樣放回 assistant content，工具迴圈內不刪。新模型的簽章綁定產生它時的前綴，前綴改過再送回可能 400，所以送回前比對雜湊，不同就不送這則的 thinking（從尾端拿掉是允許的，退回沒有 thinking 的做法）。**已知限制**：計畫提示只附在當次請求尾端（01 §5.5），下一步前綴就變了，所以有計畫之後的步驟不會送回 thinking。跨回合不送回（對話記憶不存 thinking 區塊，從前面整段拿掉是允許的）。
- **工具呼叫**：`content_block_start`（`tool_use`）帶 id 與名稱，`input_json_delta` 的 `partial_json` 依序串起來是參數；`ToolCallDelta.index` 是第幾個工具呼叫（從 0 起算），不是內容區塊的 index。沒有參數的工具可能一個 `input_json_delta` 都沒有，區塊結束時補 `{}`。
- **用量**：輸入在 `message_start`，輸出（累計值）在 `message_delta`，適配器在 `message_delta` 合併後只回一次。Anthropic 的 `input_tokens` 不含快取，統一格式的 `input_tokens` = `input_tokens` + `cache_read_input_tokens` + `cache_creation_input_tokens`，`cached_tokens` = `cache_read_input_tokens`。快取寫入實際是輸入價的 1.25 倍，這裡照一般輸入價計，成本會略為低估。
- **快取**：請求帶頂層 `cache_control: {type: "ephemeral"}`（自動快取到最後一個區塊），工具迴圈的下一步可以命中 system、工具清單和前面的歷史。
- **`stop_reason`**：`end_turn` / `stop_sequence` → `stop`、`max_tokens` / `model_context_window_exceeded` → `length`、`tool_use` → `tool_calls`、`refusal` → `content_filter`。
- **錯誤**：HTTP 429、5xx（含 529 overloaded）可以重試，其他 4xx 不行，錯誤代碼取 `error.type`。串流中途的 `error` 事件：`overloaded_error`、`api_error`、`rate_limit_error`、`timeout_error` 可以重試。

### 7.4 xAI 的差異

對照官方文件（2026-12-10，docs.x.ai 已搬到 docs.grok.com：chat-completions、reasoning、streaming、function-calling、debugging 五頁）。xAI 的 Chat Completions 和 OpenAI 相容，所以 `xai` 適配器是 `openai_chat` 的薄子類 `XAIChatProvider`（`providers/adapters/openai_chat.py`），內建廠商 `xai` 用它：

- **思考內容**：串流的 `delta.reasoning_content`，和 DeepSeek 相同，不用改。`Message` / `ToolCall` 的 `provider_meta`（別家適配器的資料）不讀也不送。Chat Completions 沒有加密的思考內容（只有 Responses API 有），請求格式也沒有 `reasoning_content`，所以**送出時拿掉歷史裡的 `reasoning_content`**。
- **用量**：`completion_tokens` 不含思考 token（文件範例 32 + 9 + 94 = `total_tokens` 135），適配器把 `completion_tokens_details.reasoning_tokens` 加回 `output_tokens`。快取命中在 `prompt_tokens_details.cached_tokens`（通用邏輯已處理）。
- **串流用量**：文件說帶 `stream_options.include_usage` 時用量只在最後一個 chunk，但範例每個 chunk 都帶（累計值）。agent loop 會把每個 usage 加總，所以適配器只送出最後一個。
- **`finish_reason`** 多了 `end_turn`，當成 `stop`（寫在通用的 `parse_chunk`）。
- **`max_tokens` 已 deprecated**，改送 `max_completion_tokens`（只限制看得到的輸出，不含思考）。
- **`reasoning_effort`**：可用的值依模型而定（例如 grok-4.3 是 `none` / `low` / `medium`，grok-4.5 之後是 `low` / `medium` / `high`）。照原樣送出；模型不接受 `none` 時，能力 `reasoning` 要設成 `always`（「關」會改送 `low`）。
- **思考模型不支援 `presence_penalty`、`frequency_penalty`、`stop`**（送了回 400）。統一格式本來就沒有這些參數。
- **還沒做**：即時搜尋 `search_parameters`。文件把整個 Chat Completions 標為 deprecated，搜尋改用 Responses API 的工具；需要時另開 Issue。
- **已知限制**：除錯頁列出「金鑰錯誤」可能回 400，但沒寫錯誤內容的格式。KeyPool 只在 401 停用金鑰，所以錯誤的 xAI 金鑰不會自動停用，要在 `/admin` 移除。
- 已經建好、`adapter` 是 `openai_chat` 的 xAI 供應商仍然可以用，只是沒有上面這些處理；新建的內建 `xai` 供應商會用 `xai`。

## 8. 資料表

```
providers(id, name, adapter, base_url, key_ref, key_encrypted, rpm, tpm, enabled, extra_json)
models(id, provider_id, model_id, alias, display_name, kind[chat|moderation|judgment|image], capabilities_json,
       price_in, price_out, price_cache_hit, multiplier, min_tier, enabled, sort_order)
model_roles(role, scope_type, scope_id, model_id, fallback_ids[])   -- role：default / fast / moderation / moderation_image / image
user_model_prefs(user_id, scope_type, scope_id, model_id)
model_allowlists(scope_type, scope_id, model_ids[])
tiers(id, name, rank, points, period, window_points, window_hours, is_default)  -- §4 模式 B
point_windows(user_id, started_at)                                   -- §4 短時間上限（#464）
tier_grants(id, target_type, target_id, guild_id, tier_id, expires_at, created_by, created_at)
```
