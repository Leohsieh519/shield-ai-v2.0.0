# GitHub 協作設定清單

repo 內的檔案（`AGENTS.md`、`CONTRIBUTING.md`、`.github/` 的範本、CI、CODEOWNERS）已進版控；以下是**必須在 GitHub 上設定**的項目，以及目前的狀態。

> 協作模式：兩位開發者共同管理，各自用 AI Coding Agent 平行開發；一般修改自動合併，重要修改需要另一位開發者核准（[`CONTRIBUTING.md`](../CONTRIBUTING.md) §5）。repo 維持在個人帳號下，不建立 Organization。

## 1. 混合式合併政策：怎麼運作

| 元件 | 作用 |
|---|---|
| `main` 的 ruleset：**required approvals = 0** | 一般 PR 不需要任何人核准 |
| 同一個 ruleset：**Require review from Code Owners** | PR 碰到 CODEOWNERS 列出的路徑時，GitHub 強制要求一位 Code Owner 核准 |
| CODEOWNERS：兩位開發者都是每條路徑的 owner | 作者不能核准自己的 PR → 一定是**另一位**開發者核准 |
| **Require approval of the most recent reviewable push** | 核准後如果有人再推新的 commit，要由「不是最後推送者」的人重新核准，避免自己推、自己核准 |
| ruleset 的 **bypass 清單留空** | repo 擁有者也不能用 `--admin` 繞過合併規則 |
| repo 開啟 **Allow auto-merge** | AI 對一般 PR 執行 `gh pr merge --auto --squash`，CI 通過後自動合併 |

**注意**：
- GitHub 判斷 Code Owner 時讀的是 **PR 目標分支（`main`）上**的 CODEOWNERS。所以修改 CODEOWNERS 的 PR，本身也受舊版 CODEOWNERS 保護（`/.github/` 已列入）。
- repo 擁有者（admin）**仍然可以修改或停用 ruleset 本身**，這是 GitHub 的權限設計，無法用設定關閉。所以規則是：ruleset 與 repo 設定的變更，要先在 Issue 取得兩人同意，並由人類操作（`AGENTS.md` §7 禁止 AI 修改）。
- CODEOWNERS 的路徑要對應真實目錄。新增高風險目錄時（例如 Phase 0 建立 `src/shield_ai/` 後的 `agent/`、`safety/`、`control/`、`storage/migrations/`、`browser/vault.py`），要在同一個 PR 更新 CODEOWNERS。

## 2. `main` 的 ruleset（Settings → Rules → Rulesets）

名稱：`main 保護`，Enforcement：**Active**，Bypass list：**空白**，目標：預設分支。

- [x] Restrict deletions
- [x] Block force pushes
- [x] Require linear history
- [x] Require a pull request before merging
  - Required approvals：**0**
  - [x] Dismiss stale pull request approvals when new commits are pushed
  - [x] Require review from Code Owners
  - [x] Require approval of the most recent reviewable push
  - [x] Require conversation resolution before merging
  - Allowed merge methods：**Squash**
- [x] Require status checks to pass：`check`、`secrets-scan`
  - [x] **Require branches to be up to date before merging**（暫時保留開啟，確保平行開發的整合正確；出現明顯的 CI 效率問題再討論是否關閉）

## 3. `deploy` 的 ruleset

名稱：`deploy 保護`，Enforcement：**Active**，目標：`deploy`。

- [x] Restrict deletions
- [x] Block force pushes（主機用 `git pull` 更新，倒退的推送它拉不到，所以回滾一律用 revert，見 09 文件 §6）

## 4. repo 設定（Settings → General → Pull Requests）

- 只勾 **Allow squash merging**（預設訊息：Pull request title and description）
- [x] Allow auto-merge
- [x] Always suggest updating pull request branches
- [x] Automatically delete head branches

## 5. 安全（Settings → Code security）

- [x] Private vulnerability reporting
- [x] Dependabot alerts / security updates（Dependabot 的 PR 會改到 `requirements.txt` / `pyproject.toml`，屬於重要修改，需要核准）
- [x] Secret scanning + Push protection（私人 repo 可能需要付費方案，見 §9）

## 6. 協作者與權限

| 對象 | 權限 | 說明 |
|---|---|---|
| Leohsieh519 | Admin（repo 擁有者） | Code Owner |
| will9487949-stack | Write | Code Owner（Code Owner 需要 Write 以上權限才有效） |

兩人在技術決策上地位相同；admin 權限只是因為 repo 建在這個帳號下。

> 正式環境的 bot token、API 金鑰**不放在 GitHub**。部署不經過 GitHub Actions（09 文件 §6），所以目前不需要任何部署用的 Secrets。

## 7. Labels、Milestones、Project

| Label | 用途 |
|---|---|
| `type: bug` / `type: feature` / `type: chore` / `type: docs` | 類型 |
| `status: triage` / `status: ready` / `status: blocked` | 狀態 |
| `area: agent` / `area: tools` / `area: providers` / `area: safety` / `area: control` / `area: discord` / `area: memory` / `area: browser` | 模組 |
| `deps` / `ci` | Dependabot 使用 |

- Milestone：`Phase 0` ～ `Phase 5`（對應 [`03-roadmap.md`](03-roadmap.md)）
- GitHub Project（Board，選用）：`Backlog → Ready → In progress → In review → Done`

## 8. 每位協作者需要準備

1. 自己的測試 Discord 應用程式與 bot token
2. 一個測試伺服器（或共用的團隊測試伺服器，各自的 bot 都加進去）
3. 各自申請的 API 金鑰（或由另一位發放、可隨時撤銷的開發用金鑰）
4. 安裝 `gh` 並登入，讓 AI Coding Agent 可以建立 PR、設定自動合併

## 9. 目前狀態與驗證紀錄

> 由實際設定與測試結果更新。

| 項目 | 狀態 |
|---|---|
| 待填 | 待填 |
