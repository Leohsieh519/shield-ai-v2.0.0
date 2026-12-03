# Discord AI Agent 機器人 🤖

一個基於 Python + discord.py 構建的 AI Agent 機器人，單一入口指令，AI 自主判斷要調用什麼功能。

## ✨ 功能特色

### 🎯 統一指令
- **單一指令**：用戶只用一個指令（`/對話` 或 `!對話`），AI 透過自然語言理解意圖
- **雙指令格式**：支援 Slash Commands（`/`）+ Prefix Commands（`!`）
- **所有輸出在 Embed**：每個回應都使用 Embed 呈現
- **繁體中文介面**：所有指令名、回覆、按鈕都是繁體中文

### 🧠 AI 自主路由
用戶發送訊息後，AI 會自動判斷意圖並執行相應操作：

```
1. 收到用戶輸入 → NVIDIA NIM 審查（每個請求都做）
2. 如果違規 → 回覆警告 Embed + 私訊開發者
3. 如果通過 → Agnes 文字模型分析意圖：
   ├── 單純聊天 → 直接回覆
   ├── 需要知識 → 呼叫 Tavily 搜尋後回覆
   ├── 需要生圖 → 呼叫 Agnes 生圖模型
   ├── 需要程式碼 → 生成程式碼，以檔案附件交付
   └── 混合需求 → 依次執行
```

### 🔒 內容安全
- **NVIDIA NIM 審查**：每個請求都經過内容審查
- **違規處理**：回覆警告 + 私訊開發者（含用戶 ID、違規內容）
- **無其他懲罰**：僅通知，不進行其他處置

### 🎨 多種功能
- 💬 **自然語言聊天**：對話、問答、建議
- 🔍 **Web 搜尋**：整合 Tavily 搜尋 API
- 🖼️ **AI 生圖**：支援多種模型生成圖片
- 💻 **程式碼生成**：根據程式類型自動決定副檔名（.py, .js, .html 等）
- 🖼️ **圖片上傳**：用戶可以上傳圖片進行分析

### ⚙️ 開發者控制面板
- **功能開關**：聊天、搜尋、生圖、程式碼、審查等功能可獨立開啟/關閉
- **白名單/黑名單**：管理用戶和頻道的存取權限
- **審查等級**：可配置 strict / normal / relaxed 三種審查強度
- **公開存取開關**：控制是否開放給所有使用者

### 🔄 技術特性
- **多 API Key 支援**：同一供應商可配置多個 key，隨機選擇
- **Rate Limit 重試**：指數退避重試邏輯（Exponential Backoff）
- **對話記憶**：按 user 隔離記憶，可配置保留訊息數量
- **免安裝**：不需要安裝到伺服器，可在應用程式中單獨運行

## 📁 專案結構

```
Agent機器人/
├── main.py                    ← Bot 主入口（根目錄）
├── pyproject.toml
├── .env.example
├── .gitignore
├── config/
│   └── settings.yaml          ← 機器人和各 API 設定
├── cogs/
│   ├── __init__.py
│   ├── agent.py               ← 核心：統一指令，AI 自主路由
│   └── admin.py               ← 開發者控制面板
├── core/
│   ├── __init__.py
│   ├── agnes.py               ← Agnes AI 客戶端（文字/生圖模型）
│   ├── tavily.py              ← Tavily 搜尋 API 客戶端
│   ├── nvidia_nim.py          ← NVIDIA NIM 審查 API 客戶端（OpenAI 相容）
│   ├── memory.py              ← 對話記憶系統（按 user 隔離）
│   └── retry.py               ← Rate Limit 重試邏輯（指數退避）
├── api_params/                ← AI 呼叫參數 JSON 目錄
│   ├── chat.json              ← 聊天提示詞
│   ├── search.json            ← 搜尋提示詞
│   ├── image.json             ← 生圖提示詞
│   └── moderation.json        ← 審查提示詞
├── utils/
│   ├── __init__.py
│   └── helpers.py             ← 通用輔助函式
└── README.md
```

