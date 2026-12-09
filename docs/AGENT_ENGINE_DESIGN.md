# LightHouse 終端代理核心設計

LightHouse 的目標是讓使用者說出任務，代理就能理解工作區、使用工具、檢查輸出，並在可修正的失敗後繼續驗證。最小驗收案例是從 Windows 普通資料夾要求建立桌面上的 Unicode 檔案，批准後寫入，再用「打開這個檔案」開啟同一路徑。測試環境無需 PostgreSQL。

## 採用的開源核心

先在隔離環境接入 **OpenCode v2.5.0**。LightHouse 的 Python API 可以啟動 Windows 原生 OpenCode 程序，透過本機 HTTP 使用它的代理循環、工作階段、工具及模型供應商。上游同時提供 API 及原始碼，方便找出事件來源和追查重試。這個版本的 V2 API 帶有實驗標記，版本升級需重跑相容性測試。 [發行版](https://github.com/anomalyco/opencode/releases/tag/v2.5.0) · [HTTP API](https://opencode.ai/docs/build/api) · [模型供應商](https://opencode.ai/docs/providers/)

| 能力 | 可直接核對的上游程式碼 |
| --- | --- |
| 模型與工具的執行循環、每步狀態及重試 | [模型循環](https://github.com/anomalyco/opencode/blob/e6b216fd824d02493c7696e0dd012ddead3e6135/packages/core/src/session/runner/llm.ts) · [工具步驟](https://github.com/anomalyco/opencode/blob/e6b216fd824d02493c7696e0dd012ddead3e6135/packages/core/src/session/runner/step.ts) · [重試](https://github.com/anomalyco/opencode/blob/e6b216fd824d02493c7696e0dd012ddead3e6135/packages/core/src/session/runner/retry.ts) |
| 執行中斷及重啟 | [session execution](https://github.com/anomalyco/opencode/blob/e6b216fd824d02493c7696e0dd012ddead3e6135/packages/core/src/session/execution.ts) |
| 會話持久化及工具 | [session store](https://github.com/anomalyco/opencode/blob/e6b216fd824d02493c7696e0dd012ddead3e6135/packages/core/src/session/store.ts) · [tool registry](https://github.com/anomalyco/opencode/blob/e6b216fd824d02493c7696e0dd012ddead3e6135/packages/core/src/tool.ts) |
| 工具批准及規則 | [permission](https://github.com/anomalyco/opencode/blob/e6b216fd824d02493c7696e0dd012ddead3e6135/packages/core/src/permission.ts) · [permission policy](https://github.com/anomalyco/opencode/blob/e6b216fd824d02493c7696e0dd012ddead3e6135/packages/core/src/permission/policy.ts) |
| Python 客戶端要接的接口 | [session handler](https://github.com/anomalyco/opencode/blob/e6b216fd824d02493c7696e0dd012ddead3e6135/packages/server/src/handlers/session.ts) · [permission handler](https://github.com/anomalyco/opencode/blob/e6b216fd824d02493c7696e0dd012ddead3e6135/packages/server/src/handlers/permission.ts) |

已在 Windows 用核對過官方 SHA-256 的 v2.5.0 原生程式啟動只監聽 loopback 的服務。隔離環境中以 HTTP 建立會話，重啟服務後讀回相同會話和工作區。此次驗證涵蓋啟動、認證及持久化，模型與工具循環仍須通過下列驗收。 [Windows 發行檔](https://github.com/anomalyco/opencode/releases/tag/v2.5.0)

Codex App Server 提供另一套已文件化的會話、工具事件和批准接口。LightHouse 的現有接入主要走 `lh code` 和進階模式，Basic 的一般 `lh` 對話仍走原生循環。以實際安裝的 Codex CLI 產生協定結構後，已確認現有接入在 thread sandbox 參數和 turn steering 欄位有版本差異。用同一個引擎介面和同一套驗收案例比較兩者。完全本機推論可另配公開權重的 Qwen3-Coder 或其他支援工具呼叫的模型。 [Codex App Server](https://learn.chatgpt.com/docs/app-server) · [Codex 工具與沙箱原始碼](https://github.com/openai/codex/blob/main/codex-rs/core/src/tools/orchestrator.rs) · [LightHouse 現有引擎](CODE_ENGINE.md) · [Qwen3-Coder 權重](https://huggingface.co/Qwen/Qwen3-Coder-30B-A3B-Instruct)

## 執行架構

```mermaid
flowchart LR
    T["lh 終端"] --> L["LightHouse 本機 API"]
    L --> S["工作區、會話對應與 Run 狀態"]
    L --> A["引擎介面"]
    L --> P["LightHouse 對話授權"]
    A --> N["LightHouse 原生執行迴圈"]
    A --> O["OpenCode HTTP 服務"]
    O --> M["使用者選擇的模型"]
    O --> F["工作區工具與測試"]
    O -->|"事件、工具結果、批准請求"| A
    L --> V["檔案或測試的驗收結果"]
```

1. **開會話。** 以帳戶和已解析的工作區隔離引擎會話，同一會話依序處理任務。LightHouse 將引擎種類、版本、會話 ID、Run ID 和終態存到內嵌 SQLite 檔案。現有 `/v1/agent/runs` 和精簡終端繼續接收同一格式。Windows Desktop 由 Known Folder API 確認，`/init desktop` 切換到該目錄。
2. **執行及檢查。** 上游引擎負責思考、工具呼叫、結果觀察與錯誤後的下一步。工作區允許修改時，代理先讀檔、修改，再執行相關測試或讀回輸出。LightHouse 依已查到的檔案、工具結果或測試退出碼呈現完成與否。時間、工具錯誤和重試達到上限時停止並保留最後一筆可核實狀態。
3. **處理批准。** Basic 模式可批准一次動作，或批准同一對話內後續的工作區編輯和終端命令。LightHouse 把批准綁到操作者、工作區與對話，對符合範圍的 OpenCode 請求逐筆回覆 `once`。命令以使用者的作業系統權限執行。`/auto off` 撤銷對話授權，`/new` 開啟需重新授權的對話。 [OpenCode 權限](https://opencode.ai/docs/permissions)
4. **重新連線。** 事件串流支援即時顯示。斷線時再查上游會話、訊息及待處理批准，依上游識別碼去重。先驗證固定版本的會話日誌游標涵蓋哪些事件，再用它補讀。若無法確定寫入有沒有發生，先檢查操作結果或檔案狀態，再決定是否重試。金鑰由本機密鑰儲存庫注入所選引擎，排除於記錄、事件和命令列之外。 [OpenCode 會話日誌](https://opencode.ai/docs/build/api#experimental.session.log)

新增一個本機引擎接入模組，提供建立或接續會話、開始或中止任務、訂閱事件、查詢狀態和回覆批准。先接 OpenCode 的 `POST /api/session`、`POST /api/session/{sessionID}/prompt`、`GET /api/event` 及會話查詢，再將工具結果映射到現有 Run 畫面。先訂閱事件再送任務，批准回覆走獨立請求，讓正在等批准的任務能繼續。以回歸案例跑通普通 `lh` 入口後，再決定預設使用哪一個引擎。 [OpenCode HTTP API](https://opencode.ai/docs/build/api)

## 預設啟用的驗收

- PowerShell 5.1 安裝後，無 PostgreSQL 可開啟 `lh`。本機引擎無法啟動時，終端說明失敗階段和原因。
- 非 Git、OneDrive 重新導向桌面、含空格和中文的路徑均能建立檔案。下一句「打開這個文件」使用成功寫入紀錄的絕對路徑。
- 一次批准涵蓋同一對話的後續修改和命令。撤銷、切換工作區、開啟新對話和斷線重連時，確認授權和操作紀錄仍能追溯。
- 設計一個可重現的失敗案例。第一次測試回傳失敗，代理讀取錯誤、修正並重跑，看到通過證據後才回覆完成。無法修正時展示測試錯誤。
- 使用本機模擬模型驗證協定和邊界，再從支援的雲端或本機供應商中挑選代表模型，重跑同一套任務。接入期間在測試環境比較 OpenCode 與現有 Codex 介面的完成率、需要的批准次數和重新連線結果。

## 自訂原生核心

在 `src/lighthouse/agent.py` 修改原生任務迴圈，在 `src/lighthouse/kernel.py` 修改工具執行與回執，在 `src/lighthouse/run_permissions.py` 修改兩種 Basic 引擎採用的對話授權範圍。可以在同一組驗收測試比較原生執行和 OpenCode。

如果選擇沿用 OpenCode 的 TypeScript 核心，上游 `@opencode/sdk` 可在 JavaScript 程序內嵌入可自訂的核心。LightHouse 的 Python 服務向這個核心發送任務時，仍需一個跨語言介面。把要由 LightHouse 設計的執行與授權邏輯留在原生 Python，可以直接修改並驗證。 [OpenCode SDK](https://opencode.ai/docs/build/sdk/)
