#!/usr/bin/env python3
"""check_fixtures.py — 用測試範本驗證「生成器」本身有沒有踩到已知的坑。

用法：
  # 1) 用內建生成器（預設）：自動複製範本到暫存 git repo 並建置、驗證
  python check_fixtures.py
  # 2) 驗證你自己寫的生成器：先讓它對 assets/fixtures 產出 graph.json，再
  python check_fixtures.py --graph path/to/graph.json

修改生成器的規則後務必重跑；全部通過才能拿去跑真實專案。
"""
import argparse, json, os, shutil, subprocess, sys, tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
FX = os.path.join(HERE, "..", "assets", "fixtures")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--graph", default="")
    a = ap.parse_args()
    exp = json.load(open(os.path.join(FX, "expected.json"), encoding="utf-8"))
    if a.graph:
        gpath = a.graph
        tmp = None
    else:
        tmp = tempfile.mkdtemp()
        shutil.copytree(FX, tmp, dirs_exist_ok=True)
        for cmd in (["git", "init", "-q"], ["git", "add", "-A"], ["git", "-c", "user.email=a@b", "-c", "user.name=t", "commit", "-qm", "fx"]):
            subprocess.run(cmd, cwd=tmp, check=True, capture_output=True)
        subprocess.run([sys.executable, os.path.join(HERE, "modmap.py"), "build", "--repo", tmp], capture_output=True)
        gpath = os.path.join(tmp, "docs", "module-map", "module-graph.json")
    g = json.load(open(gpath, encoding="utf-8"))
    byid = {n["id"]: n for n in g["nodes"]}
    names = {}
    for n in g["nodes"]:
        if n.get("level") != "L1":
            names.setdefault(n["name"], []).append(n)
    base = [e for e in g["edges"] if byid[e["source"]].get("level") != "L1" and byid[e["target"]].get("level") != "L1"]
    fails, ok = [], 0

    def nm(e, k):
        return byid[e[k]]["name"]
    for ne in exp["nodes"]:
        c = names.get(ne["name"], [])
        if not c:
            fails.append(f"節點不存在：{ne['name']}"); continue
        n = c[0]
        for k in ("module", "assignedBy", "isInterface", "isAbstract"):
            if k in ne and n.get(k) != ne[k]:
                fails.append(f"節點 {ne['name']}.{k} 應為 {ne[k]}，實際 {n.get(k)}（{ne.get('note', '')}）")
            elif k in ne:
                ok += 1
    for ee in exp["edges"]:
        hit = [e for e in base if nm(e, "source") == ee["source"] and nm(e, "target") == ee["target"] and
               (e["type"] == ee["type"] or ee["type"] in e.get("alsoTypes", [])) and
               ("sourcePath" not in ee or byid[e["source"]].get("path") == ee["sourcePath"]) and
               ("targetPath" not in ee or byid[e["target"]].get("path") == ee["targetPath"])]
        if ee.get("note", "").startswith("同檔"):
            continue
        if not hit:
            fails.append(f"缺少邊：{ee['source']} -> {ee['target']} [{ee['type']}]（{ee.get('note', '')}）")
        else:
            ok += 1
            if "viaInterface" in ee and not any(bool(e.get("viaInterface")) == ee["viaInterface"] for e in hit):
                fails.append(f"viaInterface 錯誤：{ee['source']} -> {ee['target']}")
    for fe in exp["forbidden"]:
        if fe.get("sameFile"):
            continue
        hit = [e for e in base if nm(e, "source") == fe["source"] and nm(e, "target") == fe["target"]]
        if "line" in fe:
            hit = [e for e in hit if any(ev.endswith(":" + str(fe["line"])) for ev in e["evidence"])]
        if hit:
            fails.append(f"不該出現的邊：{fe['source']} -> {fe['target']} {[(h['type'], h['evidence'][:2]) for h in hit]}（{fe['note']}）")
        else:
            ok += 1
    for s, t in exp["sameFileNoEdge"]:
        if any(nm(e, "source") == s and nm(e, "target") == t for e in base):
            fails.append(f"同檔型別不應產生邊：{s} -> {t}")
        else:
            ok += 1
    kinds = {u["kind"] for u in g.get("unresolvedDependencies", [])}
    for k in exp["unresolved"]:
        if k not in kinds:
            fails.append(f"應出現在 unresolvedDependencies：{k}")
        else:
            ok += 1
    for k in exp.get("forbiddenUnresolved", []):
        if k in kinds:
            fails.append(f"不應出現在 unresolvedDependencies：{k}")
        else:
            ok += 1
    pend = {n["path"] for n in g["nodes"] if n.get("assignedBy") == "inferred"}
    for p in exp["needsDecision"]:
        if p not in pend:
            fails.append(f"應被列為 inferred（待決）：{p}")
        else:
            ok += 1
    obs = g.get("architectureObservations", [])
    for o in exp["observations"]:
        if not any(x["rule"] == o["rule"] and byid[x["source"]]["name"] == o["source"] and byid[x["target"]]["name"] == o["target"] for x in obs):
            fails.append(f"缺少架構觀察 {o}")
        else:
            ok += 1
    mon = g.get("limitationMonitor", {})
    got = {"reflection": mon.get("reflection", {}).get("count"), "jsHttpCalls": mon.get("jsHttpCalls", {}).get("count"),
           "dynamicRoutes": mon.get("dynamicRoutes", {}).get("count"),
           "extensionCrossModuleCandidateUses": sum(x["crossModuleCandidateUses"] for x in mon.get("extensionMethods", []))}
    for k, v in exp.get("monitor", {}).items():
        if k.startswith("_"):
            continue
        if got.get(k) != v:
            fails.append(f"盲點監控 {k} 應為 {v}，實際 {got.get(k)}")
        else:
            ok += 1
    # 去重：同 (source,target,證據行) 只能出現一次
    seen = {}
    for e in base:
        for ev in e["evidence"]:
            k = (e["source"], e["target"], ev)
            if k in seen:
                fails.append(f"同一行被重複計數：{nm(e, 'source')} -> {nm(e, 'target')} {ev} ({seen[k]} / {e['type']})")
            seen[k] = e["type"]
    # N04：同檔所有型別的 typeLoc 加總不得超過檔案行數（含巢狀型別）
    byp = {}
    for n in g["nodes"]:
        if n.get("level") != "L1" and n.get("path"):
            byp.setdefault(n["path"], []).append(n)
    over = [(p, sum(x.get("typeLoc") or 0 for x in v), v[0].get("loc")) for p, v in byp.items()
            if v[0].get("loc") is not None and sum(x.get("typeLoc") or 0 for x in v) > v[0]["loc"]]
    if over:
        fails.append(f"N04 同檔 typeLoc 加總超過檔案行數：{over}")
    else:
        ok += 1
    # v2.0: schemaVersion
    if "schemaVersion" in exp:
        if g.get("schemaVersion") != exp["schemaVersion"]:
            fails.append(f"schemaVersion 應為 {exp['schemaVersion']}，實際 {g.get('schemaVersion')}")
        else:
            ok += 1
    # v2.0: coupling.blastRadiusTop10（同檔介面 DI 傳導）
    br_names = {x.get("name") for x in g.get("coupling", {}).get("blastRadiusTop10", [])}
    for name in exp.get("blastRadiusIncludes", []):
        if name not in br_names:
            fails.append(f"coupling.blastRadiusTop10 缺少 {name}，實際 {sorted(br_names)}")
        else:
            ok += 1
    # v2.0: externalDependencies.packages
    ext_by_name = {p["name"]: p for p in g.get("externalDependencies", {}).get("packages", [])}
    for pe in exp.get("externalPackages", []):
        pkg = ext_by_name.get(pe["name"])
        if not pkg:
            fails.append(f"externalDependencies 缺少套件：{pe['name']}")
            continue
        if "version" in pe and pkg.get("version") != pe["version"]:
            fails.append(f"套件 {pe['name']} version 應為 {pe['version']}，實際 {pkg.get('version')}")
        elif "version" in pe:
            ok += 1
        if "modulesInclude" in pe:
            mods = set(pkg.get("modules", []))
            missing_mods = [m for m in pe["modulesInclude"] if m not in mods]
            if missing_mods:
                fails.append(f"套件 {pe['name']} modules 應包含 {missing_mods}，實際 {sorted(mods)}")
            else:
                ok += 1
        if "modulesExact" in pe:
            if pkg.get("modules") != pe["modulesExact"]:
                fails.append(f"套件 {pe['name']} modules 應為 {pe['modulesExact']}，實際 {pkg.get('modules')}")
            else:
                ok += 1
    # v2.0: customRuleFindings
    findings = g.get("customRuleFindings", [])
    for cf in exp.get("customRuleFindings", []):
        hit = [
            f for f in findings
            if f.get("ruleId") == cf["ruleId"]
            and (f.get("source") in byid and byid[f["source"]]["name"] == cf["source"])
        ]
        if not hit:
            fails.append(f"customRuleFindings 缺少 {cf}")
        else:
            ok += 1
    # v2.0: moduleMetrics 覆蓋所有 L1 模組與 [0.0, 1.0] 值域
    l1_mods = sorted({n["module"] for n in g["nodes"] if n.get("level") == "L1"})
    mm_by_mod = {m["module"]: m for m in g.get("moduleMetrics", []) if isinstance(m, dict) and "module" in m}
    missing_mm = [m for m in l1_mods if m not in mm_by_mod]
    if missing_mm:
        fails.append(f"moduleMetrics 缺少 L1 模組：{missing_mm}")
    else:
        ok += 1
    bad_bounds = []
    for mod in l1_mods:
        m = mm_by_mod.get(mod)
        if not m:
            continue
        for mk in ("instability", "abstractness", "distance"):
            v = m.get(mk)
            if v is None or isinstance(v, bool) or not isinstance(v, (int, float)) or v < 0.0 or v > 1.0:
                bad_bounds.append(f"{mod}.{mk}={v}")
    if bad_bounds:
        fails.append(f"moduleMetrics 指標超出 [0.0, 1.0]：{bad_bounds}")
    else:
        ok += 1
    for mod, min_abs in exp.get("moduleMetricsMinAbstract", {}).items():
        actual_abs = (mm_by_mod.get(mod) or {}).get("abstractClassCount", 0)
        if actual_abs < min_abs:
            fails.append(f"moduleMetrics[{mod}].abstractClassCount 應 >= {min_abs}，實際 {actual_abs}")
        else:
            ok += 1
    # validate_graph.py 檢查（0 FAIL）
    vr = subprocess.run(
        [sys.executable, os.path.join(HERE, "validate_graph.py"), gpath, "--format", "json"],
        capture_output=True, text=True, encoding="utf-8", errors="replace",
    )
    if vr.returncode != 0:
        fails.append(f"validate_graph.py 回傳非 0（{vr.returncode}）：{vr.stdout.strip()[:300]}")
    else:
        try:
            vdata = json.loads(vr.stdout)
            vfail = vdata.get("summary", {}).get("FAIL", 0)
            if vfail:
                fails.append(f"validate_graph.py 有 {vfail} 項 FAIL")
            else:
                ok += 1
        except ValueError as exc:
            fails.append(f"validate_graph.py JSON 解析失敗：{exc}")
    print(f"通過 {ok} 項；失敗 {len(fails)} 項")
    for f in fails:
        print(" ✗", f)
    if tmp:
        shutil.rmtree(tmp, ignore_errors=True)
    sys.exit(1 if fails else 0)


if __name__ == "__main__":
    main()
