---
name: dotnet-module-map
description: 為 ASP.NET Core MVC / .NET 專案產生、驗證並「增量更新」互動式模組關聯地圖（module-graph.json + 離線單檔 module-map.html），含循環依賴、架構規則觀察、資料表對應。使用時機：使用者提到模組關聯地圖、依賴圖、架構圖、module map、dependency graph、循環依賴、模組邊界、架構違規、耦合度，或要求「更新地圖」「只抓 git 異動」「檢查這份 module-graph.json／gen 腳本有沒有問題」。內建可重複使用的生成器（不需 Agent 重寫腳本）、驗證器與測試範本；遇到歧異（模組歸屬、規則範圍、橫切型別）一律收集證據後用決策卡片詢問使用者，不自行決定。即使使用者只說「畫一下專案的模組圖」或「地圖過期了」也應使用本 Skill。
disable-model-invocation: true
---

# .NET 模組關聯地圖

目標：用**確定性腳本**完成所有可以自動的事，Agent 只負責**歧異時的決策卡片**與**結果解讀**。
這樣能省下大量額度——日常更新通常是一行指令、零額度（見 `references/incremental-and-quota.md`）。

## 先判斷情境
| 使用者想要 | 做法 |
|---|---|
| 第一次做地圖 | 走 G0 → G4 全流程 |
| 更新地圖（程式碼有改） | `python scripts/modmap.py update --repo <根目錄>`；結束碼 0 就結束，10 才處理待決事項 |
| 檢查現有的 graph/HTML/生成腳本有沒有問題 | `validate_graph.py`、`compare_graphs.py`、`check_html.py`，**不要重寫**，用輸出做診斷報告 |
| 想知道怎麼拆循環／哪些違規 | `cycles.py` 各情境 + `references/analysis-rules.md`，回報格式見該檔 |
| 分支審查 / 查變更影響範圍 | `python scripts/modmap.py query --changed [baseRef]` 或 `python scripts/modmap.py query <目標>` |
| 防倒退棘輪守門 | `python scripts/modmap.py update --fail-on-regression --baseline <baseRef>`（結束碼 `4` 表示退化） |

路徑 `scripts/…`、`assets/…`、`references/…` 都相對於本 Skill 資料夾。需要 Python 3.9+（標準函式庫即可）、git；HTML 驗證另需 playwright（可選）。

## 不可違反的原則
1. **證據優先**：每條邊都要有「檔案:行號」；查不到就標未解析，不要憑檔名臆測。
2. **兩階段**：先產生並驗證 JSON，歸屬確認後才談 HTML 與分析結論。
3. **歧異就問**：兩個以上合理選項、或證據不足、或屬使用者擁有的設計政策 → 停下來做決策卡片（`references/decision-points.md`），不要自己選。已記錄的決定不重問。
4. **不重寫生成器**：用 `scripts/modmap.py`。要調整規則改 `module-map.config.json` 或 `module-assignments.json`；真的要擴充（如 Blazor、Minimal API），先在 `assets/fixtures` 加案例，再改生成器，`check_fixtures.py` 全過才算完成。
5. **「違規 0」不等於沒耦合**：必須同時說明規則適用範圍，並附觀察（A/B/C）。
6. 輸出必須可重複（排序固定、無時間戳）；用繁體中文向使用者回報。

## 流程（五道關卡，G1 之後每關都可能需要停下來問）

### G0 探索與範圍
1. `python scripts/modmap.py init --repo <根目錄>` → 產生 `docs/module-map/00-discovery.md`（專案檔、Controllers、Services/Views 資料夾、既有架構測試/baseline、既有腳本語言、git 狀態）與 `module-map.config.json` 骨架（若尚未存在）。
2. 讀 00-discovery.md，對照 `decision-points.md` 的 DP-01～04、10、11；證據明確的直接採用並記入 decisions.md，有歧異的做成卡片一次問完（最多 7 張）。
3. 與使用者確認 config 的 `modules`、`rules`（先中先得）、`tags`（例如 Excel）、`dbContextOwners`。

### G1 產生資料並驗證
1. `python scripts/modmap.py build --repo <根目錄>`
2. 若你改過生成器：`python scripts/check_fixtures.py`（必須全過）。
3. `python scripts/validate_graph.py docs/module-map/module-graph.json`：FAIL 必修；WARN 要逐項說明（`references/graph-schema.md`）。
4. 有舊版圖時：`python scripts/compare_graphs.py 舊.json 新.json --type 呼叫`，缺漏用 DP-12 處理。
5. 結束碼 10 → 讀 `needs-decision.md`（內含 `assignment_evidence.py` 產生的證據），做 DP-08 / DP-13 卡片。使用者回覆後把決定寫入 `docs/module-map/module-assignments.json`（格式 `{"assignments":[{"path","module","status":"confirmed","reason"}]}`）並更新 `decisions.md`，重新 `build`。
6. **模組歸屬沒有全部 confirmed 之前，不要進 G2 的結論。**

