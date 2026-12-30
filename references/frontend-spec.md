# 前端（module-map.html）規格與驗收

`assets/template.html` 已實作下列規格；modmap.py 會把圖資料與 Cytoscape 3.30.4 內嵌進單一 HTML（離線可用）。
若要改版面或換前端，必須維持這些行為。

## 預設畫面（L1）
- **固定分層版面**：上排 Infrastructure（組合根）、中排業務模組、下排 Shared、最下 Data。不要預設網格或力導向（邊會穿過節點、標籤重疊）。
- 模組節點依模組配色，標籤在節點內且節點寬度隨標籤（`width:'label'`），不得截斷。
- 模組間邊聚合：每個方向一條，粗細依引用次數（對數），標註數字。
- **導覽連結預設隱藏**（勾選才顯示，虛線）；介面依賴可切換；模組內邊預設隱藏。
- 紅色 = 屬於所選循環組的邊；橘色 = 所選架構觀察（A/B/C）；邊類型有圖例。

## 互動
- 單擊節點：高亮上下游（出邊藍、入邊紫），其餘淡化；點空白處取消。
- **雙擊模組展開/收合**：展開後顯示該模組的類別（網格排列於模組框內），與其他模組的邊以聚合節點呈現；**展開後不得出現「完全沒有邊」**。
- 類別標籤放節點下方並有底色；介面為菱形、Controller 圓角方塊、View 方塊。
- 搜尋（類別/模組/路徑；命中收合模組內的項目時提示展開）、版面切換（分層/力導向/同心圓/網格，中文）、大小切換（型別行數/被依賴數）、標籤篩選（Excel 等橫切標籤以粗框標示）。
- 側欄：概況、邊類型圖例、循環（可切換 4+1 組、可點擊聚焦、顯示最小移除集）、架構觀察與規則範圍、**模組健康度（I/A/D）**、**影響半徑與核心度 Top 10**、**外部套件相依**、**自訂規則發現**、扇入/扇出 Top 10、未解析、資料表↔模組。
  - v1.x JSON 缺上述 v2.0 欄位時，對應區塊自動隱藏，不拋錯。
  - 側欄所有點擊操作採 `data-*` 屬性＋事件委派，禁止 `onclick` 字串拼接。
- **圖形／DSM 矩陣切換**：頂部提供 `圖形檢視`（預設）｜`矩陣檢視（DSM）`，`#cy` 與 `#dsm` 互斥顯示。
  - 軸序依 `GRAPH.layers`：`composition` → `business`（字母序）→ `base` → `data` → `Unassigned`；列＝來源、欄＝目標。
  - 循環格以底色標示（`.dsm-cyc`），最小移除集以粗紅框標示（`.dsm-rem`），命中觀察以橘色 `outline`／`box-shadow` 標示（`.dsm-obs`），三者疊加不互蓋。
  - 切換 `#nav`、`#iface`、`#obs`、`#cg` 時若處於 DSM 模式會即時重算重繪；點擊非空格在 `#dsmDetail` 顯示跳脫後的 L2 證據；切回圖形時呼叫 `cy.resize()` 並清空 `#dsmDetail`。
- **N-hop 聚焦子圖**：頂部提供跳數（`1`/`2`/`3`/`0` 全部傳遞）、方向（`both`/`in`/`out`）與 `只顯示聚焦子圖`（`#isolate`）。
  - 啟用 `isolate` 時保留範圍內子節點的父層 compound 節點（`inRange.union(inRange.parents())`）。
  - `clearHl()` 必須清除 `.dim`、`.hidden`、`.hlOut`、`.hlIn`、`.sel`；`toggle()` 亦不得殘留 `.hidden`。
- 深色模式、匯出 PNG、匯出 SVG（淺／深色模式皆須對比清晰）。

## 技術限制
- 單檔、離線：不得有 CDN 或外部請求；內嵌 JSON 的 `</` 要跳脫。
- `tags` 以 `Array.isArray` 防護；節點大小用 `typeLoc`（不是 `loc`，避免同檔多型別重複計入）。
- 暴露 `window.cy`、`window.__toggle(模組名)`、`window.__render()`、`window.__setView("graph"|"dsm")`、`window.__focusHops(nodeId, hops, dir, isolate)`、`window.__clearHl()`、`window.__mapReady` 供自動化驗收。

## 驗收（scripts/check_html.py + Playwright）
1. console error / pageerror / requestfailed / 對外請求皆為 0；內嵌資料與 JSON 一致。
2. 1400×900 截圖三態：`default.png`（L1 預設）、`dsm.png`（DSM 矩陣檢視）、`hops.png`（N-hop isolate 聚焦）。驗證 `isolate` 狀態下 `visible > 0 && visible + hidden === total`，`clearHl()` 後 `hidden === 0`，不存在的 `nodeId` 回傳 `false`。
3. 以移除 v2.0 欄位的 v1.x fixture JSON 生成 HTML 實測開啟，斷言 `0 pageerror`。
4. 用真實專案的圖再跑一次（資料量不同，版面問題常在這時才出現）。
