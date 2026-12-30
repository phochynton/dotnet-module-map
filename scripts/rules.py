#!/usr/bin/env python3
"""rules.py — 宣告式架構規則（customRules）的驗證與評估引擎。

支援規則類型（kind）：
- forbid-edge：禁止特定模組間（或特定邊類型、僅具象）的程式碼依賴邊。
- forbid-dbcontext：禁止特定模組以 read / write / any 模式存取指定 DbContext。
- max-fan-out：限制單一 L2 節點對其他 L2 節點的相異程式碼出度上限。
- forbid-package：禁止特定模組引用指定 NuGet 套件。
"""
import collections

VALID_KINDS = {"forbid-edge", "forbid-dbcontext", "max-fan-out", "forbid-package"}
VALID_SEVERITIES = {"observation", "error"}
VALID_ACCESS = {"read", "write", "any"}
NAV_TYPES = {"路由", "View渲染", "Script引用"}
DB_ANY_EDGE_TYPES = {"DI注入", "呼叫", "型別引用"}


def _check_module_field(val, field, label, known_modules, errors):
    if not isinstance(val, str) or not val.strip():
        errors.append(f"{label}: 缺少有效的 {field}（必須是非空字串）")
    elif known_modules and val != "*" and val not in known_modules:
        errors.append(f"{label}: {field}='{val}' 不在 modules 清單中")


def _check_optional_str_list(val, field, label, errors):
    if val is None:
        return
    if not isinstance(val, list) or any(not isinstance(x, str) or not x.strip() for x in val):
        errors.append(f"{label}: {field} 必須是非空字串陣列")


def validate_custom_rules(cfg: dict) -> list[str]:
    """驗證 cfg['customRules']，回傳錯誤訊息清單（空清單代表合法）。"""
    if not isinstance(cfg, dict):
        return ["設定檔必須是 JSON 物件"]
    raw = cfg.get("customRules", [])
    if not isinstance(raw, list):
        return ["customRules 必須是陣列 (list)"]

    known_modules = {
        m["name"]
        for m in (cfg.get("modules") or [])
        if isinstance(m, dict) and isinstance(m.get("name"), str) and m["name"].strip()
    }
    errors = []
    seen_ids = set()

    for idx, rule in enumerate(raw):
        label = f"customRules[{idx}]"
        if not isinstance(rule, dict):
            errors.append(f"{label}: 規則必須是物件 (dict)")
            continue

        rid = rule.get("id")
        if not isinstance(rid, str) or not rid.strip():
            errors.append(f"{label}: id 必須是非空字串")
        else:
            label = f"customRules[{idx}]({rid})"
            if rid in seen_ids:
                errors.append(f"{label}: 重複的規則 id '{rid}'")
            seen_ids.add(rid)

        kind = rule.get("kind")
        if kind not in VALID_KINDS:
            errors.append(f"{label}: 不支援的 kind='{kind}'，允許值：{sorted(VALID_KINDS)}")
            continue

        severity = rule.get("severity", "observation")
        if severity not in VALID_SEVERITIES:
            errors.append(f"{label}: 不支援的 severity='{severity}'，允許值：{sorted(VALID_SEVERITIES)}")

        if "excludePatterns" in rule:
            _check_optional_str_list(rule.get("excludePatterns"), "excludePatterns", label, errors)

        if kind == "forbid-edge":
            _check_module_field(rule.get("fromModule"), "fromModule", label, known_modules, errors)
            _check_module_field(rule.get("toModule"), "toModule", label, known_modules, errors)
            if "edgeTypes" in rule:
                _check_optional_str_list(rule.get("edgeTypes"), "edgeTypes", label, errors)
            if "concreteOnly" in rule and not isinstance(rule.get("concreteOnly"), bool):
                errors.append(f"{label}: concreteOnly 必須是布林值")
        elif kind == "forbid-dbcontext":
            _check_module_field(rule.get("fromModule"), "fromModule", label, known_modules, errors)
            dbc = rule.get("dbContext")
            if not isinstance(dbc, str) or not dbc.strip():
                errors.append(f"{label}: dbContext 必須是非空字串")
            access = rule.get("access", "any")
            if access not in VALID_ACCESS:
                errors.append(f"{label}: 不支援的 access='{access}'，允許值：{sorted(VALID_ACCESS)}")
        elif kind == "max-fan-out":
            _check_module_field(rule.get("module"), "module", label, known_modules, errors)
            limit = rule.get("limit")
            if not isinstance(limit, int) or isinstance(limit, bool) or limit <= 0:
                errors.append(f"{label}: limit 必須是大於 0 的整數")
        elif kind == "forbid-package":
            _check_module_field(rule.get("fromModule"), "fromModule", label, known_modules, errors)
            pkg = rule.get("package")
            if not isinstance(pkg, str) or not pkg.strip():
                errors.append(f"{label}: package 必須是非空字串")

    return errors


