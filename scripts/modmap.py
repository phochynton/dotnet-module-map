#!/usr/bin/env python3
"""modmap.py — ASP.NET Core / .NET 專案「模組關聯地圖」生成器（純標準函式庫，無需安裝套件）。

子命令：
  init    掃描專案、產生 module-map.config.json 骨架與 00-discovery.md（證據）
  build   完整建置（忽略快取）
  update  增量更新：用 git 找出上次處理後的異動，只重新解析變動的檔案
          結束碼 0＝完成且沒有待決事項；10＝有待決事項（讀 needs-decision.md）；1＝錯誤
  status  只回報「是否已是最新」，不做任何事

設計重點（為什麼）：
- 解析與連結分離：每個檔案的「原始事實」（型別、識別字、呼叫鏈）以內容雜湊快取；
  連結（名稱解析、邊、模組、循環）每次全域重算——這很快，而且保證與完整建置結果一致。
- 沒有歧異就不需要 LLM：update 在無待決事項時結束碼為 0，整個流程不消耗任何模型額度。
- 輸出可重複：排序固定、不含時間戳，沒變動就不會產生 diff。
"""
import argparse, bisect, collections, fnmatch, hashlib, html as htmllib, json, os, re, subprocess, sys, xml.etree.ElementTree as ET

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import cycles as cyc  # noqa: E402
import metrics as met  # noqa: E402
import query as qmod  # noqa: E402
import rules as rmod  # noqa: E402

VERSION = "2.0.0"
DEFAULT_OUT = "docs/module-map"
KEYWORDS = set("""abstract as base bool break byte case catch char checked class const continue decimal default delegate do double
else enum event explicit extern false finally fixed float for foreach goto if implicit in int interface internal is lock long namespace
new null object operator out override params private protected public readonly ref return sbyte sealed short sizeof stackalloc static
string struct switch this throw true try typeof uint ulong unchecked unsafe ushort using virtual void volatile while var async await
record init get set value yield when where select from let orderby group into join on equals ascending descending partial nameof
dynamic file required scoped""".split())
PRIMITIVE_TYPE_KEYWORDS = {"bool", "byte", "sbyte", "char", "decimal", "double", "float", "int", "uint", "long", "ulong", "short", "ushort"}
DECL_TYPE_SKIP = PRIMITIVE_TYPE_KEYWORDS | {"var", "void"}
DECL_ALLOWED_KEYWORDS = DECL_TYPE_SKIP | {"string", "object", "dynamic"}
CONTROLLER_AMBIGUOUS = {"User", "Request", "Response", "Url", "Session", "HttpContext", "ViewBag", "ViewData", "TempData",
                        "ModelState", "RouteData", "Content", "File", "Json", "Redirect", "Problem", "Forbid", "Challenge"}
WRITE_METHODS = {"Add", "AddAsync", "AddRange", "AddRangeAsync", "Update", "UpdateRange", "Remove", "RemoveRange", "Attach",
                 "ExecuteDelete", "ExecuteDeleteAsync", "ExecuteUpdate", "ExecuteUpdateAsync", "SaveChanges", "SaveChangesAsync"}
MATERIALIZATION_METHODS = {
    "ToList", "ToListAsync", "ToArray", "ToArrayAsync", "ToDictionary", "ToDictionaryAsync",
    "AsEnumerable", "First", "FirstOrDefault", "FirstAsync", "FirstOrDefaultAsync",
    "Single", "SingleOrDefault", "SingleAsync", "SingleOrDefaultAsync",
}
AUTO_INCLUDE = ("**/*.csproj", "**/Directory.Packages.props")
PRIORITY = ["DI注入", "繼承", "呼叫", "資料庫存取", "資料庫映射", "View模型", "型別引用", "路由", "View渲染", "Script引用"]
NAV_TYPES = {"路由", "View渲染", "Script引用"}


# ───────────────────────── 通用工具 ─────────────────────────
def glob_re(pat):
    if pat.startswith("re:"):
        return re.compile(pat[3:])
    p = pat.replace("\\", "/")
    base_only = "/" not in p
    out, i = "", 0
    while i < len(p):
        c = p[i]
        if c == "*":
            if p[i:i + 3] == "**/":
                out += "(?:.*/)?"; i += 3; continue
            if p[i:i + 2] == "**":
                out += ".*"; i += 2; continue
            out += "[^/]*"
        elif c == "?":
            out += "[^/]"
        else:
            out += re.escape(c)
        i += 1
    return re.compile(("(?:.*/)?" if base_only else "") + out + r"\Z")


def sha(b):
    return hashlib.sha1(b).hexdigest()


def run_git(repo, *args):
    try:
        r = subprocess.run(["git", "-c", "core.quotePath=false", "-C", repo, *args], capture_output=True, text=True, encoding="utf-8", errors="replace")
        return r.stdout if r.returncode == 0 else None
    except OSError:
        return None


def read_text(path):
    b = open(path, "rb").read()
    for enc in ("utf-8-sig", "utf-8", "cp950", "latin-1"):
        try:
            return b.decode(enc), sha(b)
        except UnicodeDecodeError:
            continue
    return b.decode("latin-1"), sha(b)


# ───────────────────────── C# 解析 ─────────────────────────
def strip_cs(s):
    """把註解與字串內容換成空白（保留換行與長度），讓後續掃描不會被它們干擾。"""
    n = len(s)
    out = []
    blank = lambda t: re.sub(r"[^\n]", " ", t)

    def scan(i, stop_on_brace=False):
        depth = 0
        while i < n:
            c = s[i]
            d = s[i + 1] if i + 1 < n else ""
            if stop_on_brace:
                if c == "{":
                    depth += 1
                    out.append("{")
                    i += 1
                    continue
                if c == "}":
                    if depth == 0:
                        out.append(" ")
                        return i + 1
                    depth -= 1
                    out.append("}")
                    i += 1
                    continue
            if c == "/" and d == "/":
                j = s.find("\n", i); j = n if j < 0 else j
                out.append(" " * (j - i)); i = j
            elif c == "/" and d == "*":
                j = s.find("*/", i + 2); j = n if j < 0 else j + 2
                out.append(blank(s[i:j])); i = j
            elif c == '"':
                if s.startswith('"""', i):
                    q = 3
                    while i + q < n and s[i + q] == '"':
                        q += 1
                    ds = 0
                    while i - ds - 1 >= 0 and s[i - ds - 1] == "$":
                        ds += 1
                    if ds == 0:
                        j = s.find('"' * q, i + q); j = n if j < 0 else j + q
                        out.append(blank(s[i:j])); i = j; continue
                    out.append('"' * q); i += q
                    delim = '"' * q
                    while i < n:
                        if s.startswith(delim, i):
                            out.append(delim); i += q; break
                        if s[i] == "{" and ds == 1:
                            if i + 1 < n and s[i + 1] == "{":
                                out.append("  "); i += 2; continue
                            out.append(" ")
                            i = scan(i + 1, stop_on_brace=True)
                            continue
                        if s[i] == "}" and ds == 1 and i + 1 < n and s[i + 1] == "}":
                            out.append("  "); i += 2; continue
                        out.append("\n" if s[i] == "\n" else " "); i += 1
                    continue
                verb = (i > 0 and s[i - 1] == "@") or (i > 1 and s[i - 2:i] in ("@$", "$@"))
                interp = (i > 0 and s[i - 1] == "$") or (i > 1 and s[i - 2:i] in ("@$", "$@"))
                if interp:
                    out.append('"'); i += 1
                    while i < n:
                        if verb:
                            if s[i] == '"':
                                if i + 1 < n and s[i + 1] == '"':
                                    out.append("  "); i += 2; continue
                                out.append('"'); i += 1; break
                        else:
                            if s[i] == "\\":
                                if i + 1 < n:
                                    out.append(" " if s[i] != "\n" else "\n")
                                    out.append(" " if s[i + 1] != "\n" else "\n")
                                    i += 2; continue
                                out.append(" "); i += 1; break
                            if s[i] in '"\n':
                                if s[i] == '"':
                                    out.append('"'); i += 1
                                else:
                                    out.append("\n"); i += 1
                                break
                        if s[i] == "{":
                            if i + 1 < n and s[i + 1] == "{":
                                out.append("  "); i += 2; continue
                            out.append(" ")
                            i = scan(i + 1, stop_on_brace=True)
                            continue
                        if s[i] == "}" and i + 1 < n and s[i + 1] == "}":
                            out.append("  "); i += 2; continue
                        out.append("\n" if s[i] == "\n" else " "); i += 1
                    continue
                j = i + 1
                while j < n:
                    if verb:
                        if s[j] == '"':
                            if j + 1 < n and s[j + 1] == '"':
                                j += 2; continue
                            break
                        j += 1
                    else:
                        if s[j] == "\\":
                            j += 2; continue
                        if s[j] in '"\n':
                            break
                        j += 1
                j = min(j + 1, n)
                out.append('"' + blank(s[i + 1:max(j - 1, i + 1)]) + ('"' if j - i >= 2 else "")); i = j
            elif c == "'":
                j = i + 1
                j += 2 if j < n and s[j] == "\\" else 1
                if j < n and s[j] == "'":
                    out.append(" " * (j + 1 - i)); i = j + 1
                else:
                    out.append(c); i += 1
            else:
                out.append(c); i += 1
        return i

    scan(0)
    return "".join(out)


TYPE_DECL = re.compile(r"\b(class|interface|struct|enum|record)\b(?:\s+(?:class|struct)\b)?\s+([A-Za-z_]\w*)")
CHAIN = re.compile(r"(?<![\w.@$])((?:this\s*\.\s*)?[A-Za-z_]\w*(?:\s*\??\s*\.\s*[A-Za-z_]\w*)*)")
DECL_PAIR = re.compile(r"(?<![\w.])([A-Za-z_]\w*(?:\s*\.\s*[A-Za-z_]\w*)*(?:\s*<(?:[^<>;(){}]|<[^<>;(){}]*>)*>)?(?:\s*\[\s*\])?\s*\??(?:\s*\[\s*\])?)\s+(_?[A-Za-z]\w*)\s*(?=[=;,){]|=>|\bin\b)")
NS_DECL = re.compile(r"\bnamespace\s+([\w.]+)")
USING = re.compile(r"^\s*(global\s+)?using\s+(?:static\s+)?(?:[A-Za-z_]\w*\s*=\s*)?([\w.]+)(?:\s*<[^;]*>)?\s*;", re.M)
IDENT_RE = re.compile(r"[A-Za-z_]\w*")
TYPE_MODS = {"public", "private", "protected", "internal", "sealed", "abstract", "partial", "static", "new", "readonly", "ref", "unsafe", "file"}
REG_RE = re.compile(r"\.\s*Add\w*\s*<([^;()]+?)>\s*\(")
METHOD_RE = re.compile(r"\b([A-Za-z_]\w*)\s*\([^;{}()]*(?:\([^()]*\)[^;{}()]*)*\)\s*(?:where\b[^{;=]*)?(?:=>|\{)")
NOT_METHOD = {"if", "for", "foreach", "while", "switch", "catch", "using", "lock", "return", "nameof", "typeof", "sizeof", "fixed", "when", "else"}


def split_params(txt):
    parts, depth, cur = [], 0, ""
    for ch in txt:
        if ch in "<([":
            depth += 1
        elif ch in ">)]":
            depth -= 1
        if ch == "," and depth == 0:
            parts.append(cur); cur = ""
        else:
            cur += ch
    if cur.strip():
        parts.append(cur)
    return parts


def parse_params(txt, base_off, line_of, name_starts=None):
    res, pos = [], 0
    for part in split_params(txt):
        rel = txt.find(part, pos)
        off = base_off + rel; pos = rel + len(part)
        p = re.sub(r"\[[^\]]*\]", " ", part)
        p = re.sub(r"=.*$", "", p, flags=re.S).strip()
        p = re.sub(r"\b(this|in|out|ref|params|readonly)\b", " ", p).strip()
        m = re.match(r"(.+?)\s+([A-Za-z_]\w*)\s*$", p, re.S)
        if m:
            if name_starts is not None:
                nm_pos = part.rfind(m.group(2))
                if nm_pos >= 0:
                    name_starts.add(off + nm_pos)
            res.append([re.sub(r"\s+", " ", m.group(1)), m.group(2), line_of(off + len(part) - len(part.lstrip()))])
    return res


