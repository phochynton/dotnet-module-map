#!/usr/bin/env python3
"""query.py — CLI `query` subcommand for dotnet-module-map (pure Python 3.9+ stdlib).

Supports:
- Single target query (positional target, --depends, --deps, --direction, --hops, --level)
- Branch diff impact analysis (--changed [baseRef])
- Leaf nodes / modules (--leaves)
- DI-aware orphan detection (--orphans)
- Markdown and JSON output (--format md|json)
"""
from __future__ import annotations

import collections
import io
import json
import os
import shutil
import subprocess
import sys
import tarfile
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)
import metrics as met  # noqa: E402


def _run_git(repo: str, *args: str) -> tuple[int, str, str]:
    try:
        r = subprocess.run(
            ["git", "-c", "core.quotePath=false", "-C", repo, *args],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
        return r.returncode, r.stdout, r.stderr
    except OSError as exc:
        return 1, "", str(exc)


def resolve_git_base_commit(repo: str, base_ref: str, cfg: dict | None = None) -> str:
    """Resolve git merge-base between base_ref and HEAD.

    If merge_base == HEAD and working tree is clean (ignoring paths outside analysis
    scope and outputDir when cfg is provided), falls back to HEAD~1.
    Raises RuntimeError if base_ref is empty or cannot be resolved.
    """
    ref = (base_ref or "").strip()
    if not ref:
        raise RuntimeError(
            "未指定比對基準 ref（請傳入 --changed <baseRef> 或在 module-map.config.json 設定 baselineRef）"
        )

    rc, out, err = _run_git(repo, "merge-base", ref, "HEAD")
    if rc != 0 or not out.strip():
        raise RuntimeError(f"無法解析基準 ref '{ref}' 的 merge-base：{err.strip() or '找不到 ref'}")
    merge_base = out.strip()

    rc_h, head_out, err_h = _run_git(repo, "rev-parse", "HEAD")
    if rc_h != 0 or not head_out.strip():
        raise RuntimeError(f"無法解析 HEAD：{err_h.strip()}")
    head = head_out.strip()

    if merge_base == head:
        rc_st, st_out, _ = _run_git(repo, "status", "--porcelain", "-uall")
        tree_clean = False
        if rc_st == 0:
            if cfg is None:
                tree_clean = not st_out.strip()
            else:
                import modmap  # noqa: E402

                out_dir = (cfg.get("outputDir") or "").replace("\\", "/").strip("/")
                inc = [
                    modmap.glob_re(x)
                    for x in list(cfg.get("include") or []) + list(modmap.AUTO_INCLUDE)
                ]
                exc = [modmap.glob_re(x) for x in (cfg.get("exclude") or [])]

                def _in_scope(raw_p: str) -> bool:
                    p = raw_p.strip().strip('"').replace("\\", "/").lstrip("./")
                    if not p:
                        return False
                    if out_dir and (p == out_dir or p.startswith(out_dir + "/")):
                        return False
                    return any(r.match(p) for r in inc) and not any(r.match(p) for r in exc)

                has_dirty_in_scope = False
                for ln in st_out.splitlines():
                    if len(ln) < 4:
                        continue
                    rest = ln[3:].strip()
                    if " -> " in rest:
                        old_raw, new_raw = rest.split(" -> ", 1)
                        if _in_scope(old_raw) or _in_scope(new_raw):
                            has_dirty_in_scope = True
                            break
                    elif _in_scope(rest):
                        has_dirty_in_scope = True
                        break
                tree_clean = not has_dirty_in_scope
        if tree_clean:
            rc_p, prev_out, err_p = _run_git(repo, "rev-parse", "--verify", "HEAD~1^{commit}")
            if rc_p != 0 or not prev_out.strip():
                raise RuntimeError(
                    f"HEAD 與 '{ref}' 相同且工作樹乾淨，無法取得 HEAD~1：{err_p.strip()}"
                )
            return prev_out.strip()

    return merge_base


def build_graph_at_commit(repo: str, cfg: dict, commit: str, assignments: list) -> dict:
    """Export commit via `git archive` into a temp dir and build its module graph (with `.cache/` reuse)."""
    import modmap  # noqa: E402

    assign_hash = modmap.sha(
        json.dumps(assignments or [], sort_keys=True, ensure_ascii=False).encode("utf-8")
    )
    cfg_hash = cfg.get("_hash") or modmap.sha(
        json.dumps({k: v for k, v in cfg.items() if not k.startswith("_")}, sort_keys=True).encode("utf-8")
    )
    cache_key = modmap.sha(f"{modmap.VERSION}:{commit}:{cfg_hash}:{assign_hash}".encode("utf-8"))[:12]
    out_dir = os.path.join(repo, cfg.get("outputDir", modmap.DEFAULT_OUT))
    cache_path = os.path.join(out_dir, ".cache", f"baseline-{commit[:8]}-{cache_key}.json")
    cached = modmap.load_json(cache_path)
    if isinstance(cached, dict) and "nodes" in cached:
        return cached

    try:
        r = subprocess.run(
            ["git", "-C", repo, "archive", "--format=tar", commit],
            capture_output=True,
        )
    except OSError as exc:
        raise RuntimeError(f"執行 git archive 失敗：{exc}") from exc

    if r.returncode != 0:
        err_msg = r.stderr.decode("utf-8", errors="replace").strip()
        raise RuntimeError(f"git archive {commit} 失敗：{err_msg}")

    tmpdir = tempfile.mkdtemp(prefix="modmap-baseline-")
    try:
        with tarfile.open(fileobj=io.BytesIO(r.stdout), mode="r:") as tf:
            if sys.version_info >= (3, 12):
                tf.extractall(tmpdir, filter="data")
            else:
                tf.extractall(tmpdir)

        files_list = modmap.discover(tmpdir, cfg)
        facts = {}
        for rel_path in files_list:
            text, _ = modmap.read_text(os.path.join(tmpdir, rel_path))
            facts[rel_path] = modmap.extract_file(rel_path, text)
        graph, _ = modmap.link(facts, cfg, assignments)
        try:
            modmap.jdump(graph, cache_path, indent=None)
        except OSError:
            pass
        return graph
    finally:
        shutil.rmtree(tmpdir, ignore_errors=True)


def build_baseline_graph(
    repo: str, cfg: dict, baseline_spec: str, assignments: list
) -> tuple[dict, str]:
    """Build or load an immutable baseline module graph.

    Returns (base_graph, label). Never falls back silently to disk prev.
    """
    import modmap  # noqa: E402

    spec = (baseline_spec or cfg.get("baselineRef", "") or "").strip()
    if not spec:
        raise RuntimeError(
            "未指定基準（請傳入 --baseline <ref|path> 或於 module-map.config.json 設定 baselineRef）"
        )

    file_path = None
    if os.path.isfile(spec):
        file_path = spec
    else:
        cand = os.path.join(repo, spec)
        if os.path.isfile(cand):
            file_path = cand

    if file_path is not None:
        graph = modmap.load_json(file_path)
        if not isinstance(graph, dict) or "nodes" not in graph:
            raise RuntimeError(f"無法解析基準圖譜檔案：{file_path}")
        return graph, spec

    commit = resolve_git_base_commit(repo, spec, cfg=cfg)
    graph = build_graph_at_commit(repo, cfg, commit, assignments)
    return graph, f"{spec}@{commit[:8]}"


def _intra_scc_edges(
    graph: dict, sccs: list[dict], concrete_only: bool
) -> set[tuple[str, str]]:
    mod_to_scc: dict[str, int] = {}
    for idx, s in enumerate(sccs):
        for m in s.get("modules", []):
            mod_to_scc[m] = idx
    if not mod_to_scc:
        return set()

    byid = {n["id"]: n for n in graph.get("nodes", [])}
    res: set[tuple[str, str]] = set()
    for e in graph.get("edges", []):
        src = byid.get(e.get("source"))
        tgt = byid.get(e.get("target"))
        if not src or not tgt or "L1" in (src.get("level"), tgt.get("level")):
            continue
        etype = e.get("type", "")
        if etype in met.NAV_TYPES or etype == met.DB_MAP_TYPE:
            continue
        if concrete_only and e.get("viaInterface"):
            continue
        sm = src.get("module")
        tm = tgt.get("module")
        if not sm or not tm or sm == tm:
            continue
        if sm in mod_to_scc and mod_to_scc.get(sm) == mod_to_scc.get(tm):
            res.add((e["source"], e["target"]))
    return res


def evaluate_regression(base_graph: dict, new_graph: dict) -> dict:
    """Compare new_graph against immutable base_graph using set-diff ratchet rules."""
    regressed = False
    new_cycle_modules: dict[str, list[str]] = {}
    new_intra_scc_edges: dict[str, list[str]] = {}

    base_ca = base_graph.get("cycleAnalysis") or {}
    new_ca = new_graph.get("cycleAnalysis") or {}
    for group in ("concreteCodeDependencies", "codeDependenciesWithInterfaces"):
        base_sccs = (base_ca.get(group) or {}).get("sccs") or []
        new_sccs = (new_ca.get(group) or {}).get("sccs") or []

        base_cyc_mods = {m for s in base_sccs for m in s.get("modules", [])}
        new_cyc_mods = {m for s in new_sccs for m in s.get("modules", [])}
        base_total_size = sum(s.get("size", len(s.get("modules", []))) for s in base_sccs)
        new_total_size = sum(s.get("size", len(s.get("modules", []))) for s in new_sccs)
        base_max_size = max((s.get("size", len(s.get("modules", []))) for s in base_sccs), default=0)
        new_max_size = max((s.get("size", len(s.get("modules", []))) for s in new_sccs), default=0)

        added_mods = sorted(new_cyc_mods - base_cyc_mods)
        if added_mods or new_total_size > base_total_size or new_max_size > base_max_size:
            new_cycle_modules[group] = added_mods if added_mods else sorted(new_cyc_mods)
            regressed = True

        concrete_only = group == "concreteCodeDependencies"
        base_intra = _intra_scc_edges(base_graph, base_sccs, concrete_only)
        new_intra = _intra_scc_edges(new_graph, new_sccs, concrete_only)
        added_intra = new_intra - base_intra
        if added_intra:
            new_intra_scc_edges[group] = sorted(f"{s} -> {t}" for s, t in added_intra)
            regressed = True

    def obs_key(o: dict) -> tuple[str, str, str, str]:
        return (
            o.get("rule", ""),
            o.get("source", ""),
            o.get("target", ""),
            o.get("type", ""),
        )

    base_obs_keys = {obs_key(o) for o in (base_graph.get("architectureObservations") or [])}
    new_observations = sorted(
        [o for o in (new_graph.get("architectureObservations") or []) if obs_key(o) not in base_obs_keys],
        key=obs_key,
    )
    if new_observations:
        regressed = True

    def finding_key(f: dict) -> tuple[str, str, str, str]:
        return (
            f.get("ruleId", ""),
            f.get("source", ""),
            f.get("target") or "",
            f.get("kind", ""),
        )

    base_findings_map = {
        finding_key(f): f for f in (base_graph.get("customRuleFindings") or [])
    }
    new_custom_findings: list[dict] = []
    worsened_fan_out: list[dict] = []
    for f in new_graph.get("customRuleFindings") or []:
        fk = finding_key(f)
        if fk not in base_findings_map:
            new_custom_findings.append(f)
            regressed = True
        elif f.get("kind") == "max-fan-out":
            base_actual = base_findings_map[fk].get("actual", 0)
            new_actual = f.get("actual", 0)
            if new_actual > base_actual:
                worsened_fan_out.append(
                    {
                        "ruleId": f.get("ruleId", ""),
                        "source": f.get("source", ""),
                        "sourceModule": f.get("sourceModule", ""),
                        "baseActual": base_actual,
                        "newActual": new_actual,
                    }
                )
                regressed = True

    new_custom_findings.sort(key=finding_key)
    worsened_fan_out.sort(key=lambda x: (x["ruleId"], x["source"]))

    monitor_warnings: list[str] = []
    bm = base_graph.get("limitationMonitor") or {}
    nm = new_graph.get("limitationMonitor") or {}
    if bm or nm:
        b_ref = (bm.get("reflection") or {}).get("count", 0)
        n_ref = (nm.get("reflection") or {}).get("count", 0)
        if n_ref > b_ref:
            monitor_warnings.append(f"反射（型別載入/方法呼叫）增加：{b_ref} → {n_ref}")

        b_dyn = (bm.get("dynamic") or {}).get("count", 0)
        n_dyn = (nm.get("dynamic") or {}).get("count", 0)
        if n_dyn > b_dyn:
            monitor_warnings.append(f"dynamic 增加：{b_dyn} → {n_dyn}")

        b_ext = sum(
            x.get("crossModuleCandidateUses", 0) for x in (bm.get("extensionMethods") or [])
        )
        n_ext = sum(
            x.get("crossModuleCandidateUses", 0) for x in (nm.get("extensionMethods") or [])
        )
        if n_ext > b_ext:
            monitor_warnings.append(f"擴充方法跨模組候選使用增加：{b_ext} → {n_ext}")

    return {
        "regressed": regressed,
        "newCycleModules": new_cycle_modules,
        "newIntraSccEdges": new_intra_scc_edges,
        "newObservations": new_observations,
        "newCustomFindings": new_custom_findings,
        "worsenedFanOut": worsened_fan_out,
        "monitorWarnings": monitor_warnings,
    }


def format_regression_md(res: dict, baseline_label: str) -> list[str]:
    """Format regression evaluation result as Markdown lines for changes.md."""
    lines = [f"## 棘輪門檻檢查（基準：{baseline_label}）", ""]
    if not res.get("regressed"):
        lines.append("- 狀態：PASS（未發現架構退化）")
    else:
        lines.append("- 狀態：FAIL（偵測到架構退化，結束碼 4）")
        if res.get("newCycleModules"):
            lines.append("\n### 新增循環模組")
            for g in sorted(res["newCycleModules"]):
                lines.append(f"- `{g}`：{', '.join(res['newCycleModules'][g])}")
        if res.get("newIntraSccEdges"):
            lines.append("\n### 既有循環新增跨模組邊")
            for g in sorted(res["newIntraSccEdges"]):
                for edge in res["newIntraSccEdges"][g]:
                    lines.append(f"- `{g}`：`{edge}`")
        if res.get("newObservations"):
            lines.append(f"\n### 新增架構觀察（{len(res['newObservations'])} 筆）")
            for o in res["newObservations"]:
                lines.append(
                    f"- [{o.get('rule', '')}] `{o.get('source', '')}` → `{o.get('target', '')}`"
                    f"（{o.get('sourceModule', '')} → {o.get('targetModule', '')}，{o.get('type', '')}）"
                )
        if res.get("newCustomFindings"):
            lines.append(f"\n### 新增自訂規則違規（{len(res['newCustomFindings'])} 筆）")
            for f in res["newCustomFindings"]:
                tgt = f.get("target") or "（無）"
                lines.append(
                    f"- [{f.get('ruleId', '')}] ({f.get('severity', '')}) `{f.get('source', '')}` → `{tgt}`（{f.get('kind', '')}）"
                )
        if res.get("worsenedFanOut"):
            lines.append(f"\n### 既有 max-fan-out 惡化（{len(res['worsenedFanOut'])} 筆）")
            for w in res["worsenedFanOut"]:
                lines.append(
                    f"- [{w['ruleId']}] `{w['source']}`（{w['sourceModule']}）：{w['baseActual']} → {w['newActual']}"
                )
    if res.get("monitorWarnings"):
        lines.append("\n### 盲點監控警告（僅警告，不阻擋）")
        for w in res["monitorWarnings"]:
            lines.append(f"- ⚠ {w}")
    return lines


def _same_file_bases_from_graph(graph: dict) -> dict[str, set[str]]:
    sfb: dict[str, set[str]] = collections.defaultdict(set)
    for iface_id, impl_ids in (graph.get("diImplementations") or {}).items():
        for impl_id in impl_ids:
            sfb[impl_id].add(iface_id)
    return sfb


def _build_l2_edge_lookup(
    edges: list[dict],
    l2_by_id: dict[str, dict],
    include_nav: bool,
) -> dict[tuple[str, str], list[dict]]:
    lookup: dict[tuple[str, str], list[dict]] = collections.defaultdict(list)
    for e in edges:
        src = e.get("source")
        tgt = e.get("target")
        if src not in l2_by_id or tgt not in l2_by_id or src == tgt:
            continue
        etype = e.get("type", "")
        if not include_nav and etype in met.NAV_TYPES:
            continue
        if etype == met.DB_MAP_TYPE:
            continue
        lookup[(src, tgt)].append(e)
    return lookup


def _bfs_l2(
    seeds: set[str],
    adj: dict[str, set[str]],
    iface_to_impls: dict[str, set[str]],
    l2_by_id: dict[str, dict],
    direction: str,
    max_hops: int,
    edge_lookup: dict[tuple[str, str], list[dict]],
) -> list[dict]:
    """0-1 BFS over DI-aware L2 graph (virtual DI edges cost 0 hops, real edges cost 1 hop)."""
    limit = float("inf") if max_hops == 0 else max_hops
    dist: dict[str, int] = {}
    reached_via_real: set[str] = set()
    meta: dict[str, dict] = {}
    q: collections.deque[str] = collections.deque()

    for s in sorted(seeds):
        if s in l2_by_id:
            dist[s] = 0
            q.append(s)

    def is_virtual(u: str, v: str) -> bool:
        if direction == "in":
            return u in iface_to_impls.get(v, ())
        return v in iface_to_impls.get(u, ())

    while q:
        u = q.popleft()
        du = dist[u]
        if du > limit:
            continue
        for v in sorted(adj.get(u, ())):
            if v not in l2_by_id or v in seeds:
                continue
            virt = is_virtual(u, v)
            cost = 0 if virt else 1
            nd = du + cost
            if nd > limit:
                continue
            if not virt:
                reached_via_real.add(v)
            if v not in dist or nd < dist[v]:
                dist[v] = nd
                if virt:
                    meta[v] = {
                        "via": l2_by_id[u]["name"] if direction == "out" else l2_by_id[v]["name"],
                        "edgeTypes": ["DI實作"],
                        "evidence": [],
                    }
                    q.appendleft(v)
                else:
                    pair = (v, u) if direction == "in" else (u, v)
                    es = edge_lookup.get(pair, [])
                    etypes = sorted({e.get("type", "") for e in es if e.get("type")})
                    ev: list[str] = []
                    for e in es:
                        ev.extend(e.get("evidence") or [])
                    ev = sorted(set(ev))[:5]
                    via_name = None
                    if direction == "in" and u not in seeds and u not in reached_via_real:
                        via_name = l2_by_id[u]["name"]
                    meta[v] = {
                        "via": via_name,
                        "edgeTypes": etypes,
                        "evidence": ev,
                    }
                    q.append(v)

    results: list[dict] = []
    for nid, hop in dist.items():
        if nid in seeds:
            continue
        if direction == "in" and nid not in reached_via_real:
            continue
        info = meta.get(nid, {})
        if hop == 0 and (direction != "out" or "DI實作" not in info.get("edgeTypes", [])):
            continue
        node = l2_by_id[nid]
        item = {
            "id": nid,
            "name": node["name"],
            "module": node.get("module", ""),
            "kind": node.get("kind", ""),
            "path": node.get("path", ""),
            "hop": hop,
            "edgeTypes": info.get("edgeTypes", []),
            "evidence": info.get("evidence", []),
        }
        if info.get("via"):
            item["via"] = info["via"]
        results.append(item)

    results.sort(key=lambda x: (x["hop"], x["id"]))
    return results


def _build_l1_adj(
    nodes: list[dict],
    edges: list[dict],
    include_nav: bool,
) -> tuple[
    dict[str, set[str]],
    dict[str, set[str]],
    dict[tuple[str, str], dict],
]:
    l2_by_id = {n["id"]: n for n in nodes if n.get("level") != "L1"}
    l1_mods = sorted({n["module"] for n in nodes if n.get("level") == "L1" and n.get("module")})
    fwd: dict[str, set[str]] = {m: set() for m in l1_mods}
    rev: dict[str, set[str]] = {m: set() for m in l1_mods}
    pair_info: dict[tuple[str, str], dict] = {}

    for e in edges:
        src = l2_by_id.get(e.get("source"))
        tgt = l2_by_id.get(e.get("target"))
        if not src or not tgt:
            continue
        etype = e.get("type", "")
        if not include_nav and etype in met.NAV_TYPES:
            continue
        if etype == met.DB_MAP_TYPE:
            continue
        sm = src.get("module")
        tm = tgt.get("module")
        if not sm or not tm or sm == tm:
            continue
        fwd.setdefault(sm, set()).add(tm)
        rev.setdefault(tm, set()).add(sm)
        entry = pair_info.setdefault((sm, tm), {"count": 0, "types": set(), "evidence": []})
        entry["count"] += e.get("count", 1)
        if etype:
            entry["types"].add(etype)
        entry["evidence"].extend(e.get("evidence") or [])

    # Normalize pair_info
    norm_info: dict[tuple[str, str], dict] = {}
    for k, v in pair_info.items():
        norm_info[k] = {
            "count": v["count"],
            "edgeTypes": sorted(v["types"]),
            "evidence": sorted(set(v["evidence"]))[:5],
        }
    return fwd, rev, norm_info


def _bfs_l1(
    seed_mod: str,
    adj: dict[str, set[str]],
    direction: str,
    max_hops: int,
    pair_info: dict[tuple[str, str], dict],
) -> list[dict]:
    limit = float("inf") if max_hops == 0 else max_hops
    dist: dict[str, int] = {seed_mod: 0}
    info_map: dict[str, dict] = {}
    q: collections.deque[str] = collections.deque([seed_mod])

    while q:
        u = q.popleft()
        du = dist[u]
        if du >= limit:
            continue
        for v in sorted(adj.get(u, ())):
            if v in dist:
                continue
            dist[v] = du + 1
            pair = (v, u) if direction == "in" else (u, v)
            info_map[v] = pair_info.get(pair, {"count": 0, "edgeTypes": [], "evidence": []})
            q.append(v)

    results = []
    for mod, hop in dist.items():
        if mod == seed_mod:
            continue
        inf = info_map.get(mod, {})
        results.append(
            {
                "id": f"module:{mod}",
                "name": mod,
                "module": mod,
                "hop": hop,
                "count": inf.get("count", 0),
                "edgeTypes": inf.get("edgeTypes", []),
                "evidence": inf.get("evidence", []),
            }
        )
    results.sort(key=lambda x: (x["hop"], x["name"]))
    return results


def _check_stale(repo: str, cfg: dict, graph_path: str, explicit_graph: bool) -> tuple[bool, str]:
    import modmap  # noqa: E402

    out_dir, state_path, _ = modmap.state_paths(repo, cfg)
    if explicit_graph:
        abs_out = os.path.abspath(out_dir)
        abs_gp = os.path.abspath(graph_path)
        try:
            if os.path.commonpath([abs_out, abs_gp]) != abs_out:
                return False, ""
        except ValueError:
            return False, ""

    st = modmap.load_json(state_path)
    if not st or not st.get("commit"):
        return False, ""

    gcommit = st["commit"]
    rc = modmap.relevant_changed(repo, cfg, gcommit)
    if rc is None:
        return False, gcommit
    changed, head, _ = rc
    return (head != gcommit or bool(changed)), gcommit


def _stale_warning_line(gcommit: str) -> str:
    return f"⚠ 注意：module-graph.json 基準為 {gcommit[:8]}，目前工作樹已有異動，建議先執行 modmap.py update"


def _has_real_incoming(
    nid: str,
    rev_adj: dict[str, set[str]],
    iface_to_impls: dict[str, set[str]],
    l2_by_id: dict[str, dict],
) -> bool:
    """Return True if nid has at least one real (non-virtual) incoming edge in DI-aware graph."""
    visited: set[str] = {nid}
    q: collections.deque[str] = collections.deque([nid])
    while q:
        curr = q.popleft()
        for prev in rev_adj.get(curr, ()):
            if prev not in l2_by_id or prev == nid:
                continue
            if curr in iface_to_impls.get(prev, ()):
                # Virtual edge impl -> iface: continue checking if iface has real callers
                if prev not in visited:
                    visited.add(prev)
                    q.append(prev)
            else:
                return True
    return False


def _cmd_orphans(
    graph: dict,
    cfg: dict,
    args,
    stale: bool,
    gcommit: str,
) -> int:
    nodes = graph.get("nodes", [])
    edges = graph.get("edges", [])
    layers = graph.get("layers") or cfg.get("layers") or {}
    sfb = _same_file_bases_from_graph(graph)
    l2_nodes = [n for n in nodes if n.get("level") != "L1"]
    l2_by_id = {n["id"]: n for n in l2_nodes}

    _, rev_adj, iface_to_impls = met.build_di_aware_graph(
        nodes, edges, sfb, layers, include_nav=args.include_nav
    )

    orphans = []
    for n in sorted(l2_nodes, key=lambda x: x["id"]):
        if n.get("kind") == "Controller":
            continue
        if n.get("name") == "Program":
            continue
        if n.get("conventionalLoad"):
            continue
        if n.get("hostType"):
            continue
        if not _has_real_incoming(n["id"], rev_adj, iface_to_impls, l2_by_id):
            orphans.append(
                {
                    "id": n["id"],
                    "name": n["name"],
                    "module": n.get("module", ""),
                    "kind": n.get("kind", ""),
                    "path": n.get("path", ""),
                }
            )

    if args.format == "json":
        payload = {
            "mode": "orphans",
            "stale": stale,
            "graphCommit": gcommit,
            "count": len(orphans),
            "orphans": orphans,
        }
        print(json.dumps(payload, ensure_ascii=False, indent=2))
    else:
        lines = []
        if stale:
            lines.append(_stale_warning_line(gcommit))
            lines.append("")
        lines.append(f"## 孤立節點（DI-aware，共 {len(orphans)} 個）")
        if not orphans:
            lines.append("- （無）")
        else:
            for item in orphans:
                lines.append(
                    f"- `{item['id']}`（{item['module']} / {item['kind']}）— `{item['path']}`"
                )
        print("\n".join(lines))
    return 0


def _cmd_leaves(
    graph: dict,
    cfg: dict,
    args,
    stale: bool,
    gcommit: str,
) -> int:
    nodes = graph.get("nodes", [])
    edges = graph.get("edges", [])
    level = args.level or "L2"

    leaves = []
    if level == "L1":
        fwd, _, _ = _build_l1_adj(nodes, edges, args.include_nav)
        l1_nodes = sorted(
            [n for n in nodes if n.get("level") == "L1"],
            key=lambda x: x["name"],
        )
        for n in l1_nodes:
            mod = n.get("module") or n.get("name")
            if not fwd.get(mod):
                leaves.append(
                    {
                        "id": n["id"],
                        "name": n["name"],
                        "module": mod,
                    }
                )
    else:
        l2_nodes = [n for n in nodes if n.get("level") != "L1"]
        l2_by_id = {n["id"]: n for n in l2_nodes}
        out_set: set[str] = set()
        for e in edges:
            src = e.get("source")
            tgt = e.get("target")
            if src not in l2_by_id or tgt not in l2_by_id or src == tgt:
                continue
            etype = e.get("type", "")
            if not args.include_nav and etype in met.NAV_TYPES:
                continue
            if etype == met.DB_MAP_TYPE:
                continue
            out_set.add(src)
        for iface_id, impl_ids in (graph.get("diImplementations") or {}).items():
            if impl_ids:
                out_set.add(iface_id)

        for n in sorted(l2_nodes, key=lambda x: x["id"]):
            if n["id"] not in out_set:
                leaves.append(
                    {
                        "id": n["id"],
                        "name": n["name"],
                        "module": n.get("module", ""),
                        "kind": n.get("kind", ""),
                        "path": n.get("path", ""),
                    }
                )

    if args.format == "json":
        payload = {
            "mode": "leaves",
            "level": level,
            "stale": stale,
            "graphCommit": gcommit,
            "count": len(leaves),
            "leaves": leaves,
        }
        print(json.dumps(payload, ensure_ascii=False, indent=2))
    else:
        lines = []
        if stale:
            lines.append(_stale_warning_line(gcommit))
            lines.append("")
        lines.append(f"## 葉節點（{level}，無對外程式碼依賴，共 {len(leaves)} 個）")
        if not leaves:
            lines.append("- （無）")
        else:
            for item in leaves:
                if level == "L1":
                    lines.append(f"- `{item['name']}`（{item['id']}）")
                else:
                    lines.append(
                        f"- `{item['id']}`（{item['module']} / {item['kind']}）— `{item['path']}`"
                    )
        print("\n".join(lines))
    return 0


def _collect_git_changed_files(
    repo: str, cfg: dict, base_commit: str
) -> tuple[set[str], set[str], list[dict]]:
    """Return (current_changed_paths, deleted_or_old_paths, file_records)."""
    import modmap  # noqa: E402

    inc = [modmap.glob_re(x) for x in list(cfg["include"]) + list(modmap.AUTO_INCLUDE)]
    exc = [modmap.glob_re(x) for x in cfg["exclude"]]
    ok = lambda p: any(r.match(p) for r in inc) and not any(r.match(p) for r in exc)

    current_paths: set[str] = set()
    deleted_or_old: set[str] = set()
    records: dict[str, dict] = {}

    # 1. Committed diff: base_commit..HEAD
    rc, diff_out, _ = _run_git(repo, "diff", "--name-status", "-M", f"{base_commit}..HEAD")
    if rc == 0:
        for ln in diff_out.splitlines():
            if not ln.strip():
                continue
            parts = ln.split("\t")
            status = parts[0]
            if status.startswith("R") and len(parts) >= 3:
                old_p = parts[1].replace("\\", "/")
                new_p = parts[2].replace("\\", "/")
                if ok(old_p):
                    deleted_or_old.add(old_p)
                if ok(new_p):
                    current_paths.add(new_p)
                if ok(old_p) or ok(new_p):
                    records[f"R:{old_p}->{new_p}"] = {"status": "R", "oldPath": old_p, "path": new_p}
            elif status.startswith("C") and len(parts) >= 3:
                new_p = parts[2].replace("\\", "/")
                if ok(new_p):
                    current_paths.add(new_p)
                    records[f"A:{new_p}"] = {"status": "A", "path": new_p}
            elif len(parts) >= 2:
                st_ch = status[0]
                p = parts[1].replace("\\", "/")
                if not ok(p):
                    continue
                if st_ch == "D":
                    deleted_or_old.add(p)
                    records[f"D:{p}"] = {"status": "D", "path": p}
                else:
                    current_paths.add(p)
                    records[f"{st_ch}:{p}"] = {"status": st_ch, "path": p}

    # 2. Uncommitted working tree changes
    rc_st, st_out, _ = _run_git(repo, "status", "--porcelain", "-uall")
    if rc_st == 0:
        for ln in st_out.splitlines():
            if len(ln) < 4:
                continue
            xy = ln[:2]
            rest = ln[3:].strip()
            if " -> " in rest:
                old_raw, new_raw = rest.split(" -> ", 1)
                old_p = old_raw.strip().strip('"').replace("\\", "/")
                new_p = new_raw.strip().strip('"').replace("\\", "/")
                if ok(old_p):
                    deleted_or_old.add(old_p)
                if ok(new_p):
                    current_paths.add(new_p)
                if ok(old_p) or ok(new_p):
                    records[f"R:{old_p}->{new_p}"] = {"status": "R", "oldPath": old_p, "path": new_p}
            else:
                p = rest.strip('"').replace("\\", "/")
                if not ok(p):
                    continue
                if "D" in xy:
                    deleted_or_old.add(p)
                    current_paths.discard(p)
                    records[f"D:{p}"] = {"status": "D", "path": p}
                else:
                    current_paths.add(p)
                    st_ch = "A" if ("?" in xy or "A" in xy) else "M"
                    records.setdefault(f"{st_ch}:{p}", {"status": st_ch, "path": p})

    sorted_records = [records[k] for k in sorted(records)]
    return current_paths, deleted_or_old, sorted_records


def _cmd_changed(
    repo: str,
    cfg: dict,
    graph: dict,
    args,
    stale: bool,
    gcommit: str,
) -> int:
    import modmap  # noqa: E402

    ref = cfg.get("baselineRef", "") if args.changed == "__AUTO__" else args.changed
    if not (ref or "").strip():
        print(
            "錯誤：未指定比對基準 ref。請傳入 --changed <baseRef>（例如 --changed main）"
            "或在 module-map.config.json 設定 baselineRef。",
            file=sys.stderr,
        )
        return 1

    try:
        base_commit = resolve_git_base_commit(repo, ref, cfg=cfg)
    except RuntimeError as exc:
        print(f"錯誤：{exc}", file=sys.stderr)
        return 1

    current_paths, deleted_or_old, file_records = _collect_git_changed_files(repo, cfg, base_commit)

    nodes = graph.get("nodes", [])
    edges = graph.get("edges", [])
    layers = graph.get("layers") or cfg.get("layers") or {}
    l2_nodes = [n for n in nodes if n.get("level") != "L1"]
    l2_by_id = {n["id"]: n for n in l2_nodes}

    changed_nodes = sorted(
        [n for n in l2_nodes if n.get("path", "").replace("\\", "/") in current_paths],
        key=lambda x: x["id"],
    )
    changed_seed_ids = {n["id"] for n in changed_nodes}

    sfb = _same_file_bases_from_graph(graph)
    _, rev_adj, iface_to_impls = met.build_di_aware_graph(
        nodes, edges, sfb, layers, include_nav=args.include_nav
    )
    edge_lookup = _build_l2_edge_lookup(edges, l2_by_id, args.include_nav)
    cur_callers = (
        _bfs_l2(
            changed_seed_ids,
            rev_adj,
            iface_to_impls,
            l2_by_id,
            "in",
            args.hops,
            edge_lookup,
        )
        if changed_seed_ids
        else []
    )

    deleted_nodes: list[dict] = []
    base_callers: list[dict] = []
    if deleted_or_old:
        try:
            assignments = modmap.load_assignments(repo, cfg)
            base_graph = build_graph_at_commit(repo, cfg, base_commit, assignments)
        except RuntimeError as exc:
            print(f"錯誤：無法建置基準 commit {base_commit[:8]} 的圖譜：{exc}", file=sys.stderr)
            return 1

        b_nodes = base_graph.get("nodes", [])
        b_edges = base_graph.get("edges", [])
        b_layers = base_graph.get("layers") or layers
        b_l2 = [n for n in b_nodes if n.get("level") != "L1"]
        b_l2_by_id = {n["id"]: n for n in b_l2}
        deleted_nodes = sorted(
            [n for n in b_l2 if n.get("path", "").replace("\\", "/") in deleted_or_old],
            key=lambda x: x["id"],
        )
        del_seed_ids = {n["id"] for n in deleted_nodes}
        if del_seed_ids:
            b_sfb = _same_file_bases_from_graph(base_graph)
            _, b_rev, b_iface = met.build_di_aware_graph(
                b_nodes, b_edges, b_sfb, b_layers, include_nav=args.include_nav
            )
            b_edge_lookup = _build_l2_edge_lookup(b_edges, b_l2_by_id, args.include_nav)
            base_callers = _bfs_l2(
                del_seed_ids,
                b_rev,
                b_iface,
                b_l2_by_id,
                "in",
                args.hops,
                b_edge_lookup,
            )

    # Merge callers keeping smallest hop per node id
    merged: dict[str, dict] = {}
    for item in cur_callers + base_callers:
        cid = item["id"]
        if cid in changed_seed_ids:
            continue
        prev = merged.get(cid)
        if prev is None or item["hop"] < prev["hop"]:
            merged[cid] = dict(item)
        elif item["hop"] == prev["hop"]:
            prev["edgeTypes"] = sorted(set(prev.get("edgeTypes", [])) | set(item.get("edgeTypes", [])))
            prev["evidence"] = sorted(set(prev.get("evidence", [])) | set(item.get("evidence", [])))[:5]

    upstream_by_hop: dict[str, list[dict]] = {}
    for item in sorted(merged.values(), key=lambda x: (x["hop"], x["id"])):
        upstream_by_hop.setdefault(str(item["hop"]), []).append(item)

    affected_modules = sorted(
        {
            *(n["module"] for n in changed_nodes if n.get("module")),
            *(n["module"] for n in deleted_nodes if n.get("module")),
            *(c["module"] for c in merged.values() if c.get("module")),
        }
    )

    changed_out = [
        {"id": n["id"], "name": n["name"], "module": n.get("module", ""), "path": n.get("path", "")}
        for n in changed_nodes
    ]
    deleted_out = [
        {"id": n["id"], "name": n["name"], "module": n.get("module", ""), "path": n.get("path", "")}
        for n in deleted_nodes
    ]

    if args.format == "json":
        payload = {
            "mode": "changed",
            "baseRef": ref,
            "baseCommit": base_commit,
            "hops": args.hops,
            "stale": stale,
            "graphCommit": gcommit,
            "changedFiles": file_records,
            "changedNodes": changed_out,
            "deletedOrRenamedNodes": deleted_out,
            "affectedModules": affected_modules,
            "upstreamByHop": upstream_by_hop,
        }
        print(json.dumps(payload, ensure_ascii=False, indent=2))
    else:
        lines = []
        if stale:
            lines.append(_stale_warning_line(gcommit))
            lines.append("")
        lines.append(f"## 異動影響分析（基準 `{ref}` @ `{base_commit[:8]}`，hops={args.hops}）")
        lines.append(f"- 異動檔案：{len(file_records)} 個")
        lines.append(f"- 異動節點：{len(changed_out)} 個；刪除/更名節點：{len(deleted_out)} 個")
        lines.append(f"- 影響模組（{len(affected_modules)}）：{', '.join(affected_modules) if affected_modules else '（無）'}")
        if changed_out:
            lines.append("\n### 異動節點")
            for n in changed_out:
                lines.append(f"- `{n['id']}`（{n['module']}）— `{n['path']}`")
        if deleted_out:
            lines.append("\n### 刪除／更名節點（來自基準 commit）")
            for n in deleted_out:
                lines.append(f"- `{n['id']}`（{n['module']}）— `{n['path']}`")
        lines.append("\n### 上游呼叫者（依 hop 分組）")
        if not upstream_by_hop:
            lines.append("- （無）")
        else:
            for hop_k in sorted(upstream_by_hop, key=int):
                lines.append(f"\n#### Hop {hop_k}")
                for c in upstream_by_hop[hop_k]:
                    via_txt = f" via `{c['via']}`" if c.get("via") else ""
                    ev_txt = f" [{', '.join(c['evidence'][:3])}]" if c.get("evidence") else ""
                    lines.append(f"- `{c['id']}`（{c['module']}）{via_txt}{ev_txt}")
        print("\n".join(lines))
    return 0


def _resolve_target(
    target: str,
    nodes: list[dict],
    level_flag: str,
) -> tuple[str, object, list[str], list[dict]]:
    """Resolve target string to a query subject.

    Returns (status, resolved, same_name_types, candidates):
    - status == "ok_l1": resolved is L1 node dict
    - status == "ok_l2": resolved is list[dict] of L2 seed nodes
    - status == "ambiguous": candidates is list[dict]
    - status == "not_found": candidates is []
    """
    l1_nodes = [n for n in nodes if n.get("level") == "L1"]
    l2_nodes = [n for n in nodes if n.get("level") != "L1"]
    by_id = {n["id"]: n for n in nodes}

    # 1. Exact ID match
    if target in by_id:
        node = by_id[target]
        if node.get("level") == "L1":
            if level_flag == "L2":
                seeds = sorted(
                    [n for n in l2_nodes if n.get("module") == node.get("module")],
                    key=lambda x: x["id"],
                )
                return ("ok_l2", seeds, [], []) if seeds else ("not_found", None, [], [])
            return "ok_l1", node, [], []
        return "ok_l2", [node], [], []

    # 2. Exact L1 module name & exact L2 name
    l1_exact = [n for n in l1_nodes if n.get("name") == target or n.get("module") == target]
    l2_exact = sorted([n for n in l2_nodes if n.get("name") == target], key=lambda x: x["id"])

    if l1_exact and l2_exact:
        same_ids = [n["id"] for n in l2_exact]
        if level_flag == "L2":
            if len(l2_exact) == 1:
                return "ok_l2", l2_exact, [], []
            return "ambiguous", None, [], l2_exact
        # Default (empty level_flag) or explicit L1 -> L1 module view with same-name notice
        return "ok_l1", l1_exact[0], same_ids, []

    if l1_exact:
        mod_node = l1_exact[0]
        if level_flag == "L2":
            seeds = sorted(
                [n for n in l2_nodes if n.get("module") == mod_node.get("module")],
                key=lambda x: x["id"],
            )
            return ("ok_l2", seeds, [], []) if seeds else ("not_found", None, [], [])
        return "ok_l1", mod_node, [], []

    if l2_exact and level_flag != "L1":
        if len(l2_exact) == 1:
            return "ok_l2", l2_exact, [], []
        return "ambiguous", None, [], l2_exact

    # 3. Substring match (id / name / path, case-insensitive)
    q = target.lower()
    pool = l1_nodes if level_flag == "L1" else (l2_nodes if level_flag == "L2" else nodes)
    matches = sorted(
        [
            n
            for n in pool
            if q in n.get("id", "").lower()
            or q in n.get("name", "").lower()
            or q in n.get("path", "").lower()
        ],
        key=lambda x: x["id"],
    )
    if len(matches) == 1:
        node = matches[0]
        if node.get("level") == "L1":
            return "ok_l1", node, [], []
        return "ok_l2", [node], [], []
    if len(matches) > 1:
        return "ambiguous", None, [], matches
    return "not_found", None, [], []


def _cmd_single_target(
    graph: dict,
    cfg: dict,
    target: str,
    direction: str,
    args,
    stale: bool,
    gcommit: str,
) -> int:
    nodes = graph.get("nodes", [])
    edges = graph.get("edges", [])
    layers = graph.get("layers") or cfg.get("layers") or {}

    status, resolved, same_name_types, candidates = _resolve_target(target, nodes, args.level)
    if status == "not_found":
        print(f"找不到符合 '{target}' 的節點或模組。", file=sys.stderr)
        return 1
    if status == "ambiguous":
        print(f"目標 '{target}' 符合多個候選（共 {len(candidates)} 個），請使用更精確的名稱或完整 ID：", file=sys.stderr)
        for c in candidates[:30]:
            extra = f"（{c.get('module', '')}）" if c.get("level") != "L1" else "（L1 模組）"
            print(f"  - {c['id']}  {c['name']} {extra}", file=sys.stderr)
        return 1

    if status == "ok_l1":
        mod_node = resolved
        mod_name = mod_node.get("module") or mod_node.get("name")
        fwd, rev, pair_info = _build_l1_adj(nodes, edges, args.include_nav)
        upstream = (
            _bfs_l1(mod_name, rev, "in", args.hops, pair_info)
            if direction in ("in", "both")
            else []
        )
        downstream = (
            _bfs_l1(mod_name, fwd, "out", args.hops, pair_info)
            if direction in ("out", "both")
            else []
        )
        notice = ""
        if same_name_types:
            joined = "、".join(f"{target}（{tid}）" for tid in same_name_types)
            notice = f"ℹ 另有同名型別：{joined}，可用 --level L2 或完整 ID 查詢"

        if args.format == "json":
            payload = {
                "mode": "target",
                "target": {
                    "id": mod_node["id"],
                    "name": mod_node["name"],
                    "level": "L1",
                    "module": mod_name,
                },
                "direction": direction,
                "hops": args.hops,
                "stale": stale,
                "graphCommit": gcommit,
                "sameNameTypes": same_name_types,
                "upstream": upstream,
                "downstream": downstream,
            }
            print(json.dumps(payload, ensure_ascii=False, indent=2))
        else:
            lines = []
            if stale:
                lines.append(_stale_warning_line(gcommit))
                lines.append("")
            lines.append(f"## 模組查詢：`{mod_name}`（`{mod_node['id']}`，hops={args.hops}）")
            if notice:
                lines.append(notice)
            if direction in ("in", "both"):
                lines.append(f"\n### 上游依賴者（誰依賴 {mod_name}，共 {len(upstream)} 個）")
                if not upstream:
                    lines.append("- （無）")
                else:
                    for u in upstream:
                        ev = f" [{', '.join(u['evidence'][:3])}]" if u.get("evidence") else ""
                        lines.append(f"- [hop {u['hop']}] `{u['name']}`（{', '.join(u['edgeTypes']) or '依賴'}，{u['count']} 處）{ev}")
            if direction in ("out", "both"):
                lines.append(f"\n### 下游依賴（{mod_name} 依賴誰，共 {len(downstream)} 個）")
                if not downstream:
                    lines.append("- （無）")
                else:
                    for d in downstream:
                        ev = f" [{', '.join(d['evidence'][:3])}]" if d.get("evidence") else ""
                        lines.append(f"- [hop {d['hop']}] `{d['name']}`（{', '.join(d['edgeTypes']) or '依賴'}，{d['count']} 處）{ev}")
            print("\n".join(lines))
        return 0

    # status == "ok_l2"
    seed_nodes: list[dict] = resolved
    seed_ids = {n["id"] for n in seed_nodes}
    l2_nodes = [n for n in nodes if n.get("level") != "L1"]
    l2_by_id = {n["id"]: n for n in l2_nodes}
    sfb = _same_file_bases_from_graph(graph)
    fwd_adj, rev_adj, iface_to_impls = met.build_di_aware_graph(
        nodes, edges, sfb, layers, include_nav=args.include_nav
    )
    edge_lookup = _build_l2_edge_lookup(edges, l2_by_id, args.include_nav)

    upstream = (
        _bfs_l2(seed_ids, rev_adj, iface_to_impls, l2_by_id, "in", args.hops, edge_lookup)
        if direction in ("in", "both")
        else []
    )
    downstream = (
        _bfs_l2(seed_ids, fwd_adj, iface_to_impls, l2_by_id, "out", args.hops, edge_lookup)
        if direction in ("out", "both")
        else []
    )

    # Full blast radius (unlimited reverse BFS)
    all_upstream = _bfs_l2(seed_ids, rev_adj, iface_to_impls, l2_by_id, "in", 0, edge_lookup)
    blast_radius = {
        "transitiveFanIn": len(all_upstream),
        "affectedModules": sorted({u["module"] for u in all_upstream if u.get("module")}),
    }

    primary = seed_nodes[0]
    target_obj = (
        {
            "id": primary["id"],
            "name": primary["name"],
            "level": "L2",
            "module": primary.get("module", ""),
            "kind": primary.get("kind", ""),
            "path": primary.get("path", ""),
        }
        if len(seed_nodes) == 1
        else {
            "id": f"module:{primary.get('module', target)}",
            "name": target,
            "level": "L2",
            "module": primary.get("module", ""),
            "seedCount": len(seed_nodes),
            "seeds": [n["id"] for n in seed_nodes],
        }
    )

    if args.format == "json":
        payload = {
            "mode": "target",
            "target": target_obj,
            "direction": direction,
            "hops": args.hops,
            "stale": stale,
            "graphCommit": gcommit,
            "blastRadius": blast_radius,
            "upstream": upstream,
            "downstream": downstream,
        }
        print(json.dumps(payload, ensure_ascii=False, indent=2))
    else:
        lines = []
        if stale:
            lines.append(_stale_warning_line(gcommit))
            lines.append("")
        lines.append(
            f"## 節點查詢：`{target_obj['name']}`（`{target_obj['id']}`，模組 {target_obj['module']}，hops={args.hops}）"
        )
        lines.append(
            f"- Blast Radius：transitiveFanIn={blast_radius['transitiveFanIn']}，"
            f"影響模組={', '.join(blast_radius['affectedModules']) or '（無）'}"
        )
        if direction in ("in", "both"):
            lines.append(f"\n### 上游呼叫者（共 {len(upstream)} 個）")
            if not upstream:
                lines.append("- （無）")
            else:
                for u in upstream:
                    via_txt = f" via `{u['via']}`" if u.get("via") else ""
                    ev_txt = f" [{', '.join(u['evidence'][:3])}]" if u.get("evidence") else ""
                    lines.append(f"- [hop {u['hop']}] `{u['id']}`（{u['module']}）{via_txt}{ev_txt}")
        if direction in ("out", "both"):
            lines.append(f"\n### 下游依賴（共 {len(downstream)} 個）")
            if not downstream:
                lines.append("- （無）")
            else:
                for d in downstream:
                    via_txt = f" via `{d['via']}`" if d.get("via") else ""
                    ev_txt = f" [{', '.join(d['evidence'][:3])}]" if d.get("evidence") else ""
                    hop_lbl = (
                        "hop 0 (DI實作)"
                        if d["hop"] == 0 and "DI實作" in d.get("edgeTypes", [])
                        else f"hop {d['hop']}"
                    )
                    lines.append(f"- [{hop_lbl}] `{d['id']}`（{d['module']}）{via_txt}{ev_txt}")
        print("\n".join(lines))
    return 0


def cmd_query(repo: str, cfg: dict, args) -> int:
    """Entry point for `modmap.py query`."""
    import modmap  # noqa: E402

    explicit_graph = bool(args.graph)
    if explicit_graph:
        graph_path = args.graph
        if not os.path.isabs(graph_path) and not os.path.exists(graph_path):
            cand = os.path.join(repo, graph_path)
            if os.path.exists(cand):
                graph_path = cand
    else:
        graph_path = os.path.join(repo, cfg["outputDir"], "module-graph.json")

    if not os.path.exists(graph_path):
        print(f"錯誤：找不到 module-graph.json（{graph_path}），請先執行 modmap.py build。", file=sys.stderr)
        return 1

    graph = modmap.load_json(graph_path)
    if not isinstance(graph, dict) or "nodes" not in graph:
        print(f"錯誤：無法解析圖譜檔案（{graph_path}）。", file=sys.stderr)
        return 1

    stale, gcommit = _check_stale(repo, cfg, graph_path, explicit_graph)

    if args.changed is not None:
        return _cmd_changed(repo, cfg, graph, args, stale, gcommit)
    if args.orphans:
        return _cmd_orphans(graph, cfg, args, stale, gcommit)
    if args.leaves:
        return _cmd_leaves(graph, cfg, args, stale, gcommit)

    dep_target = "" if args.depends in (None, "", "__TARGET__") else args.depends
    deps_target = "" if args.deps in (None, "", "__TARGET__") else args.deps
    target = args.target or dep_target or deps_target
    if not target:
        print(
            "錯誤：請指定查詢目標（target / --depends / --deps），或使用 --changed / --leaves / --orphans。",
            file=sys.stderr,
        )
        return 1

    if args.direction:
        direction = args.direction
    elif args.depends is not None:
        direction = "in"
    elif args.deps is not None:
        direction = "out"
    else:
        direction = "both"

    return _cmd_single_target(graph, cfg, target, direction, args, stale, gcommit)
