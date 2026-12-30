# 增量更新與額度（token）節省

**額度被燒光的原因**不是腳本跑得慢，而是每次都讓 Agent 重新讀程式碼、重寫分析腳本、反覆除錯。
這個 Skill 的做法：把所有確定性的工作交給 `scripts/`，Agent 只負責「有歧異時的決策卡片」。

## 日常更新：一行指令，通常 0 額度
```
python <skill>/scripts/modmap.py update --repo <專案根目錄>
```
| 結束碼 | 意義 | Agent 要做什麼 |
|---|---|---|
| 0 | 完成或已是最新，沒有待決事項（棘輪檢查通過） | **什麼都不用做**（可以直接把 changes.md 摘要貼給使用者） |
| 1 | 執行錯誤（設定檔錯誤、缺圖譜、無法解析基準 ref 等） | 看錯誤訊息修正設定或參數，不要重寫腳本 |
| 2 | CLI 參數語法錯誤（`argparse`） | 修正指令參數後重跑 |
| 3（`status`） | 需要更新 | 執行 `update` |
| 4（`--fail-on-regression`） | 棘輪退化（新增循環、循環新增跨模組邊、新增觀察、新增自訂規則違規或 `max-fan-out` 惡化） | 讀 `changes.md` 棘輪門檻檢查段落，回報退化項目 |
| 10 | 完成，但有待決事項 | 只讀 `docs/module-map/needs-decision.md`，做決策卡片 |

## 增量如何運作
1. `.cache/state.json` 記錄上次處理的 commit、設定雜湊、產生器版本、assignments 雜湊。
2. `git diff --name-status -M <上次 commit> HEAD` + `git status --porcelain`：找出相關異動；沒有異動、設定與 assignments 都沒變 → 直接結束（不重建、不產生 diff）。
3. 有異動：每個檔案以**內容雜湊**比對 `.cache/facts.json`，**只重新解析變動/新增的檔案**，刪除的檔案移除；連結階段（名稱解析、邊、歸屬、循環）全域重算（毫秒～秒級，且保證與完整建置結果逐位元相同）。
4. 寫出 `changes.md`：git log、異動檔案、節點/模組依賴/架構觀察/循環/**盲點監控**的變化——**給人與 Agent 讀這份就夠，不要再讀整張圖**。
5. 基準 commit 消失（rebase/shallow clone）→ 自動完整重建（DP-14）。

## 省額度守則（給 Agent）
- **不要重寫生成器**；用內建的 `modmap.py`。要改規則就改 config 或 assignments。
- 先跑 `status`/`update`，結束碼 0 就停。
- 只有結束碼 10 才讀 `needs-decision.md`；證據一律由腳本產生，不要自己 grep 全專案。
- 讀圖用 `changes.md`、`validate_graph.py` 輸出、`cycles.py` 輸出；不要把 module-graph.json（上百 KB）讀進對話。
- `.cache/` 加入 `.gitignore`；`module-graph.json`、`module-map.html`、`module-assignments.json`、`decisions.md` 建議納入版控。
- 放進 CI（push 後 `modmap.py update`）可完全不經過 Agent；結束碼 10 時才通知人。

### CI 範例（GitHub Actions，不用 Agent）
```yaml
- uses: actions/checkout@v4
  with:
    fetch-depth: 0   # 必要：git merge-base 需要完整歷史才能比對基準分支
- name: Update module map & ratchet gate
  shell: bash
  run: |
    set +e
    python tools/dotnet-module-map/scripts/modmap.py update --fail-on-regression --baseline origin/main
    rc=$?
    set -e
    if [ "$rc" -eq 0 ]; then
      echo "Module map updated and ratchet gate passed."
    elif [ "$rc" -eq 10 ]; then
      echo "::warning::Module map has pending decisions (see docs/module-map/needs-decision.md)."
    elif [ "$rc" -eq 4 ]; then
      echo "::error::Architecture regression detected (exit 4). See docs/module-map/changes.md."
      exit 4
    else
      echo "::error::modmap.py failed with exit code $rc."
      exit "$rc"
    fi
- uses: actions/upload-artifact@v4
  if: always()
  with: { name: module-map, path: docs/module-map/ }
```