def _skip_ws(s, i):
    n = len(s)
    while i < n and s[i].isspace():
        i += 1
    return i


def _skip_balanced(s, i, open_ch, close_ch):
    n = len(s)
    depth = 0
    while i < n:
        ch = s[i]
        if ch == open_ch:
            depth += 1
        elif ch == close_ch:
            depth -= 1
            if depth == 0:
                return i + 1
        elif ch in ";{}":
            if open_ch == "[" or depth == 0:
                return -1
        i += 1
    return -1


def _try_skip_generic_call(s, i):
    n = len(s)
    if i >= n or s[i] != "<":
        return -1
    depth = 0
    j = i
    while j < n:
        ch = s[j]
        if ch == "<":
            depth += 1
        elif ch == ">":
            depth -= 1
            if depth == 0:
                k = _skip_ws(s, j + 1)
                return k if k < n and s[k] == "(" else -1
        elif not (ch.isalnum() or ch in "_.,?[] \t\r\n"):
            return -1
        j += 1
    return -1


def _scan_chained_calls(s, owner, line_of):
    """掃描以變數為根的成員呼叫鏈（支援多行、巢狀括號、泛型），遇到實體化方法立即停止。"""
    res = collections.defaultdict(list)
    props_res = collections.defaultdict(list)
    n = len(s)
    for m in IDENT_RE.finditer(s):
        start = m.start()
        tok = m.group(0)
        prev_i = start - 1
        while prev_i >= 0 and s[prev_i].isspace():
            prev_i -= 1
        if prev_i >= 0 and s[prev_i] == ".":
            continue
        if start > 0 and s[start - 1] == "@":
            continue
        root = tok
        pos = m.end()
        if tok == "this":
            p = _skip_ws(s, pos)
            if p < n and s[p] == ".":
                p = _skip_ws(s, p + 1)
                m2 = IDENT_RE.match(s, p)
                if m2:
                    root = m2.group(0)
                    pos = m2.end()
                else:
                    continue
            else:
                continue
        elif tok in KEYWORDS:
            continue
        k = owner(start)
        if k is None:
            continue
        methods = []
        first_prop = None
        step_idx = 0
        while pos < n:
            pos = _skip_ws(s, pos)
            if pos >= n:
                break
            if s[pos] == "!" and (pos + 1 >= n or s[pos + 1] != "="):
                pos += 1
                continue
            if s[pos] == "[":
                nxt = _skip_balanced(s, pos, "[", "]")
                if nxt < 0:
                    break
                pos = nxt
                continue
            if s[pos] == "?" and pos + 1 < n and s[pos + 1] == ".":
                pos += 2
            elif s[pos] == ".":
                pos += 1
            else:
                break
            pos = _skip_ws(s, pos)
            mm = IDENT_RE.match(s, pos)
            if not mm:
                break
            member = mm.group(0)
            pos = mm.end()
            p = _skip_ws(s, pos)
            call_lparen = -1
            if p < n and s[p] == "(":
                call_lparen = p
            elif p < n and s[p] == "<":
                call_lparen = _try_skip_generic_call(s, p)
            if call_lparen >= 0:
                methods.append(member)
                if member in MATERIALIZATION_METHODS:
                    break
                nxt = _skip_balanced(s, call_lparen, "(", ")")
                if nxt < 0:
                    break
                pos = nxt
            elif step_idx == 0:
                first_prop = member
            step_idx += 1
        if methods:
            ln = line_of(start)
            res[k].append([root, methods, ln])
            if first_prop:
                props_res[k].append([root, first_prop, methods, ln])
    return res, props_res


def extract_cs(text):
    s = strip_cs(text)
    starts = [0] + [m.end() for m in re.finditer(r"\n", s)]
    line_of = lambda off: bisect.bisect_right(starts, off)
    usings, global_usings = set(), set()
    for um in USING.finditer(s):
        usings.add(um.group(2))
        if um.group(1):
            global_usings.add(um.group(2))
    f = {"kind": "cs", "loc": len(text.splitlines()), "ns": "", "usings": sorted(usings),
         "globalUsings": sorted(global_usings), "types": [], "ctrlConventions": []}
    m = NS_DECL.search(s)
    if m:
        f["ns"] = m.group(1)
    spans = []
    for m in TYPE_DECL.finditer(s):
        prev = s[:m.start()].rstrip()[-1:]
        if prev in (":", ",", "(") or s[max(0, m.start() - 4):m.start()].strip() == "new":
            continue
        kind = m.group(1)
        name = m.group(2)
        i = m.end(); depth_p = 0
        hdr_start = i
        while i < len(s):
            ch = s[i]
            if ch == "(":
                depth_p += 1
            elif ch == ")":
                depth_p -= 1
            elif ch in "{;" and depth_p == 0:
                break
            i += 1
        header = s[hdr_start:i]
        end_off = i
        if i < len(s) and s[i] == "{":
            d, j = 0, i
            while j < len(s):
                if s[j] == "{":
                    d += 1
                elif s[j] == "}":
                    d -= 1
                    if d == 0:
                        break
                j += 1
            end_off = j
        primary = None
        pm = re.match(r"\s*(?:<[^>]*>)?\s*\(", header)
        if pm:
            o = header.find("(", pm.start()); d = 0; k = o
            while k < len(header):
                d += header[k] == "("; d -= header[k] == ")"
                if d == 0:
                    break
                k += 1
            primary = (header[o + 1:k], hdr_start + o + 1)
            header_wo = header[:o] + " " * (k - o + 1) + header[k + 1:]
        else:
            header_wo = header
        bases = []
        if ":" in header_wo:
            bl = header_wo.split(":", 1)[1]
            bl = re.split(r"\bwhere\b", bl)[0]
            bases = [re.sub(r"\s+", " ", b).strip() for b in split_params(bl) if b.strip()]
        is_abstract = False
        if kind in ("class", "record"):
            q = m.start()
            while q > 0:
                while q > 0 and s[q - 1].isspace():
                    q -= 1
                wm = re.search(r"([A-Za-z_]\w*)$", s[:q])
                if wm and wm.group(1) in TYPE_MODS:
                    if wm.group(1) == "abstract":
                        is_abstract = True
                    q = wm.start(1)
                    continue
                break
        spans.append({"name": name, "kind": kind, "start": m.start(), "end": end_off, "line": line_of(m.start()),
                      "endLine": line_of(end_off), "bases": bases, "primary": primary, "hdrLine": line_of(m.start()),
                      "isAbstract": is_abstract})
    for k, sp in enumerate(spans):
        outer = None; best = None
        for k2, o in enumerate(spans):
            if k2 != k and o["start"] < sp["start"] and o["end"] >= sp["end"]:
                if best is None or (o["end"] - o["start"]) < (spans[best]["end"] - spans[best]["start"]):
                    best = k2
        sp["outer"] = spans[best]["name"] if best is not None else None
        sp["outerIdx"] = best

    def owner(off):
        best = None
        for k, sp in enumerate(spans):
            if sp["start"] <= off <= sp["end"]:
                if best is None or (sp["end"] - sp["start"]) < (spans[best]["end"] - spans[best]["start"]):
                    best = k
        return best

    children = collections.defaultdict(list)
    for k, sp in enumerate(spans):
        if sp["outerIdx"] is not None:
            children[sp["outerIdx"]].append(sp)

    T = []
    for k, sp in enumerate(spans):
        own_lines = set(range(sp["line"], sp["endLine"] + 1))
        for ch in children.get(k, ()):
            own_lines.difference_update(range(ch["line"], ch["endLine"] + 1))
        T.append({"name": sp["name"], "kind": sp["kind"], "line": sp["line"], "typeLoc": len(own_lines),
                  "outer": sp["outer"], "bases": [{"expr": b, "line": sp["hdrLine"]} for b in sp["bases"]],
                  "ctor": [], "decls": [], "alias": [], "chains": [], "chainedCalls": [], "chainedDbSets": [], "dbSets": [], "views": [],
                  "redirects": [], "regs": [], "isController": False, "isAbstract": sp["isAbstract"],
                  "routeAliases": [], "actions": []})
    decl_name_starts = set()
    for k, sp in enumerate(spans):
        t = T[k]
        if sp["primary"]:
            t["ctor"].extend(parse_params(sp["primary"][0], sp["primary"][1], line_of, decl_name_starts))
        body = s[sp["start"]:sp["end"] + 1]
        for cm in re.finditer(r"(?<![\w.])" + re.escape(sp["name"]) + r"\s*\(([^)]*)\)\s*(?::\s*(?:base|this)\s*\([^)]*\)\s*)?(?=\{|=>)", body):
            if owner(sp["start"] + cm.start()) == k:
                t["ctor"].extend(parse_params(cm.group(1), sp["start"] + cm.start(1), line_of, decl_name_starts))
        t["isController"] = sp["name"].endswith("Controller") or any(re.search(r"\b(Controller|ControllerBase|PageModel)\b", b) for b in sp["bases"])
    for dm in DECL_PAIR.finditer(s):
        first = re.match(r"[A-Za-z_]\w*", dm.group(1)).group(0)
        if first in KEYWORDS and first not in DECL_ALLOWED_KEYWORDS:
            continue
        decl_name_starts.add(dm.start(2))
        k = owner(dm.start())
        if k is None or first in DECL_TYPE_SKIP:
            continue
        T[k]["decls"].append([re.sub(r"\s+", " ", dm.group(1)), dm.group(2), line_of(dm.start())])
    for tm in re.finditer(r"\)\s*(?:\[\s*\])?\s*\??\s+(_?[A-Za-z]\w*)\s*(?=[=;,){]|=>)", s):
        if owner(tm.start()) is None:
            continue
        p = tm.start()
        depth, has_comma, i = 0, False, p
        while i >= 0:
            ch = s[i]
            if ch == ")":
                depth += 1
            elif ch == "(":
                depth -= 1
                if depth == 0:
                    break
            elif ch == "," and depth == 1:
                has_comma = True
            i -= 1
        if has_comma and depth == 0:
            decl_name_starts.add(tm.start(1))
    for nm in re.finditer(r"(?<=[(,])\s*([A-Za-z_]\w*)\s*:(?!:)", s):
        if owner(nm.start(1)) is not None:
            decl_name_starts.add(nm.start(1))
    METHOD_DECL_PRE_SKIP = {"new", "return", "throw", "await", "yield", "case", "in", "is", "as", "ref", "out", "else"}
    for mm in re.finditer(r"\b([A-Za-z_]\w*)\s*(?:<[^;{}()<>]+>)?\s*\([^;{}()]*(?:\([^()]*\)[^;{}()]*)*\)\s*(?:where\b[^{;=]*)?(?:=>|\{)", s):
        mname = mm.group(1)
        if mname in NOT_METHOD or owner(mm.start(1)) is None:
            continue
        pre_txt = s[max(0, mm.start(1) - 40):mm.start(1)]
        if re.search(r"[\w>\])?]\s+$", pre_txt):
            prev_word = re.search(r"([A-Za-z_]\w*)\s+$", pre_txt)
            if prev_word and prev_word.group(1) in METHOD_DECL_PRE_SKIP:
                continue
            decl_name_starts.add(mm.start(1))
    for im in re.finditer(r"(?<=[{,])\s*([A-Za-z_]\w*)\s*=(?![=>])", s):
        if owner(im.start(1)) is not None:
            decl_name_starts.add(im.start(1))
    for am in re.finditer(r"(?<![\w.])(?:this\s*\.\s*)?(_?\w+)\s*=\s*(\w+)\s*(?:;|\?\?)", s):
        k = owner(am.start())
        if k is not None:
            T[k]["alias"].append([am.group(1), am.group(2)])
    for sm in re.finditer(r"DbSet\s*<\s*([A-Za-z_]\w*)\s*>\s+([A-Za-z_]\w*)", s):
        k = owner(sm.start())
        if k is not None:
            T[k]["dbSets"].append([sm.group(1), sm.group(2), line_of(sm.start())])
    for cm in CHAIN.finditer(s):
        if cm.start() in decl_name_starts:
            continue
        raw = cm.group(1)
        segs = [x for x in re.split(r"\s*\??\s*\.\s*", raw) if x]
        if segs and segs[0] == "this":
            segs = segs[1:]
        if not segs or segs[0] in KEYWORDS:
            continue
        k = owner(cm.start())
        if k is None:
            continue
        pre = s[max(0, cm.start() - 12):cm.start()]
        isnew = bool(re.search(r"\bnew\s*$", pre))
        T[k]["chains"].append([segs, line_of(cm.start()), isnew])
    chained_by_type, chained_props_by_type = _scan_chained_calls(s, owner, line_of)
    for k, calls in chained_by_type.items():
        T[k]["chainedCalls"].extend(calls)
    for k, cprops in chained_props_by_type.items():
        T[k]["chainedDbSets"].extend(cprops)
    # 方法清單與 View()/Redirect 與 Route 別名
    MODS = {"public", "private", "protected", "internal", "sealed", "abstract", "partial", "static"}
    for k, sp in enumerate(spans):
        t = T[k]
        if not t["isController"]:
            continue
        j = sp["start"]
        while j > 0:
            while j > 0 and s[j - 1].isspace():
                j -= 1
            if j > 0 and s[j - 1] == "]":
                d, q = 0, j - 1
                while q >= 0:
                    if s[q] == "]":
                        d += 1
                    elif s[q] == "[":
                        d -= 1
                        if d == 0:
                            break
                    q -= 1
                if d == 0:
                    j = q
                    continue
            wm = re.search(r"([A-Za-z_]\w*)$", s[:j])
            if wm and wm.group(1) in MODS:
                j = wm.start(1)
                continue
            break
        for rtm in re.finditer(r'\[\s*Route\s*\(\s*"([^"]+)"', text[j:sp["start"]]):
            if s[j + rtm.start()] != "[":
                continue
            rsegs = [x.strip() for x in rtm.group(1).split("/") if x.strip()]
            for idx, rseg in enumerate(rsegs):
                if rseg.lower() == "[action]" and idx > 0:
                    cand = rsegs[idx - 1]
                    if cand and not cand.startswith(("{", "[")) and cand not in t["routeAliases"]:
                        t["routeAliases"].append(cand)
        methods = [(mm.start(), mm.group(1)) for mm in METHOD_RE.finditer(s, sp["start"], sp["end"] + 1)
                   if mm.group(1) not in NOT_METHOD and mm.group(1) != sp["name"] and owner(mm.start()) == k]
        t["actions"] = sorted({nm for _, nm in methods})
        offs = [o for o, _ in methods]
        for vm in re.finditer(r"\b(View|PartialView)\s*\(", s[sp["start"]:sp["end"] + 1]):
            off = sp["start"] + vm.start()
            if owner(off) != k:
                continue
            lit = re.match(r"\s*\(\s*\"([^\"]+)\"", text[off + len(vm.group(1)):off + len(vm.group(1)) + 200])
            lit2 = re.match(r"\(\s*\"([^\"]+)\"", text[off + len(vm.group(1)):off + len(vm.group(1)) + 200])
            name = (lit2 or lit).group(1) if (lit2 or lit) else None
            idx = bisect.bisect_right(offs, off) - 1
            t["views"].append([name, methods[idx][1] if idx >= 0 else None, line_of(off), vm.group(1) == "PartialView"])
        for rm in re.finditer(r"Redirect(?:ToAction|ToActionPermanent)\s*\(\s*(?:\"([^\"]*)\"|nameof\(\s*(\w+)\s*\))(?:\s*,\s*\"([^\"]+)\")?", text):
            if owner(rm.start()) == k and s[rm.start():rm.start() + 8] == "Redirect":
                t["redirects"].append([rm.group(1) or rm.group(2), rm.group(3), line_of(rm.start())])
        for rm in re.finditer(r"Url\.Action\s*\(\s*\"([^\"]*)\"\s*,\s*\"([^\"]+)\"", text):
            if owner(rm.start()) == k and s[rm.start():rm.start() + 3] == "Url":
                t["redirects"].append([rm.group(1), rm.group(2), line_of(rm.start())])
    for rm in REG_RE.finditer(s):
        k = owner(rm.start())
        if k is not None:
            T[k]["regs"].append([rm.group(1), line_of(rm.start())])
    # 頂層語句（Program.cs 沒有型別宣告）
    if not T and re.search(r"\bWebApplication\b|\bCreateBuilder\b|\bservices\.Add", s):
        n = len(s)
        prog_calls, prog_props = _scan_chained_calls(s, lambda _: 0, line_of)
        t = {"name": "Program", "kind": "class", "line": 1, "typeLoc": f["loc"], "outer": None, "bases": [], "ctor": [],
             "decls": [], "alias": [], "chains": [], "chainedCalls": prog_calls.get(0, []), "chainedDbSets": prog_props.get(0, []),
             "dbSets": [], "views": [], "redirects": [], "regs": [], "isController": False, "isAbstract": False}
        for dm in DECL_PAIR.finditer(s):
            first = re.match(r"[A-Za-z_]\w*", dm.group(1)).group(0)
            if first in KEYWORDS and first not in DECL_ALLOWED_KEYWORDS:
                continue
            decl_name_starts.add(dm.start(2))
            if first in DECL_TYPE_SKIP:
                continue
            t["decls"].append([re.sub(r"\s+", " ", dm.group(1)), dm.group(2), line_of(dm.start())])
        for cm in CHAIN.finditer(s):
            if cm.start() in decl_name_starts:
                continue
            segs = [x for x in re.split(r"\s*\??\s*\.\s*", cm.group(1)) if x]
            if segs and segs[0] not in KEYWORDS:
                t["chains"].append([segs, line_of(cm.start()), bool(re.search(r"\bnew\s*$", s[max(0, cm.start() - 12):cm.start()]))])
        for rm in REG_RE.finditer(s):
            t["regs"].append([rm.group(1), line_of(rm.start())])
        T.append(t)
    risks = []
    for m in re.finditer(r"\b(?:Activator\s*\.\s*CreateInstance|Type\s*\.\s*GetType|Assembly\s*\.\s*(?:Load|LoadFrom|LoadFile)|\.\s*(?:GetMethods?|GetTypes|MakeGenericType|InvokeMember)\s*\()", s):
        risks.append(["reflection", line_of(m.start())])
    for m in re.finditer(r"\.\s*(?:GetProperty|GetProperties|GetField|GetFields)\s*\(", s):
        risks.append(["reflection-property", line_of(m.start())])
    for m in re.finditer(r"\bdynamic\b", s):
        risks.append(["dynamic", line_of(m.start())])
    f["risks"] = sorted({(k, ln) for k, ln in risks})  # 同一行多個命中只算一次
    f["risks"] = [list(x) for x in f["risks"]]
    ext = []
    for m in re.finditer(r"\bstatic\s+[\w<>\[\],.? ]+?\s+(\w+)\s*(?:<[^>()]*>)?\s*\(\s*this\s+", s):
        k = owner(m.start())
        ext.append([T[k]["name"] if k is not None else "?", m.group(1), line_of(m.start())])
    if "ControllerName" in s:
        for cm in re.finditer(r'\bControllerName\s*=\s*"([A-Za-z_]\w*)"', text):
            if s[cm.start():cm.start() + 14] != "ControllerName":
                continue
            k = owner(cm.start())
            scope = s[spans[k]["start"]:spans[k]["end"] + 1] if k is not None else s
            for tm in re.finditer(r"\btypeof\s*\(\s*([A-Za-z_]\w*Controller)\s*\)", scope):
                f["ctrlConventions"].append([cm.group(1), tm.group(1)])
    f["extDecl"] = ext
    f["types"] = T
    return f


