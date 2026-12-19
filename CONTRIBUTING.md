# 協作指南

輝盾 AI 2.0.0 由**兩位開發者共同管理**，各自使用自己的 AI Coding Agent 平行開發，透過 GitHub 的 branch 與 Pull Request 整合。

- 人類：需求決策、功能規劃、架構方向；重要變更合併前說「好」，也可以隨時否決。
- AI Coding Agent：實作、測試、commit、push、開 PR、一般修改的合併。**AI 的詳細規則在 [`AGENTS.md`](AGENTS.md)**。
- GitHub 上需要手動完成的設定在 [`docs/04-github-setup.md`](docs/04-github-setup.md)。

這三份文件必須一致；修改其中一份時，同一個 PR 要一起更新另外兩份。

## 1. 開始之前

1. 讀 [`docs/DECISIONS.md`](docs/DECISIONS.md)，以及 [`docs/01-architecture.md`](docs/01-architecture.md) §10「模組邊界規則」。
2. 工作一律從 **Issue** 開始。Issue 要寫清楚範圍與**驗收條件**，大小以「一個 AI 工作階段能完成」為準。兩位都可以開 Issue 並自己認領（範圍在 [`docs/03-roadmap.md`](docs/03-roadmap.md) 之內）。
3. 會動到**共用介面**（`docs/01-architecture.md` §5 的 Protocol、DB schema、設定格式、指令名稱）的 Issue，要**兩邊的人類**都在 Issue 同意才開 PR，另一邊 AI 的回覆不算（只有一邊的人類決定時，AI 會寫「等另一邊確認」，不會標成「決定」就開 PR，#275）；兩個任務有相依時，也先在 Issue 確認共用介面，再平行開發。
4. 認領 Issue：把自己設為 Assignee，避免兩邊做同一件事。工作是依 Issue 動態分配，不固定誰負責哪個模組。
5. 架構層級的變更先更新 `docs/DECISIONS.md` 或寫 ADR（`docs/adr/`）。
6. 兩邊的協調（交接、請對方確認、卡住的地方）一律寫在 **Issue / PR 留言**。兩邊的 AI 開工前都會讀 Issue，留在個人對話裡的內容另一邊看不到。
7. 每次開工，AI 會先跑 `scripts/pending.py`，回報：等你審查 / 核准的 PR、你的 PR 已核准但還沒合併（或核准被作廢、落後 `main`、CI 失敗）的、另一邊在 PR / Issue 上等你回覆的留言。推 commit、核准、合併、開始做 Issue 之前，AI 也會先看那個 PR / Issue 的最新留言。AI 可以依 `AGENTS.md` §5 的條件與「怎麼審查 PR」審查、核准另一位的 PR（先對照 Issue 的決定、在 PR 最新的 commit 跑檢查；有要修的地方用 Comment，不用 Request changes）；重要修改合併前會等你說「好」（開 PR 時已勾「核准後可由另一邊合併」的除外）。

## 2. 開發環境（macOS 與 Windows 都適用）

```bash
# 安裝 uv：https://docs.astral.sh/uv/
uv sync                       # 安裝相依（含 dev 群組）
cp .env.example .env          # 填入自己的測試用金鑰（Windows PowerShell：Copy-Item .env.example .env）
uv run pre-commit install     # 提交前自動格式化 / 檢查
uv run pytest                 # 跑測試
uv run python -m shield_ai    # 啟動 bot
```

- **每個人用自己的測試 Discord bot 與測試伺服器**，不要拿正式 token 開發。
- 每個工作階段用自己的 **Git worktree**（`git worktree add ../shield-<issue> -b <branch> origin/main`），兩個 Agent 不共用同一個工作目錄。
- 換行一律 LF（`.gitattributes` 已設定），Windows 不需要另外調整 `core.autocrlf`。

## 3. 分支

- `main`：受保護，只能透過 PR 合併；合併前必須是最新的 `main`、CI 全綠。
- `deploy`：正式主機拉取的分支，只能快轉、只在人工發布時更新（`docs/09-deployment.md` §6）。
- 功能分支從最新的 `main` 切出：

| 前綴 | 用途 | 例 |
|---|---|---|
| `feat/` | 新功能 | `feat/tool-registry` |
| `fix/` | 修 bug | `fix/moderation-timeout` |
| `refactor/` | 重構 | `refactor/provider-router` |
| `docs/` | 文件 | `docs/admin-guide` |
| `chore/` | 建置、CI、相依 | `chore/ci-mypy` |

- **例外**：工具限制只能推到特定前綴的分支時（例如 Claude Code 雲端環境只能推 `claude/...`），可以用那個前綴。PR 標題仍須遵守 Conventional Commits，因為 squash 合併後，`main` 上的 commit 訊息就是 PR 標題。
- 分支保持短命，大功能拆成小 PR。
- PR 落後 `main` 時，用 `gh pr update-branch` 跟上；有衝突就在本機 `git merge origin/main` 解決後再推。**不用 rebase**（需要 force push，而且會讓已經給的核准失效，`AGENTS.md` §5）。

