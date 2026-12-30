# 依賴偵測規則與已知陷阱

`scripts/modmap.py` 已實作下列規則並通過 `scripts/check_fixtures.py`。**修改或移植生成器時，逐條對照**；
這些都是實際專案踩過的坑，每一條在 `assets/fixtures/expected.json` 都有對應斷言。

## 解析原則
1. **先剝註解與字串再掃描**（保留換行以維持行號）。註解與字串裡的型別名稱不是依賴。
2. **每個檔案的事實獨立、可快取**；名稱解析與連結在全域重算。
3. 不用型別推論；只做「宣告可見」的對應。查不到的記入 `unresolvedDependencies`，不要猜。

## 依賴來源（邊類型與優先序）
同一個 (source, target, 證據行) 只算一次，主類型依序取：
`DI注入 > 繼承 > 呼叫 > 資料庫存取 > 資料庫映射 > View模型 > 型別引用 > 路由 > View渲染 > Script引用`，其餘放 `alsoTypes`。
`count` = 唯一證據行數。違反這點，引用次數與扇入/扇出會被灌水。

| 來源 | 規則 |
|---|---|
| 建構子（含 primary constructor） | 參數型別 → DI注入 |
| 欄位/屬性/區域變數宣告 | 建立 `變數名 → 型別` 對照；`List<IFoo>` 取第一個已知型別 |
| 指派 `_x = x;` | 把欄位名接到建構子參數的型別 |
| `_x.Method()`、`this._x.`、`_x?.`、`await _x.` | 呼叫（**用欄位名比對，不是只比對建構子參數名**） |
| `TypeName.Member` | 呼叫（enum 例外，記型別引用） |
| 回傳/參數/泛型引數/`new`/`typeof`/欄位型別 | 型別引用 |
| 基底清單 | 繼承（介面實作也記繼承，viaInterface=true） |
| `Add{Scoped,Singleton,Transient,DbContext…}<A,B>()` | 組合根 DI注入（source 為 Program） |
| `DbSet<T> Prop` | 資料庫映射 DbContext→T |
| `_ctx.Prop.Method()`（Prop 是 DbSet） | 資料庫存取 → 實體；Add/Update/Remove/SaveChanges 為寫入，其餘讀取 |
| Razor `@model`/`@inject` | View模型 / DI注入 |
| `asp-controller="X"`、`Url.Action(_, "X")`、`RedirectToAction(_, "X")` | 路由 → XController（動態值 `@…` 記入 unresolved） |
| `View()`/`View("Name")` | View渲染 → Views/<Controller>/<名稱或動作名>.cshtml，其次 Views/Shared |
| `<script src="~/js/x.js">` | Script引用 |
| `Layout = "_Layout"` | View渲染；`_ViewStart`/`_ViewImports` 標 conventionalLoad（不算孤立） |

## 必須避免的誤判
- **框架屬性同名**：控制器內的 `User.Identity`、`Request`、`Url` 等不是專案的 `Models.User`。控制器內「成員存取形式」的這些名稱一律略過（`ambiguousMemberNames` 可擴充）；宣告形式 `User user` 照常算型別引用。
- **命名空間與型別同名**（如 `Services.Report` 與 `Models.Report`）：`Report.ReportService` 的第一段是命名空間，不是型別。
- **同檔型別互相引用不產生邊**（介面與實作、輔助類別）；沒有任何邊的附屬型別標 `hostType`，不要當孤立。
- **自我迴圈**（路由到自己、靜態自呼叫）不產生邊。
- **Razor 內文**不做識別字掃描（「Report」這個字出現在畫面文字不是依賴），只解析明確語法。
- **partial class** 合併為同一型別解析目標。
- 同名型別無法判定時記 unresolved，不要任選一個。

## 檔案與模組歸屬
- 歸屬以**檔案**為單位：同一檔案的所有型別（介面、實作、巢狀、Request/ViewModel）同模組。
- 優先序：`module-assignments.json`（使用者決定）> config `rules`（先中先得）> 介面跟實作走（pair）> 推論。
- 推論只用「與已歸屬檔案之間的唯一證據行」比大小；**平手或無證據 → Unassigned 並列入待決**，不要亂猜。
- 介面與實作分居兩個檔案時必須同模組。
- 測試專案預設排除。

## 數字
- `loc` = 檔案行數（只算一次）；`typeLoc` = 該型別起訖行數；L1 的 `fileCount`/`loc` = 唯一檔案加總。
- 節點 `tags` 一律輸出為**陣列**（PowerShell 單一元素會被展開成字串，空雜湊會變 `{}`，用 `@()`）。
- 輸出排序固定、無時間戳；JSON/HTML 用 UTF-8（無 BOM）；`.ps1` 檔需 UTF-8 with BOM 才能在 Windows PowerShell 5.1 正確顯示中文。

## 盲點監控（抓不到的東西改成「有計數」）
| 項目 | 偵測方式 | 解讀 |
|---|---|---|
| 反射（型別載入/方法呼叫） | `Activator.CreateInstance`、`Type.GetType`、`Assembly.Load*`、`GetMethod(s)`、`GetTypes`、`MakeGenericType`、`InvokeMember`（同一行只計一次） | 這些依賴完全看不到；增加就要人工檢查 |
| 反射（讀屬性/欄位） | `GetProperty/GetProperties/GetField(s)` | 通常只是讀資料，風險低 |
| `dynamic` | 關鍵字 | 呼叫目標無法靜態判定 |
| 動態路由 | Razor `asp-controller="@…"`（unresolved 的 dynamic-route） | 僅影響導覽圖，不影響程式碼循環 |
| JS 直接呼叫後端 | `fetch/$.ajax/$.get/$.post/axios` 與 `url:` 後接 `/Controller/` | 只計數，不建邊 |
| 擴充方法 | 宣告 `static … (this T x)`；以**方法名**比對他模組的呼叫鏈，列出「跨模組候選使用」 | 候選，可能高估；用來提示「這個靜態類別其實被別的模組在用」 |
測試範本 `assets/fixtures` 與 `expected.json` 的 `monitor` 區塊斷言這些計數。