def _mod_match(rule_mod: str, actual_mod: str) -> bool:
    return rule_mod == "*" or rule_mod == actual_mod


def _is_excluded(path: str, excl_res) -> bool:
    if not excl_res or not path:
        return False
    return any(rx.match(path) for rx in excl_res)


def evaluate_custom_rules(
    cfg: dict,
    nodes: list[dict],
    edges: list[dict],
    db_events: list[dict],
    glob_re_fn,
    pkg_usages: list[dict] | None = None,
) -> list[dict]:
    """評估所有 customRules 並回傳決定性排序的違規/觀察清單。"""
    custom_rules = cfg.get("customRules") or []
    if not custom_rules:
        return []

    byid = {n["id"]: n for n in nodes}
    l2_nodes = [n for n in nodes if n.get("level") != "L1"]
    l2_edges = [
        e
        for e in edges
        if e.get("source") in byid
        and e.get("target") in byid
        and byid[e["source"]].get("level") != "L1"
        and byid[e["target"]].get("level") != "L1"
    ]

    findings = []

    for rule in custom_rules:
        rid = rule["id"]
        desc = rule.get("description", "")
        severity = rule.get("severity", "observation")
        kind = rule["kind"]
        excl_res = [glob_re_fn(p) for p in (rule.get("excludePatterns") or [])]

        if kind == "forbid-edge":
            from_mod = rule["fromModule"]
            to_mod = rule["toModule"]
            edge_types = set(rule.get("edgeTypes") or [])
            concrete_only = bool(rule.get("concreteOnly", False))

            grouped = {}
            for e in l2_edges:
                src = byid[e["source"]]
                tgt = byid[e["target"]]
                sm = src["module"]
                tm = tgt["module"]
                if not (_mod_match(from_mod, sm) and _mod_match(to_mod, tm)):
                    continue
                if concrete_only and e.get("viaInterface"):
                    continue
                all_types = {e["type"]} | set(e.get("alsoTypes") or [])
                if edge_types:
                    matched_types = all_types & edge_types
                    if not matched_types:
                        continue
                else:
                    matched_types = all_types
                if _is_excluded(src.get("path", ""), excl_res):
                    continue

                key = (rid, src["id"], tgt["id"])
                bucket = grouped.get(key)
                if bucket is None:
                    bucket = {
                        "sourceModule": sm,
                        "targetModule": tm,
                        "types": set(),
                        "evidence": set(),
                    }
                    grouped[key] = bucket
                bucket["types"].update(matched_types)
                bucket["evidence"].update(e.get("evidence") or [])

            for (_, src_id, tgt_id), b in grouped.items():
                findings.append(
                    {
                        "ruleId": rid,
                        "description": desc,
                        "severity": severity,
                        "kind": kind,
                        "source": src_id,
                        "target": tgt_id,
                        "sourceModule": b["sourceModule"],
                        "targetModule": b["targetModule"],
                        "evidence": sorted(b["evidence"])[:5],
                        "detail": f"{b['sourceModule']} -> {b['targetModule']}（{', '.join(sorted(b['types']))}）",
                    }
                )

        elif kind == "forbid-dbcontext":
            from_mod = rule["fromModule"]
            target_db = rule["dbContext"]
            access = rule.get("access", "any")

            grouped = {}
            for ev in db_events or []:
                sm = ev.get("sourceModule", "")
                if not _mod_match(from_mod, sm):
                    continue
                if ev.get("dbContext") != target_db and ev.get("dbContextId") != target_db:
                    continue
                ev_access = ev.get("access")
                if access == "write" and ev_access != "write":
                    continue
                if access == "read" and ev_access != "read":
                    continue
                src_id = ev["source"]
                src_node = byid.get(src_id)
                if src_node and _is_excluded(src_node.get("path", ""), excl_res):
                    continue

                tgt_id = ev["dbContextId"]
                tgt_node = byid.get(tgt_id)
                tm = tgt_node["module"] if tgt_node else None
                key = (rid, src_id, tgt_id)
                bucket = grouped.get(key)
                if bucket is None:
                    bucket = {
                        "sourceModule": sm,
                        "targetModule": tm,
                        "modes": set(),
                        "evidence": set(),
                    }
                    grouped[key] = bucket
                if ev_access:
                    bucket["modes"].add(ev_access)
                if ev.get("evidence"):
                    bucket["evidence"].add(ev["evidence"])

            if access == "any":
                for e in l2_edges:
                    src = byid[e["source"]]
                    tgt = byid[e["target"]]
                    sm = src["module"]
                    if not _mod_match(from_mod, sm):
                        continue
                    if not tgt.get("isDbContext"):
                        continue
                    if tgt["name"] != target_db and tgt["id"] != target_db:
                        continue
                    all_types = {e["type"]} | set(e.get("alsoTypes") or [])
                    if not (all_types & DB_ANY_EDGE_TYPES):
                        continue
                    if _is_excluded(src.get("path", ""), excl_res):
                        continue

                    key = (rid, src["id"], tgt["id"])
                    bucket = grouped.get(key)
                    if bucket is None:
                        bucket = {
                            "sourceModule": sm,
                            "targetModule": tgt["module"],
                            "modes": set(),
                            "evidence": set(),
                        }
                        grouped[key] = bucket
                    bucket["modes"].update(all_types & DB_ANY_EDGE_TYPES)
                    bucket["evidence"].update(e.get("evidence") or [])

            for (_, src_id, tgt_id), b in grouped.items():
                modes_str = ", ".join(sorted(b["modes"])) if b["modes"] else access
                findings.append(
                    {
                        "ruleId": rid,
                        "description": desc,
                        "severity": severity,
                        "kind": kind,
                        "source": src_id,
                        "target": tgt_id,
                        "sourceModule": b["sourceModule"],
                        "targetModule": b["targetModule"],
                        "evidence": sorted(b["evidence"])[:5],
                        "detail": f"存取 {target_db}（{modes_str}）",
                    }
                )

        elif kind == "max-fan-out":
            mod_pat = rule["module"]
            limit = rule["limit"]

            out_targets = collections.defaultdict(set)
            out_evidence = collections.defaultdict(set)
            for e in l2_edges:
                if e["type"] in NAV_TYPES or e["type"] == "資料庫映射":
                    continue
                src_id = e["source"]
                out_targets[src_id].add(e["target"])
                out_evidence[src_id].update(e.get("evidence") or [])

            for n in l2_nodes:
                if not _mod_match(mod_pat, n["module"]):
                    continue
                if _is_excluded(n.get("path", ""), excl_res):
                    continue
                actual = len(out_targets.get(n["id"], ()))
                if actual > limit:
                    findings.append(
                        {
                            "ruleId": rid,
                            "description": desc,
                            "severity": severity,
                            "kind": kind,
                            "source": n["id"],
                            "target": None,
                            "sourceModule": n["module"],
                            "targetModule": None,
                            "actual": actual,
                            "evidence": sorted(out_evidence.get(n["id"], ()))[:5],
                            "detail": f"出度 {actual} 超過上限 {limit}",
                        }
                    )

        elif kind == "forbid-package":
            from_mod = rule["fromModule"]
            target_pkg = rule["package"]
            dedup = {}
            for u in pkg_usages or ():
                if u.get("package") != target_pkg:
                    continue
                mod = u.get("module", "")
                if not _mod_match(from_mod, mod):
                    continue
                path = u.get("path", "")
                if _is_excluded(path, excl_res):
                    continue
                key = (target_pkg, path)
                prev = dedup.get(key)
                is_global = bool(u.get("global"))
                if prev is None:
                    dedup[key] = {"module": mod, "global": is_global}
                elif is_global:
                    prev["global"] = True

            for (pkg, path), info in dedup.items():
                findings.append(
                    {
                        "ruleId": rid,
                        "description": desc,
                        "severity": severity,
                        "kind": kind,
                        "source": path,
                        "target": f"nuget:{pkg}",
                        "sourceModule": info["module"],
                        "targetModule": "External",
                        "evidence": [path],
                        "detail": f"使用禁止套件 {pkg}" + ("（global using）" if info["global"] else ""),
                    }
                )

    findings.sort(key=lambda f: (f["ruleId"], f["source"], f["target"] or "", f["kind"]))
    return findings
