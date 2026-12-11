# AI Coding Agent 共用規則

> 這份檔案給所有參與本專案的 AI Coding Agent（Claude Code、Codex 或其他）閱讀。`CLAUDE.md` 只引用這份檔案，規則只寫在這裡。
> 人類協作流程見 [`CONTRIBUTING.md`](CONTRIBUTING.md)，GitHub 設定見 [`docs/04-github-setup.md`](docs/04-github-setup.md)。三份文件內容必須一致。

## 1. 專案現況

- 這是「輝盾 AI」（Shield AI）2.0.0：Agent 化的 Discord bot，由兩位開發者各自使用 AI Coding Agent 平行開發。
- **repo 根目錄的 `core/`、`cogs/`、`utils/`、`api_params/`、`config/`、`data/`、`main.py`、`test.py` 是 v1 的程式碼，只當參考**。除非 Issue 明確要求，不要修改。v2 的程式會放在 `src/shield_ai/`（Phase 0 建立）。
- v2 的規劃在 `docs/`。**開始任何工作前先讀 [`docs/DECISIONS.md`](docs/DECISIONS.md)**；文件之間有衝突時以它為準。和任務相關的文件也要讀（`docs/README.md` 有索引）。
- **開始工作前先跑一次 `uv run python scripts/pending.py`**（只讀，列出這一邊要處理的 PR 與 Issue 留言），把結果回報給人類：
  1. 等這位開發者審查或核准的 PR（目前的 commit 還沒審過的）；
  2. 他的 PR 已經核准但還沒合併、核准被作廢、落後 `main`、有衝突或 CI 失敗；
  3. PR 或 Issue 上**另一邊在等回覆的留言**（設計確認、schema 確認、提問）。Issue 上等確認的共用介面提案，和等審查的 PR 一樣會卡住另一邊。
- **下列動作之前，先看那個 PR / Issue 最新的留言與審查狀態**（`gh pr view <編號> --comments`、`gh issue view <編號> --comments`），有新的意見或決定就先處理，不要照舊計畫直接做：
  - 推 commit 到 PR（包含用 merge 跟上 `main`、解衝突）：先確認對方是不是剛核准，推了會讓核准作廢；
  - 核准或合併 PR；
  - 開始做某個 Issue，或回覆另一邊的提案前。

  不修改別人的 PR。審查、核准另一位開發者的 PR 照 §5「AI 核准」的條件；合併照 §5（重要修改要等作者這一邊的人類說「好」）。
- **沒有 Issue 就不開始寫程式**。目前沒有被指派的 Issue 時，不要自行開始實作 v2 功能。人類要求時，可以開路線圖範圍內的 Issue 並認領（共用介面的規則見 §2）。

## 2. 工作單位：一個 Issue → 一個 branch → 一個 worktree → 一個 PR

```bash
git fetch origin
git worktree add ../shield-<issue 編號> -b <前綴>/<簡短名稱> origin/main
```

- branch 前綴：`feat/`、`fix/`、`refactor/`、`docs/`、`chore/`。工具限制只能推到特定前綴時（例如 `claude/...`）可以例外，但 PR 標題仍須遵守 Conventional Commits（§5）。
- **不要在別人的 branch 上工作**，也不要和另一個 Agent 共用同一個工作目錄。
- 任務太大（預估超過一個工作階段、或 PR 會超過約 400 行變更）時，先在 Issue 留言提出拆分方式，不要硬做。
- 任務會改到**共用介面**（`docs/01-architecture.md` §5 的 Protocol、DB schema、設定格式、指令名稱）時，先在 Issue 說明要怎麼改，等人類確認再動手，避免和另一邊平行開發的任務衝突。
- 和另一邊的協調（交接、請對方確認、卡住的地方）寫在 **Issue / PR 留言**，不要只回報給自己的人類：另一邊的 AI 只看得到 GitHub。

## 3. 實作原則

- **只做目前 Issue 與目前 Phase 需要的最小版本**。文件描述的是目標樣貌；標成「之後」「選用」「Phase N」的項目，在那個階段到來前不要預先實作。
- **不加沒有實際需求的抽象層、Fallback、例外處理或防禦性程式碼**。只處理真的會發生、文件有要求的情況。
- **文件明確要求的安全措施一定要做**：外部內容標記為不可信、netguard、金鑰不進日誌、權限檢查、核准流程、審查 fail-closed。這些不算過度工程。
- **不能讓現有功能退化**。簡化時如果會移除某個既有行為，要在 PR 說明「移除了什麼、為什麼」，不能悄悄拿掉。
- 模組邊界：除了 `adapters/discord` 和 `app`，其他模組都不得 import `discord`（`docs/01-architecture.md` §10）。
- 跨平台：兩位開發者分別用 macOS 與 Windows。輔助腳本用 Python 寫（不用 bash / PowerShell 專屬語法），路徑用 `pathlib`，換行一律 LF（`.gitattributes` 已設定）。
- 文件、commit 訊息、使用者看得到的文字一律**繁體中文**。