def extract_razor(text):
    f = {"kind": "razor", "loc": len(text.splitlines()), "usings": [], "models": [], "injects": [], "routes": [], "dynRoutes": [],
         "partials": [], "scripts": [], "layout": None, "components": []}
    razor_usings = set()
    for i, line in enumerate(text.splitlines(), 1):
        m = re.match(r"\s*@using\s+(?:static\s+)?(?:[A-Za-z_]\w*\s*=\s*)?([\w.]+)\s*;?\s*$", line)
        if m:
            razor_usings.add(m.group(1))
        m = re.match(r"\s*@model\s+(.+?)\s*$", line)
        if m:
            f["models"].append([m.group(1), i])
        m = re.match(r"\s*@inject\s+(.+?)\s+\w+\s*$", line)
        if m:
            f["injects"].append([m.group(1), i])
        for m in re.finditer(r'asp-controller="([^"]*)"', line):
            ctrl = m.group(1)
            ts = line.rfind("<", 0, m.start())
            te = line.find(">", m.end())
            tag = line[ts if ts >= 0 else 0:te if te >= 0 else len(line)]
            am = re.search(r'asp-action="([^"]*)"', tag)
            action = am.group(1) if am else None
            (f["dynRoutes"] if ctrl.startswith("@") or not ctrl else f["routes"]).append([ctrl, i, action])
        for m in re.finditer(r'Url\.Action\(\s*(?:"([^"]*)"|nameof\(\s*(\w+)\s*\))\s*,\s*"([^"]+)"', line):
            f["routes"].append([m.group(3), i, m.group(1) or m.group(2)])
        for m in re.finditer(r'Html\.(?:Render)?Partial(?:Async)?\(\s*"([^"]+)"', line):
            f["partials"].append([m.group(1), i])
        for m in re.finditer(r'<partial\s+name="([^"]+)"', line):
            f["partials"].append([m.group(1), i])
        for m in re.finditer(r'<script[^>]+src="~?/?([^"?]+\.js)', line):
            if not m.group(1).startswith(("http", "//")):
                f["scripts"].append([m.group(1), i])
        m = re.search(r'Layout\s*=\s*"([^"]+)"', line)
        if m:
            f["layout"] = [m.group(1), i]
        for m in re.finditer(r'Component\.InvokeAsync\(\s*"(\w+)"', line):
            f["components"].append([m.group(1), i])
    f["usings"] = sorted(razor_usings)
    return f


def extract_csproj(text):
    pkgs = set()
    try:
        root = ET.fromstring(text.lstrip("\ufeff"))
        for elem in root.iter():
            if elem.tag.rsplit("}", 1)[-1] == "PackageReference":
                inc = (elem.attrib.get("Include") or "").strip()
                if not inc:
                    continue
                ver = (elem.attrib.get("Version") or "").strip()
                if not ver:
                    for ch in elem:
                        if ch.tag.rsplit("}", 1)[-1] == "Version":
                            ver = (ch.text or "").strip()
                            if ver:
                                break
                pkgs.add((inc, ver))
    except ET.ParseError:
        pass
    return {"kind": "csproj", "loc": len(text.splitlines()), "packages": [list(x) for x in sorted(pkgs)]}


def extract_props(text):
    pv = {}
    try:
        root = ET.fromstring(text.lstrip("\ufeff"))
        for elem in root.iter():
            if elem.tag.rsplit("}", 1)[-1] == "PackageVersion":
                inc = (elem.attrib.get("Include") or "").strip()
                if not inc:
                    continue
                ver = (elem.attrib.get("Version") or "").strip()
                if not ver:
                    for ch in elem:
                        if ch.tag.rsplit("}", 1)[-1] == "Version":
                            ver = (ch.text or "").strip()
                            if ver:
                                break
                pv[inc] = ver
    except ET.ParseError:
        pass
    return {"kind": "props", "loc": len(text.splitlines()), "packageVersions": dict(sorted(pv.items()))}


def extract_file(path, text):
    if path.endswith(".cs"):
        return extract_cs(text)
    if path.endswith(".cshtml"):
        return extract_razor(text)
    if path.lower().endswith(".csproj"):
        return extract_csproj(text)
    if os.path.basename(path).lower() == "directory.packages.props":
        return extract_props(text)
    ajax = []
    for i, line in enumerate(text.splitlines(), 1):
        for m in re.finditer(r"""(?:fetch|\$\.(?:ajax|get|post|getJSON)|axios\.\w+)\s*\(\s*['"`]/?([A-Za-z][\w-]*)/|url\s*:\s*['"`]/?([A-Za-z][\w-]*)/""", line):
            ajax.append([m.group(1) or m.group(2), i])
    return {"kind": "js", "loc": len(text.splitlines()), "ajax": ajax}


