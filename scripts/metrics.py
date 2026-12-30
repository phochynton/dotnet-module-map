#!/usr/bin/env python3
"""metrics.py — DI-aware dependency graph, Blast Radius, PageRank, and Martin module metrics.

Pure Python 3.9+ stdlib, deterministic output.
"""
from __future__ import annotations

import collections

NAV_TYPES = {"路由", "View渲染", "Script引用"}
DB_MAP_TYPE = "資料庫映射"
INHERIT_TYPE = "繼承"


def build_di_aware_graph(
    nodes: list[dict],
    edges: list[dict],
    same_file_bases: dict[str, set[str]],
    layers: dict,
    include_nav: bool = False,
) -> tuple[dict[str, set[str]], dict[str, set[str]], dict[str, set[str]]]:
    """Build DI-aware forward/reverse adjacency maps and interface->impls mapping over L2 nodes.

    Excludes:
    - NAV_TYPES (unless include_nav=True)
    - "資料庫映射"
    - edges whose source is in layers["composition"]
    - "繼承" edges whose target is an interface (prevents sibling-impl leakage)

    Adds virtual edges:
    - forward_adj: iface_id -> impl_id
    - reverse_adj: impl_id -> iface_id
    """
    l2_by_id = {n["id"]: n for n in nodes if n.get("level") != "L1"}
    comp = set((layers or {}).get("composition", []))

    forward_adj: dict[str, set[str]] = {nid: set() for nid in sorted(l2_by_id)}
    reverse_adj: dict[str, set[str]] = {nid: set() for nid in sorted(l2_by_id)}
    iface_to_impls_raw: dict[str, set[str]] = collections.defaultdict(set)

    # 1. Collect same-file interface implementations
    for src_id, base_ids in (same_file_bases or {}).items():
        if src_id not in l2_by_id:
            continue
        for base_id in base_ids:
            if base_id != src_id and base_id in l2_by_id and l2_by_id[base_id].get("isInterface"):
                iface_to_impls_raw[base_id].add(src_id)

    # 2. Process L2 edges
    for e in edges:
        src_id = e.get("source")
        tgt_id = e.get("target")
        if src_id not in l2_by_id or tgt_id not in l2_by_id or src_id == tgt_id:
            continue
        etype = e.get("type", "")
        also_types = e.get("alsoTypes") or ()
        tgt_is_iface = bool(l2_by_id[tgt_id].get("isInterface"))

        # Record cross-file interface implementation before composition-root filtering
        if tgt_is_iface and (etype == INHERIT_TYPE or INHERIT_TYPE in also_types):
            iface_to_impls_raw[tgt_id].add(src_id)

        if not include_nav and etype in NAV_TYPES:
            continue
        if etype == DB_MAP_TYPE:
            continue
        if l2_by_id[src_id].get("module") in comp:
            continue
        # Exclude "繼承" edges targeting an interface to prevent sibling-impl leakage
        if etype == INHERIT_TYPE and tgt_is_iface:
            continue

        forward_adj[src_id].add(tgt_id)
        reverse_adj[tgt_id].add(src_id)

    # 3. Add virtual DI edges: iface -> impl (forward), impl -> iface (reverse)
    iface_to_impls = {
        iface_id: set(impl_ids)
        for iface_id, impl_ids in sorted(iface_to_impls_raw.items())
        if impl_ids
    }
    for iface_id, impl_ids in iface_to_impls.items():
        for impl_id in impl_ids:
            if impl_id != iface_id:
                forward_adj[iface_id].add(impl_id)
                reverse_adj[impl_id].add(iface_id)

    return forward_adj, reverse_adj, iface_to_impls