## 4. Commit 訊息

採 [Conventional Commits](https://www.conventionalcommits.org/zh-hant/)，描述用中文：

```
feat(tools): 新增 web_search 工具與 Exa 實作
fix(safety): 審查逾時改為 fail-closed
```

scope 使用模組名稱：`agent`、`tools`、`providers`、`safety`、`memory`、`control`、`storage`、`discord`、`ci`、`docs`。

## 5. Pull Request 與混合式合併

1. PR 由 AI 建立（`gh pr create`），標題同 Commit 格式，填寫 PR 範本每一項。
2. CI（`check`、`secrets-scan`）必須全綠。
3. 依 [`.github/CODEOWNERS`](.github/CODEOWNERS) 決定合併方式。**風險由 GitHub 依檔案路徑判斷，不依賴 AI 自行宣稱**：

| | 一般修改 | 重要修改 |
|---|---|---|
| 判斷方式 | 沒有碰到 CODEOWNERS 列出的路徑 | 碰到 CODEOWNERS 列出的路徑 |
| 例子 | 一般文件、範圍明確的小功能或 bug 修復 | Agent 核心、工具權限、認證 / 鑰匙圈、安全設定、DB 結構、相依、CI、協作規則、技術決策 |
| 需要的核准 | 不需要 | **另一位開發者這一邊**核准（人類或他的 AI，AI 核准的條件見 `AGENTS.md` §5；作者這一邊不能核准） |
| 合併 | AI 設定自動合併（`gh pr merge --auto --squash`），CI 通過就合併 | 核准後，**作者這一邊的人類說「好」**，再由 AI 或人類合併 |
| AI Code Review | 只有 Copilot 自動留的評論（當參考） | Copilot 評論當參考；更深入的 AI 審查由人類決定要不要做 |

4. 只用 **Squash merge**，合併後自動刪除分支。重要修改核准後**不會自動合併**：作者這一邊的 AI 讓分支跟上 `main`、在跟上後的 commit 本機跑檢查、等 CI 通過、確認核准在最新的 commit 上，作者說「好」之後合併（固定步驟見 `AGENTS.md` §5）。開 PR 時作者可以事先授權：PR 範本勾「核准後可由另一邊合併」，另一邊核准後就直接合併；作者的 AI 開 PR 後會開啟監看，核准後通知你；AI 也會**每 30 分鐘定期檢查**整個 repo（所有開著的 PR / Issue、已核准待合併、等你審查、@ 你的留言，範圍見 `AGENTS.md` §5「持續監看」，#275），回覆或回報給你。PR 最多疊 2 層，從最底層往上合併；解衝突的 commit 要在 PR 留言說明保留了什麼；合併後在 Issue 更新進度。任何一位人類留 Request changes 或說「先不要合併」，AI 就停止合併。
5. CI 失敗由原本負責的 AI 修正；同一個失敗修兩次還不過就交給人類（`AGENTS.md` §6）。
6. GitHub Copilot 會自動在 PR 留下審查評論。這些評論只當參考：AI 只修真的錯誤，不逐條照做，也不反覆要求重審（`AGENTS.md` §6）。

### 審閱重要修改時檢查

- [ ] 符合模組邊界（核心模組沒有 import `discord`）
- [ ] 新工具有設定正確的 `risk`、`flag`、`timeout_s`
- [ ] 外部內容有用 `ToolResult.untrusted` 包裝
- [ ] 沒有在日誌輸出使用者原文或金鑰
- [ ] 有對應測試；修 bug 的 PR 有重現該 bug 的測試
- [ ] 沒有超出需求的抽象層或防禦性程式碼，也沒有悄悄移除既有行為

## 6. 程式風格

- `ruff format` 格式化、`ruff check` lint、`mypy --strict`。
- 全部 I/O 都用 async；禁止在事件迴圈中做同步網路 / 檔案 / DB 呼叫。
- 公開函式要有型別標註；docstring 可用中文。
- 使用者看得到的文字一律繁體中文。
- 工程複雜度要和實際需求相符：只做目前 Issue 需要的東西（`AGENTS.md` §3）。

## 7. 新增一個工具（範例流程）

1. 在 `src/shield_ai/tools/builtin/`（或適當子目錄）新增一個檔案，用 `@tool` 宣告。
2. 在 `config/default.yaml` 的 `flags.tools` 新增預設開關。
3. 在 `tests/unit/tools/` 新增測試（用 fake service，不打真實 API）。
4. 如有行為期望，在 `tests/evals/` 加一個情境。

## 8. 部署

合併到 `main` **不會**更新正式環境。發布由人類決定、手動執行，步驟見 [`docs/09-deployment.md`](docs/09-deployment.md) §6。

## 9. 機密

- 絕對不要提交 `.env`、金鑰、token。誤提交請立刻撤銷金鑰並通知另一位開發者——從 git 歷史刪除並不夠。
- 安全問題請依 [`SECURITY.md`](SECURITY.md) 私下回報。
