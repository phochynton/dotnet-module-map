# 分析規則：違規、觀察與循環

## 三條規則（對應專案常見的 A/B/C 架構測試）
| 規則 | 內容 | 本工具輸出 |
|---|---|---|
| A | 業務模組不得直接依賴他模組的**具象**型別（介面依賴允許） | `architectureObservations` rule=A |
| B | DbContext 只有 owner 模組可用 | rule=B（需在 config `dbContextOwners` 設定，否則無資料） |
| C | 基礎層（Shared）不得依賴業務模組或 Data/DbContext | rule=C |

重要觀念：
- `architectureViolations` 只放「專案**既有架構測試**」的結果；本工具產生的是**觀察（資訊性）**。
- **「違規 0」不等於沒有耦合**：現行測試常只檢查建構子依賴。報告時一定要同時說明各規則的適用範圍（`ruleScope` / `architectureRuleStatus`）。
- 歷史 baseline 的例外清單是「棘輪」（只許減少），不是許可。
- 介面依賴允許，但要確認介面與實作的模組歸屬正確，否則會產生假的跨模組具象依賴。

## 循環分析（scripts/cycles.py；modmap.py 會自動算多組）
- 引用次數 = 唯一證據行，不是邊的筆數。
- 預設排除 Data（EF 映射）與 Infrastructure（組合根）；它們本來就會依賴所有模組，納入會讓所有模組擠進同一個環。
- 四組情境：`concreteCodeDependencies`（只看具象）、`codeDependenciesWithInterfaces`、`navigationOnly`（asp-controller/路由/View 渲染）、`allDependencies`；另有 `baseLayerScenario`（Shared 當基礎層，移除它對業務模組的依賴後再算）。
- 一個 SCC 可能涵蓋大半模組，**列一條長路徑沒有用**。要輸出：
  1. SCC 成員數（不要用路徑長度）；
  2. 兩兩互依的模組對（雙向引用數）—— 最好動手的地方；
  3. **整組**最小移除邊集（DP 求最小回饋邊集）並驗證移除後無環；單邊候選不能破環，不要當結論。
- 解讀：導覽連結造成的環與程式碼依賴造成的環要分開講。

## 回報格式（給使用者看）
先講結論再附證據：「具象依賴有 N 個模組互相循環；移除這 K 組邊（共 M 處引用）即可破環：…；其中 Shared 對業務模組的依賴占 …」。