## 🚀 快速開始

### 1. 安裝 Python

確保您已安裝 Python 3.10 或更高版本：

```bash
python3 --version
```

### 2. 安裝依賴

```bash
# 進入專案目錄
cd "Agent機器人"

# 安裝依賴
pip install -r requirements.txt

# 或者使用 pyproject.toml
pip install .
```

### 3. 設置環境變數

複製 `.env.example` 並填寫您的 API Keys：

```bash
cp .env.example .env
```

編輯 `.env` 文件：

```env
# Discord Bot Token
DISCORD_TOKEN=your_discord_bot_token_here

# 開發者 Discord Snowflake ID
DEVELOPER_IDS=123456789012345678,987654321098765432

# Agnes AI API Keys（多個 key 用逗號分隔）
AGNES_API_KEYS=your_key1_here,your_key2_here

# Tavily Search API Key
TAVILY_API_KEY=your_tavily_api_key_here
```

### 4. 運行機器人

```bash
python main.py
```

## 📝 API 配置

### Agnes AI
- **文字模型**：agnes-20-flash
- **生圖模型**：agnes-image-21-flash
- **Base URL**：https://api.agnes.ai/v1
- **文件**：https://agnes-ai.com/zh-Hans/docs/agnes-20-flash

### NVIDIA NIM
- **模型**：meta/llama-guard-4-12b
- **Base URL**：https://integrate.api.nvidia.com/v1
- **Rate Limit**：40 RPM
- **文件**：https://build.nvidia.com/meta/llama-guard-4-12b

### Tavily Search
- **Max Results**：可配置在 settings.yaml
- **文件**：https://docs.tavily.com/

## 🛡️ 內容審查流程

所有用戶訊息都會經過 NVIDIA NIM 審查：

1. 用戶發送消息
2. NVIDIA NIM 審查內容
3. 如果違規：
   - 回覆警告 Embed 給用戶
   - 私訊開發者 Embed（含：違規內容、用戶 Snowflake ID、觸發時間）
4. 如果安全：繼續處理

## 🎮 指令用法

### 基本對話
```
/對話 今天天氣如何？
!對話 請畫一隻貓
```

### 搜尋
```
/對話 搜尋最新的 AI 新聞
```

### 生圖
```
/對話 畫一張海灘日落風景
```

### 程式碼
```
/對話 寫一個 Python 快速排序函式
```

## 🔧 開發者控制面板

### 功能開關
- `chat_enabled`：聊天功能
- `search_enabled`：搜尋功能
- `image_enabled`：生圖功能
- `moderation_enabled`：審查功能
- `code_enabled`：程式碼功能
- `allow_public_access`：公開存取

### 權限管理
- **白名單用戶**：允許使用的用戶 ID
- **黑名單用戶**：禁止使用的用戶 ID
- **白名單頻道**：允許使用的頻道 ID
- **黑名單頻道**：禁止使用的頻道 ID

### 審查等級
- `strict`：嚴格模式（阻擋大部分內容）
- `normal`：正常模式（預設）
- `relaxed`：鬆散模式（只阻擋嚴重違規）

## 📊 記憶體系統

- **隔離**：按 user 隔離，每個用戶有自己的對話歷史
- **容量**：預設保留最近 50 則訊息
- **冷卻**：每個用戶每 3 秒可發送一次請求

## 🔒 安全性

- API Keys 存储在 `.env` 文件中，不應提交到版本控制
- 開發者 ID 硬編碼在程式碼中，確保只有授權人員可管理機器人
- 所有對外 API 請求都經過 Rate Limit 保護

## 📄 License

MIT License

## 👤 作者

Agnes AI Team

---

**注意**：請務必妥善保管您的 API Keys，不要將其提交到公共倉庫中。
