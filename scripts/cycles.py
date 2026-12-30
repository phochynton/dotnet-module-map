#!/usr/bin/env python3
"""cycles.py — 模組層級循環分析（SCC、兩兩互依、整組最小移除邊集、情境分析）。

用法：
  python cycles.py graph.json                                  # 預設：程式碼依賴（含介面），排除 Data/Infrastructure
  python cycles.py graph.json --group navigation               # 只看導覽連結（路由/View渲染/Script引用）
  python cycles.py graph.json --concrete-only                  # 只看具象依賴（viaInterface=false）
  python cycles.py graph.json --base-layer Shared              # 情境：Shared 為基礎層，移除 Shared → 業務模組的邊再算
  python cycles.py graph.json --format json

為什麼這樣設計（來自實戰）：
- 引用次數以「唯一證據行」計，同一行被多種邊類型重複命中只算一次。
- Data（EF 映射）與 Infrastructure（組合根）預設排除，否則所有模組都會被拉進同一個環。
- 單邊「候選」無法破環；必須算「整組」最小移除集並驗證移除後為 DAG。
- 用位元遮罩 DP 找最小回饋邊集（n<=20），不是列舉前 10 條便宜的邊。
"""
import argparse, collections, json, sys

NAV = {"路由", "View渲染", "Script引用"}
MAP_TYPES = {"資料庫映射"}


def load_edges(g, group, concrete_only, exclude, types):
    byid = {n["id"]: n for n in g["nodes"]}
    agg = collections.defaultdict(lambda: {"lines": {}, "edges": set(), "types": collections.Counter()})
    for e in g["edges"]:
        s, t = byid.get(e["source"]), byid.get(e["target"])
        if not s or not t or "L1" in (s.get("level"), t.get("level")):
            continue  # 聚合模組邊另算，避免重複
        if e["type"] in MAP_TYPES:
            continue
        if types and e["type"] not in types:
            continue
        if not types:
            if group == "code" and e["type"] in NAV:
                continue
            if group == "navigation" and e["type"] not in NAV:
                continue
        if concrete_only and e.get("viaInterface"):
            continue
        sm, tm = s["module"], t["module"]
        if sm == tm or sm in exclude or tm in exclude:
            continue
        slot = agg[(sm, tm)]
        slot["edges"].add(e["id"])
        for ev in e.get("evidence", []):
            slot["lines"].setdefault(ev, e["type"])
        slot["types"][e["type"]] += 1
    return {k: {"weight": len(v["lines"]), "lines": sorted(v["lines"]), "edges": sorted(v["edges"]),
                "types": dict(v["types"])} for k, v in agg.items()}


def tarjan(nodes, adj):
    idx, low, on, st, out, c = {}, {}, set(), [], [], [0]

    def sc(v):
        stack = [(v, iter(adj.get(v, ())))]
        idx[v] = low[v] = c[0]; c[0] += 1; st.append(v); on.add(v)
        while stack:
            u, it = stack[-1]
            adv = False
            for w in it:
                if w not in idx:
                    idx[w] = low[w] = c[0]; c[0] += 1; st.append(w); on.add(w)
                    stack.append((w, iter(adj.get(w, ())))); adv = True; break
                elif w in on:
                    low[u] = min(low[u], idx[w])
            if adv:
                continue
            stack.pop()
            if stack:
                low[stack[-1][0]] = min(low[stack[-1][0]], low[u])
            if low[u] == idx[u]:
                comp = []
                while True:
                    w = st.pop(); on.discard(w); comp.append(w)
                    if w == u:
                        break
                out.append(sorted(comp))
    for v in sorted(nodes):
        if v not in idx:
            sc(v)
    return out


def min_feedback(mods, w):
    """位元遮罩 DP：把模組排成一列，反向邊（排在後面的指向排在前面的）就是要移除的邊。"""
    n = len(mods)
    ix = {m: i for i, m in enumerate(mods)}
    back = [[0] * n for _ in range(n)]   # back[v][u] = v->u 的權重
    cnt = [[0] * n for _ in range(n)]
    for (a, b), d in w.items():
        if a in ix and b in ix:
            back[ix[a]][ix[b]] = d["weight"]; cnt[ix[a]][ix[b]] = 1
    INF = (10**9, 10**9)
    dp = {0: ((0, 0), None, None)}
    for mask in range(1 << n):
        if mask not in dp:
            continue
        cost, _, _ = dp[mask]
        for v in range(n):
            if mask >> v & 1:
                continue
            c1 = sum(back[v][u] for u in range(n) if mask >> u & 1)
            c2 = sum(cnt[v][u] for u in range(n) if mask >> u & 1)
            nm = mask | 1 << v
            cand = ((cost[0] + c1, cost[1] + c2), mask, v)
            if nm not in dp or cand[0] < dp[nm][0]:
                dp[nm] = cand
    mask, order = (1 << n) - 1, []
    while mask:
        _, prev, v = dp[mask]
        order.append(v); mask = prev
    order.reverse()
    pos = {v: i for i, v in enumerate(order)}
    removed = [(a, b) for (a, b) in w if a in ix and b in ix and pos[ix[a]] > pos[ix[b]]]
    return [mods[i] for i in order], sorted(removed)


