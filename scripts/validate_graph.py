#!/usr/bin/env python3
"""validate_graph.py — 模組關聯地圖 JSON 品質檢查。

用法：python validate_graph.py graph.json [--strict] [--format md|json] [--allow-tests]
結束碼：0 = 無 FAIL；1 = 有 FAIL（--strict 時 WARN 也算失敗）。
檢查項目來自實戰踩過的坑，每個代碼的意義見 references/graph-schema.md 結尾。
"""
import argparse, collections, json, sys

NAV_TYPES = {"路由", "View渲染", "Script引用"}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("graph")
    ap.add_argument("--strict", action="store_true")
    ap.add_argument("--format", default="md", choices=["md", "json"])
    ap.add_argument("--allow-tests", action="store_true")
    a = ap.parse_args()
    g = json.load(open(a.graph, encoding="utf-8"))
    res = []  # (level, code, message, details)

    def add(level, code, msg, details=None):
        res.append((level, code, msg, details or []))

    for k in ("nodes", "edges", "modules", "summary"):
        if k not in g:
            add("FAIL", "S01", f"缺少頂層欄位 {k}")
    for k in ("unresolvedDependencies",):
        if k not in g:
            add("WARN", "S01", f"缺少頂層欄位 {k}")
    if not ("cycleAnalysis" in g or "circularDependencies" in g):
        add("WARN", "S01", "缺少 cycleAnalysis / circularDependencies")
    nodes = g.get("nodes", [])
    edges = g.get("edges", [])
    byid = {}
    dup = []
    for n in nodes:
        if n["id"] in byid:
            dup.append(n["id"])
        byid[n["id"]] = n
    if dup:
        add("FAIL", "S02", f"節點 id 重複 {len(dup)} 個", dup[:10])
    # 聚合用的「模組邊」（兩端為 L1）與一般邊分開檢查，避免重複計數
    all_edges = edges
    edges = [e for e in all_edges if not (e["source"] in byid and e["target"] in byid and
             (byid[e["source"]].get("level") == "L1" or byid[e["target"]].get("level") == "L1"))]
    module_edges = [e for e in all_edges if e not in edges] if len(edges) != len(all_edges) else []
    dang = [e for e in all_edges if e["source"] not in byid or e["target"] not in byid]
    if dang:
        add("FAIL", "S03", f"懸空邊 {len(dang)} 條", [f'{e["source"]} -> {e["target"]}' for e in dang[:10]])
    noev = [e for e in all_edges if not e.get("evidence")]
    if noev:
        add("FAIL", "S04", f"{len(noev)} 條邊沒有證據（檔案:行號）", [f'{e["source"]} -> {e["target"]} ({e["type"]})' for e in noev[:10]])
    seen = collections.Counter((e["source"], e["target"], e["type"]) for e in edges)
    seen.update(collections.Counter((e["source"], e["target"], e["type"], e.get("viaInterface")) for e in module_edges))
    d = [k for k, c in seen.items() if c > 1]
    if d:
        add("WARN", "S05", f"重複邊（source,target,type 相同）{len(d)} 組", [str(x) for x in d[:10]])
    sl = [e for e in edges if e["source"] == e["target"]]
    if sl:
        add("WARN", "S06", f"自我迴圈 {len(sl)} 條（路由到自己、靜態自呼叫通常無意義）",
            [f'{byid[e["source"]]["name"]} ({e["type"]}) {e["evidence"][:1]}' for e in sl if e["source"] in byid])

    non_l1 = [n for n in nodes if n.get("level") != "L1"]
    mods = {m["name"] for m in g.get("modules", [])}
    badmod = sorted({n["module"] for n in nodes if n.get("module") not in mods})
    if badmod and mods:
        add("WARN", "M01", "節點的 module 不在 modules 清單", badmod[:10])

    # M02 moduleMetrics 完整性與值域檢查
    def _ver_tuple(v):
        try:
            return tuple(int(x) for x in str(v).split(".")[:2])
        except ValueError:
            return (0, 0)

    mm = g.get("moduleMetrics")
    if _ver_tuple(g.get("schemaVersion", "1.0")) >= (2, 0) and mm is None:
        add("WARN", "M02", "schemaVersion >= 2.0 但缺少 moduleMetrics")
    elif isinstance(mm, list):
        bad_m = []
        for m in mm:
            if not isinstance(m, dict):
                bad_m.append(str(m))
                continue
            for mk in ("instability", "abstractness", "distance"):
                val = m.get(mk)
                if val is None or isinstance(val, bool) or not isinstance(val, (int, float)) or val < 0.0 or val > 1.0:
                    bad_m.append(f'{m.get("module", "?")}.{mk}={val}')
        if bad_m:
            add("WARN", "M02", f"moduleMetrics 有 {len(bad_m)} 項指標超出 [0.0, 1.0] 範圍", bad_m[:10])

    # N01 同檔多模組
    byp = collections.defaultdict(list)
    for n in non_l1:
        if n.get("path"):
            byp[n["path"]].append(n)
    split = {p: v for p, v in byp.items() if len({x["module"] for x in v}) > 1}
    if split:
        add("FAIL", "N01", f"同一檔案被拆到多個模組 {len(split)} 個檔案（介面/實作/巢狀型別必須同模組）",
            [f'{p.split("/")[-1]}: ' + ", ".join(f'{x["name"]}={x["module"]}' for x in v) for p, v in list(split.items())[:10]])
    # N03 LOC
    l1 = [n for n in nodes if n.get("level") == "L1" and not n.get("filterOnly")]
    z = [n["name"] for n in l1 if not n.get("loc") or not n.get("fileCount")]
    if z:
        add("FAIL", "N03", "L1 模組的 loc/fileCount 為 0（應為唯一檔案加總）", z)
    uniq_loc = sum(v[0]["loc"] for v in byp.values() if v[0].get("loc") is not None)
    l1_loc = sum(n.get("loc", 0) for n in l1)
    if l1 and abs(uniq_loc - l1_loc) > 0:
        add("WARN", "N03", f"L1 loc 加總 {l1_loc} ≠ 唯一檔案 loc {uniq_loc}")
    nt = [n["name"] for n in non_l1 if n.get("typeLoc") is None]
    if nt:
        add("WARN", "N04", f"{len(nt)} 個節點缺 typeLoc（同檔多型別時大小會失真）", nt[:10])
    over = [(p, sum(x.get("typeLoc") or 0 for x in v), v[0]["loc"]) for p, v in byp.items()
            if v[0].get("loc") is not None and sum(x.get("typeLoc") or 0 for x in v) > v[0]["loc"]]
    if over:
        add("FAIL", "N04", f"{len(over)} 個檔案的 typeLoc 加總超過檔案行數", [str(o) for o in over[:10]])
    shared_no_flag = [p for p, v in byp.items() if len(v) > 1 and not all(x.get("sharedFile") for x in v)]
    if shared_no_flag:
        add("WARN", "N04", f"{len(shared_no_flag)} 個多型別檔案未標 sharedFile", shared_no_flag[:5])
    badtags = [n["name"] for n in nodes if "tags" in n and not isinstance(n["tags"], list)]
    if badtags:
        add("FAIL", "N05", "tags 不是陣列（PowerShell 單一元素展開 / 空雜湊），前端 forEach 會出錯；請用 @()", badtags[:10])
    if non_l1 and not any("isInterface" in n for n in non_l1):
        add("WARN", "N06", "節點缺 isInterface（無法分辨介面/具象依賴，規則 A 不可靠）")
    if not a.allow_tests:
        tn = [n["path"] for n in non_l1 if ".Tests/" in (n.get("path") or "") or (n.get("path") or "").startswith("tests/")]
        if tn:
            add("FAIL", "N07", f"測試專案節點混入圖中 {len(tn)} 個", tn[:5])
    inf = [n for n in nodes if n.get("assignedBy") == "inferred"]
    pend = [n for n in nodes if n.get("assignmentStatus") in ("needs-user-confirm", "pending-review")]
    if inf:
        add("WARN", "N08", f"{len(inf)} 個節點歸屬仍是 inferred（猜測），需使用者確認", sorted({n["path"] for n in inf})[:10])
    if pend:
        add("WARN", "N08", f"{len(pend)} 個節點歸屬待使用者確認", sorted({n["path"] for n in pend})[:10])

    # 邊品質
    lines = collections.defaultdict(set)
    for e in edges:
        for ev in e.get("evidence", []):
            lines[(e["source"], e["target"], ev)].add(e["type"])
    multi = {k: v for k, v in lines.items() if len(v) > 1}
    if multi:
        ex = [f'{byid[k[0]]["name"]}->{byid[k[1]]["name"]} {k[2].split("/")[-1]} {sorted(v)}' for k, v in list(multi.items())[:6] if k[0] in byid and k[1] in byid]
        add("WARN", "E01", f"同一行程式碼被多種邊類型重複計數 {len(multi)} 處（引用次數、扇入/扇出被灌水）；應以主類型保留，其餘放 alsoTypes", ex)
    cl = [e for e in edges if e.get("count") is not None and e["count"] < len(set(e.get("evidence", [])))]
    if cl:
        add("WARN", "E02", f"{len(cl)} 條邊 count 小於唯一證據行數")
    if edges and not any("viaInterface" in e for e in edges):
        add("WARN", "E03", "邊缺 viaInterface（無法區分介面與具象依賴）")
    di = sum(1 for e in edges if e["type"] == "DI注入")
    call = sum(1 for e in edges if e["type"] == "呼叫")
    if di and call < 0.3 * di:
        add("WARN", "E04", f"呼叫邊({call})遠少於 DI 邊({di})：可能只用建構子參數名比對，漏掉 _欄位名. 的呼叫")
    deg = collections.Counter()
    for e in edges:
        deg[e["source"]] += 1
        deg[e["target"]] += 1
    iso = [n for n in non_l1 if deg[n["id"]] == 0 and not n.get("conventionalLoad") and not n.get("hostType")]
    isoc = [n["name"] for n in iso if n.get("kind") == "Controller"]
    if isoc:
        add("FAIL", "E05", "Controller 沒有任何邊（至少應有 DI 或 View）", isoc)
    if non_l1 and len(iso) > 0.05 * len(non_l1):
        add("WARN", "E05", f"孤立節點 {len(iso)} 個（>{5}%）：多為型別引用未解析", [f'{n["kind"]}:{n["name"]}' for n in iso[:15]])
    elif iso:
        add("INFO", "E05", f"孤立節點 {len(iso)} 個（同檔附屬型別請標 hostType）", [f'{n["kind"]}:{n["name"]}' for n in iso[:15]])

    # 循環與違規
    ca = g.get("cycleAnalysis", {})
    for gname, grp in ca.items():
        if not isinstance(grp, dict):
            continue
        cyc = [s for s in grp.get("sccs", []) if s.get("cyclic")]
        for s in cyc:
            ex = [m for m in s["modules"] if m in ("Data", "Infrastructure")]
            if ex:
                add("WARN", "C01", f"[{gname}] SCC 含 {ex}：EF 映射/組合根依賴應排除於模組循環之外")
        sizes = grp.get("sccSizes")
        if sizes and cyc and sorted(sizes) != sorted(s["size"] for s in cyc):
            add("WARN", "C01", f"[{gname}] sccSizes {sizes} 與 SCC 成員數 {[s['size'] for s in cyc]} 不符（可能是路徑長度）")
        for s in cyc:
            cands = s.get("minimalRemovalCandidates", [])
            if cands and not any(k in s for k in ("removalSet", "minimumRemovalSet")) and not any(c.get("sccDisappearsAfterRemoval") for c in cands):
                add("WARN", "C02", f"[{gname}] 只有單邊候選且移除後皆未破環；需輸出『整組最小移除邊集』並驗證無環")
    viol = g.get("architectureViolations")
    obs = g.get("architectureObservations")
    if viol is not None and len(viol) == 0 and obs is None:
        add("WARN", "V01", "違規為 0 但沒有 architectureObservations/ruleScope：0 只代表測試範圍內通過，不代表無耦合")
    if viol is not None and "architectureRuleStatus" not in g and "ruleScope" not in g:
        add("WARN", "V01", "缺少各規則適用範圍說明（ruleScope / architectureRuleStatus）")

    # R01 customRuleFindings error 級別檢查
    crf = g.get("customRuleFindings") or []
    crf_err = [f for f in crf if isinstance(f, dict) and f.get("severity") == "error"]
    if crf_err:
        sample_ids = sorted({str(f.get("ruleId", "?")) for f in crf_err})[:10]
        add("WARN", "R01", f"customRuleFindings 有 {len(crf_err)} 筆 severity=error 違規", sample_ids)

    counts = collections.Counter(r[0] for r in res)
    out = {"summary": {"nodes": len(nodes), "edges": len(edges), "moduleEdges": len(module_edges), **counts}, "results": [
        {"level": l, "code": c, "message": m, "details": d} for l, c, m, d in res]}
    if a.format == "json":
        print(json.dumps(out, ensure_ascii=False, indent=2))
    else:
        print(f"# 圖資料檢查：{a.graph}\n")
        print(f"節點 {len(nodes)}、邊 {len(edges)}（另有聚合模組邊 {len(module_edges)}）；FAIL {counts['FAIL']}、WARN {counts['WARN']}、INFO {counts['INFO']}\n")
        order = {"FAIL": 0, "WARN": 1, "INFO": 2}
        for l, c, m, d in sorted(res, key=lambda r: (order[r[0]], r[1])):
            print(f"- **{l} {c}** {m}")
            for x in d[:10]:
                print(f"  - {x}")
        if not res:
            print("全部通過。")
    bad = counts["FAIL"] + (counts["WARN"] if a.strict else 0)
    sys.exit(1 if bad else 0)


if __name__ == "__main__":
    main()