# ───────────────────────── 設定與檔案探索 ─────────────────────────
DEFAULT_CFG = {
    "project": "", "include": ["**/*.cs", "**/*.cshtml", "**/wwwroot/js/**/*.js", "**/*.csproj", "**/Directory.Packages.props"],
    "exclude": ["**/bin/**", "**/obj/**", "**/node_modules/**", "**/wwwroot/lib/**", "**/*.Tests/**", "**/*.Test/**",
                "**/Migrations/**", "**/*.Designer.cs", "**/.git/**"],
    "modules": [], "rules": [], "kinds": [], "tags": {},
    "layers": {"base": ["Shared"], "data": ["Data"], "composition": ["Infrastructure"]},
    "dbContextOwners": {}, "ambiguousMemberNames": [], "controllerAliases": {}, "externalNamespaceMap": {}, "pairInterfaces": True, "ignoreTypeNames": [],
    "customRules": [], "baselineRef": "",
    "outputDir": DEFAULT_OUT, "assignmentsFile": ""}


def load_cfg(repo, path):
    cfg = json.loads(json.dumps(DEFAULT_CFG))
    p = path or os.path.join(repo, "module-map.config.json")
    if os.path.exists(p):
        user = json.load(open(p, encoding="utf-8-sig"))
        for k, v in user.items():
            if k.startswith("_"):
                continue
            cfg[k] = {**cfg[k], **v} if isinstance(v, dict) and isinstance(cfg.get(k), dict) else v
        cfg["_path"] = p
    errs = rmod.validate_custom_rules(cfg)
    if errs:
        for err in errs:
            print(f"設定檔錯誤（customRules）：{err}", file=sys.stderr)
        sys.exit(1)
    cfg["_hash"] = sha(json.dumps({k: v for k, v in cfg.items() if not k.startswith("_")}, sort_keys=True).encode())
    if not cfg["assignmentsFile"]:
        cfg["assignmentsFile"] = os.path.join(cfg["outputDir"], "module-assignments.json").replace("\\", "/")
    return cfg


def discover(repo, cfg):
    out = run_git(repo, "ls-files", "-c", "-o", "--exclude-standard")
    if out is not None:
        files = [x.strip() for x in out.splitlines() if x.strip()]
    else:
        files = []
        for root, dirs, fs in os.walk(repo):
            dirs[:] = [d for d in dirs if d not in (".git", "bin", "obj", "node_modules")]
            for fn in fs:
                files.append(os.path.relpath(os.path.join(root, fn), repo).replace(os.sep, "/"))
    inc = [glob_re(x) for x in list(cfg["include"]) + list(AUTO_INCLUDE)]; exc = [glob_re(x) for x in cfg["exclude"]]
    outdir = cfg["outputDir"].replace("\\", "/").rstrip("/") + "/"
    res = [f for f in files if any(r.match(f) for r in inc) and not any(r.match(f) for r in exc)
           and not f.startswith(outdir) and os.path.isfile(os.path.join(repo, f))]
    return sorted(set(res))


def collect_external_dependencies(files, fmod, cfg):
    """彙總非測試 .csproj 的 NuGet 套件（含 CPM Directory.Packages.props），並回傳 (externalDependencies, pkg_usages)。"""
    def ancestor_dirs(path):
        d = os.path.dirname(path.replace("\\", "/"))
        res = []
        while True:
            res.append(d)
            if not d:
                break
            parent = os.path.dirname(d)
            if parent == d:
                break
            d = parent
        return res

    props_by_dir = {}
    fallback_versions = {}
    for p in sorted(files):
        f = files[p]
        if f.get("kind") != "props":
            continue
        pv = f.get("packageVersions") or {}
        d = os.path.dirname(p.replace("\\", "/"))
        props_by_dir.setdefault(d, {}).update(pv)
        for k, v in sorted(pv.items()):
            if v and k not in fallback_versions:
                fallback_versions[k] = v

    def resolve_cpm_version(csproj_path, pkg_name):
        for anc in ancestor_dirs(csproj_path):
            pv = props_by_dir.get(anc)
            if pv and pv.get(pkg_name):
                return pv[pkg_name]
        return fallback_versions.get(pkg_name, "")

    pkg_map = {}
    for p in sorted(files):
        f = files[p]
        if f.get("kind") != "csproj":
            continue
        for inc, ver in f.get("packages") or []:
            if not inc:
                continue
            v = ver or resolve_cpm_version(p, inc)
            entry = pkg_map.get(inc)
            if entry is None:
                pkg_map[inc] = {"version": v, "projects": {p}}
            else:
                entry["projects"].add(p)
                if not entry["version"] and v:
                    entry["version"] = v

    ns_map = cfg.get("externalNamespaceMap") or {}
    code_files = [(p, f) for p, f in sorted(files.items()) if f.get("kind") in ("cs", "razor")]

    def matches_any(u, prefixes):
        for pref in prefixes:
            if u == pref or u.startswith(pref + "."):
                return True
        return False

    packages = []
    pkg_usages = []
    by_module_sets = collections.defaultdict(set)
    for name in sorted(pkg_map):
        info = pkg_map[name]
        raw_prefixes = ns_map.get(name)
        if isinstance(raw_prefixes, str):
            prefixes = [raw_prefixes] if raw_prefixes else [name]
        elif raw_prefixes:
            prefixes = list(raw_prefixes)
        else:
            prefixes = [name]

        matched_files = set()
        matched_modules = set()
        is_global = False
        for p, f in code_files:
            file_uses = any(matches_any(u, prefixes) for u in f.get("usings") or ())
            file_global = any(matches_any(u, prefixes) for u in f.get("globalUsings") or ())
            if file_uses or file_global:
                matched_files.add(p)
                mod = fmod[p][0] if p in fmod else "Unassigned"
                if p in fmod:
                    matched_modules.add(mod)
                pkg_usages.append({
                    "package": name,
                    "path": p,
                    "module": mod,
                    "global": file_global,
                })
            if file_global:
                is_global = True

        mods_sorted = sorted(matched_modules)
        for m in mods_sorted:
            by_module_sets[m].add(name)
        packages.append({
            "name": name,
            "version": info["version"],
            "projects": sorted(info["projects"]),
            "modules": mods_sorted,
            "fileCount": len(matched_files),
            "global": is_global,
        })

    by_module = {m: sorted(pkgs) for m, pkgs in sorted(by_module_sets.items())}
    return {"packages": packages, "byModule": by_module}, pkg_usages


def compute_external_dependencies(files, fmod, cfg):
    """彙總非測試 .csproj 的 NuGet 套件（向下相容包裝）。"""
    ext_deps, _ = collect_external_dependencies(files, fmod, cfg)
    return ext_deps