def compute_module_metrics(
    nodes: list[dict],
    edges: list[dict],
    layers: dict,
) -> list[dict]:
    """Compute Robert C. Martin package metrics (Ca, Ce, I, A, D, zone) per L1 module."""
    l2_nodes = [n for n in nodes if n.get("level") != "L1"]
    l2_by_id = {n["id"]: n for n in l2_nodes}

    layers = layers or {}
    comp = set(layers.get("composition", []))
    base_layer = set(layers.get("base", []))
    data_layer = set(layers.get("data", []))

    module_names = sorted({n["module"] for n in nodes if n.get("module")})
    mod_l2: dict[str, list[dict]] = collections.defaultdict(list)
    for n in l2_nodes:
        mod = n.get("module")
        if mod:
            mod_l2[mod].append(n)

    ca_sets: dict[str, set[str]] = collections.defaultdict(set)
    ce_sets: dict[str, set[str]] = collections.defaultdict(set)

    for e in edges:
        src = l2_by_id.get(e.get("source"))
        tgt = l2_by_id.get(e.get("target"))
        if not src or not tgt:
            continue
        etype = e.get("type", "")
        if etype in NAV_TYPES or etype == DB_MAP_TYPE:
            continue
        sm = src.get("module")
        tm = tgt.get("module")
        if not sm or not tm or sm == tm:
            continue
        if sm not in comp:
            ca_sets[tm].add(src["id"])
        ce_sets[sm].add(src["id"])

    def layer_of(mod: str) -> str:
        if mod in comp:
            return "composition"
        if mod in base_layer:
            return "base"
        if mod in data_layer:
            return "data"
        if mod == "Unassigned":
            return "unassigned"
        return "business"

    result: list[dict] = []
    for mod in module_names:
        cs_nodes = [n for n in mod_l2.get(mod, ()) if n["id"].startswith("csharp:")]
        enum_count = sum(1 for n in cs_nodes if n.get("declKind") == "enum")
        type_count = sum(1 for n in cs_nodes if n.get("declKind") != "enum")
        interface_count = sum(1 for n in cs_nodes if n.get("isInterface"))
        abstract_class_count = sum(
            1 for n in cs_nodes if n.get("isAbstract") and not n.get("isInterface")
        )
        ca = len(ca_sets.get(mod, ()))
        ce = len(ce_sets.get(mod, ()))
        instability = round(ce / (ca + ce), 4) if (ca + ce) > 0 else 0.0
        abstractness = (
            round((interface_count + abstract_class_count) / type_count, 4)
            if type_count > 0
            else 0.0
        )
        distance = round(abs(abstractness + instability - 1.0), 4)

        if instability < 0.3 and abstractness < 0.3 and ca > 0:
            zone = "pain"
        elif instability > 0.7 and abstractness > 0.7:
            zone = "uselessness"
        elif distance <= 0.3:
            zone = "main-sequence"
        else:
            zone = "balanced"

        result.append(
            {
                "module": mod,
                "layer": layer_of(mod),
                "typeCount": type_count,
                "enumCount": enum_count,
                "interfaceCount": interface_count,
                "abstractClassCount": abstract_class_count,
                "ca": ca,
                "ce": ce,
                "instability": instability,
                "abstractness": abstractness,
                "distance": distance,
                "zone": zone,
            }
        )
    return result


def compute_blast_radius_and_pagerank(
    nodes: list[dict],
    forward_adj: dict[str, set[str]],
    reverse_adj: dict[str, set[str]],
    iface_to_impls: dict[str, set[str]] | None = None,
) -> tuple[list[dict], list[dict]]:
    """Compute top-10 DI-aware blast radius (reverse BFS) and PageRank (30 iterations, d=0.85)."""
    l2_by_id = {n["id"]: n for n in nodes if n.get("level") != "L1"}
    l2_ids = sorted(l2_by_id)
    if not l2_ids:
        return [], []

    def is_virtual_rev(u: str, v: str) -> bool:
        if iface_to_impls is not None:
            return u in iface_to_impls.get(v, ())
        return bool(l2_by_id.get(v, {}).get("isInterface"))

    # ── Blast Radius (reverse BFS) ──
    blast_items: list[dict] = []
    for nid in l2_ids:
        direct_callers: set[str] = set()
        for v in reverse_adj.get(nid, ()):
            if v == nid or v not in l2_by_id:
                continue
            if is_virtual_rev(nid, v):
                for w in reverse_adj.get(v, ()):
                    if w != nid and w in l2_by_id and not is_virtual_rev(v, w):
                        direct_callers.add(w)
            else:
                direct_callers.add(v)

        visited: set[str] = {nid}
        real_callers: set[str] = set()
        q: collections.deque[str] = collections.deque([nid])
        while q:
            curr = q.popleft()
            for nxt in sorted(reverse_adj.get(curr, ())):
                if nxt not in l2_by_id or nxt == nid:
                    continue
                if not is_virtual_rev(curr, nxt):
                    real_callers.add(nxt)
                if nxt not in visited:
                    visited.add(nxt)
                    q.append(nxt)

        if real_callers:
            node = l2_by_id[nid]
            affected_modules = sorted(
                {l2_by_id[c]["module"] for c in real_callers if l2_by_id[c].get("module")}
            )
            blast_items.append(
                {
                    "id": nid,
                    "name": node["name"],
                    "module": node["module"],
                    "directFanIn": len(direct_callers),
                    "transitiveFanIn": len(real_callers),
                    "affectedModules": affected_modules,
                }
            )

    blast_items.sort(key=lambda x: (-x["transitiveFanIn"], -x["directFanIn"], x["id"]))
    blast_top10 = blast_items[:10]

    # ── PageRank (d = 0.85, 30 iterations, dangling nodes distributed evenly) ──
    n_count = len(l2_ids)
    d = 0.85
    out_links = {
        nid: sorted(t for t in forward_adj.get(nid, ()) if t in l2_by_id and t != nid)
        for nid in l2_ids
    }
    rank = {nid: 1.0 / n_count for nid in l2_ids}
    for _ in range(30):
        dangling_sum = sum(rank[nid] for nid in l2_ids if not out_links[nid])
        base = (1.0 - d) / n_count + d * dangling_sum / n_count
        new_rank = {nid: base for nid in l2_ids}
        for u in l2_ids:
            outs = out_links[u]
            if outs:
                share = d * rank[u] / len(outs)
                for v in outs:
                    new_rank[v] += share
        rank = new_rank

    pr_items = [
        {
            "id": nid,
            "name": l2_by_id[nid]["name"],
            "module": l2_by_id[nid]["module"],
            "score": round(rank[nid], 6),
        }
        for nid in l2_ids
    ]
    pr_items.sort(key=lambda x: (-x["score"], x["id"]))
    pr_top10 = pr_items[:10]

    return blast_top10, pr_top10