## 4. 測試

- 推送前執行和修改範圍相關的檢查。v2 骨架建立後：

```bash
uv run ruff check src tests
uv run ruff format --check src tests
uv run mypy src
uv run lint-imports
uv run pytest -q
```

- 修 bug 要附上能重現該 bug 的測試。測試不打真實外部 API（用 fake）。

## 5. Commit、Push、PR

- Commit 訊息採 Conventional Commits，scope 用模組名稱，例如 `feat(tools): 新增 web_search 工具`。
- 用 `gh` 建立 PR，填寫 PR 範本的每一項，內文寫 `Closes #<Issue 編號>`。
- **判斷風險**：

```bash
gh pr diff <PR 編號> --name-only
```

  把變更的檔案和 [`.github/CODEOWNERS`](.github/CODEOWNERS) 比對：

  | 有沒有碰到 CODEOWNERS 列出的路徑 | 做法 |
  |---|---|
  | **沒有**（一般修改） | `gh pr merge <PR 編號> --auto --squash`，CI 通過後 GitHub 自動合併 |
  | **有**（重要修改） | 在 PR 勾選「碰到高風險路徑」，回報人類「需要另一位開發者核准」，**不要設定自動合併** |

  CODEOWNERS 是 GitHub 強制執行的，AI 宣稱「修改很安全」不會改變結果。
- **AI 核准**（#100）：AI 可以核准**另一位開發者**的 PR，包含重要修改，條件是：
  1. 在本機跑過 §4 的檢查；
  2. 核准的內文寫出看了什麼、驗證了什麼，不能只寫「LGTM」；
  3. 自己提出的問題都已經修好，而且確認過修正。
- **重要修改的合併**：核准、CI 通過、跟上 `main` 之後，**等作者這一邊的人類說「好」**，才用 `gh pr merge <PR 編號> --squash --match-head-commit <核准的 commit>` 合併。
- **人類的否決權**：任何一位人類留了 Request changes，或說「先不要合併」，AI 就停止合併，等人類再決定。
- PR 落後 `main` 時（`main` 規定必須是最新的才能合併）：
  - 沒有衝突：`gh pr update-branch <PR 編號>`。
  - 有衝突：在本機 `git fetch origin && git merge origin/main`，解完衝突後一般 `git push`。
  - **用 merge，不用 rebase**：rebase 會改寫 commit，必須 force push，PR 的修改內容一變，另一位開發者的核准就會被作廢。用 merge 跟上 `main` 時，只要 PR 本身的修改內容沒變，核准會保留（2026-12-04 實測）。最後是 squash 合併，branch 上多出的 merge commit 不會進 `main`。

## 6. CI 失敗與自動審查評論

- 由負責這個 PR 的 Agent 修正。
- **同一個失敗連續修兩次還沒過，就停下來**，在 PR 留言說明卡在哪裡，交給人類判斷。不要無限制地反覆嘗試。
- **GitHub Copilot 的自動 PR 審查**（`copilot-pull-request-reviewer`）是開著的，它的評論**只當參考**：
  - 只修正**真的錯誤**：會造成 bug、安全問題、和文件或決策矛盾的地方。
  - 風格建議、假設性的情境、要求加更多防禦性程式碼的建議，**不需要照做**，也不需要逐條回覆；要說明的話，在 PR 說明裡用一兩句話帶過。
  - 修正後**不要**為了讓 Copilot 再審一次而重新要求審查。Copilot 對新 commit 留的新評論，同樣照這條規則處理，不形成「評論 → 修改 → 再評論」的循環。
  - Copilot 的評論**不算核准**，也不會擋住合併；高風險 PR 仍然要另一位開發者核准。

## 7. 絕對不要做的事

- 直接推送到 `main` 或 `deploy`；對任何共用 branch 做 force push。
- 用 `gh pr merge --admin` 或任何方式繞過保護規則；修改 GitHub 的 ruleset、分支保護、repo 設定。
- 核准自己這一邊的 PR（作者這邊的 AI 不能核准），或在不符合 §5「AI 核准」條件時核准。
- 在沒有人類決定的情況下修改 `docs/DECISIONS.md`、`.github/CODEOWNERS`、本檔案。
- 提交 `.env`、金鑰、token、使用者資料。
- **部署**：除非人類明確要求，不要更新 `deploy` 分支或操作主機（流程見 `docs/09-deployment.md` §6）。
- 自行建立多 Agent 協調系統、AI 互相審查的循環，或額外的自動化機制。流程有瓶頸時，先提出來讓人類決定。