# ───────────────────────── 連結（名稱解析 → 節點/邊 → 分析） ─────────────────────────
def link(files, cfg, assignments):
    """files: {path: facts}。回傳 (graph, unresolved, decisions)"""
    unresolved = []
    recs, by_name, by_full = [], collections.defaultdict(list), {}
    namespaces, ns_parts, ns_roots = set(), set(), set()
    for path in sorted(files):
        f = files[path]
        if f["kind"] != "cs":
            continue
        ns = f.get("ns", "")
        if ns:
            parts = ns.split(".")
            ns_roots.add(parts[0]); ns_parts.update(parts)
            for i in range(1, len(parts) + 1):
                namespaces.add(".".join(parts[:i]))
        for t in f["types"]:
            full = ".".join(x for x in (ns, t["outer"], t["name"]) if x)
            rid = "csharp:" + full
            dup = full in by_full
            if dup:
                rid += "@" + os.path.basename(path)
            rec = {"id": rid, "name": t["name"], "path": path, "ns": ns, "t": t, "full": full, "iface": t["kind"] == "interface",
                   "decl": t["kind"], "usings": f.get("usings", []), "db": False, "dbset": {}, "var": {}}
            recs.append(rec)
            if not dup:
                by_full[full] = rec
                if t["name"] not in cfg["ignoreTypeNames"]:
                    by_name[t["name"]].append(rec)
    views = {p: f for p, f in files.items() if f["kind"] == "razor"}
    jss = {p: f for p, f in files.items() if f["kind"] == "js"}
    file_types = collections.defaultdict(list)
    for r in recs:
        file_types[r["path"]].append(r)

    # DbContext 判定（含繼承鏈）
    def base_names(r):
        return [re.findall(r"[A-Za-z_]\w*", b["expr"].split("<")[0])[-1:] for b in r["t"]["bases"]]
    changed = True
    for r in recs:
        r["db"] = any(n and n[0].endswith("DbContext") for n in base_names(r))
    while changed:
        changed = False
        for r in recs:
            if not r["db"] and any(n and any(x["db"] for x in by_name.get(n[0], [])) for n in base_names(r)):
                r["db"] = True; changed = True

    def resolve(name, frm):
        c = by_name.get(name)
        if not c:
            return None
        if len(c) == 1:
            return c[0]
        for x in c:
            if x["ns"] == frm["ns"]:
                return x
        for x in c:
            if x["ns"] in frm["usings"]:
                return x
        unresolved.append({"kind": "ambiguous-type", "name": name, "from": frm["path"], "candidates": sorted(x["path"] for x in c)[:5]})
        return None

    def known_in(expr, frm, first_only=False):
        res = []
        for tok in re.findall(r"[A-Za-z_]\w*", expr):
            if tok in KEYWORDS:
                continue
            r = resolve(tok, frm)
            if r and r is not frm and r not in res:
                res.append(r)
                if first_only:
                    break
        return res

    for r in recs:
        if r["db"]:
            for ent, prop, line in r["t"]["dbSets"]:
                e = resolve(ent, r)
                if e:
                    r["dbset"][prop] = e
    amb = set(cfg["ambiguousMemberNames"]) | CONTROLLER_AMBIGUOUS
    for r in recs:
        t, vm = r["t"], {}
        for typ, name, _ in t["decls"]:
            x = known_in(typ, r, True)
            if x:
                vm[name] = x[0]
        params = {n: ty for ty, n, _ in t["ctor"]}
        for lhs, rhs in t["alias"]:
            if rhs in params:
                x = known_in(params[rhs], r, True)
                if x:
                    vm[lhs] = x[0]
        for ty, n, _ in t["ctor"]:
            x = known_in(ty, r, True)
            vm[n] = x[0] if x else None
        r["var"] = vm

    acc = collections.defaultdict(set)      # (src,tgt,path,line) -> types
    same_file = collections.defaultdict(set)
    same_file_bases = collections.defaultdict(set)
    db_access = []

    def add(src, tgt, typ, line, path=None):
        if tgt is None or src["id"] == tgt["id"]:
            return
        if src["path"] == tgt["path"]:
            same_file[src["id"]].add(tgt["id"])
            if typ == "繼承":
                same_file_bases[src["id"]].add(tgt["id"])
            return
        acc[(src["id"], tgt["id"], (path or src["path"]), line)].add(typ)

    for r in recs:
        t = r["t"]
        for b in t["bases"]:
            for x in known_in(b["expr"], r, True):
                add(r, x, "繼承", b["line"])
        for ty, n, line in t["ctor"]:
            for x in known_in(ty, r):
                add(r, x, "DI注入", line)
        for args, line in t["regs"]:
            for x in known_in(args, r):
                add(r, x, "DI注入", line)
        for ent, prop, line in t["dbSets"]:
            if r["db"]:
                add(r, resolve(ent, r), "資料庫映射", line)
        for segs, line, isnew in t["chains"]:
            first = segs[0]
            if first in r["var"]:
                tg = r["var"][first]
                if tg is None:
                    if not isnew:
                        continue
                else:
                    if len(segs) < 2:
                        continue
                    if tg["db"] and len(segs) >= 3 and segs[1] in tg["dbset"]:
                        ent = tg["dbset"][segs[1]]
                        add(r, ent, "資料庫存取", line)
                        db_access.append((r, tg, ent, segs[1], segs[2], line))
                    else:
                        add(r, tg, "呼叫", line)
                    continue
            start = None
            if len(segs) > 1 and first in ns_parts and segs[1] in by_name:
                start = 1
            else:
                for i, seg in enumerate(segs):
                    if seg in by_name and (i == 0 or ".".join(segs[:i]) in namespaces):
                        start = i; break
                    if i == 0 and seg not in ns_roots:
                        break
            if start is None:
                continue
            tg = resolve(segs[start], r)
            if tg is None or tg is r:
                continue
            if len(segs) > start + 1:
                if start == 0 and first in amb and t["isController"]:
                    continue
                add(r, tg, "型別引用" if tg["decl"] == "enum" else "呼叫", line)
            else:
                add(r, tg, "型別引用", line)

    # 控制器 → View / 路由
    view_paths = sorted(views)
    ctrl_by_name = {}
    for r in recs:
        if r["name"].endswith("Controller"):
            ctrl_by_name.setdefault(r["name"][:-10], r)
    ctrl_aliases = collections.defaultdict(list)
    aliases_of = collections.defaultdict(list)

    def reg_alias(alias, r):
        if alias and r["name"][:-10] != alias:
            if r not in ctrl_aliases[alias]:
                ctrl_aliases[alias].append(r)
            if alias not in aliases_of[r["id"]]:
                aliases_of[r["id"]].append(alias)

    for r in recs:
        if r["name"].endswith("Controller"):
            for alias in r["t"].get("routeAliases", []):
                reg_alias(alias, r)
    for f in files.values():
        for alias, cls in f.get("ctrlConventions", []):
            cn = cls[:-10] if cls.endswith("Controller") else cls
            if cn in ctrl_by_name:
                reg_alias(alias, ctrl_by_name[cn])
    for alias, ctrls in cfg.get("controllerAliases", {}).items():
        for cls in ctrls:
            cn = cls[:-10] if cls.endswith("Controller") else cls
            if cn in ctrl_by_name:
                reg_alias(alias, ctrl_by_name[cn])

    def find_view(r, name):
        cn = r["name"][:-10]
        folders = [cn] + aliases_of.get(r["id"], []) + ["Shared"]
        for fld in folders:
            cand = f"/Views/{fld}/{name}.cshtml"
            for p in view_paths:
                if ("/" + p).endswith(cand):
                    return p
        return None

    def resolve_route_targets(ctrl_name, action=None):
        if ctrl_name in ctrl_by_name:
            return [ctrl_by_name[ctrl_name]]
        cands = ctrl_aliases.get(ctrl_name)
        if not cands:
            return []
        if action and not action.startswith("@"):
            matched = [c for c in cands if action in c["t"].get("actions", ())]
            if matched:
                return matched
        return cands

    vnodes = {p: {"id": "view:" + p, "path": p} for p in view_paths}
    for r in recs:
        t = r["t"]
        if not r["name"].endswith("Controller"):
            continue
        cn = r["name"][:-10]
        for name, action, line, partial in t["views"]:
            vname = name or action
            vp = find_view(r, vname) if vname else None
            if vp:
                acc[(r["id"], "view:" + vp, r["path"], line)].add("View渲染")
            else:
                unresolved.append({"kind": "view-not-found", "evidence": f"{r['path']}:{line}", "reason": f"找不到 Views/{cn}/{vname}.cshtml 或 Views/Shared/"})
        for action, ctrl, line in t["redirects"]:
            if ctrl:
                for tg in resolve_route_targets(ctrl, action):
                    if tg is not r:
                        add(r, tg, "路由", line)
    for p, f in sorted(views.items()):
        src = {"id": "view:" + p, "path": p, "ns": "", "usings": []}
        for expr, line in f["models"]:
            for x in known_in(expr, src):
                acc[(src["id"], x["id"], p, line)].add("View模型")
        for expr, line in f["injects"]:
            for x in known_in(expr, src):
                acc[(src["id"], x["id"], p, line)].add("DI注入")
        for item in f["routes"]:
            name, line = item[0], item[1]
            action = item[2] if len(item) > 2 else None
            targets = resolve_route_targets(name, action)
            if targets:
                for c in targets:
                    acc[(src["id"], c["id"], p, line)].add("路由")
            else:
                unresolved.append({"kind": "route-target-not-found", "evidence": f"{p}:{line}", "reason": f"找不到控制器 {name}Controller"})
        for item in f["dynRoutes"]:
            name, line = item[0], item[1]
            unresolved.append({"kind": "dynamic-route", "evidence": f"{p}:{line}", "reason": "asp-controller 為動態值，無法靜態解析"})
        for name, line in f["partials"]:
            base = os.path.dirname(p)
            cands = [q for q in view_paths if os.path.basename(q) in (name + ".cshtml", "_" + name + ".cshtml") or q.endswith("/" + name + ".cshtml")]
            cands.sort(key=lambda q: (os.path.dirname(q) != base, "/Shared/" not in q, q))
            if cands:
                acc[(src["id"], "view:" + cands[0], p, line)].add("View渲染")
        if f["layout"]:
            name, line = f["layout"]
            c = [q for q in view_paths if os.path.basename(q) == name + ".cshtml"]
            if c:
                acc[(src["id"], "view:" + sorted(c, key=lambda q: "/Shared/" not in q)[0], p, line)].add("View渲染")
        for name, line in f["scripts"]:
            c = [q for q in jss if q.endswith("/" + name.lstrip("/")) or q.endswith("wwwroot/" + name.lstrip("/"))]
            if c:
                acc[(src["id"], "js:" + c[0], p, line)].add("Script引用")
        for name, line in f["components"]:
            c = by_name.get(name + "ViewComponent")
            if c:
                acc[(src["id"], c[0]["id"], p, line)].add("呼叫")

    # ── 模組歸屬（檔案為單位） ──
    amap = {}
    for a in assignments:
        amap[a["path"]] = a
    rule_res = [(glob_re(x["pattern"]), x["module"]) for x in cfg["rules"]]
    all_paths = sorted(p for p, f in files.items() if f.get("kind") not in ("csproj", "props"))
    fmod = {}
    for p in all_paths:
        a = amap.get(p) or next((v for k, v in amap.items() if p.endswith(k) or k.endswith(p)), None)
        if a:
            fmod[p] = (a["module"], "assignments", a.get("status", "confirmed"))
            continue
        for rx, m in rule_res:
            if rx.match(p):
                fmod[p] = (m, "rule", "confirmed"); break
    if cfg.get("pairInterfaces", True):
        for p in all_paths:
            if p in fmod or files[p]["kind"] != "cs":
                continue
            names = [x["name"] for x in file_types.get(p, [])]
            for nm in names:
                if re.match(r"^I[A-Z]", nm):
                    impl = [x for x in by_name.get(nm[1:], []) if x["path"] in fmod and x["path"] != p]
                    if impl:
                        fmod[p] = (fmod[impl[0]["path"]][0], "pair", "confirmed"); break
    node_path = {}
    for r in recs:
        node_path[r["id"]] = r["path"]
    for p in view_paths:
        node_path["view:" + p] = p
    for p in jss:
        node_path["js:" + p] = p
    # 初步邊（以唯一證據行去重）
    edges_raw = collections.defaultdict(lambda: {"lines": collections.defaultdict(set)})
    for (s, tg, path, line), types in sorted(acc.items()):
        prim = next((x for x in PRIORITY if x in types), sorted(types)[0])
        d = edges_raw[(s, tg, prim)]
        d["lines"][f"{path}:{line}"] = types - {prim}
    # 推論未歸屬檔案
    unassigned = [p for p in all_paths if p not in fmod]
    score = collections.defaultdict(collections.Counter)
    for (s, tg, prim), d in edges_raw.items():
        sp, tp = node_path.get(s), node_path.get(tg)
        for a, b in ((sp, tp), (tp, sp)):
            if a in unassigned and b in fmod:
                score[a][fmod[b][0]] += len(d["lines"])
    inferred = {}
    for p in unassigned:
        top = score[p].most_common(2)
        if top and (len(top) == 1 or top[0][1] > top[1][1]):
            m = top[0][0]
        else:
            m = "Unassigned"   # 無證據或平手：不替使用者亂猜
        fmod[p] = (m, "inferred", "pending-review"); inferred[p] = dict(score[p].most_common(4))

    # ── 節點 ──
    nodes = []
    def tags_for(p):
        return sorted(k for k, pats in cfg["tags"].items() if any(glob_re(x).match(p) for x in pats))
    def kind_of(r):
        p = r["path"]
        for k in cfg["kinds"]:
            if glob_re(k["pattern"]).match(p):
                return k["kind"]
        if r["name"].endswith("Controller") and r["t"]["isController"]:
            return "Controller"
        if r["db"] or "/Data/" in "/" + p:
            return "Data"
        if r["name"] in ("Program", "Startup") or re.search(r"/(Extensions|Conventions)/", "/" + p):
            return "Infrastructure"
        if "/Services/" in "/" + p:
            return "Service"
        return "Model" if ("/Models/" in "/" + p or "/Controllers/" in "/" + p) else "Other"
    uniq_files = {}
    for r in recs:
        m, by, st = fmod[r["path"]]
        t = r["t"]
        n = {"id": r["id"], "name": r["name"], "level": "L2", "kind": kind_of(r), "module": m, "path": r["path"],
             "fileCount": 1, "loc": files[r["path"]]["loc"], "typeLoc": t["typeLoc"], "sharedFile": len(file_types[r["path"]]) > 1,
             "isInterface": r["iface"], "isAbstract": bool(t.get("isAbstract", False)), "declKind": r["decl"],
             "assignedBy": by, "assignmentStatus": st, "tags": tags_for(r["path"])}
        if r["db"]:
            n["isDbContext"] = True
        if t["outer"]:
            n["outerType"] = t["outer"]
        nodes.append(n)
        uniq_files[r["path"]] = (m, files[r["path"]]["loc"])
    for p in view_paths:
        m, by, st = fmod[p]
        nodes.append({"id": "view:" + p, "name": os.path.basename(p)[:-7], "level": "L2", "kind": "View", "module": m, "path": p,
                      "fileCount": 1, "loc": files[p]["loc"], "typeLoc": files[p]["loc"], "sharedFile": False, "isInterface": False,
                      "assignedBy": by, "assignmentStatus": st, "tags": tags_for(p),
                      "conventionalLoad": os.path.basename(p) in ("_ViewStart.cshtml", "_ViewImports.cshtml")})
        uniq_files[p] = (m, files[p]["loc"])
    for p in sorted(jss):
        m, by, st = fmod[p]
        nodes.append({"id": "js:" + p, "name": os.path.basename(p)[:-3], "level": "L2", "kind": "JavaScript", "module": m, "path": p,
                      "fileCount": 1, "loc": files[p]["loc"], "typeLoc": files[p]["loc"], "sharedFile": False, "isInterface": False,
                      "assignedBy": by, "assignmentStatus": st, "tags": tags_for(p)})
        uniq_files[p] = (m, files[p]["loc"])
    nodes.sort(key=lambda n: (n["module"], n["path"], n["id"]))
    byid = {n["id"]: n for n in nodes}

    # ── 邊 ──
    edges = []
    for k, ((s, tg, prim), d) in enumerate(sorted(edges_raw.items()), 1):
        if s not in byid or tg not in byid:
            continue
        lines = sorted(d["lines"])
        also = sorted({x for v in d["lines"].values() for x in v})
        e = {"id": f"edge:{k:05d}", "source": s, "target": tg, "type": prim, "viaInterface": bool(byid[tg]["isInterface"]),
             "count": len(lines), "evidence": lines[:60]}
        if also:
            e["alsoTypes"] = also
        e["compositionRoot"] = byid[s]["module"] in cfg["layers"]["composition"]
        edges.append(e)
    deg = collections.Counter()
    for e in edges:
        deg[e["source"]] += 1; deg[e["target"]] += 1
    for r in recs:
        if deg[r["id"]] == 0 and same_file.get(r["id"]):
            pass
    host = {}
    for r in recs:
        if deg[r["id"]] == 0:
            users = [x for x in recs if x["path"] == r["path"] and x is not r and r["id"] in same_file.get(x["id"], ())]
            if users:
                byid[r["id"]]["hostType"] = users[0]["name"]
    # 模組節點與聚合邊
    mods = {m["name"]: m for m in cfg["modules"]}
    for n in nodes:
        mods.setdefault(n["module"], {"name": n["module"], "responsibility": ""})
    mod_nodes = []
    for name in sorted(mods):
        fl = [(p, l) for p, (m, l) in uniq_files.items() if m == name]
        mod_nodes.append({"id": "module:" + name, "name": name, "level": "L1", "kind": "Module", "module": name,
                          "fileCount": len(fl), "loc": sum(l for _, l in fl), "tags": [], "assignedBy": "module"})
    agg = collections.defaultdict(lambda: {"edges": [], "lines": set()})
    for e in edges:
        sm, tm = byid[e["source"]]["module"], byid[e["target"]]["module"]
        if sm == tm:
            continue
        a = agg[(sm, tm, e["type"], e["viaInterface"])]
        a["edges"].append(e["id"]); a["lines"].update(e["evidence"])
    medges = []
    for k, ((sm, tm, ty, vi), a) in enumerate(sorted(agg.items()), 1):
        medges.append({"id": f"module-edge:{len(edges) + k:05d}", "source": "module:" + sm, "target": "module:" + tm, "type": ty,
                       "viaInterface": vi, "count": len(a["lines"]), "evidence": sorted(a["lines"])[:5],
                       "contributingEdges": a["edges"][:20]})
    all_nodes = mod_nodes + nodes

    risk = {"reflection": [], "reflection-property": [], "dynamic": []}
    for p, f in sorted(files.items()):
        for kind, line in f.get("risks", []):
            risk[kind].append(f"{p}:{line}")
    meth_owner = collections.defaultdict(list)
    ext_decl = collections.defaultdict(set)
    for p, f in files.items():
        for cls, meth, line in f.get("extDecl", []):
            ext_decl[(cls, p)].add(meth); meth_owner[meth].append((cls, p))
    ext_uses = collections.defaultdict(lambda: collections.defaultdict(set))
    for r in recs:
        for segs, line, isnew in r["t"]["chains"]:
            for sg in segs[1:]:
                for cls, p in meth_owner.get(sg, ()):
                    if p != r["path"]:
                        ext_uses[(cls, p)][fmod[r["path"]][0]].add(f"{r['path']}:{line}")
    ajax = [f"{p}:{l}" for p, f in sorted(files.items()) for _, l in f.get("ajax", [])]
    dynr = [u["evidence"] for u in unresolved if u["kind"] == "dynamic-route"]
    ext_list = [{"class": c, "path": p, "module": fmod[p][0], "methods": sorted(ms),
                 "candidateUses": {m: len(v) for m, v in sorted(ext_uses[(c, p)].items())},
                 "crossModuleCandidateUses": sum(len(v) for m, v in ext_uses[(c, p)].items() if m != fmod[p][0])}
                for (c, p), ms in sorted(ext_decl.items())]
    monitor = {"說明": "工具靜態分析抓不到的類型；數量增加時請人工看一眼。擴充方法以方法名比對，屬候選（可能高估）",
               "reflection": {"count": len(risk["reflection"]), "samples": risk["reflection"][:10]},
               "reflectionProperty": {"count": len(risk["reflection-property"]), "samples": risk["reflection-property"][:10]},
               "dynamic": {"count": len(risk["dynamic"]), "samples": risk["dynamic"][:10]},
               "dynamicRoutes": {"count": len(dynr), "samples": dynr[:10]},
               "jsHttpCalls": {"count": len(ajax), "samples": ajax[:10]},
               "extensionMethods": ext_list}
    graph = {"schemaVersion": "2.0", "generator": {"name": "dotnet-module-map/modmap.py", "version": VERSION},
             "project": cfg["project"], "layers": cfg["layers"], "modules": [{"name": m["name"], "responsibility": m.get("responsibility", "")} for _, m in sorted(mods.items())],
             "tagFilters": sorted(cfg["tags"]), "nodes": all_nodes, "edges": edges + medges}
    # ── 分析 ──
    base = set(cfg["layers"]["base"]); data = set(cfg["layers"]["data"]); comp = set(cfg["layers"]["composition"])
    biz = {m for m in mods if m not in base | data | comp | {"Unassigned"}}
    obs = []
    for e in edges:
        s, tg = byid[e["source"]], byid[e["target"]]
        sm, tm = s["module"], tg["module"]
        if sm == tm or e["type"] in NAV_TYPES or e["type"] == "資料庫映射":
            continue
        rule = None
        if sm in biz and tm in biz and not e["viaInterface"]:
            rule = "A"
        if sm in base and (tm in biz or tm in data):
            rule = "C"
        own = cfg["dbContextOwners"]
        if tg.get("isDbContext") and own.get(tg["name"]) and own[tg["name"]] != sm and sm not in comp:
            rule = "B"
        if rule:
            obs.append({"rule": rule, "source": e["source"], "target": e["target"], "sourceModule": sm, "targetModule": tm,
                        "type": e["type"], "viaInterface": e["viaInterface"], "count": e["count"], "evidence": e["evidence"][:3], "edge": e["id"]})
    graph["architectureObservations"] = obs
    graph["architectureViolations"] = []
    graph["architectureRuleStatus"] = {
        "A": "觀察：業務模組直接依賴他模組具象型別（介面依賴允許）。尚未接上架構測試，僅供參考",
        "B": "觀察：非 owner 模組使用 DbContext。需在 config.dbContextOwners 設定 owner" + ("" if cfg["dbContextOwners"] else "（目前未設定，故無資料）"),
        "C": "觀察：基礎層（Shared）依賴業務模組或 Data"}
    graph["ruleScope"] = "architectureViolations 只放『專案既有架構測試』的違規；本工具產生的是 architectureObservations（資訊性）。0 違規不代表沒有耦合。"
    excl = sorted(data | comp)
    cg = {"concreteCodeDependencies": dict(group="code", concrete_only=True),
          "codeDependenciesWithInterfaces": dict(group="code", concrete_only=False),
          "navigationOnly": dict(group="navigation", concrete_only=False),
          "allDependencies": dict(group="all", concrete_only=False)}
    ca = {}
    for key, kw in cg.items():
        w = cyc.load_edges(graph, kw["group"], kw["concrete_only"], set(excl), set())
        r = cyc.analyze(w)
        for s in r["sccs"]:
            s["cyclic"] = True
        ca[key] = {"name": key, "excludedModules": excl, "edgeCount": len(w), "sccs": r["sccs"],
                   "sccSizes": [s["size"] for s in r["sccs"]]}
    if base:
        w = cyc.load_edges(graph, "code", False, set(excl), set())
        r = cyc.analyze(w, sorted(base)[0])
        for s in r["sccs"]:
            s["cyclic"] = True
        ca["baseLayerScenario"] = {"name": "baseLayerScenario", "baseLayer": sorted(base)[0], "excludedModules": excl,
                                   "removedEdges": r["scenarioRemoved"], "sccs": r["sccs"], "sccSizes": [s["size"] for s in r["sccs"]]}
    graph["cycleAnalysis"] = ca
    graph["circularDependencies"] = [{"group": k, "modules": s["modules"]} for k, v in ca.items() for s in v["sccs"]]
    # 耦合度 + DI-aware 指標
    fin, fout = collections.Counter(), collections.Counter()
    for e in edges:
        fin[byid[e["target"]]["name"]] += e["count"]; fout[byid[e["source"]]["name"]] += e["count"]
    fwd_adj, rev_adj, iface_to_impls = met.build_di_aware_graph(all_nodes, edges, same_file_bases, cfg["layers"])
    blast_top10, pr_top10 = met.compute_blast_radius_and_pagerank(all_nodes, fwd_adj, rev_adj, iface_to_impls)
    graph["diImplementations"] = {k: sorted(v) for k, v in sorted(iface_to_impls.items()) if v}
    graph["moduleMetrics"] = met.compute_module_metrics(all_nodes, edges, cfg["layers"])
    graph["coupling"] = {"fanInTop10": [{"name": k, "count": v} for k, v in fin.most_common(10)],
                         "fanOutTop10": [{"name": k, "count": v} for k, v in fout.most_common(10)],
                         "blastRadiusTop10": blast_top10,
                         "pageRankTop10": pr_top10}
    # 資料表對應
    tbl = collections.defaultdict(lambda: {"reads": set(), "writes": set(), "evidence": []})
    db_events = []
    for src, ctx, ent, prop, meth, line in db_access:
        is_write = meth in WRITE_METHODS
        d = tbl[(ctx["name"], ent["name"], prop)]
        d["writes" if is_write else "reads"].add(fmod[src["path"]][0])
        d["evidence"].append(f"{src['path']}:{line}")
        db_events.append({
            "source": src["id"],
            "sourceModule": fmod[src["path"]][0],
            "dbContext": ctx["name"],
            "dbContextId": ctx["id"],
            "entity": ent["name"],
            "access": "write" if is_write else "read",
            "evidence": f"{src['path']}:{line}",
        })
    for r in recs:
        prop_by_key = {}
        for root_var, first_prop, methods, line in r["t"].get("chainedDbSets", []):
            prop_by_key[(root_var, tuple(methods), line)] = first_prop
        for root_var, methods, line in r["t"].get("chainedCalls", []):
            first_prop = prop_by_key.get((root_var, tuple(methods), line))
            tg = r["var"].get(root_var)
            if tg is not None and tg["db"] and any(m in WRITE_METHODS for m in methods):
                ent_name = None
                if first_prop and first_prop in tg["dbset"]:
                    ent = tg["dbset"][first_prop]
                    ent_name = ent["name"]
                    d = tbl[(tg["name"], ent["name"], first_prop)]
                    d["writes"].add(fmod[r["path"]][0])
                    d["evidence"].append(f"{r['path']}:{line}")
                db_events.append({
                    "source": r["id"],
                    "sourceModule": fmod[r["path"]][0],
                    "dbContext": tg["name"],
                    "dbContextId": tg["id"],
                    "entity": ent_name,
                    "access": "write",
                    "evidence": f"{r['path']}:{line}",
                })
    for r in recs:
        for prop, ent in r["dbset"].items():
            tbl[(r["name"], ent["name"], prop)]
    graph["tableToModule"] = [{"dbContext": k[0], "entity": k[1], "property": k[2], "reads": sorted(v["reads"]), "writes": sorted(v["writes"]),
                               "evidence": sorted(set(v["evidence"]))[:6]} for k, v in sorted(tbl.items())]
    ext_deps, pkg_usages = collect_external_dependencies(files, fmod, cfg)
    findings = rmod.evaluate_custom_rules(cfg, all_nodes, edges, db_events, glob_re, pkg_usages=pkg_usages)
    graph["customRuleFindings"] = findings
    graph["externalDependencies"] = ext_deps
    isolated = [n for n in nodes if deg[n["id"]] == 0 and not n.get("conventionalLoad")]
    graph["isolatedNodes"] = [{"id": n["id"], "name": n["name"], "kind": n["kind"], "hostType": n.get("hostType")} for n in isolated]
    graph["limitationMonitor"] = monitor
    graph["unresolvedDependencies"] = sorted(unresolved, key=lambda x: json.dumps(x, sort_keys=True, ensure_ascii=False))
    graph["summary"] = {"nodeCount": len(all_nodes), "moduleCount": len(mod_nodes), "typeNodeCount": len(nodes), "edgeCount": len(edges),
                        "moduleEdgeCount": len(medges), "uniqueFileCount": len(uniq_files), "uniqueFileLoc": sum(l for _, l in uniq_files.values()),
                        "inferredNodeCount": sum(1 for n in nodes if n["assignedBy"] == "inferred"),
                        "observationCount": len(obs), "unresolvedCount": len(unresolved), "isolatedCount": len(isolated),
                        "customRuleFindingCount": len(findings),
                        "customRuleErrorCount": sum(1 for f in findings if f["severity"] == "error")}
    decisions = {"inferred": {p: inferred[p] for p in sorted(inferred)}, "ambiguous": [u for u in unresolved if u["kind"] == "ambiguous-type"]}
    return graph, decisions


