# Shield AI v2 規劃文件

> **先讀 [DECISIONS.md](DECISIONS.md)**：所有已確認的決策都在這份清單，文件之間如果有衝突，以它為準。
>
> 協作流程：人類看 [`../CONTRIBUTING.md`](../CONTRIBUTING.md)，AI Coding Agent 看 [`../AGENTS.md`](../AGENTS.md)。

| 文件 | 內容 |
|---|---|
| [DECISIONS.md](DECISIONS.md) | 已確認的決策與待決定事項 |
| [00-v1-audit.md](00-v1-audit.md) | v1 問題盤點：為什麼重寫 |
| [01-architecture.md](01-architecture.md) | v2 架構：分層、目錄、核心介面、安全、技術選型 |
| [02-developer-controls-and-review.md](02-developer-controls-and-review.md) | 角色權限、開發者可管控項目、內容審查與行為審查 |
| [03-roadmap.md](03-roadmap.md) | Phase 0–5 路線圖與 v1 → v2 遷移 |
| [04-github-setup.md](04-github-setup.md) | 混合式合併政策（CODEOWNERS + ruleset）、GitHub 設定清單與目前的生效狀態 |
| [05-model-management.md](05-model-management.md) | 多家 AI 供應商、執行期新增模型、使用者選模型、費用控管、Jev 整合 |
| [06-skills-extensions-tools.md](06-skills-extensions-tools.md) | 工具目錄、Skills、擴充功能、連接器（MCP）、市集 |
| [07-interaction-ui.md](07-interaction-ui.md) | Components V2、任務卡（計畫 / 進度）、Agent 提問、核准卡、串流、指令入口 |
| [08-personal-browser.md](08-personal-browser.md) | 每人一個雲端瀏覽器：工具、鑰匙圈登入、安全規則、管控 |
| [09-deployment.md](09-deployment.md) | 512 MB 託管主機的資源預算、Colab / InstaBox / Cloudflare 的分工、資料庫與備份、部署流程、升級路線 |
| [10-memory-personalization.md](10-memory-personalization.md) | 記憶分類、個人化設定、寫入與檢索、隱私（公開頻道不說溜嘴）、`/memory` 面板 |
| [11-user-flows.md](11-user-flows.md) | 使用者怎麼用：回應時機、指令、新手引導、各情境流程、私訊與伺服器差異、錯誤處理 |
| [12-attachments-and-media.md](12-attachments-and-media.md) | 附件、連結、Google 雲端、文件閱讀 Skills、程式產生影片 |
| [adr/](adr/) | 架構決策紀錄 |
