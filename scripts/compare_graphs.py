#!/usr/bin/env python3
"""compare_graphs.py — 新舊圖對帳：邊少了/多了，原因是什麼。

用法：python compare_graphs.py old.json new.json [--type 呼叫] [--list 30]

把「舊邊在新圖找不到」分成四類，避免憑感覺說「邊變少了」：
  preserved    同 source+target 仍有邊（類型可能改變）
  retargeted   source 仍有邊指向「目標所在檔案」的其他型別（例如改指向介面）
  node-gone    端點節點在新圖不存在（改名、合併、移除）
  missing      以上皆非 → 需要人工/腳本逐條查證（最重要的清單）
"""
import argparse, collections, json


def base_edges(g):
    byid = {n["id"]: n for n in g["nodes"]}
    return byid, [e for e in g["edges"] if e["source"] in byid and e["target"] in byid and
                  "L1" not in (byid[e["source"]].get("level"), byid[e["target"]].get("level"))]


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("old"); ap.add_argument("new")
    ap.add_argument("--type", default="")
    ap.add_argument("--list", type=int, default=30)
    a = ap.parse_args()
    go = json.load(open(a.old, encoding="utf-8")); gn = json.load(open(a.new, encoding="utf-8"))
    bo, eo = base_edges(go); bn, en = base_edges(gn)
    print("# 新舊圖對帳\n")
    print(f"舊：節點 {len(go['nodes'])}、邊 {len(eo)}；新：節點 {len(gn['nodes'])}、邊 {len(en)}（皆不含聚合模組邊）\n")
    co = collections.Counter(e["type"] for e in eo); cn = collections.Counter(e["type"] for e in en)
    print("| 邊類型 | 舊 | 新 |\n|---|---:|---:|")
    for t in sorted(set(co) | set(cn)):
        print(f"| {t} | {co[t]} | {cn[t]} |")
    pairs = collections.defaultdict(set); filepairs = collections.defaultdict(set)
    for e in en:
        pairs[e["source"]].add(e["target"])
        filepairs[e["source"]].add(bn[e["target"]].get("path"))
    cat = collections.Counter(); missing = []
    for e in eo:
        if a.type and e["type"] != a.type:
            continue
        if e["source"] not in bn or e["target"] not in bn:
            cat["node-gone"] += 1; continue
        if e["target"] in pairs[e["source"]]:
            cat["preserved"] += 1; continue
        tp = bo[e["target"]].get("path")
        if tp in filepairs[e["source"]] or any(tp == bn[t].get("path") for t in pairs[e["source"]]):
            cat["retargeted"] += 1; continue
        # 來源型別所在檔案層級是否仍引用目標檔案
        sp = bo[e["source"]].get("path")
        if any(bn[s].get("path") == sp and tp in filepairs[s] for s in bn if bn[s].get("path") == sp):
            cat["retargeted"] += 1; continue
        cat["missing"] += 1; missing.append(e)
    print(f"\n舊邊（{a.type or '全部類型'}）在新圖的去向：{dict(cat)}\n")
    if missing:
        print(f"## missing（{len(missing)} 條，需逐條查證；前 {a.list} 條）\n")
        for e in missing[:a.list]:
            print(f"- {bo[e['source']]['name']} → {bo[e['target']]['name']}（{e['type']}）證據 {e['evidence'][:2]}")
    print("\n> 判讀：retargeted 多半是「改指向介面/同檔其他型別」，屬正常；missing 才是疑似漏抓，請交給 Agent 逐條回報原因。")


if __name__ == "__main__":
    main()