# ───────────────────────── 輸出、快取、增量、CLI ─────────────────────────
def jdump(obj, path, indent=1):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8", newline="\n") as fh:
        json.dump(obj, fh, ensure_ascii=False, indent=indent)
        fh.write("\n")


def load_json(path, default=None):
    try:
        return json.load(open(path, encoding="utf-8-sig"))
    except (OSError, ValueError):
        return default


def load_assignments(repo, cfg):
    d = load_json(os.path.join(repo, cfg["assignmentsFile"]), {})
    return d.get("assignments", []) if isinstance(d, dict) else []


def relevant_changed(repo, cfg, since):
    """git 找出自上次處理後、屬於分析範圍的異動檔案。回傳 (changed:list[(status,path)], commit, log:list[str])；非 git 回傳 None。"""
    head = (run_git(repo, "rev-parse", "HEAD") or "").strip()
    if not head:
        return None
    inc = [glob_re(x) for x in list(cfg["include"]) + list(AUTO_INCLUDE)]; exc = [glob_re(x) for x in cfg["exclude"]]
    ok = lambda f: any(r.match(f) for r in inc) and not any(r.match(f) for r in exc)
    changed = {}
    log = []
    if since and run_git(repo, "cat-file", "-e", since + "^{commit}") is not None:
        out = run_git(repo, "diff", "--name-status", "-M", since, "HEAD") or ""
        for ln in out.splitlines():
            parts = ln.split("\t")
            if len(parts) >= 2 and ok(parts[-1]):
                changed[parts[-1]] = parts[0][0] if parts[0][0] != "R" else "R"
        log = (run_git(repo, "log", "--oneline", "--no-merges", "-n", "30", f"{since}..HEAD") or "").splitlines()
    elif since:
        changed["(history-changed)"] = "?"
    st = run_git(repo, "status", "--porcelain", "-uall") or ""
    for ln in st.splitlines():
        p = ln[3:].split(" -> ")[-1].strip().strip('"')
        if ok(p):
            changed.setdefault(p, "W")
    return sorted((v, k) for k, v in changed.items()), head, log


