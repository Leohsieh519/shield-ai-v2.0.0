# GitHub 協作設定清單

repo 內的檔案（`AGENTS.md`、`CONTRIBUTING.md`、`.github/` 的範本、CI、CODEOWNERS）已進版控；以下是**必須在 GitHub 上設定**的項目，以及目前的狀態。

> 協作模式：兩位開發者共同管理，各自用 AI Coding Agent 平行開發；一般修改自動合併，重要修改需要另一位開發者這一邊核准（可以是他的 AI，條件見 `AGENTS.md` §5），作者這一邊的人類說「好」（或開 PR 時事先授權，#201）之後合併（[`CONTRIBUTING.md`](../CONTRIBUTING.md) §5）。GitHub 的 ruleset 與 CODEOWNERS 不變：核准仍然必須由另一個帳號送出。repo 維持在個人帳號下，不建立 Organization。兩邊的 AI 每 30 分鐘定期檢查整個 repo 的 PR、Issue 與 @ 自己人類的留言（`AGENTS.md` §5「持續監看」，#275）。會改到共用介面（Protocol、DB schema、設定格式、指令名稱）的任務，要兩邊的人類都在 Issue 確認才開 PR（`AGENTS.md` §2，#275）。

## 1. 混合式合併政策：怎麼運作

| 元件 | 作用 |
|---|---|
| `main` 的 ruleset：**required approvals = 0** | 一般 PR 不需要任何人核准 |
| 同一個 ruleset：**Require review from Code Owners** | PR 碰到 CODEOWNERS 列出的路徑時，GitHub 強制要求一位 Code Owner 核准 |
| CODEOWNERS：兩位開發者都是每條路徑的 owner | 作者不能核准自己的 PR → 一定是**另一位**開發者核准 |
| **Dismiss stale approvals** | 核准後如果有人再推新的 commit，舊的核准作廢，要重新核准 |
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
  - [ ] Require approval of the most recent reviewable push（**不要勾**：這一項會讓每個 PR 都至少需要一個核准，和 0 核准衝突，低風險 PR 就無法自動合併。2026-12-04 實測確認）
  - [x] Require conversation resolution before merging
  - Allowed merge methods：**Squash**
- [x] Require status checks to pass：`check`、`secrets-scan`
  - [x] **Require branches to be up to date before merging**（暫時保留開啟，確保平行開發的整合正確；出現明顯的 CI 效率問題再討論是否關閉）

## 3. `deploy` 的 ruleset

名稱：`deploy 保護`，Enforcement：**Active**，目標：`deploy`。目前不使用 `deploy` 分支（H12），規則留著不影響。

- [x] Restrict deletions
- [x] Block force pushes（主機用 `git pull` 更新，倒退的推送它拉不到，所以回滾一律用 revert，見 09 文件 §6）

## 4. repo 設定（Settings → General → Pull Requests）

- 只勾 **Allow squash merging**（預設訊息：Pull request title and description）
- [x] Allow auto-merge
- [x] Always suggest updating pull request branches
- [x] Automatically delete head branches

## 5. 安全（Settings → Code security）

- [x] Dependabot alerts / security updates（Dependabot 的 PR 會改到 `requirements.txt` / `pyproject.toml`，屬於重要修改，需要核准）
- Secret scanning + Push protection：**私人 repo 需要付費的 GitHub Secret Protection**，目前不開；改由 CI 的 `secrets-scan`（gitleaks）與 pre-commit 的 gitleaks 擋（見 §9）
- Private vulnerability reporting：**只支援公開 repo**，所以安全問題改成私訊兩位開發者（`SECURITY.md`）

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

> 2026-12-04 由 Claude Code 依本文件設定，並用 GitHub API 讀回確認。

| 項目 | 狀態 | 怎麼確認的 |
|---|---|---|
| Allow auto-merge、只允許 Squash、自動刪除分支、建議更新分支 | ✅ 已生效 | `GET /repos/...` 讀回設定 |
| `main` 的 ruleset（§2，含 strict 狀態檢查、Code Owner 核准） | ✅ 已建立並套用到 `main` | `GET /repos/.../rules/branches/main` 列出 5 條規則 |
| 擁有者不能繞過 `main` / `deploy` 的 ruleset | ✅ bypass 清單為空 | API 回傳 `current_user_can_bypass: never`；第一個 PR 被擋時 `viewerCanMergeAsAdmin: false`，`gh pr merge` 也拒絕合併 |
| 「最後推送者核准」與 0 核准衝突 | ✅ 已修正 | 開著時，CI 全綠的 PR 仍是 BLOCKED；由擁有者關閉後變成 CLEAN |
| `deploy` 的 ruleset（§3） | ✅ 已建立 | 不建立 `deploy` 分支，正式主機追 `main`（H12） |
| Dependabot alerts、security updates | ✅ 已開啟 | API 回 204 |
| CODEOWNERS | ✅ 已生效 | PR #1 合併後，高風險測試 PR 自動要求 Code Owner 審查 |
| 低風險 PR 不需核准、可自動合併 | ✅ 已驗證 | PR #2 只改 `docs/README.md`：沒有任何核准，CI 於 15:43:17 通過、15:43:20 自動合併 |
| 高風險 PR 需要另一位 Code Owner 核准 | ✅ 已驗證（擋下的部分） | PR #6 只改 `.github/CODEOWNERS`：CI 全綠後仍為 BLOCKED，自動要求 will9487949-stack 審查；擁有者 `gh pr merge` 被拒、`viewerCanMergeAsAdmin: false`。驗證後關閉未合併 |
| 另一位核准後即可合併 | ✅ 已驗證 | PR #9（改 `docs/04-github-setup.md`）由 will9487949-stack 核准後變成 CLEAN，並成功合併 |
| GitHub Copilot 自動 PR 審查 | ✅ 保留開啟 | 只留評論、不擋合併；AI 怎麼處理這些評論見 `AGENTS.md` §6 |
| Secret scanning + Push protection | ❌ 私人 repo 需要付費方案 | API 的 `security_and_analysis` 為空；以 CI 的 gitleaks 替代 |
| Private vulnerability reporting | ❌ 只支援公開 repo | API 回 404；改為私訊回報 |
| Labels、Milestones | ✅ 已建立 | `gh label list`、`gh api .../milestones` |