### G2 分析
1. `python scripts/cycles.py <graph> [--concrete-only | --group navigation | --base-layer Shared]`（modmap.py 已把五組結果寫進 `cycleAnalysis`）。
2. 讀 `architectureObservations` 與 `ruleScope`。
3. 以 DP-05/06/07/09 詢問政策（規則範圍、導覽連結是否算、Shared 是否基礎層）。
4. 依 `references/analysis-rules.md` 的格式回報：SCC 成員數、兩兩互依、整組最小移除邊集（含證據行）、觀察 A/B/C 的前幾筆。

### G3 前端
`module-map.html` 由 modmap.py 自動產生（預設為 L1 分層圖，並提供 `圖形檢視／矩陣檢視（DSM）`、N-hop 聚焦與側欄 v2.0 指標面板）。用 `python scripts/check_html.py docs/module-map/module-map.html --graph docs/module-map/module-graph.json --out shots/` 檢查，並依 `references/frontend-spec.md` 的驗收清單用 Playwright 截三態圖（`default.png`、`dsm.png`、`hops.png`），**看圖**檢查重疊、截斷、DSM 疊加與聚焦還原。

### G4 交付
- 回報：節點/邊/模組數、驗證結果、待決與已決事項、假設清單、**怎麼更新**（`modmap.py update`）。
- 建議納入版控：`module-map.config.json`、`docs/module-map/{module-graph.json,module-map.html,module-assignments.json,decisions.md}`；`.cache/` 加入 `.gitignore`。
- 日常更新放進 CI（見 incremental-and-quota.md），結束碼 10 才需要人或 Agent。

## 腳本一覽
| 腳本 | 用途 |
|---|---|
| `modmap.py init/build/update/status/query` | 生成器：探索、完整建置、git 增量更新、是否最新、影響範圍查詢與棘輪守門 |
| `metrics.py` | DI-aware 依賴圖、Blast Radius、PageRank 與 Robert C. Martin 模組指標計算 |
| `rules.py` | 宣告式架構規則（`customRules`：`forbid-edge`、`forbid-dbcontext`、`max-fan-out`、`forbid-package`）驗證與評估 |
| `query.py` | `modmap.py query` 查詢引擎（單點上下游、`--changed` 變更影響、`--leaves`、`--orphans`）與棘輪比對；進階旗標：`--depends`、`--deps`、`--hops`、`--level`、`--leaves`、`--orphans`、`--include-nav`、`--format`、`--graph` |
| `validate_graph.py` | 圖資料品質檢查（結構、歸屬、LOC、重複計數、孤立、循環、違規範圍、`M02`/`R01`） |
| `cycles.py` | SCC、兩兩互依、整組最小移除邊集、情境（只看具象／導覽／Shared 基礎層） |
| `assignment_evidence.py` | 歸屬歧異的證據（引用關係、候選分數、橫切旗標、介面/實作分居、原始碼 grep） |
| `compare_graphs.py` | 新舊圖對帳（preserved / retargeted / node-gone / missing） |
| `check_html.py` | 無頭瀏覽器檢查 console 錯誤、離線性、資料一致性並截圖 |
| `check_fixtures.py` | 用 `assets/fixtures` 驗證生成器本身（修改規則後必跑） |
| `test_v2_wave1.py` | v2.0 Wave 1 單元與整合測試套件（解析、指標、外部依賴、自訂規則、查詢、棘輪） |

## 參考文件（需要時再讀）
- `references/decision-points.md`：歧異處理協議、卡片格式、DP-01～14 目錄（含證據配方與預設）
- `references/detection-rules.md`：依賴偵測規則與已知陷阱（改生成器前必讀）
- `references/analysis-rules.md`：A/B/C 規則、觀察與違規的差別、循環分析與回報格式
- `references/graph-schema.md`：JSON 結構與驗證代碼
- `references/frontend-spec.md`：前端規格與驗收
- `references/incremental-and-quota.md`：增量更新、結束碼、省額度守則、CI 範例

## 已知限制（回報時要誠實說明）
- 以文字與語法掃描為主，沒有編譯器語意：區域變數的型別推論、擴充方法、反射、動態路由、`dynamic` 都抓不到（動態路由會列入 unresolved）。
- 跨陳述式 EF 查詢變數（如 `var q = _db.Rows...; q.ExecuteDeleteAsync()`）無法靜態串接；需為同一陳述式的鏈式呼叫才能由 `forbid-dbcontext` 偵測。
- `GlobalUsings.cs` 放在 `Infrastructure` 時，`forbid-package` 僅能抓到宣告檔本身，抓不到業務模組透過 `global using` 間接使用禁用套件。
- 型別解析以簡單名稱為主，同名型別以命名空間/using 判斷，無法判定時列為待決。
- 第一次用在新專案時，先在小範圍比對 5～10 條已知依賴（`compare_graphs.py`、`assignment_evidence.py --src`），再信任整張圖。
