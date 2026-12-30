# module-graph.json 結構與檢查代碼

## 頂層欄位（`schemaVersion: "2.0"`）
`schemaVersion, generator, project, layers, modules[], tagFilters[], nodes[], edges[], architectureObservations[], architectureViolations[],
architectureRuleStatus, ruleScope, cycleAnalysis{}, circularDependencies[], diImplementations{}, moduleMetrics[],
coupling{fanInTop10,fanOutTop10,blastRadiusTop10,pageRankTop10}, tableToModule[], customRuleFindings[], externalDependencies{packages[],byModule{}},
isolatedNodes[], limitationMonitor{}, unresolvedDependencies[], summary{}`

### v2.0 新增頂層欄位說明
- `moduleMetrics[]`：各 L1 模組的 Robert C. Martin 套件指標（`module, layer, typeCount, enumCount, interfaceCount, abstractClassCount, ca, ce, instability, abstractness, distance, zone`；`instability`/`abstractness`/`distance` 皆落在 `[0.0, 1.0]`）。
  - 備註：以 DTO／Model 為主的模組（例如資料契約或 ViewModel 模組）自然會有較低的 `abstractness`，解讀 `distance` 與 `zone` 時應搭配其 `layer` 與職責一併判斷。
- `coupling.blastRadiusTop10`：DI-aware 反向 BFS 爆炸半徑前 10（`id, name, module, directFanIn, transitiveFanIn, affectedModules`）。
- `coupling.pageRankTop10`：DI-aware PageRank 前 10（`id, name, module, score`）。
- `externalDependencies`：彙總非測試 `.csproj` 與 CPM `Directory.Packages.props` 的 NuGet 套件（`packages[{name, version, projects[], modules[], fileCount, global}]` 與 `byModule{模組: 套件[]}`）。
  - 備註：若套件僅透過 `global using`（例如集中於 `GlobalUsings.cs`）引入，`modules` 只會列宣告檔所在模組，並標記 `"global": true` 提示其作用範圍涵蓋整個專案，而非僅限該模組使用。
- `customRuleFindings[]`：`config.customRules`（`forbid-edge`、`forbid-dbcontext`、`max-fan-out`、`forbid-package`）評估結果（`ruleId, description, severity, kind, source, target, sourceModule, targetModule, evidence[], detail`）。
  - `forbid-package`：`source` 為檔案路徑（非 Cytoscape 節點 id），`target` 為 `nuget:<package>`，`targetModule` 為 `"External"`，`evidence` 為 `[path]`，`global using` 命中時於 `detail` 標註 `（global using）`。
  - 已知限制：`GlobalUsings.cs` 放在 `Infrastructure` 時，`forbid-package` 僅能抓到宣告檔本身，抓不到業務模組透過 `global using` 間接使用禁用套件。
- `diImplementations{}`：介面節點 id → 實作節點 id 清單的對照表（含同檔與跨檔實作），供 DI-aware 爆炸半徑與查詢展開使用。

## 節點
- `id`：`module:<名稱>`（L1）、`csharp:<完整名稱>`、`view:<路徑>`、`js:<路徑>`
- `level`：L1 模組 / L2 型別·View·JS；`kind`：Module/Controller/Service/Model/Data/View/JavaScript/Infrastructure/Other
- `module, path, fileCount, loc`（檔案行數，只算一次）、`typeLoc`（型別自己的行數）、`sharedFile`、`isInterface`、`isAbstract`（抽象類別為 `true`）、`declKind`（`class`/`interface`/`record`/`struct`/`enum` 等）、`isDbContext`
- `assignedBy`：assignments / rule / pair / inferred；`assignmentStatus`：confirmed / pending-review / needs-user-confirm
- `tags[]`（一定是陣列）、`hostType`（同檔附屬型別）、`conventionalLoad`、`outerType`

## 邊
- 一般邊（兩端皆 L2）：`id=edge:NNNNN, source, target, type, viaInterface, count（唯一證據行數）, evidence["路徑:行號"], alsoTypes?, compositionRoot`
- 聚合模組邊（兩端 L1）：`id=module-edge:NNNNN`，另有 `contributingEdges`；**統計時只用一般邊**，聚合邊只給前端畫 L1。
- 邊類型：DI注入、繼承、呼叫、資料庫存取、資料庫映射、型別引用、View模型、路由、View渲染、Script引用

## validate_graph.py 代碼
| 代碼 | 意義 | 等級 |
|---|---|---|
| S01–S06 | 結構：缺欄位、id 重複、懸空邊、無證據、重複邊、自我迴圈 | FAIL/WARN |
| M01 | 節點 module 不在 modules 清單 | WARN |
| M02 | `schemaVersion >= 2.0` 卻缺 `moduleMetrics`，或指標超出 `[0.0, 1.0]` | WARN |
| N01 | 同檔案被拆到多個模組 | FAIL |
| N03 | L1 loc/fileCount 為 0 或與唯一檔案加總不符 | FAIL/WARN |
| N04 | typeLoc 缺漏、加總超過檔案行數、多型別檔未標 sharedFile | FAIL/WARN |
| N05 | tags 不是陣列 | FAIL |
| N06 | 缺 isInterface | WARN |
| N07 | 測試專案混入 | FAIL |
| N08 | 仍有 inferred / 待確認歸屬 | WARN |
| E01 | 同一行被多種邊類型重複計數 | WARN |
| E02/E03 | count 小於唯一證據行；缺 viaInterface | WARN |
| E04 | 呼叫邊遠少於 DI 邊（疑似漏掉 `_欄位.` 呼叫） | WARN |
| E05 | Controller 孤立（FAIL）；孤立比例過高（WARN） | FAIL/WARN |
| C01/C02 | SCC 含 Data/Infrastructure；sccSizes 與成員數不符；只有單邊候選沒有整組移除集 | WARN |
| V01 | 違規為 0 卻沒有觀察/範圍說明 | WARN |
| R01 | `customRuleFindings` 有 `severity=error` 違規 | WARN |