def state_paths(repo, cfg):
    out = os.path.join(repo, cfg["outputDir"])
    return out, os.path.join(out, ".cache", "state.json"), os.path.join(out, ".cache", "facts.json")


def is_current(repo, cfg):
    out, sp, fp = state_paths(repo, cfg)
    st = load_json(sp)
    if not st or st.get("generator") != VERSION or st.get("config") != cfg["_hash"]:
        return False, "尚未建置或設定/產生器版本已變"
    if not os.path.exists(os.path.join(out, "module-graph.json")):
        return False, "缺少輸出"
    ah = sha(open(os.path.join(repo, cfg["assignmentsFile"]), "rb").read()) if os.path.exists(os.path.join(repo, cfg["assignmentsFile"])) else ""
    if ah != st.get("assignments", ""):
        return False, "module-assignments.json 已變"
    r = relevant_changed(repo, cfg, st.get("commit"))
    if r is None:
        return False, "非 git 專案，需比對雜湊"
    changed, head, _ = r
    if head == st.get("commit") and not changed:
        return True, f"已是最新（{head[:8]}）"
    return False, f"有 {len(changed)} 個相關檔案異動"


def _print_regression_summary(reg_res, base_label):
    if reg_res["regressed"]:
        parts = []
        if reg_res["newCycleModules"]:
            parts.append(f"新增循環群組 {len(reg_res['newCycleModules'])}")
        if reg_res["newIntraSccEdges"]:
            parts.append(f"循環新增跨模組邊 {sum(len(v) for v in reg_res['newIntraSccEdges'].values())}")
        if reg_res["newObservations"]:
            parts.append(f"新增觀察 {len(reg_res['newObservations'])}")
        if reg_res["newCustomFindings"]:
            parts.append(f"新增自訂規則違規 {len(reg_res['newCustomFindings'])}")
        if reg_res["worsenedFanOut"]:
            parts.append(f"max-fan-out 惡化 {len(reg_res['worsenedFanOut'])}")
        print(f"棘輪門檻檢查 FAIL（基準 {base_label}）：{'、'.join(parts)}（結束碼 4）")
    else:
        print(f"棘輪門檻檢查 PASS（基準 {base_label}）。")
    for w in reg_res.get("monitorWarnings") or []:
        print(f"⚠ 盲點監控警告：{w}")


def _upsert_changes_regression(out, reg_lines):
    path = os.path.join(out, "changes.md")
    block = "\n".join(reg_lines) + "\n"
    if os.path.exists(path):
        with open(path, encoding="utf-8") as fh:
            txt = fh.read()
        marker = "\n## 棘輪門檻檢查"
        idx = txt.find(marker)
        if idx >= 0:
            txt = txt[:idx].rstrip() + "\n"
        elif txt.startswith("## 棘輪門檻檢查"):
            txt = ""
        else:
            txt = txt.rstrip() + "\n"
        content = (txt + "\n" + block) if txt else block
    else:
        os.makedirs(out, exist_ok=True)
        content = block
    with open(path, "w", encoding="utf-8", newline="\n") as fh:
        fh.write(content)


def build(repo, cfg, full, fail_on_regression=False, baseline=""):
    out, sp, fp = state_paths(repo, cfg)
    files_list = discover(repo, cfg)
    cache = {} if full else (load_json(fp, {}) if (load_json(fp, {}) or {}).get("v") == VERSION else {})
    cached = cache.get("files", {})
    facts, newcache, stats = {}, {}, {"reparsed": 0, "reused": 0}
    for p in files_list:
        text, h = read_text(os.path.join(repo, p))
        c = cached.get(p)
        if c and c["h"] == h:
            f = c["f"]; stats["reused"] += 1
        else:
            f = extract_file(p, text); stats["reparsed"] += 1
        facts[p] = f; newcache[p] = {"h": h, "f": f}
    removed = sorted(set(cached) - set(files_list))
    prev = load_json(os.path.join(out, "module-graph.json"))
    assignments = load_assignments(repo, cfg)
    graph, dec = link(facts, cfg, assignments)
    reg_res = None
    reg_lines = None
    base_label = ""
    if fail_on_regression:
        try:
            base_graph, base_label = qmod.build_baseline_graph(repo, cfg, baseline, assignments)
        except RuntimeError as exc:
            print(f"錯誤：{exc}", file=sys.stderr)
            return 1
        reg_res = qmod.evaluate_regression(base_graph, graph)
        reg_lines = qmod.format_regression_md(reg_res, base_label)
    jdump(graph, os.path.join(out, "module-graph.json"))
    jdump({"v": VERSION, "files": newcache}, fp, indent=None)
    write_html(graph, os.path.join(out, "module-map.html"))
    since = (load_json(sp) or {}).get("commit")
    rc = relevant_changed(repo, cfg, since) if not full else None
    n_dec = write_needs_decision(repo, cfg, out, graph, dec)
    write_changes(out, prev, graph, rc, stats, removed, full, regression_lines=reg_lines)
    head = (run_git(repo, "rev-parse", "HEAD") or "").strip()
    ah = sha(open(os.path.join(repo, cfg["assignmentsFile"]), "rb").read()) if os.path.exists(os.path.join(repo, cfg["assignmentsFile"])) else ""
    jdump({"commit": head, "config": cfg["_hash"], "generator": VERSION, "assignments": ah}, sp)
    s = graph["summary"]
    print(f"完成：節點 {s['nodeCount']}、邊 {s['edgeCount']}（+聚合 {s['moduleEdgeCount']}）；重新解析 {stats['reparsed']} 檔、沿用快取 {stats['reused']} 檔、移除 {len(removed)} 檔")
    print(f"輸出：{out}/module-graph.json、module-map.html、changes.md")
    if reg_res is not None:
        _print_regression_summary(reg_res, base_label)
        if reg_res["regressed"]:
            return 4
    if n_dec:
        print(f"待決事項 {n_dec} 項 → 請讀 {out}/needs-decision.md（結束碼 10）")
        return 10
    print("沒有待決事項（不需要 Agent 介入）。")
    return 0


def write_html(graph, path):
    tpl = os.path.join(HERE, "..", "assets", "template.html")
    cy = os.path.join(HERE, "..", "assets", "cytoscape.min.js")
    if not (os.path.exists(tpl) and os.path.exists(cy)):
        print("（找不到 template.html / cytoscape.min.js，略過 HTML）")
        return
    t = open(tpl, encoding="utf-8").read()
    data = json.dumps(graph, ensure_ascii=False, separators=(",", ":")).replace("</", "<\\/")
    js = open(cy, encoding="utf-8").read().replace("</script", "<\\/script")
    proj = graph.get("project")
    if isinstance(proj, dict):
        proj = proj.get("name") or proj.get("title")
    t = t.replace("/*__CYTOSCAPE__*/", js).replace("/*__GRAPH_JSON__*/", data).replace("__PROJECT__", htmllib.escape(str(proj or "專案")))
    with open(path, "w", encoding="utf-8", newline="\n") as fh:
        fh.write(t)


def write_needs_decision(repo, cfg, out, graph, dec):
    path = os.path.join(out, "needs-decision.md")
    lines = []
    pend = sorted({n["path"] for n in graph["nodes"] if n.get("level") != "L1" and
                   (n.get("assignedBy") == "inferred" or n.get("assignmentStatus") in ("needs-user-confirm", "pending-review"))})
    if pend:
        lines.append(f"## 模組歸屬待確認（{len(pend)} 個檔案）\n")
        lines.append("以下檔案沒有規則或已確認的決定，歸屬是工具推論或暫定值。請用證據做成決策卡片（見 references/decision-points.md），"
                     "使用者回覆後寫入 module-assignments.json（status=confirmed）。\n")
        r = subprocess.run([sys.executable, os.path.join(HERE, "assignment_evidence.py"), os.path.join(out, "module-graph.json"), "--pending", "--src", repo],
                           capture_output=True, text=True, encoding="utf-8", errors="replace")
        lines.append(r.stdout.split("\n", 2)[-1] if r.returncode == 0 else f"（證據收集失敗：{r.stderr[:200]}）")
    if dec["ambiguous"]:
        lines.append(f"## 同名型別無法判定（{len(dec['ambiguous'])} 處）\n")
        for a in dec["ambiguous"][:20]:
            lines.append(f"- `{a['name']}` 被 `{a['from']}` 引用，候選：{a['candidates']}")
        lines.append("\n建議：在 config 的 `ignoreTypeNames` 排除，或調整命名空間。\n")
    if lines:
        with open(path, "w", encoding="utf-8", newline="\n") as fh:
            fh.write("# 待決事項\n\n" + "\n".join(lines) + "\n")
        return len(pend) + len(dec["ambiguous"])
    if os.path.exists(path):
        os.remove(path)
    return 0


def monitor_lines(graph, prev):
    m, pm = graph.get("limitationMonitor"), (prev or {}).get("limitationMonitor") or {}
    if not m:
        return []
    L = ["\n## 盲點監控（工具抓不到的類型；變多就請人工看一眼）\n"]
    for label, key in (("反射（型別載入/方法呼叫）", "reflection"), ("反射（讀取屬性/欄位）", "reflectionProperty"),
                       ("dynamic", "dynamic"), ("動態路由", "dynamicRoutes"), ("JS 直接呼叫後端", "jsHttpCalls")):
        now = m[key]["count"]; before = (pm.get(key) or {}).get("count")
        flag = " ⚠ 增加" if before is not None and now > before else ""
        L.append(f"- {label}：{now}" + (f"（前次 {before}）" if before is not None else "") + flag)
        if flag:
            L += [f"  - {x}" for x in m[key]["samples"][:5]]
    cross = sum(c["crossModuleCandidateUses"] for c in m["extensionMethods"])
    pb = sum(c["crossModuleCandidateUses"] for c in pm.get("extensionMethods", [])) if pm else None
    L.append(f"- 擴充方法：{len(m['extensionMethods'])} 個靜態類別；跨模組候選使用 {cross} 處" + (f"（前次 {pb}）" if pb is not None else "") + (" ⚠ 增加" if pb is not None and cross > pb else ""))
    return L


