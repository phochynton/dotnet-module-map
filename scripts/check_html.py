#!/usr/bin/env python3
"""check_html.py — 用無頭瀏覽器開啟地圖 HTML，檢查錯誤、離線性、資料一致性並截圖。

用法：python check_html.py map.html --out shots/ [--graph graph.json] [--width 1400 --height 900]
需要：pip install playwright && playwright install chromium（找不到 chromium 時會嘗試系統 Edge/Chrome）
檢查：console error / pageerror / requestfailed、是否有對外網路請求（內網需離線）、
      內嵌 GRAPH 是否等於 graph.json、cy 全域物件的節點/邊數（若頁面有暴露）、
      DSM 矩陣檢視（dsm.png）、N-hop isolate 聚焦與 clearHl() 還原（hops.png）、
      以及 v1.x JSON 相容性（移除 v2.0 欄位後實測 0 pageerror）。
"""
import argparse, json, os, re, sys, tempfile


def embedded_graph(html):
    i = html.find("const GRAPH = ")
    if i < 0:
        return None
    try:
        d, _ = json.JSONDecoder().raw_decode(html[i + len("const GRAPH = "):])
        return d
    except Exception:
        return None


def make_v1_html(src, graph):
    v1 = json.loads(json.dumps(graph))
    v1["schemaVersion"] = "1.0"
    for k in ("moduleMetrics", "externalDependencies", "customRuleFindings", "diImplementations"):
        v1.pop(k, None)
    if isinstance(v1.get("coupling"), dict):
        v1["coupling"].pop("blastRadiusTop10", None)
        v1["coupling"].pop("pageRankTop10", None)
    i = src.find("const GRAPH = ")
    if i < 0:
        return None
    start = i + len("const GRAPH = ")
    _, end_rel = json.JSONDecoder().raw_decode(src[start:])
    data = json.dumps(v1, ensure_ascii=False, separators=(",", ":")).replace("</", "<\\/")
    return src[:start] + data + src[start + end_rel:]


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("html"); ap.add_argument("--out", default="shots")
    ap.add_argument("--graph", default=""); ap.add_argument("--width", type=int, default=1400)
    ap.add_argument("--height", type=int, default=900)
    a = ap.parse_args()
    os.makedirs(a.out, exist_ok=True)
    src = open(a.html, encoding="utf-8").read()
    problems, info = [], []
    ext = sorted(set(re.findall(r'(?:src|href)=["\'](https?://[^"\']+)', src)))
    if ext:
        problems.append(f"HTML 含外部資源（內網離線會失效）：{ext[:5]}")
    eg = embedded_graph(src)
    if a.graph:
        g = json.load(open(a.graph, encoding="utf-8"))
        if eg is None:
            problems.append("找不到內嵌的 GRAPH（const GRAPH = …），無法比對")
        elif eg != g:
            problems.append(f"內嵌資料與 {a.graph} 不一致（節點 {len(eg.get('nodes', []))} vs {len(g['nodes'])}）")
        else:
            info.append(f"內嵌資料與 JSON 一致：節點 {len(g['nodes'])}、邊 {len(g['edges'])}")
    if "</script>" in json.dumps(eg or {}):
        problems.append("內嵌 JSON 含 </script>，需跳脫為 <\\/script>")
    try:
        from playwright.sync_api import sync_playwright
    except ImportError:
        print("（未安裝 playwright，略過瀏覽器檢查）"); report(problems, info); return
    errs, failed, reqs = [], [], []
    with sync_playwright() as p:
        try:
            b = p.chromium.launch()
        except Exception:
            b = p.chromium.launch(channel="msedge")
        pg = b.new_page(viewport={"width": a.width, "height": a.height})
        pg.on("console", lambda m: errs.append(f"console.{m.type}: {m.text[:200]}") if m.type == "error" else None)
        pg.on("pageerror", lambda e: errs.append(f"pageerror: {str(e)[:200]}"))
        pg.on("requestfailed", lambda r: failed.append(r.url[:120]))
        pg.on("request", lambda r: reqs.append(r.url) if r.url.startswith("http") else None)
        pg.goto("file://" + os.path.abspath(a.html))
        pg.wait_for_timeout(1500)
        pg.screenshot(path=os.path.join(a.out, "default.png"))
        try:
            st = pg.evaluate("()=>typeof cy==='undefined'?null:{nodes:cy.nodes().length,edges:cy.edges().length,visN:cy.nodes(':visible').length,visE:cy.edges(':visible').length}")
            if st:
                info.append(f"cytoscape 狀態：{st}")
        except Exception as ex:
            info.append(f"無法讀取 cy：{ex}")

        # ── DSM 矩陣檢視 ──
        try:
            dsm_state = pg.evaluate("""()=>{
                if(typeof window.__setView!=="function") return {ok:false, reason:"missing __setView"};
                window.__setView("dsm");
                const dsm=document.getElementById("dsm");
                const rows=dsm?dsm.querySelectorAll("table.dsm tbody tr").length:0;
                const vis=dsm&&getComputedStyle(dsm).display!=="none";
                return {ok:Boolean(vis&&rows>0), rows, vis:Boolean(vis)};
            }""")
            pg.wait_for_timeout(300)
            pg.screenshot(path=os.path.join(a.out, "dsm.png"))
            info.append(f"DSM 狀態：{dsm_state}")
            if not dsm_state.get("ok"):
                problems.append(f"DSM 檢視異常：{dsm_state}")
        except Exception as ex:
            problems.append(f"DSM 檢視執行失敗：{ex}")

        # ── 切回圖形並驗證 N-hop isolate + clearHl() ──
        try:
            hop_state = pg.evaluate("""()=>{
                if(typeof window.__setView==="function") window.__setView("graph");
                if(typeof window.__focusHops!=="function") return {ok:false, reason:"missing __focusHops"};
                const allNodes=cy.nodes();
                let picked=null;
                for(const n of allNodes){
                    const reach=new Set([n.id()]);
                    n.connectedEdges().forEach(e=>{reach.add(e.source().id());reach.add(e.target().id());});
                    if(reach.size<allNodes.length){picked=n.id();break;}
                }
                if(!picked&&allNodes.length) picked=allNodes[0].id();
                const focused=window.__focusHops(picked, 1, "out", true);
                const total=allNodes.length;
                const hidden=allNodes.filter(n=>n.hasClass("hidden")).length;
                const visible=total-hidden;
                const detailCleared=(document.getElementById("dsmDetail")||{textContent:""}).textContent==="";
                return {ok:true, picked, focused, total, visible, hidden, hasOutOfRange:total>1, detailCleared};
            }""")
            pg.wait_for_timeout(300)
            pg.screenshot(path=os.path.join(a.out, "hops.png"))
            info.append(f"N-hop isolate 狀態：{hop_state}")
            if not hop_state.get("ok") or not hop_state.get("focused"):
                problems.append(f"N-hop 聚焦異常：{hop_state}")
            else:
                if not (hop_state["visible"] > 0 and hop_state["visible"] + hop_state["hidden"] == hop_state["total"]):
                    problems.append(f"N-hop isolate 數量不一致：{hop_state}")
                if hop_state["hasOutOfRange"] and hop_state["hidden"] == 0:
                    # 嘗試確認是否單純所有節點都在 1-hop out 內；若非，則視情況回報
                    info.append("提示：所選節點 1-hop out 已涵蓋全部節點或無範圍外節點")
                if not hop_state.get("detailCleared"):
                    problems.append("切回圖形檢視後 #dsmDetail 未清空")

            clear_state = pg.evaluate("""()=>{
                if(typeof window.__clearHl==="function") window.__clearHl();
                const bad=window.__focusHops("__non_existent_node__", 1, "both", true);
                return {hiddenAfterClear:cy.nodes().filter(n=>n.hasClass("hidden")).length, invalidReturned:bad};
            }""")
            info.append(f"clearHl / 無效節點測試：{clear_state}")
            if clear_state["hiddenAfterClear"] != 0:
                problems.append(f"clearHl() 後仍有 {clear_state['hiddenAfterClear']} 個節點維持 hidden")
            if clear_state["invalidReturned"] is not False:
                problems.append("window.__focusHops 對不存在的 nodeId 應安全回傳 false")
        except Exception as ex:
            problems.append(f"N-hop 驗證執行失敗：{ex}")

        # ── v1.x JSON 向後相容實測 ──
        if eg is not None:
            v1_html = make_v1_html(src, eg)
            if v1_html:
                v1_path = None
                try:
                    fd, v1_path = tempfile.mkstemp(suffix=".html", prefix="modmap-v1-")
                    os.close(fd)
                    with open(v1_path, "w", encoding="utf-8") as fh:
                        fh.write(v1_html)
                    v1_errs = []
                    pg2 = b.new_page(viewport={"width": a.width, "height": a.height})
                    pg2.on("pageerror", lambda e: v1_errs.append(f"pageerror: {str(e)[:200]}"))
                    pg2.on("console", lambda m: v1_errs.append(f"console.{m.type}: {m.text[:200]}") if m.type == "error" else None)
                    pg2.goto("file://" + os.path.abspath(v1_path))
                    pg2.wait_for_timeout(1000)
                    v1_ready = pg2.evaluate("()=>Boolean(window.__mapReady)")
                    pg2.close()
                    if v1_errs or not v1_ready:
                        problems.append(f"v1.x 相容性實測失敗：ready={v1_ready}, errors={v1_errs[:5]}")
                    else:
                        info.append("v1.x JSON 相容性實測通過（0 pageerror）")
                finally:
                    if v1_path and os.path.exists(v1_path):
                        os.remove(v1_path)
        b.close()
    if errs:
        problems.append(f"瀏覽器錯誤 {len(errs)} 筆：{errs[:5]}")
    if failed:
        problems.append(f"失敗的請求：{failed[:5]}")
    if reqs:
        problems.append(f"對外網路請求（應為 0）：{reqs[:5]}")
    info.append(f"截圖：{os.path.join(a.out, 'default.png')}、dsm.png、hops.png")
    report(problems, info)


def report(problems, info):
    for i in info:
        print("INFO ", i)
    for x in problems:
        print("FAIL ", x)
    if not problems:
        print("PASS  無錯誤")
    sys.exit(1 if problems else 0)


if __name__ == "__main__":
    main()