def analyze(w, base_layer=None):
    removed_scn = []
    if base_layer:
        keep = {}
        for (a, b), d in w.items():
            if a == base_layer and b != base_layer:
                removed_scn.append((a, b, d)); continue
            keep[(a, b)] = d
        w = keep
    mods = sorted({m for k in w for m in k})
    adj = collections.defaultdict(set)
    for (a, b) in w:
        adj[a].add(b)
    comps = [c for c in tarjan(mods, adj) if len(c) > 1]
    res = []
    for comp in comps:
        cs = set(comp)
        sub = {k: v for k, v in w.items() if k[0] in cs and k[1] in cs}
        pairs = []
        for (a, b) in sorted(sub):
            if a < b and (b, a) in sub:
                pairs.append({"modules": [a, b], "a_to_b": sub[(a, b)]["weight"], "b_to_a": sub[(b, a)]["weight"]})
        if len(comp) <= 20:
            order, rem = min_feedback(comp, sub)
        else:
            order, rem = comp, []
        rem_d = [{"source": a, "target": b, "weight": sub[(a, b)]["weight"], "types": sub[(a, b)]["types"],
                  "evidence": sub[(a, b)]["lines"][:5], "edges": sub[(a, b)]["edges"][:5]} for a, b in rem]
        rest = {k: v for k, v in sub.items() if k not in set(rem)}
        adj2 = collections.defaultdict(set)
        for (a, b) in rest:
            adj2[a].add(b)
        dag = not [c for c in tarjan(comp, adj2) if len(c) > 1]
        res.append({"modules": comp, "size": len(comp), "twoWayPairs": pairs, "suggestedOrder": order,
                    "removalSet": rem_d, "removalWeight": sum(r["weight"] for r in rem_d),
                    "removalEdgeCount": len(rem_d), "acyclicAfterRemoval": dag})
    return {"sccs": res, "scenarioRemoved": [{"source": a, "target": b, "weight": d["weight"], "types": d["types"],
            "evidence": d["lines"][:3]} for a, b, d in removed_scn]}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("graph")
    ap.add_argument("--group", default="code", choices=["code", "navigation", "all"])
    ap.add_argument("--concrete-only", action="store_true")
    ap.add_argument("--exclude", default="Data,Infrastructure")
    ap.add_argument("--types", default="")
    ap.add_argument("--base-layer", default="")
    ap.add_argument("--format", default="md", choices=["md", "json"])
    a = ap.parse_args()
    g = json.load(open(a.graph, encoding="utf-8"))
    excl = {x for x in a.exclude.split(",") if x}
    types = {x for x in a.types.split(",") if x}
    w = load_edges(g, a.group, a.concrete_only, excl, types)
    r = analyze(w, a.base_layer or None)
    r["params"] = {"group": a.group, "concreteOnly": a.concrete_only, "exclude": sorted(excl), "baseLayer": a.base_layer,
                   "moduleEdges": len(w), "totalWeight": sum(d["weight"] for d in w.values())}
    if a.format == "json":
        print(json.dumps(r, ensure_ascii=False, indent=2)); return
    p = r["params"]
    print(f"# 循環分析（group={p['group']}，具象限定={p['concreteOnly']}，排除={p['exclude']}，Base layer={p['baseLayer'] or '-'}）\n")
    print(f"模組邊 {p['moduleEdges']} 組，引用（唯一證據行）合計 {p['totalWeight']}\n")
    if a.base_layer:
        print(f"## 情境：{a.base_layer} 為基礎層，移除它對其他模組的 {len(r['scenarioRemoved'])} 組依賴\n")
        for x in r["scenarioRemoved"]:
            print(f"- {x['source']} → {x['target']}：{x['weight']} 處 {x['types']}  證據 {x['evidence']}")
        print()
    if not r["sccs"]:
        print("**沒有循環（DAG）**。")
    for s in r["sccs"]:
        print(f"## SCC（{s['size']} 個模組）：{', '.join(s['modules'])}\n")
        print("兩兩互依：")
        for pr in s["twoWayPairs"]:
            print(f"- {pr['modules'][0]} ⇄ {pr['modules'][1]}（{pr['a_to_b']} / {pr['b_to_a']} 處）")
        print(f"\n建議分層順序（上層可依賴下層）：{' → '.join(s['suggestedOrder'])}")
        print(f"\n最小移除邊集：{s['removalEdgeCount']} 組邊、{s['removalWeight']} 處引用，移除後無環：{s['acyclicAfterRemoval']}\n")
        for x in sorted(s["removalSet"], key=lambda x: -x["weight"]):
            print(f"- {x['source']} → {x['target']}（{x['weight']}，{x['types']}）證據 {x['evidence'][:3]}")
    sys.exit(0)


if __name__ == "__main__":
    main()