def write_changes(out, prev, graph, rc, stats, removed, full, regression_lines=None):
    L = ["# 本次更新摘要\n"]
    L.append(f"- 解析：重新解析 {stats['reparsed']} 檔，沿用快取 {stats['reused']} 檔，移除 {len(removed)} 檔")
    if rc:
        changed, head, log = rc
        L.append(f"- Git：HEAD {head[:8]}，自上次處理後相關異動 {len(changed)} 個檔案")
        if log:
            L.append("\n## 提交記錄（git log，最多 30 筆）\n")
            L += [f"- {x}" for x in log]
        if changed:
            L.append("\n## 異動檔案（狀態 A 新增 / M 修改 / D 刪除 / R 更名 / W 未提交）\n")
            L += [f"- {s} `{p}`" for s, p in changed[:80]]
    if prev:
        pn = {n["id"]: n for n in prev["nodes"] if n.get("level") != "L1"}
        nn = {n["id"]: n for n in graph["nodes"] if n.get("level") != "L1"}
        add_, rem_ = sorted(set(nn) - set(pn)), sorted(set(pn) - set(nn))
        L.append(f"\n## 節點變化：+{len(add_)} / -{len(rem_)}\n")
        L += [f"- 新增 `{nn[i]['name']}`（{nn[i]['module']}，{nn[i]['path']}）" for i in add_[:40]]
        L += [f"- 移除 `{pn[i]['name']}`（{pn[i]['module']}）" for i in rem_[:40]]
        moved = [(pn[i], nn[i]) for i in set(pn) & set(nn) if pn[i]["module"] != nn[i]["module"]]
        L += [f"- 改歸屬 `{b['name']}`：{a['module']} → {b['module']}" for a, b in sorted(moved, key=lambda x: x[1]['name'])[:40]]
        def mkey(g):
            return {(e["source"], e["target"], e["type"], e["viaInterface"]): e["count"] for e in g["edges"] if e["id"].startswith("module-edge")}
        pm, nm = mkey(prev), mkey(graph)
        newm = sorted(set(nm) - set(pm)); gone = sorted(set(pm) - set(nm))
        L.append(f"\n## 模組間依賴變化：新增 {len(newm)} 組 / 消失 {len(gone)} 組\n")
        L += [f"- 新增 {k[0][7:]} → {k[1][7:]}（{k[2]}{'，介面' if k[3] else '，具象'}，{nm[k]} 處）" for k in newm[:40]]
        L += [f"- 消失 {k[0][7:]} → {k[1][7:]}（{k[2]}）" for k in gone[:40]]
        po = {(o["source"], o["target"], o["type"], o["rule"]) for o in prev.get("architectureObservations", [])}
        no = [o for o in graph["architectureObservations"] if (o["source"], o["target"], o["type"], o["rule"]) not in po]
        L.append(f"\n## 新增的架構觀察（規則 A/B/C）：{len(no)} 筆\n")
        L += [f"- [{o['rule']}] {o['source'].split(':')[-1]} → {o['target'].split(':')[-1]}（{o['sourceModule']} → {o['targetModule']}，{o['type']}）{o['evidence'][:1]}" for o in no[:40]]
        ps = {k: [s["size"] for s in v["sccs"]] for k, v in prev.get("cycleAnalysis", {}).items()}
        ns = {k: [s["size"] for s in v["sccs"]] for k, v in graph["cycleAnalysis"].items()}
        L.append("\n## 循環（SCC 大小）\n")
        for k in ns:
            L.append(f"- {k}：{ps.get(k, '-')} → {ns[k]}")
        L += monitor_lines(graph, prev)
    else:
        L.append("\n（首次建置：沒有前一版可比較）")
        L += monitor_lines(graph, None)
    if regression_lines:
        L.append("")
        L.extend(regression_lines)
    with open(os.path.join(out, "changes.md"), "w", encoding="utf-8", newline="\n") as fh:
        fh.write("\n".join(L) + "\n")


def cmd_init(repo, cfg_path):
    files = run_git(repo, "ls-files") or ""
    files = [x for x in files.splitlines()] or [os.path.relpath(os.path.join(r, f), repo).replace(os.sep, "/") for r, _, fs in os.walk(repo) for f in fs if ".git" not in r]
    cfg = load_cfg(repo, cfg_path)
    out = os.path.join(repo, cfg["outputDir"])
    def has(pat):
        rx = glob_re(pat); return sorted(f for f in files if rx.match(f))
    csproj = has("**/*.csproj")
    svc = sorted({m.group(1) for f in files for m in [re.search(r"/Services/([^/]+)/[^/]+\.cs$", "/" + f)] if m})
    views = sorted({m.group(1) for f in files for m in [re.search(r"/Views/([^/]+)/[^/]+\.cshtml$", "/" + f)] if m})
    ctrls = [os.path.basename(f)[:-13] for f in files if f.endswith("Controller.cs")]
    tests = has("**/*ArchitectureTests*.cs") + has("**/ModuleBoundaryBaseline*.json") + has("**/codegraph.json")
    scripts = has("**/*.ps1")[:5] + has("**/*.py")[:5]
    branch = (run_git(repo, "rev-parse", "--abbrev-ref", "HEAD") or "").strip()
    head = (run_git(repo, "rev-parse", "--short", "HEAD") or "").strip()
    L = ["# 00 專案探索（證據）\n", f"- 專案檔：{csproj[:10]}", f"- Git：分支 `{branch}`，HEAD `{head}`",
         f"- Controllers（{len(ctrls)}）：{sorted(ctrls)}", f"- Services 子資料夾：{svc}", f"- Views 資料夾：{views}",
         f"- 既有架構邊界定義/測試：{tests or '（沒有找到）'}", f"- 既有腳本風格（可作為產出腳本語言的證據）：{scripts or '（沒有）'}",
         f"- Python：{sys.version.split()[0]}（本工具需要 3.9+）\n"]
    open_q = []
    if tests:
        open_q.append("DP-02 模組邊界以哪裡為準（既有架構測試/baseline 與資料夾推導不一致時）")
    if not svc and not views:
        open_q.append("DP-01 找不到 Services/Views 子資料夾可推導模組：需要使用者提供模組清單")
    L.append("## 建議的決策卡片\n" + ("\n".join(f"- {x}" for x in open_q) if open_q else "- 無（資料夾慣例足以推導；仍請確認 DP-03 Excel/橫切標籤、DP-05 規則範圍）"))
    os.makedirs(out, exist_ok=True)
    with open(os.path.join(out, "00-discovery.md"), "w", encoding="utf-8", newline="\n") as fh:
        fh.write("\n".join(L) + "\n")
    cfgp = cfg_path or os.path.join(repo, "module-map.config.json")
    if not os.path.exists(cfgp):
        mods = sorted(set(svc) | {v for v in views if v not in ("Shared", "Home")} | {c for c in ctrls if c in views})
        mods = [m for m in mods if m not in ("Shared", "Exceptions")]
        rules = [{"pattern": "**/Program.cs", "module": "Infrastructure"}, {"pattern": "**/Extensions/**", "module": "Infrastructure"},
                 {"pattern": "**/Conventions/**", "module": "Infrastructure"}, {"pattern": "**/Data/**", "module": "Data"},
                 {"pattern": "**/Services/Shared/**", "module": "Shared"}, {"pattern": "**/Views/Shared/**", "module": "Shared"},
                 {"pattern": "**/Views/_View*.cshtml", "module": "Shared"}, {"pattern": "**/Views/Home/**", "module": "Shared"},
                 {"pattern": "**/Controllers/HomeController.cs", "module": "Shared"}]
        for m in mods:
            rules += [{"pattern": f"**/Services/{m}/**", "module": m}, {"pattern": f"**/Views/{m}/**", "module": m},
                      {"pattern": f"**/Controllers/{m}Controller.cs", "module": m}]
        skeleton = {"_說明": "規則由上而下、先中先得；沒中的檔案會被『推論』並列入 needs-decision.md 讓使用者確認",
                    "project": os.path.basename(os.path.abspath(repo)),
                    "modules": [{"name": m, "responsibility": ""} for m in mods + ["Shared", "Data", "Infrastructure"]],
                    "rules": rules, "tags": {}, "dbContextOwners": {}, "outputDir": DEFAULT_OUT}
        jdump(skeleton, cfgp, indent=2)
        print(f"已建立 {cfgp}（請檢視 modules/rules 後再 build）")
    print(f"已寫入 {out}/00-discovery.md")
    return 0


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--repo", default=".")
    ap.add_argument("--config", default="")
    sub = ap.add_subparsers(dest="cmd", required=True)

    for name in ("init", "build", "update", "status"):
        sp = sub.add_parser(name)
        sp.add_argument("--repo", default=argparse.SUPPRESS)
        sp.add_argument("--config", default=argparse.SUPPRESS)
        if name in ("build", "update"):
            sp.add_argument("--fail-on-regression", action="store_true", default=False)
            sp.add_argument("--baseline", default="")

    qp = sub.add_parser("query")
    qp.add_argument("target", nargs="?", default="")
    qp.add_argument("--changed", nargs="?", const="__AUTO__", default=None)
    dep_grp = qp.add_mutually_exclusive_group()
    dep_grp.add_argument("--depends", nargs="?", const="__TARGET__", default=None)
    dep_grp.add_argument("--deps", nargs="?", const="__TARGET__", default=None)
    qp.add_argument("--hops", type=int, default=1)
    qp.add_argument("--direction", choices=["in", "out", "both"], default="")
    qp.add_argument("--level", choices=["L1", "L2"], default="")
    qp.add_argument("--leaves", action="store_true")
    qp.add_argument("--orphans", action="store_true")
    qp.add_argument("--include-nav", action="store_true")
    qp.add_argument("--format", choices=["md", "json"], default="md")
    qp.add_argument("--graph", default="")
    qp.add_argument("--repo", default=argparse.SUPPRESS)
    qp.add_argument("--config", default=argparse.SUPPRESS)

    a = ap.parse_args()
    repo = os.path.abspath(a.repo)
    if a.cmd == "init":
        sys.exit(cmd_init(repo, a.config))
    cfg = load_cfg(repo, a.config)
    if a.cmd == "query":
        sys.exit(qmod.cmd_query(repo, cfg, a))
    if a.cmd == "status":
        ok, why = is_current(repo, cfg)
        print(("最新：" if ok else "需要更新：") + why); sys.exit(0 if ok else 3)
    if a.cmd == "update":
        ok, why = is_current(repo, cfg)
        if ok:
            if not a.fail_on_regression:
                print(why + "；不需要任何動作。"); sys.exit(0)
            print(why + "；執行棘輪門檻檢查...")
            out, _, _ = state_paths(repo, cfg)
            graph = load_json(os.path.join(out, "module-graph.json"))
            if not isinstance(graph, dict) or "nodes" not in graph:
                print("錯誤：找不到有效的 module-graph.json。", file=sys.stderr)
                sys.exit(1)
            try:
                base_graph, base_label = qmod.build_baseline_graph(
                    repo, cfg, a.baseline, load_assignments(repo, cfg)
                )
            except RuntimeError as exc:
                print(f"錯誤：{exc}", file=sys.stderr)
                sys.exit(1)
            reg_res = qmod.evaluate_regression(base_graph, graph)
            reg_lines = qmod.format_regression_md(reg_res, base_label)
            _upsert_changes_regression(out, reg_lines)
            _print_regression_summary(reg_res, base_label)
            if reg_res["regressed"]:
                sys.exit(4)
            if os.path.exists(os.path.join(out, "needs-decision.md")):
                sys.exit(10)
            sys.exit(0)
        print("更新原因：" + why)
    sys.exit(build(repo, cfg, full=(a.cmd == "build"), fail_on_regression=a.fail_on_regression, baseline=a.baseline))


if __name__ == "__main__":
    main()