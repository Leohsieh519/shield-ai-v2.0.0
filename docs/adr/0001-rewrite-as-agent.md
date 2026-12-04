# ADR 0001：以 Agent 架構完全重寫

- 狀態：提議中
- 日期：2026-12-04

## 背景

v1 的核心集中在單一 679 行的 `AgentCoordinator`，工具分派寫死、核心直接依賴 Discord、設定散落、沒有測試，且有多個安全問題（審查 fail-open、`eval`、SSRF）。完整清單見 [`../00-v1-audit.md`](../00-v1-audit.md)。

## 決策

1. 不在 v1 上修補，改以 [`../01-architecture.md`](../01-architecture.md) 的分層架構重寫。
2. 採「單一主迴圈 + 可插拔工具 + 子 Agent」，不採多 Agent 互相對話的架構。
3. 不使用 LangChain / CrewAI 等大型框架，自建精簡的 provider / tool 抽象。
4. 審查預設 fail-closed；危險工具需人工核准。

## 後果

- 正面：模組可平行開發、可測試、可換模型供應商、安全性提升。
- 負面：Phase 2 完成前會同時存在 v1 與 v2；重寫期間 v1 只修嚴重錯誤。

## ADR 規則

架構層級的決定（換框架、換資料庫、改模組邊界）都要新增一份 ADR，編號遞增，透過 PR 審閱後合併。已接受的 ADR 不修改內容，只能由新 ADR 取代。
