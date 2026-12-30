#!/usr/bin/env python3
"""assignment_evidence.py — 為「模組歸屬有歧異的檔案」收集證據，供決策卡片使用。

用法：
  python assignment_evidence.py graph.json --pending               # 所有 inferred / needs-user-confirm / pending-review 的檔案
  python assignment_evidence.py graph.json --paths Services/AdminService.cs,Models/User.cs
  python assignment_evidence.py graph.json --pending --src /path/to/repo   # 另外 grep 原始碼，補圖上抓不到的使用處

輸出（Markdown）每個檔案包含：目前歸屬、被哪些模組引用／引用哪些模組（含證據行）、
候選模組分數、是否橫切（>=3 個模組使用）、介面/實作是否分居不同檔案或模組、啟發式建議。
建議只是線索，不是結論；請放進決策卡片讓使用者決定。
"""
import argparse, collections, json, os, re, sys

INFRA = {"Infrastructure"}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("graph")
    ap.add_argument("--pending", action="store_true")
    ap.add_argument("--paths", default="")
    ap.add_argument("--src", default="")
    ap.add_argument("--top", type=int, default=5)
    a = ap.parse_args()
    g = json.load(open(a.graph, encoding="utf-8"))
    nodes = [n for n in g["nodes"] if n.get("level") != "L1"]
    byid = {n["id"]: n for n in g["nodes"]}
    byp = collections.defaultdict(list)
    for n in nodes:
        if n.get("path"):
            byp[n["path"]].append(n)
    if a.pending:
        paths = sorted({n["path"] for n in nodes if n.get("assignedBy") == "inferred" or
                        n.get("assignmentStatus") in ("needs-user-confirm", "pending-review")})
    else:
        want = [p for p in a.paths.split(",") if p]
        paths = sorted(p for p in byp if any(p.endswith(w) for w in want))
    if not paths:
        print("沒有符合的檔案。"); return
    inc = collections.defaultdict(list)   # path -> (src module, src path, evidence, type, viaInterface)
    out = collections.defaultdict(list)
    for e in g["edges"]:
        s, t = byid.get(e["source"]), byid.get(e["target"])
        if not s or not t or "L1" in (s.get("level"), t.get("level")):
            continue
        if s.get("path") == t.get("path"):
            continue
        for ev in e.get("evidence", [])[:50]:
            inc[t["path"]].append((s["module"], s["path"], ev, e["type"], t["name"]))
            out[s["path"]].append((t["module"], t["path"], ev, e["type"], t["name"]))
    path2mod = {p: v[0]["module"] for p, v in byp.items()}
    names_by_module = collections.defaultdict(set)
    for p, v in byp.items():
        for n in v:
            names_by_module[n["name"]].add(p)
    print(f"# 歸屬證據（{len(paths)} 個檔案）\n")
    for p in paths:
        ns = byp[p]
        cur = ns[0]["module"]
        print(f"## {p}\n")
        print(f"- 型別：{', '.join(n['name'] for n in ns)}；目前歸屬 **{cur}**（assignedBy={ns[0].get('assignedBy')}，status={ns[0].get('assignmentStatus', '-')}）；{ns[0].get('loc')} 行")
        i = collections.defaultdict(set); o = collections.defaultdict(set)
        for m, sp, ev, ty, tn in inc[p]:
            i[m].add(ev)
        for m, tp, ev, ty, tn in out[p]:
            o[m].add(ev)
        print(f"- 被引用（唯一證據行，依模組）：{ {m: len(v) for m, v in sorted(i.items(), key=lambda x: -len(x[1]))} }")
        print(f"- 引用他人（唯一證據行，依模組）：{ {m: len(v) for m, v in sorted(o.items(), key=lambda x: -len(x[1]))} }")
        for m, v in sorted(i.items(), key=lambda x: -len(x[1]))[:a.top]:
            print(f"  - 被 {m} 引用：{sorted(v)[:3]}")
        for m, v in sorted(o.items(), key=lambda x: -len(x[1]))[:a.top]:
            print(f"  - 引用 {m}：{sorted(v)[:3]}")
        score = collections.Counter()
        for m, v in list(i.items()) + list(o.items()):
            if m != cur and m not in INFRA:
                score[m] += len(v)
        users = {m for m in i if m not in INFRA}
        cross = len(users) >= 3
        print(f"- 候選模組分數（排除目前歸屬與 Infrastructure）：{dict(score.most_common(4)) or '無跨模組證據'}")
        print(f"- 橫切旗標：{'是（被 ' + str(len(users)) + ' 個模組使用）' if cross else '否'}")
        sib = []
        for n in ns:
            nm = n["name"]
            pair = nm[1:] if re.match(r"^I[A-Z]", nm) else "I" + nm
            for q in names_by_module.get(pair, ()):
                if q != p:
                    sib.append(f"{nm} ↔ {pair}（{q}，{path2mod[q]}）")
        if sib:
            print(f"- 介面/實作分居：{sib}（歸屬規則：介面跟實作走；請確認兩邊同模組）")
        # 啟發式
        sug, why = cur, "維持目前歸屬"
        if cross and not any(m not in ("Shared", "Data", "Infrastructure") for m in o):
            sug, why = "Shared", "被多個模組使用，且自己不依賴任何業務模組"
        elif cross:
            sug, why = cur, "被多個模組使用但也依賴業務模組：放 Shared 會違反 Shared 不得依賴業務；建議維持並讓呼叫端走介面"
        elif i and max(len(v) for v in i.values()) >= 0.7 * sum(len(v) for v in i.values()) and max(i, key=lambda m: len(i[m])) not in INFRA:
            top = max(i, key=lambda m: len(i[m])); sug, why = top, f"七成以上的引用來自 {top}"
        elif not i and not o:
            sug, why = cur, "圖上沒有任何證據：需要 --src grep 或詢問使用者"
        print(f"- 啟發式建議：**{sug}**（{why}；這只是線索，不是結論）")
        if a.src:
            hits = collections.defaultdict(list)
            for n in ns:
                pat = re.compile(r"\b" + re.escape(n["name"]) + r"\b")
                for root, dirs, files in os.walk(a.src):
                    dirs[:] = [d for d in dirs if d not in ("bin", "obj", "node_modules", ".git", "lib")]
                    for f in files:
                        if not f.endswith((".cs", ".cshtml", ".js")):
                            continue
                        fp = os.path.join(root, f)
                        rel = os.path.relpath(fp, a.src).replace(os.sep, "/")
                        if rel.endswith(p) or ".Tests" in rel:
                            continue
                        try:
                            for ln, line in enumerate(open(fp, encoding="utf-8", errors="ignore"), 1):
                                if pat.search(line) and not line.lstrip().startswith("//"):
                                    hits[path2mod.get(next((k for k in path2mod if rel.endswith(k) or k.endswith(rel)), ""), "(未在圖中)")].append(f"{rel}:{ln}")
                        except OSError:
                            pass
            print(f"- 原始碼 grep（排除自身與測試、註解行）：{ {m: len(v) for m, v in hits.items()} or '無命中' }")
            for m, v in list(hits.items())[:a.top]:
                print(f"  - {m}：{v[:3]}")
        print()


if __name__ == "__main__":
    main()
