#!/usr/bin/env python3
"""Unit tests for dotnet-module-map v2.0 Wave 1."""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import modmap  # noqa: E402


class TestParserUpgrades(unittest.TestCase):
    def test_version_bumped(self):
        self.assertEqual(modmap.VERSION, "2.0.0")

    def test_is_abstract_on_classes(self):
        code = """
namespace Demo;
public abstract class BaseService
{
    public abstract void Run();
}
abstract partial class PartialBase {}
public class ConcreteService : BaseService
{
    public override void Run() {}
}
public interface IService {}
"""
        f = modmap.extract_cs(code)
        by_name = {t["name"]: t for t in f["types"]}
        self.assertTrue(by_name["BaseService"]["isAbstract"])
        self.assertTrue(by_name["PartialBase"]["isAbstract"])
        self.assertFalse(by_name["ConcreteService"]["isAbstract"])
        self.assertFalse(by_name["IService"]["isAbstract"])

    def test_usings_and_global_usings(self):
        code = """
global using Demo.Shared;
global using System.Collections.Generic;
using System.Linq;
using static System.Math;
using Alias = MailKit.Net.Smtp.SmtpClient;

namespace Demo;
public class Worker
{
    public void Go()
    {
        using (var s = new object()) {}
        using var x = new object();
    }
}
"""
        f = modmap.extract_cs(code)
        self.assertEqual(
            f["usings"],
            [
                "Demo.Shared",
                "MailKit.Net.Smtp.SmtpClient",
                "System.Collections.Generic",
                "System.Linq",
                "System.Math",
            ],
        )
        self.assertEqual(
            f["globalUsings"],
            ["Demo.Shared", "System.Collections.Generic"],
        )

    def test_chained_calls_multiline_nested_and_direct(self):
        code = """
namespace Demo;
public class Repo
{
    private readonly AppDbContext _db;
    public void Work()
    {
        _db.Rows
            .Where(r => r.Id == Helper(1, 2))
            .ExecuteDeleteAsync();
        _db.SaveChangesAsync();
        _db.Set<Row>().Add(new Row());
        this._db.UpdateRange(items);
    }
}
"""
        f = modmap.extract_cs(code)
        t = f["types"][0]
        chains = [(root, meths) for root, meths, _ in t["chainedCalls"]]
        self.assertIn(("_db", ["Where", "ExecuteDeleteAsync"]), chains)
        self.assertIn(("_db", ["SaveChangesAsync"]), chains)
        self.assertIn(("_db", ["Set", "Add"]), chains)
        self.assertIn(("_db", ["UpdateRange"]), chains)

    def test_chained_calls_stop_on_materialization(self):
        code = """
namespace Demo;
public class Repo
{
    private readonly AppDbContext _db;
    public void Work(object x)
    {
        _db.Rows.ToList().Remove(x);
        _db.Rows.Where(r => r.Active).ToListAsync().Remove(x);
        _db.Rows.ToArray().Remove(x);
        _db.Rows.AsEnumerable().Remove(x);
        _db.Rows.FirstOrDefault().Remove(x);
    }
}
"""
        f = modmap.extract_cs(code)
        t = f["types"][0]
        for root, meths, _ in t["chainedCalls"]:
            if root == "_db":
                self.assertNotIn("Remove", meths)

    def test_extract_razor_usings(self):
        razor = """
@using Demo.Models
@using Demo.Services;
@using static System.Math
@using MailAlias = MailKit.Net.Smtp.SmtpClient
@model Demo.Models.IndexVm
@using (Html.BeginForm())
{
    <p>Hello</p>
}
"""
        f = modmap.extract_razor(razor)
        self.assertEqual(
            f["usings"],
            [
                "Demo.Models",
                "Demo.Services",
                "MailKit.Net.Smtp.SmtpClient",
                "System.Math",
            ],
        )

    def test_extract_file_csproj_and_cpm_and_malformed(self):
        csproj = """<Project Sdk="Microsoft.NET.Sdk.Web">
  <ItemGroup>
    <PackageReference Include="ClosedXML" Version="0.102.2" />
    <PackageReference Include="MailKit">
      <Version>4.3.0</Version>
    </PackageReference>
    <PackageReference Include="Serilog" />
  </ItemGroup>
</Project>
"""
        f = modmap.extract_file("App/App.csproj", csproj)
        self.assertEqual(f["kind"], "csproj")
        self.assertEqual(f["loc"], len(csproj.splitlines()))
        self.assertEqual(
            f["packages"],
            [
                ["ClosedXML", "0.102.2"],
                ["MailKit", "4.3.0"],
                ["Serilog", ""],
            ],
        )

        bad_csproj = "<Project><ItemGroup><PackageReference Include='Broken'"
        f_bad = modmap.extract_file("App/Broken.csproj", bad_csproj)
        self.assertEqual(f_bad["kind"], "csproj")
        self.assertEqual(f_bad["packages"], [])

        props = """<Project>
  <ItemGroup>
    <PackageVersion Include="Serilog" Version="3.1.1" />
    <PackageVersion Include="ClosedXML">
      <Version>0.102.2</Version>
    </PackageVersion>
  </ItemGroup>
</Project>
"""
        fp = modmap.extract_file("Directory.Packages.props", props)
        self.assertEqual(fp["kind"], "props")
        self.assertEqual(
            fp["packageVersions"],
            {"ClosedXML": "0.102.2", "Serilog": "3.1.1"},
        )

        bad_props = "<Project><PackageVersion"
        fp_bad = modmap.extract_file("Directory.Packages.props", bad_props)
        self.assertEqual(fp_bad["kind"], "props")
        self.assertEqual(fp_bad["packageVersions"], {})

    def test_discover_auto_includes_csproj_and_link_excludes_from_nodes(self):
        tmp = tempfile.mkdtemp()
        try:
            os.makedirs(os.path.join(tmp, "App", "Services", "Orders"))
            os.makedirs(os.path.join(tmp, "App.Tests"))
            with open(os.path.join(tmp, "Directory.Packages.props"), "w", encoding="utf-8") as fh:
                fh.write('<Project><ItemGroup><PackageVersion Include="Serilog" Version="3.1.1" /></ItemGroup></Project>\n')
            with open(os.path.join(tmp, "App", "App.csproj"), "w", encoding="utf-8") as fh:
                fh.write('<Project><ItemGroup><PackageReference Include="Serilog" /></ItemGroup></Project>\n')
            with open(os.path.join(tmp, "App.Tests", "App.Tests.csproj"), "w", encoding="utf-8") as fh:
                fh.write('<Project><ItemGroup><PackageReference Include="xunit" Version="2.6.0" /></ItemGroup></Project>\n')
            with open(os.path.join(tmp, "App", "Services", "Orders", "OrderService.cs"), "w", encoding="utf-8") as fh:
                fh.write("namespace App.Services.Orders;\npublic class OrderService {}\n")

            cfg = modmap.load_cfg(tmp, "")
            cfg["include"] = ["**/*.cs"]
            cfg["rules"] = [{"pattern": "**/Services/Orders/**", "module": "Orders"}]
            cfg["modules"] = [{"name": "Orders", "responsibility": ""}]

            discovered = modmap.discover(tmp, cfg)
            self.assertIn("App/App.csproj", discovered)
            self.assertIn("Directory.Packages.props", discovered)
            self.assertIn("App/Services/Orders/OrderService.cs", discovered)
            self.assertNotIn("App.Tests/App.Tests.csproj", discovered)

            facts = {}
            for p in discovered:
                txt, _ = modmap.read_text(os.path.join(tmp, p))
                facts[p] = modmap.extract_file(p, txt)

            graph, decisions = modmap.link(facts, cfg, [])
            node_paths = {n.get("path") for n in graph["nodes"] if n.get("level") != "L1"}
            self.assertNotIn("App/App.csproj", node_paths)
            self.assertNotIn("Directory.Packages.props", node_paths)
            self.assertNotIn("App/App.csproj", decisions["inferred"])
            self.assertNotIn("Directory.Packages.props", decisions["inferred"])
            self.assertEqual(graph["summary"]["uniqueFileCount"], 1)
        finally:
            shutil.rmtree(tmp, ignore_errors=True)


class TestMetricsEngine(unittest.TestCase):
    def _build_graph_from_files(self, file_map, rules, modules, layers=None):
        facts = {p: modmap.extract_file(p, txt) for p, txt in file_map.items()}
        cfg = modmap.load_cfg(tempfile.gettempdir(), "")
        cfg["rules"] = rules
        cfg["modules"] = [{"name": m, "responsibility": ""} for m in modules]
        if layers is not None:
            cfg["layers"] = layers
        graph, _ = modmap.link(facts, cfg, [])
        return graph

    def test_same_file_interface_implementation_blast_radius(self):
        files = {
            "App/Services/Shared/Clock.cs": (
                "namespace Demo.Shared;\n"
                "public interface IClock { int Now(); }\n"
                "public class SystemClock : IClock { public int Now() => 1; }\n"
            ),
            "App/Services/Report/ReportService.cs": (
                "using Demo.Shared;\n"
                "namespace Demo.Report;\n"
                "public class ReportService\n"
                "{\n"
                "    private readonly IClock _clock;\n"
                "    public ReportService(IClock clock) { _clock = clock; }\n"
                "    public int Run() => _clock.Now();\n"
                "}\n"
            ),
        }
        rules = [
            {"pattern": "**/Services/Shared/**", "module": "Shared"},
            {"pattern": "**/Services/Report/**", "module": "Report"},
        ]
        graph = self._build_graph_from_files(files, rules, ["Shared", "Report"])

        self.assertEqual(graph["schemaVersion"], "2.0")
        self.assertEqual(
            graph["diImplementations"],
            {"csharp:Demo.Shared.IClock": ["csharp:Demo.Shared.SystemClock"]},
        )

        by_id = {n["id"]: n for n in graph["nodes"] if n.get("level") != "L1"}
        self.assertFalse(by_id["csharp:Demo.Shared.SystemClock"]["isAbstract"])
        self.assertEqual(by_id["csharp:Demo.Shared.SystemClock"]["declKind"], "class")
        self.assertEqual(by_id["csharp:Demo.Shared.IClock"]["declKind"], "interface")

        blast = {x["id"]: x for x in graph["coupling"]["blastRadiusTop10"]}
        self.assertIn("csharp:Demo.Shared.SystemClock", blast)
        sc = blast["csharp:Demo.Shared.SystemClock"]
        self.assertGreaterEqual(sc["directFanIn"], 1)
        self.assertGreaterEqual(sc["transitiveFanIn"], 1)
        self.assertIn("Report", sc["affectedModules"])

    def test_no_sibling_implementation_leakage(self):
        import metrics  # noqa: E402

        nodes = [
            {"id": "csharp:IFoo", "name": "IFoo", "level": "L2", "module": "Shared", "isInterface": True, "isAbstract": False, "declKind": "interface"},
            {"id": "csharp:ImplA", "name": "ImplA", "level": "L2", "module": "ModA", "isInterface": False, "isAbstract": False, "declKind": "class"},
            {"id": "csharp:ImplB", "name": "ImplB", "level": "L2", "module": "ModB", "isInterface": False, "isAbstract": False, "declKind": "class"},
            {"id": "csharp:Caller", "name": "Caller", "level": "L2", "module": "Web", "isInterface": False, "isAbstract": False, "declKind": "class"},
        ]
        edges = [
            {"id": "edge:00001", "source": "csharp:ImplA", "target": "csharp:IFoo", "type": "繼承", "viaInterface": True, "count": 1, "evidence": ["a.cs:1"]},
            {"id": "edge:00002", "source": "csharp:ImplB", "target": "csharp:IFoo", "type": "繼承", "viaInterface": True, "count": 1, "evidence": ["b.cs:1"]},
            {"id": "edge:00003", "source": "csharp:Caller", "target": "csharp:IFoo", "type": "DI注入", "viaInterface": True, "count": 1, "evidence": ["c.cs:1"]},
        ]
        layers = {"base": ["Shared"], "data": ["Data"], "composition": ["Infrastructure"]}

        fwd, rev, iface_to_impls = metrics.build_di_aware_graph(nodes, edges, {}, layers)
        self.assertEqual(iface_to_impls, {"csharp:IFoo": {"csharp:ImplA", "csharp:ImplB"}})
        # IFoo -> ImplA/ImplB in forward, ImplA -> IFoo in reverse, NO IFoo -> ImplB in reverse
        self.assertNotIn("csharp:ImplB", rev.get("csharp:IFoo", set()))
        self.assertNotIn("csharp:ImplA", rev.get("csharp:IFoo", set()))

        blast, _ = metrics.compute_blast_radius_and_pagerank(nodes, fwd, rev)
        by_id = {x["id"]: x for x in blast}
        self.assertIn("csharp:ImplA", by_id)
        self.assertEqual(by_id["csharp:ImplA"]["directFanIn"], 1)
        self.assertEqual(by_id["csharp:ImplA"]["transitiveFanIn"], 1)
        self.assertEqual(by_id["csharp:ImplA"]["affectedModules"], ["Web"])
        self.assertNotIn("ModB", by_id["csharp:ImplA"]["affectedModules"])

    def test_martin_module_metrics_symmetric_ce_and_abstractness(self):
        import metrics  # noqa: E402

        nodes = [
            {"id": "module:Core", "name": "Core", "level": "L1", "module": "Core"},
            {"id": "module:External", "name": "External", "level": "L1", "module": "External"},
            {"id": "module:Infrastructure", "name": "Infrastructure", "level": "L1", "module": "Infrastructure"},
            {"id": "module:PainMod", "name": "PainMod", "level": "L1", "module": "PainMod"},
            {"id": "module:UselessMod", "name": "UselessMod", "level": "L1", "module": "UselessMod"},
            # Core: 1 interface + 1 abstract class + 1 concrete class + 1 enum
            {"id": "csharp:Core.IWorker", "name": "IWorker", "level": "L2", "module": "Core", "isInterface": True, "isAbstract": False, "declKind": "interface"},
            {"id": "csharp:Core.BaseWorker", "name": "BaseWorker", "level": "L2", "module": "Core", "isInterface": False, "isAbstract": True, "declKind": "class"},
            {"id": "csharp:Core.Worker", "name": "Worker", "level": "L2", "module": "Core", "isInterface": False, "isAbstract": False, "declKind": "class"},
            {"id": "csharp:Core.WorkerStatus", "name": "WorkerStatus", "level": "L2", "module": "Core", "isInterface": False, "isAbstract": False, "declKind": "enum"},
            # External: 5 concrete classes
            {"id": "csharp:Ext.E1", "name": "E1", "level": "L2", "module": "External", "isInterface": False, "isAbstract": False, "declKind": "class"},
            {"id": "csharp:Ext.E2", "name": "E2", "level": "L2", "module": "External", "isInterface": False, "isAbstract": False, "declKind": "class"},
            {"id": "csharp:Ext.E3", "name": "E3", "level": "L2", "module": "External", "isInterface": False, "isAbstract": False, "declKind": "class"},
            {"id": "csharp:Ext.E4", "name": "E4", "level": "L2", "module": "External", "isInterface": False, "isAbstract": False, "declKind": "class"},
            {"id": "csharp:Ext.E5", "name": "E5", "level": "L2", "module": "External", "isInterface": False, "isAbstract": False, "declKind": "class"},
            # Composition root
            {"id": "csharp:Infra.Program", "name": "Program", "level": "L2", "module": "Infrastructure", "isInterface": False, "isAbstract": False, "declKind": "class"},
            # PainMod: concrete, ca > 0, ce == 0 -> I=0, A=0 -> pain
            {"id": "csharp:Pain.Concrete", "name": "Concrete", "level": "L2", "module": "PainMod", "isInterface": False, "isAbstract": False, "declKind": "class"},
            # UselessMod: all interfaces, ca == 0, ce > 0 -> I=1, A=1 -> uselessness
            {"id": "csharp:Useless.IOnly", "name": "IOnly", "level": "L2", "module": "UselessMod", "isInterface": True, "isAbstract": False, "declKind": "interface"},
        ]
        edges = [
            # 1 internal class (Worker) calls 5 external classes -> ce must be 1, NOT 5
            {"id": "edge:00001", "source": "csharp:Core.Worker", "target": "csharp:Ext.E1", "type": "呼叫", "viaInterface": False, "count": 1, "evidence": ["w.cs:1"]},
            {"id": "edge:00002", "source": "csharp:Core.Worker", "target": "csharp:Ext.E2", "type": "呼叫", "viaInterface": False, "count": 1, "evidence": ["w.cs:2"]},
            {"id": "edge:00003", "source": "csharp:Core.Worker", "target": "csharp:Ext.E3", "type": "呼叫", "viaInterface": False, "count": 1, "evidence": ["w.cs:3"]},
            {"id": "edge:00004", "source": "csharp:Core.Worker", "target": "csharp:Ext.E4", "type": "呼叫", "viaInterface": False, "count": 1, "evidence": ["w.cs:4"]},
            {"id": "edge:00005", "source": "csharp:Core.Worker", "target": "csharp:Ext.E5", "type": "呼叫", "viaInterface": False, "count": 1, "evidence": ["w.cs:5"]},
            # Composition root into Core -> excluded from Core's ca
            {"id": "edge:00006", "source": "csharp:Infra.Program", "target": "csharp:Core.Worker", "type": "DI注入", "viaInterface": False, "count": 1, "evidence": ["p.cs:1"]},
            # External calls PainMod -> PainMod ca=1, ce=0
            {"id": "edge:00007", "source": "csharp:Ext.E1", "target": "csharp:Pain.Concrete", "type": "呼叫", "viaInterface": False, "count": 1, "evidence": ["e.cs:1"]},
            # UselessMod references External -> UselessMod ca=0, ce=1
            {"id": "edge:00008", "source": "csharp:Useless.IOnly", "target": "csharp:Ext.E1", "type": "型別引用", "viaInterface": False, "count": 1, "evidence": ["u.cs:1"]},
        ]
        layers = {"base": ["Shared"], "data": ["Data"], "composition": ["Infrastructure"]}

        mm = {m["module"]: m for m in metrics.compute_module_metrics(nodes, edges, layers)}
        core = mm["Core"]
        self.assertEqual(core["layer"], "business")
        self.assertEqual(core["typeCount"], 3)
        self.assertEqual(core["enumCount"], 1)
        self.assertEqual(core["interfaceCount"], 1)
        self.assertEqual(core["abstractClassCount"], 1)
        self.assertEqual(core["ca"], 0)
        self.assertEqual(core["ce"], 1)
        self.assertEqual(core["instability"], 1.0)
        self.assertEqual(core["abstractness"], round(2 / 3, 4))
        self.assertEqual(core["distance"], round(abs(round(2 / 3, 4) + 1.0 - 1.0), 4))
        self.assertEqual(core["zone"], "balanced")

        self.assertEqual(mm["PainMod"]["zone"], "pain")
        self.assertEqual(mm["UselessMod"]["zone"], "uselessness")
        self.assertEqual(mm["Infrastructure"]["layer"], "composition")

    def test_pagerank_determinism_and_top_ranked_hub(self):
        import metrics  # noqa: E402

        nodes = [
            {"id": "csharp:Hub", "name": "Hub", "level": "L2", "module": "Shared", "isInterface": False},
            {"id": "csharp:Leaf", "name": "Leaf", "level": "L2", "module": "Shared", "isInterface": False},
            {"id": "csharp:C1", "name": "C1", "level": "L2", "module": "App", "isInterface": False},
            {"id": "csharp:C2", "name": "C2", "level": "L2", "module": "App", "isInterface": False},
            {"id": "csharp:C3", "name": "C3", "level": "L2", "module": "App", "isInterface": False},
            {"id": "csharp:C4", "name": "C4", "level": "L2", "module": "App", "isInterface": False},
        ]
        edges = [
            {"id": "edge:00001", "source": "csharp:C1", "target": "csharp:Hub", "type": "呼叫", "viaInterface": False, "count": 1, "evidence": ["c1.cs:1"]},
            {"id": "edge:00002", "source": "csharp:C2", "target": "csharp:Hub", "type": "呼叫", "viaInterface": False, "count": 1, "evidence": ["c2.cs:1"]},
            {"id": "edge:00003", "source": "csharp:C3", "target": "csharp:Hub", "type": "呼叫", "viaInterface": False, "count": 1, "evidence": ["c3.cs:1"]},
            {"id": "edge:00004", "source": "csharp:C4", "target": "csharp:Hub", "type": "呼叫", "viaInterface": False, "count": 1, "evidence": ["c4.cs:1"]},
            {"id": "edge:00005", "source": "csharp:C1", "target": "csharp:Leaf", "type": "呼叫", "viaInterface": False, "count": 1, "evidence": ["c1.cs:2"]},
        ]
        layers = {"base": ["Shared"], "data": ["Data"], "composition": ["Infrastructure"]}

        fwd1, rev1, _ = metrics.build_di_aware_graph(nodes, edges, {}, layers)
        _, pr1 = metrics.compute_blast_radius_and_pagerank(nodes, fwd1, rev1)

        fwd2, rev2, _ = metrics.build_di_aware_graph(list(reversed(nodes)), list(reversed(edges)), {}, layers)
        _, pr2 = metrics.compute_blast_radius_and_pagerank(list(reversed(nodes)), fwd2, rev2)

        self.assertEqual(pr1, pr2)
        self.assertEqual(pr1[0]["id"], "csharp:Hub")
        self.assertGreater(pr1[0]["score"], pr1[1]["score"])

    def test_linked_graph_emits_schema_v2_and_metrics_fields(self):
        files = {
            "App/Services/Shared/IGreeter.cs": "namespace Demo.Shared;\npublic interface IGreeter { string Hi(); }\n",
            "App/Services/Shared/Greeter.cs": "namespace Demo.Shared;\npublic class Greeter : IGreeter { public string Hi() => \"hi\"; }\n",
            "App/Services/App/HomeService.cs": (
                "using Demo.Shared;\n"
                "namespace Demo.App;\n"
                "public class HomeService\n"
                "{\n"
                "    private readonly IGreeter _g;\n"
                "    public HomeService(IGreeter g) { _g = g; }\n"
                "    public string Run() => _g.Hi();\n"
                "}\n"
            ),
        }
        rules = [
            {"pattern": "**/Services/Shared/**", "module": "Shared"},
            {"pattern": "**/Services/App/**", "module": "App"},
        ]
        graph = self._build_graph_from_files(files, rules, ["Shared", "App"])
        self.assertEqual(graph["schemaVersion"], "2.0")
        self.assertEqual(
            graph["diImplementations"],
            {"csharp:Demo.Shared.IGreeter": ["csharp:Demo.Shared.Greeter"]},
        )
        self.assertIsInstance(graph["moduleMetrics"], list)
        self.assertEqual([m["module"] for m in graph["moduleMetrics"]], ["App", "Shared"])
        self.assertIn("blastRadiusTop10", graph["coupling"])
        self.assertIn("pageRankTop10", graph["coupling"])
        self.assertTrue(len(graph["coupling"]["pageRankTop10"]) > 0)


class TestExternalDependencies(unittest.TestCase):
    def _link_with_cfg(self, file_map, rules, modules, external_ns_map=None):
        facts = {p: modmap.extract_file(p, txt) for p, txt in file_map.items()}
        cfg = modmap.load_cfg(tempfile.gettempdir(), "")
        cfg["rules"] = rules
        cfg["modules"] = [{"name": m, "responsibility": ""} for m in modules]
        if external_ns_map is not None:
            cfg["externalNamespaceMap"] = external_ns_map
        graph, _ = modmap.link(facts, cfg, [])
        return graph

    def test_cpm_version_resolution_and_closest_ancestor_props(self):
        files = {
            "Directory.Packages.props": (
                "<Project><ItemGroup>\n"
                '  <PackageVersion Include="Serilog" Version="3.0.0" />\n'
                '  <PackageVersion Include="ClosedXML" Version="0.104.2" />\n'
                "</ItemGroup></Project>\n"
            ),
            "src/Directory.Packages.props": (
                "<Project><ItemGroup>\n"
                '  <PackageVersion Include="Serilog" Version="3.1.1" />\n'
                "</ItemGroup></Project>\n"
            ),
            "src/App/App.csproj": (
                "<Project><ItemGroup>\n"
                '  <PackageReference Include="Serilog" />\n'
                '  <PackageReference Include="ClosedXML" />\n'
                '  <PackageReference Include="NoVersionPkg" />\n'
                "</ItemGroup></Project>\n"
            ),
            "src/App/Services/Report/Exporter.cs": (
                "using ClosedXML.Excel;\n"
                "namespace App.Services.Report;\n"
                "public class Exporter {}\n"
            ),
        }
        rules = [{"pattern": "**/Services/Report/**", "module": "Report"}]
        graph = self._link_with_cfg(files, rules, ["Report"])

        self.assertIn("externalDependencies", graph)
        ext = graph["externalDependencies"]
        by_name = {p["name"]: p for p in ext["packages"]}
        self.assertEqual([p["name"] for p in ext["packages"]], ["ClosedXML", "NoVersionPkg", "Serilog"])
        self.assertEqual(by_name["Serilog"]["version"], "3.1.1")
        self.assertEqual(by_name["ClosedXML"]["version"], "0.104.2")
        self.assertEqual(by_name["NoVersionPkg"]["version"], "")
        self.assertEqual(by_name["ClosedXML"]["projects"], ["src/App/App.csproj"])
        self.assertEqual(by_name["ClosedXML"]["modules"], ["Report"])
        self.assertEqual(by_name["ClosedXML"]["fileCount"], 1)
        self.assertFalse(by_name["ClosedXML"]["global"])

    def test_matching_cs_global_alias_razor_namespace_map_and_unmatched(self):
        files = {
            "src/App.csproj": (
                "<Project><ItemGroup>\n"
                '  <PackageReference Include="ClosedXML" Version="0.104.2" />\n'
                '  <PackageReference Include="MailKit" Version="4.3.0" />\n'
                '  <PackageReference Include="Newtonsoft.Json" Version="13.0.3" />\n'
                '  <PackageReference Include="Microsoft.EntityFrameworkCore" Version="8.0.0" />\n'
                '  <PackageReference Include="Humanizer.Core" Version="2.14.1" />\n'
                '  <PackageReference Include="UnusedPkg" Version="1.0.0" />\n'
                "</ItemGroup></Project>\n"
            ),
            "src/Infrastructure/GlobalUsings.cs": (
                "global using Microsoft.EntityFrameworkCore;\n"
            ),
            "src/Services/Report/ExcelExporter.cs": (
                "using ClosedXML.Excel;\n"
                "using Smtp = MailKit.Net.Smtp.SmtpClient;\n"
                "namespace App.Services.Report;\n"
                "public class ExcelExporter {}\n"
            ),
            "src/Services/Billing/InvoiceFormatter.cs": (
                "using Humanizer;\n"
                "namespace App.Services.Billing;\n"
                "public class InvoiceFormatter {}\n"
            ),
            "src/Views/Billing/Index.cshtml": (
                "@using Newtonsoft.Json\n"
                "@using Humanizer.Localisation\n"
                "<h1>Billing</h1>\n"
            ),
        }
        rules = [
            {"pattern": "**/Infrastructure/**", "module": "Infrastructure"},
            {"pattern": "**/Services/Report/**", "module": "Report"},
            {"pattern": "**/Services/Billing/**", "module": "Billing"},
            {"pattern": "**/Views/Billing/**", "module": "Billing"},
        ]
        graph = self._link_with_cfg(
            files,
            rules,
            ["Infrastructure", "Report", "Billing"],
            external_ns_map={"Humanizer.Core": ["Humanizer"]},
        )

        self.assertIn("externalNamespaceMap", modmap.DEFAULT_CFG)
        ext = graph["externalDependencies"]
        by_name = {p["name"]: p for p in ext["packages"]}

        # C# using
        self.assertEqual(by_name["ClosedXML"]["modules"], ["Report"])
        self.assertEqual(by_name["ClosedXML"]["fileCount"], 1)
        self.assertFalse(by_name["ClosedXML"]["global"])

        # C# alias using
        self.assertEqual(by_name["MailKit"]["modules"], ["Report"])
        self.assertEqual(by_name["MailKit"]["fileCount"], 1)
        self.assertFalse(by_name["MailKit"]["global"])

        # global using
        self.assertEqual(by_name["Microsoft.EntityFrameworkCore"]["modules"], ["Infrastructure"])
        self.assertEqual(by_name["Microsoft.EntityFrameworkCore"]["fileCount"], 1)
        self.assertTrue(by_name["Microsoft.EntityFrameworkCore"]["global"])

        # Razor @using
        self.assertEqual(by_name["Newtonsoft.Json"]["modules"], ["Billing"])
        self.assertEqual(by_name["Newtonsoft.Json"]["fileCount"], 1)
        self.assertFalse(by_name["Newtonsoft.Json"]["global"])

        # externalNamespaceMap matching both C# and Razor in same module
        self.assertEqual(by_name["Humanizer.Core"]["modules"], ["Billing"])
        self.assertEqual(by_name["Humanizer.Core"]["fileCount"], 2)
        self.assertFalse(by_name["Humanizer.Core"]["global"])

        # Unmatched package
        self.assertEqual(by_name["UnusedPkg"]["modules"], [])
        self.assertEqual(by_name["UnusedPkg"]["fileCount"], 0)
        self.assertFalse(by_name["UnusedPkg"]["global"])

        # byModule sorted output
        self.assertEqual(list(ext["byModule"].keys()), ["Billing", "Infrastructure", "Report"])
        self.assertEqual(ext["byModule"]["Billing"], ["Humanizer.Core", "Newtonsoft.Json"])
        self.assertEqual(ext["byModule"]["Infrastructure"], ["Microsoft.EntityFrameworkCore"])
        self.assertEqual(ext["byModule"]["Report"], ["ClosedXML", "MailKit"])


class TestCustomRulesAndValidation(unittest.TestCase):
    def _link_with_rules(self, file_map, rules_cfg, modules, custom_rules):
        facts = {p: modmap.extract_file(p, txt) for p, txt in file_map.items()}
        cfg = modmap.load_cfg(tempfile.gettempdir(), "")
        cfg["rules"] = rules_cfg
        cfg["modules"] = [{"name": m, "responsibility": ""} for m in modules]
        cfg["customRules"] = custom_rules
        graph, _ = modmap.link(facts, cfg, [])
        return graph

    def test_default_cfg_has_custom_rules_and_baseline_ref(self):
        self.assertIn("customRules", modmap.DEFAULT_CFG)
        self.assertEqual(modmap.DEFAULT_CFG["customRules"], [])
        self.assertIn("baselineRef", modmap.DEFAULT_CFG)
        self.assertEqual(modmap.DEFAULT_CFG["baselineRef"], "")

    def test_validate_custom_rules_rejects_malformed(self):
        import rules  # noqa: E402

        base_mods = [{"name": "Orders", "responsibility": ""}, {"name": "Billing", "responsibility": ""}]

        # Valid rules pass
        valid_cfg = {
            "modules": base_mods,
            "customRules": [
                {"id": "R-EDGE", "kind": "forbid-edge", "fromModule": "Orders", "toModule": "Billing", "severity": "error"},
                {"id": "R-DB", "kind": "forbid-dbcontext", "fromModule": "Orders", "dbContext": "AppDbContext", "access": "write"},
                {"id": "R-FAN", "kind": "max-fan-out", "module": "*", "limit": 5},
            ],
        }
        self.assertEqual(rules.validate_custom_rules(valid_cfg), [])

        # Invalid kind
        errs = rules.validate_custom_rules({
            "modules": base_mods,
            "customRules": [{"id": "R1", "kind": "unknown-kind"}],
        })
        self.assertTrue(len(errs) > 0)

        # Unknown fromModule
        errs = rules.validate_custom_rules({
            "modules": base_mods,
            "customRules": [{"id": "R2", "kind": "forbid-edge", "fromModule": "Ghost", "toModule": "Billing"}],
        })
        self.assertTrue(len(errs) > 0)

        # Duplicate id
        errs = rules.validate_custom_rules({
            "modules": base_mods,
            "customRules": [
                {"id": "DUP", "kind": "forbid-edge", "fromModule": "Orders", "toModule": "Billing"},
                {"id": "DUP", "kind": "max-fan-out", "module": "Orders", "limit": 3},
            ],
        })
        self.assertTrue(len(errs) > 0)

        # limit <= 0
        errs = rules.validate_custom_rules({
            "modules": base_mods,
            "customRules": [{"id": "R3", "kind": "max-fan-out", "module": "Orders", "limit": 0}],
        })
        self.assertTrue(len(errs) > 0)

        # limit = True (bool is a subclass of int in Python!)
        errs = rules.validate_custom_rules({
            "modules": base_mods,
            "customRules": [{"id": "R4", "kind": "max-fan-out", "module": "Orders", "limit": True}],
        })
        self.assertTrue(len(errs) > 0)

    def test_cli_build_exits_1_on_invalid_custom_rule(self):
        tmp = tempfile.mkdtemp()
        try:
            os.makedirs(os.path.join(tmp, "Services", "Orders"))
            with open(os.path.join(tmp, "Services", "Orders", "OrderService.cs"), "w", encoding="utf-8") as fh:
                fh.write("namespace App.Orders;\npublic class OrderService {}\n")
            cfg = {
                "project": "TestInvalidRules",
                "modules": [{"name": "Orders", "responsibility": ""}],
                "rules": [{"pattern": "**/Services/Orders/**", "module": "Orders"}],
                "customRules": [{"id": "BAD", "kind": "not-a-kind"}],
            }
            cfg_path = os.path.join(tmp, "module-map.config.json")
            with open(cfg_path, "w", encoding="utf-8") as fh:
                json.dump(cfg, fh)

            env = {**os.environ, "PYTHONUTF8": "1"}
            r = subprocess.run(
                [sys.executable, os.path.join(HERE, "modmap.py"), "build", "--repo", tmp, "--config", cfg_path],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                env=env,
            )
            self.assertEqual(r.returncode, 1)
            self.assertTrue(len(r.stderr.strip()) > 0)
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    def test_forbid_edge_also_types_concrete_only_and_exclude_patterns(self):
        import rules  # noqa: E402

        nodes = [
            {"id": "module:A", "name": "A", "level": "L1", "module": "A"},
            {"id": "module:B", "name": "B", "level": "L1", "module": "B"},
            {"id": "csharp:A.Svc", "name": "Svc", "level": "L2", "module": "A", "path": "App/Services/A/Svc.cs", "isInterface": False},
            {"id": "csharp:A.LegacySvc", "name": "LegacySvc", "level": "L2", "module": "A", "path": "App/Services/A/Legacy/LegacySvc.cs", "isInterface": False},
            {"id": "csharp:B.Concrete", "name": "Concrete", "level": "L2", "module": "B", "path": "App/Services/B/Concrete.cs", "isInterface": False},
            {"id": "csharp:B.Iface", "name": "Iface", "level": "L2", "module": "B", "path": "App/Services/B/Iface.cs", "isInterface": True},
        ]
        edges = [
            # Primary type is DI注入, alsoTypes contains 呼叫 -> must match edgeTypes=["呼叫"]
            {"id": "edge:00001", "source": "csharp:A.Svc", "target": "csharp:B.Concrete", "type": "DI注入", "alsoTypes": ["呼叫"], "viaInterface": False, "count": 2, "evidence": ["App/Services/A/Svc.cs:10", "App/Services/A/Svc.cs:20"]},
            # Interface edge -> must be skipped when concreteOnly=True
            {"id": "edge:00002", "source": "csharp:A.Svc", "target": "csharp:B.Iface", "type": "呼叫", "viaInterface": True, "count": 1, "evidence": ["App/Services/A/Svc.cs:15"]},
            # Excluded by excludePatterns
            {"id": "edge:00003", "source": "csharp:A.LegacySvc", "target": "csharp:B.Concrete", "type": "呼叫", "viaInterface": False, "count": 1, "evidence": ["App/Services/A/Legacy/LegacySvc.cs:8"]},
        ]
        cfg = {
            "modules": [{"name": "A"}, {"name": "B"}],
            "customRules": [
                {
                    "id": "NO-A-TO-B-CALL",
                    "description": "A 不得直接呼叫 B 具象類別",
                    "kind": "forbid-edge",
                    "severity": "error",
                    "fromModule": "A",
                    "toModule": "B",
                    "edgeTypes": ["呼叫"],
                    "concreteOnly": True,
                    "excludePatterns": ["**/Legacy/**"],
                }
            ],
        }
        findings = rules.evaluate_custom_rules(cfg, nodes, edges, [], modmap.glob_re)
        self.assertEqual(len(findings), 1)
        f = findings[0]
        self.assertEqual(f["ruleId"], "NO-A-TO-B-CALL")
        self.assertEqual(f["severity"], "error")
        self.assertEqual(f["kind"], "forbid-edge")
        self.assertEqual(f["source"], "csharp:A.Svc")
        self.assertEqual(f["target"], "csharp:B.Concrete")
        self.assertEqual(f["sourceModule"], "A")
        self.assertEqual(f["targetModule"], "B")
        self.assertEqual(f["evidence"], ["App/Services/A/Svc.cs:10", "App/Services/A/Svc.cs:20"])

    def test_forbid_dbcontext_write_catches_chained_and_savechanges_ignores_materialized(self):
        files = {
            "App/Data/AppDbContext.cs": (
                "namespace App.Data;\n"
                "public class Row { public int Id { get; set; } }\n"
                "public class AppDbContext : DbContext\n"
                "{\n"
                "    public DbSet<Row> Rows { get; set; }\n"
                "}\n"
            ),
            "App/Services/Reports/ChainedWriter.cs": (
                "using App.Data;\n"
                "namespace App.Services.Reports;\n"
                "public class ChainedWriter\n"
                "{\n"
                "    private readonly AppDbContext _db;\n"
                "    public ChainedWriter(AppDbContext db) { _db = db; }\n"
                "    public int Foo(int a, int b) => a + b;\n"
                "    public void DeleteRows()\n"
                "    {\n"
                "        _db.Rows\n"
                "            .Where(r => r.Id == Foo(1, 2))\n"
                "            .ExecuteDeleteAsync();\n"
                "    }\n"
                "}\n"
            ),
            "App/Services/Reports/DirectSaver.cs": (
                "using App.Data;\n"
                "namespace App.Services.Reports;\n"
                "public class DirectSaver\n"
                "{\n"
                "    private readonly AppDbContext _db;\n"
                "    public DirectSaver(AppDbContext db) { _db = db; }\n"
                "    public void Save() { _db.SaveChangesAsync(); }\n"
                "}\n"
            ),
            "App/Services/Reports/MaterializedReader.cs": (
                "using App.Data;\n"
                "namespace App.Services.Reports;\n"
                "public class MaterializedReader\n"
                "{\n"
                "    private readonly AppDbContext _db;\n"
                "    public MaterializedReader(AppDbContext db) { _db = db; }\n"
                "    public void ReadOnly(Row x) { _db.Rows.ToList().Remove(x); }\n"
                "}\n"
            ),
        }
        rules_cfg = [
            {"pattern": "**/Data/**", "module": "Data"},
            {"pattern": "**/Services/Reports/**", "module": "Reports"},
        ]
        custom_rules = [
            {
                "id": "NO-REPORT-DB-WRITE",
                "description": "Reports 模組不得寫入 AppDbContext",
                "kind": "forbid-dbcontext",
                "severity": "error",
                "fromModule": "Reports",
                "dbContext": "AppDbContext",
                "access": "write",
            }
        ]
        graph = self._link_with_rules(files, rules_cfg, ["Data", "Reports"], custom_rules)
        findings = graph["customRuleFindings"]
        sources = [f["source"] for f in findings]
        self.assertEqual(
            sources,
            [
                "csharp:App.Services.Reports.ChainedWriter",
                "csharp:App.Services.Reports.DirectSaver",
            ],
        )
        self.assertNotIn("csharp:App.Services.Reports.MaterializedReader", sources)
        self.assertEqual(graph["summary"]["customRuleFindingCount"], 2)
        self.assertEqual(graph["summary"]["customRuleErrorCount"], 2)

    def test_forbid_dbcontext_any_catches_di_injection_without_dbset_call(self):
        files = {
            "App/Data/AppDbContext.cs": (
                "namespace App.Data;\n"
                "public class Row {}\n"
                "public class AppDbContext : DbContext\n"
                "{\n"
                "    public DbSet<Row> Rows { get; set; }\n"
                "}\n"
            ),
            "App/Services/Billing/DiOnlyService.cs": (
                "using App.Data;\n"
                "namespace App.Services.Billing;\n"
                "public class DiOnlyService\n"
                "{\n"
                "    private readonly AppDbContext _db;\n"
                "    public DiOnlyService(AppDbContext db) { _db = db; }\n"
                "}\n"
            ),
        }
        rules_cfg = [
            {"pattern": "**/Data/**", "module": "Data"},
            {"pattern": "**/Services/Billing/**", "module": "Billing"},
        ]
        custom_rules = [
            {
                "id": "NO-BILLING-DB",
                "description": "Billing 模組不得接觸 AppDbContext",
                "kind": "forbid-dbcontext",
                "severity": "observation",
                "fromModule": "Billing",
                "dbContext": "AppDbContext",
                "access": "any",
            }
        ]
        graph = self._link_with_rules(files, rules_cfg, ["Data", "Billing"], custom_rules)
        findings = graph["customRuleFindings"]
        self.assertEqual(len(findings), 1)
        self.assertEqual(findings[0]["source"], "csharp:App.Services.Billing.DiOnlyService")
        self.assertEqual(findings[0]["target"], "csharp:App.Data.AppDbContext")
        self.assertEqual(findings[0]["severity"], "observation")
        self.assertEqual(graph["summary"]["customRuleFindingCount"], 1)
        self.assertEqual(graph["summary"]["customRuleErrorCount"], 0)

    def test_max_fan_out_and_deterministic_sorting(self):
        import rules  # noqa: E402

        nodes = [
            {"id": "module:App", "name": "App", "level": "L1", "module": "App"},
            {"id": "csharp:App.BigB", "name": "BigB", "level": "L2", "module": "App", "path": "App/BigB.cs", "isInterface": False},
            {"id": "csharp:App.BigA", "name": "BigA", "level": "L2", "module": "App", "path": "App/BigA.cs", "isInterface": False},
            {"id": "csharp:App.Small", "name": "Small", "level": "L2", "module": "App", "path": "App/Small.cs", "isInterface": False},
            {"id": "csharp:App.T1", "name": "T1", "level": "L2", "module": "App", "path": "App/T1.cs", "isInterface": False},
            {"id": "csharp:App.T2", "name": "T2", "level": "L2", "module": "App", "path": "App/T2.cs", "isInterface": False},
            {"id": "csharp:App.T3", "name": "T3", "level": "L2", "module": "App", "path": "App/T3.cs", "isInterface": False},
            {"id": "view:Views/Index.cshtml", "name": "Index", "level": "L2", "module": "App", "path": "Views/Index.cshtml", "isInterface": False},
        ]
        edges = [
            # BigB -> T1, T2, T3 (3 code targets)
            {"id": "edge:1", "source": "csharp:App.BigB", "target": "csharp:App.T1", "type": "呼叫", "viaInterface": False, "count": 1, "evidence": ["App/BigB.cs:1"]},
            {"id": "edge:2", "source": "csharp:App.BigB", "target": "csharp:App.T2", "type": "DI注入", "viaInterface": False, "count": 1, "evidence": ["App/BigB.cs:2"]},
            {"id": "edge:3", "source": "csharp:App.BigB", "target": "csharp:App.T3", "type": "型別引用", "viaInterface": False, "count": 1, "evidence": ["App/BigB.cs:3"]},
            # BigA -> T1, T2, T3 (3 code targets, plus duplicate edge to T1 should only count once)
            {"id": "edge:4", "source": "csharp:App.BigA", "target": "csharp:App.T1", "type": "DI注入", "viaInterface": False, "count": 1, "evidence": ["App/BigA.cs:1"]},
            {"id": "edge:5", "source": "csharp:App.BigA", "target": "csharp:App.T1", "type": "呼叫", "viaInterface": False, "count": 1, "evidence": ["App/BigA.cs:2"]},
            {"id": "edge:6", "source": "csharp:App.BigA", "target": "csharp:App.T2", "type": "呼叫", "viaInterface": False, "count": 1, "evidence": ["App/BigA.cs:3"]},
            {"id": "edge:7", "source": "csharp:App.BigA", "target": "csharp:App.T3", "type": "呼叫", "viaInterface": False, "count": 1, "evidence": ["App/BigA.cs:4"]},
            # Small -> T1, T2 (2 code targets) + View渲染 + 資料庫映射 (excluded) => actual == 2 <= limit(2)
            {"id": "edge:8", "source": "csharp:App.Small", "target": "csharp:App.T1", "type": "呼叫", "viaInterface": False, "count": 1, "evidence": ["App/Small.cs:1"]},
            {"id": "edge:9", "source": "csharp:App.Small", "target": "csharp:App.T2", "type": "呼叫", "viaInterface": False, "count": 1, "evidence": ["App/Small.cs:2"]},
            {"id": "edge:10", "source": "csharp:App.Small", "target": "view:Views/Index.cshtml", "type": "View渲染", "viaInterface": False, "count": 1, "evidence": ["App/Small.cs:3"]},
            {"id": "edge:11", "source": "csharp:App.Small", "target": "csharp:App.T3", "type": "資料庫映射", "viaInterface": False, "count": 1, "evidence": ["App/Small.cs:4"]},
        ]
        cfg = {
            "modules": [{"name": "App"}],
            "customRules": [
                {"id": "MAX-OUT", "description": "單類別出度限制", "kind": "max-fan-out", "module": "App", "limit": 2}
            ],
        }
        findings = rules.evaluate_custom_rules(cfg, nodes, edges, [], modmap.glob_re)
        self.assertEqual([f["source"] for f in findings], ["csharp:App.BigA", "csharp:App.BigB"])
        for f in findings:
            self.assertIsNone(f["target"])
            self.assertIsNone(f["targetModule"])
            self.assertEqual(f["actual"], 3)
            self.assertEqual(f["detail"], "出度 3 超過上限 2")

    def test_validate_graph_triggers_m02_and_r01(self):
        tmp = tempfile.mkdtemp()
        try:
            g = {
                "schemaVersion": "2.0",
                "modules": [{"name": "App", "responsibility": ""}],
                "nodes": [
                    {"id": "module:App", "name": "App", "level": "L1", "module": "App", "fileCount": 1, "loc": 10, "tags": []},
                    {"id": "csharp:App.A", "name": "A", "level": "L2", "kind": "Service", "module": "App", "path": "App/A.cs", "loc": 10, "typeLoc": 10, "isInterface": False, "tags": []},
                ],
                "edges": [],
                "unresolvedDependencies": [],
                "cycleAnalysis": {},
                "summary": {},
                "moduleMetrics": [
                    {"module": "App", "instability": 1.5, "abstractness": 0.0, "distance": 0.5}
                ],
                "customRuleFindings": [
                    {"ruleId": "NO-DB-WRITE", "severity": "error", "kind": "forbid-dbcontext", "source": "csharp:App.A", "target": "csharp:Db"}
                ],
            }
            gpath = os.path.join(tmp, "graph.json")
            with open(gpath, "w", encoding="utf-8") as fh:
                json.dump(g, fh, ensure_ascii=False)

            env = {**os.environ, "PYTHONUTF8": "1"}
            r = subprocess.run(
                [sys.executable, os.path.join(HERE, "validate_graph.py"), gpath, "--format", "json"],
                capture_output=True,
                text=True,
                encoding="utf-8",
                env=env,
            )
            self.assertTrue(r.stdout.strip(), f"validate_graph.py produced empty stdout; stderr={r.stderr}")
            out = json.loads(r.stdout)
            codes = {(item["level"], item["code"]) for item in out["results"]}
            self.assertIn(("WARN", "M02"), codes)
            self.assertIn(("WARN", "R01"), codes)

            # Also verify M02 fires when moduleMetrics is missing in schemaVersion 2.0
            del g["moduleMetrics"]
            g["customRuleFindings"] = []
            with open(gpath, "w", encoding="utf-8") as fh:
                json.dump(g, fh, ensure_ascii=False)
            r2 = subprocess.run(
                [sys.executable, os.path.join(HERE, "validate_graph.py"), gpath, "--format", "json"],
                capture_output=True,
                text=True,
                encoding="utf-8",
                env=env,
            )
            self.assertTrue(r2.stdout.strip(), f"validate_graph.py produced empty stdout; stderr={r2.stderr}")
            out2 = json.loads(r2.stdout)
            codes2 = {(item["level"], item["code"]) for item in out2["results"]}
            self.assertIn(("WARN", "M02"), codes2)
            self.assertNotIn(("WARN", "R01"), codes2)
        finally:
            shutil.rmtree(tmp, ignore_errors=True)


class TestQuerySubcommand(unittest.TestCase):
    def _run_modmap(self, *cli_args):
        env = {**os.environ, "PYTHONUTF8": "1"}
        return subprocess.run(
            [sys.executable, os.path.join(HERE, "modmap.py"), *cli_args],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            env=env,
        )

    def _git(self, repo, *git_args):
        r = subprocess.run(
            ["git", "-C", repo, *git_args],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
        if r.returncode != 0:
            raise RuntimeError(f"git {' '.join(git_args)} failed: {r.stderr}")
        return r.stdout

    def _write(self, repo, rel_path, content):
        full = os.path.join(repo, rel_path.replace("/", os.sep))
        os.makedirs(os.path.dirname(full), exist_ok=True)
        with open(full, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(content)

    def _make_sample_repo(self, with_git=False):
        tmp = tempfile.mkdtemp()
        self._write(
            tmp,
            "App/Services/Shared/Clock.cs",
            (
                "namespace Demo.Shared;\n"
                "public interface IClock { int Now(); }\n"
                "public class SystemClock : IClock { public int Now() => 1; }\n"
            ),
        )
        self._write(
            tmp,
            "App/Services/Report/ReportService.cs",
            (
                "using Demo.Shared;\n"
                "namespace Demo.Report;\n"
                "public interface IReportService { int Run(); }\n"
                "public class ReportService : IReportService\n"
                "{\n"
                "    private readonly IClock _clock;\n"
                "    public ReportService(IClock clock) { _clock = clock; }\n"
                "    public int Run() => _clock.Now();\n"
                "}\n"
            ),
        )
        self._write(
            tmp,
            "App/Controllers/ReportController.cs",
            (
                "using Demo.Report;\n"
                "namespace Demo.Controllers;\n"
                "public class ReportController\n"
                "{\n"
                "    private readonly IReportService _svc;\n"
                "    public ReportController(IReportService svc) { _svc = svc; }\n"
                "    public int Index() => _svc.Run();\n"
                "}\n"
            ),
        )
        self._write(
            tmp,
            "App/Models/Report.cs",
            (
                "namespace Demo.Models;\n"
                "public class Report { public int Id { get; set; } }\n"
            ),
        )
        self._write(
            tmp,
            "App/Services/Report/OrphanHelper.cs",
            (
                "namespace Demo.Report;\n"
                "public class OrphanHelper { public int Value() => 42; }\n"
            ),
        )
        self._write(
            tmp,
            "App/Program.cs",
            (
                "var builder = WebApplication.CreateBuilder(args);\n"
                "var app = builder.Build();\n"
            ),
        )
        cfg = {
            "project": "QueryDemo",
            "modules": [
                {"name": "Shared", "responsibility": ""},
                {"name": "Report", "responsibility": ""},
                {"name": "Infrastructure", "responsibility": ""},
            ],
            "rules": [
                {"pattern": "**/Program.cs", "module": "Infrastructure"},
                {"pattern": "**/Services/Shared/**", "module": "Shared"},
                {"pattern": "**/Services/Report/**", "module": "Report"},
                {"pattern": "**/Controllers/ReportController.cs", "module": "Report"},
                {"pattern": "**/Models/**", "module": "Shared"},
            ],
        }
        self._write(tmp, "module-map.config.json", json.dumps(cfg, ensure_ascii=False, indent=2))
        if with_git:
            self._git(tmp, "init", "-b", "main")
            self._git(tmp, "config", "user.email", "test@example.com")
            self._git(tmp, "config", "user.name", "Test User")
            self._git(tmp, "add", ".")
            self._git(tmp, "commit", "-m", "initial")
        return tmp

    def test_query_single_target_di_aware_upstream(self):
        tmp = self._make_sample_repo(with_git=False)
        try:
            rb = self._run_modmap("build", "--repo", tmp)
            self.assertEqual(rb.returncode, 0, rb.stdout + rb.stderr)

            r = self._run_modmap("query", "SystemClock", "--repo", tmp, "--format", "json")
            self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
            data = json.loads(r.stdout)
            upstream_ids = [item["id"] for item in data["upstream"]]
            self.assertIn("csharp:Demo.Report.ReportService", upstream_ids)
            self.assertGreaterEqual(data["blastRadius"]["transitiveFanIn"], 1)
            self.assertIn("Report", data["blastRadius"]["affectedModules"])
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    def test_query_interface_forward_deps_includes_di_implementation(self):
        tmp = self._make_sample_repo(with_git=False)
        try:
            rb = self._run_modmap("build", "--repo", tmp)
            self.assertEqual(rb.returncode, 0, rb.stdout + rb.stderr)

            r = self._run_modmap("query", "IClock", "--deps", "--repo", tmp, "--format", "json")
            self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
            data = json.loads(r.stdout)
            downstream_by_id = {item["id"]: item for item in data["downstream"]}
            self.assertIn("csharp:Demo.Shared.SystemClock", downstream_by_id)
            sc = downstream_by_id["csharp:Demo.Shared.SystemClock"]
            self.assertEqual(sc["hop"], 0)
            self.assertIn("DI實作", sc["edgeTypes"])

            r_md = self._run_modmap("query", "IClock", "--deps", "--repo", tmp)
            self.assertEqual(r_md.returncode, 0, r_md.stdout + r_md.stderr)
            self.assertIn("SystemClock", r_md.stdout)
            self.assertIn("DI實作", r_md.stdout)
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    def test_query_orphans_di_aware_and_exclusions(self):
        tmp = self._make_sample_repo(with_git=False)
        try:
            rb = self._run_modmap("build", "--repo", tmp)
            self.assertEqual(rb.returncode, 0, rb.stdout + rb.stderr)

            # Inject synthetic conventionalLoad and hostType nodes into graph to verify exclusion
            gpath = os.path.join(tmp, "docs", "module-map", "module-graph.json")
            with open(gpath, encoding="utf-8") as fh:
                g = json.load(fh)
            g["nodes"].append({
                "id": "view:Views/Shared/_Layout.cshtml",
                "name": "_Layout",
                "level": "L2",
                "kind": "View",
                "module": "Shared",
                "path": "App/Views/Shared/_Layout.cshtml",
                "conventionalLoad": True,
            })
            g["nodes"].append({
                "id": "csharp:Demo.Report.NestedDto",
                "name": "NestedDto",
                "level": "L2",
                "kind": "Model",
                "module": "Report",
                "path": "App/Services/Report/ReportService.cs",
                "hostType": "csharp:Demo.Report.ReportService",
            })
            with open(gpath, "w", encoding="utf-8") as fh:
                json.dump(g, fh, ensure_ascii=False)

            r = self._run_modmap("query", "--orphans", "--repo", tmp, "--format", "json")
            self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
            data = json.loads(r.stdout)
            orphan_ids = {item["id"] for item in data["orphans"]}
            orphan_names = {item["name"] for item in data["orphans"]}

            self.assertNotIn("csharp:Demo.Shared.SystemClock", orphan_ids)
            self.assertNotIn("csharp:Demo.Report.ReportService", orphan_ids)
            self.assertNotIn("ReportController", orphan_names)
            self.assertNotIn("Program", orphan_names)
            self.assertNotIn("view:Views/Shared/_Layout.cshtml", orphan_ids)
            self.assertNotIn("csharp:Demo.Report.NestedDto", orphan_ids)
            self.assertIn("csharp:Demo.Report.OrphanHelper", orphan_ids)
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    def test_query_same_name_collision_defaults_to_l1_with_notice(self):
        tmp = self._make_sample_repo(with_git=False)
        try:
            rb = self._run_modmap("build", "--repo", tmp)
            self.assertEqual(rb.returncode, 0, rb.stdout + rb.stderr)

            r_md = self._run_modmap("query", "Report", "--repo", tmp)
            self.assertEqual(r_md.returncode, 0, r_md.stdout + r_md.stderr)
            self.assertIn("Demo.Models.Report", r_md.stdout)

            r_json = self._run_modmap("query", "Report", "--repo", tmp, "--format", "json")
            self.assertEqual(r_json.returncode, 0, r_json.stdout + r_json.stderr)
            data = json.loads(r_json.stdout)
            self.assertEqual(data["target"]["level"], "L1")
            self.assertEqual(data["target"]["id"], "module:Report")
            self.assertIn("csharp:Demo.Models.Report", data["sameNameTypes"])
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    def test_query_changed_without_base_ref_exits_1(self):
        tmp = self._make_sample_repo(with_git=True)
        try:
            rb = self._run_modmap("build", "--repo", tmp)
            self.assertEqual(rb.returncode, 0, rb.stdout + rb.stderr)

            r = self._run_modmap("query", "--changed", "--repo", tmp)
            self.assertEqual(r.returncode, 1)
            combined = r.stdout + r.stderr
            self.assertTrue("baselineRef" in combined or "--changed" in combined)
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    def test_query_changed_catches_modified_and_deleted_file_callers(self):
        tmp = self._make_sample_repo(with_git=True)
        try:
            # Add a helper in Shared and a caller in Report on main
            self._write(
                tmp,
                "App/Services/Shared/LegacyUtil.cs",
                "namespace Demo.Shared;\npublic class LegacyUtil { public static int Calc() => 7; }\n",
            )
            self._write(
                tmp,
                "App/Services/Report/LegacyConsumer.cs",
                (
                    "using Demo.Shared;\n"
                    "namespace Demo.Report;\n"
                    "public class LegacyConsumer { public int Use() => LegacyUtil.Calc(); }\n"
                ),
            )
            self._git(tmp, "add", ".")
            self._git(tmp, "commit", "-m", "add legacy util and consumer")

            # Create feature branch: modify Clock.cs and delete LegacyUtil.cs
            self._git(tmp, "checkout", "-b", "feat/refactor")
            self._write(
                tmp,
                "App/Services/Shared/Clock.cs",
                (
                    "namespace Demo.Shared;\n"
                    "public interface IClock { int Now(); }\n"
                    "public class SystemClock : IClock { public int Now() => 2; }\n"
                ),
            )
            os.remove(os.path.join(tmp, "App", "Services", "Shared", "LegacyUtil.cs"))
            self._git(tmp, "add", "-A")
            self._git(tmp, "commit", "-m", "modify clock and delete legacy util")

            rb = self._run_modmap("build", "--repo", tmp)
            self.assertEqual(rb.returncode, 0, rb.stdout + rb.stderr)

            r = self._run_modmap("query", "--changed", "main", "--repo", tmp, "--format", "json")
            self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
            data = json.loads(r.stdout)

            changed_ids = {n["id"] for n in data["changedNodes"]}
            deleted_ids = {n["id"] for n in data["deletedOrRenamedNodes"]}
            caller_ids = {
                item["id"]
                for items in data["upstreamByHop"].values()
                for item in items
            }

            self.assertIn("csharp:Demo.Shared.SystemClock", changed_ids)
            self.assertIn("csharp:Demo.Shared.LegacyUtil", deleted_ids)
            self.assertIn("csharp:Demo.Report.ReportService", caller_ids)
            self.assertIn("csharp:Demo.Report.LegacyConsumer", caller_ids)
            self.assertIn("Report", data["affectedModules"])
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    def test_query_stale_graph_warning_after_cs_modification(self):
        tmp = self._make_sample_repo(with_git=True)
        try:
            rb = self._run_modmap("build", "--repo", tmp)
            self.assertEqual(rb.returncode, 0, rb.stdout + rb.stderr)

            # Modify a tracked .cs file after build
            self._write(
                tmp,
                "App/Services/Report/OrphanHelper.cs",
                "namespace Demo.Report;\npublic class OrphanHelper { public int Value() => 99; }\n",
            )

            r_md = self._run_modmap("query", "SystemClock", "--repo", tmp)
            self.assertEqual(r_md.returncode, 0, r_md.stdout + r_md.stderr)
            self.assertIn("⚠ 注意：module-graph.json 基準為", r_md.stdout)

            r_json = self._run_modmap("query", "SystemClock", "--repo", tmp, "--format", "json")
            self.assertEqual(r_json.returncode, 0, r_json.stdout + r_json.stderr)
            data = json.loads(r_json.stdout)
            self.assertTrue(data["stale"])
            self.assertTrue(len(data["graphCommit"]) >= 7)
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    def test_query_ambiguous_substring_exits_1_with_candidates(self):
        tmp = self._make_sample_repo(with_git=False)
        try:
            rb = self._run_modmap("build", "--repo", tmp)
            self.assertEqual(rb.returncode, 0, rb.stdout + rb.stderr)

            r = self._run_modmap("query", "Clock", "--repo", tmp)
            self.assertEqual(r.returncode, 1)
            combined = r.stdout + r.stderr
            self.assertIn("IClock", combined)
            self.assertIn("SystemClock", combined)
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    def test_backward_compatible_cli_arg_order(self):
        tmp = self._make_sample_repo(with_git=True)
        try:
            rb = self._run_modmap("--repo", tmp, "build")
            self.assertEqual(rb.returncode, 0, rb.stdout + rb.stderr)

            rs1 = self._run_modmap("--repo", tmp, "status")
            self.assertIn(rs1.returncode, (0, 3), rs1.stdout + rs1.stderr)
            self.assertEqual(rs1.returncode, 0)

            rs2 = self._run_modmap("status", "--repo", tmp)
            self.assertEqual(rs2.returncode, 0, rs2.stdout + rs2.stderr)

            rq = self._run_modmap("--repo", tmp, "query", "--leaves", "--format", "json")
            self.assertEqual(rq.returncode, 0, rq.stdout + rq.stderr)
            data = json.loads(rq.stdout)
            self.assertIn("leaves", data)
        finally:
            shutil.rmtree(tmp, ignore_errors=True)


class TestRatchetGate(unittest.TestCase):
    def _run_modmap(self, *cli_args):
        env = {**os.environ, "PYTHONUTF8": "1"}
        return subprocess.run(
            [sys.executable, os.path.join(HERE, "modmap.py"), *cli_args],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            env=env,
        )

    def _git(self, repo, *git_args):
        r = subprocess.run(
            ["git", "-C", repo, *git_args],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
        if r.returncode != 0:
            raise RuntimeError(f"git {' '.join(git_args)} failed: {r.stderr}")
        return r.stdout

    def _write(self, repo, rel_path, content):
        full = os.path.join(repo, rel_path.replace("/", os.sep))
        os.makedirs(os.path.dirname(full), exist_ok=True)
        with open(full, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(content)

    def _make_business_repo(self, with_initial_obs=False):
        tmp = tempfile.mkdtemp()
        self._write(
            tmp,
            "App/Services/Billing/LegacyBilling.cs",
            "namespace Demo.Billing;\npublic class LegacyBilling { public int Calc() => 1; }\n",
        )
        self._write(
            tmp,
            "App/Services/Billing/NewBilling.cs",
            "namespace Demo.Billing;\npublic class NewBilling { public int Calc() => 2; }\n",
        )
        if with_initial_obs:
            order_cs = (
                "using Demo.Billing;\n"
                "namespace Demo.Orders;\n"
                "public class OrderService\n"
                "{\n"
                "    private readonly LegacyBilling _b;\n"
                "    public OrderService(LegacyBilling b) { _b = b; }\n"
                "    public int Run() => _b.Calc();\n"
                "}\n"
            )
        else:
            order_cs = (
                "namespace Demo.Orders;\n"
                "public class OrderService { public int Run() => 0; }\n"
            )
        self._write(tmp, "App/Services/Orders/OrderService.cs", order_cs)
        cfg = {
            "project": "RatchetDemo",
            "modules": [
                {"name": "Orders", "responsibility": ""},
                {"name": "Billing", "responsibility": ""},
            ],
            "rules": [
                {"pattern": "**/Services/Orders/**", "module": "Orders"},
                {"pattern": "**/Services/Billing/**", "module": "Billing"},
            ],
        }
        self._write(tmp, "module-map.config.json", json.dumps(cfg, ensure_ascii=False, indent=2))
        self._git(tmp, "init", "-b", "main")
        self._git(tmp, "config", "user.email", "test@example.com")
        self._git(tmp, "config", "user.name", "Test User")
        self._git(tmp, "add", ".")
        self._git(tmp, "commit", "-m", "initial")
        return tmp

    def test_idempotency_after_committing_degraded_graph(self):
        tmp = self._make_business_repo(with_initial_obs=False)
        try:
            self._git(tmp, "checkout", "-b", "feat")
            # Introduce a new Rule A observation (Orders -> Billing concrete)
            self._write(
                tmp,
                "App/Services/Orders/OrderService.cs",
                (
                    "using Demo.Billing;\n"
                    "namespace Demo.Orders;\n"
                    "public class OrderService\n"
                    "{\n"
                    "    private readonly LegacyBilling _b;\n"
                    "    public OrderService(LegacyBilling b) { _b = b; }\n"
                    "    public int Run() => _b.Calc();\n"
                    "}\n"
                ),
            )
            rb = self._run_modmap("build", "--repo", tmp)
            self.assertEqual(rb.returncode, 0, rb.stdout + rb.stderr)
            self._git(tmp, "add", "-f", ".")
            self._git(tmp, "commit", "-m", "degrade and commit refreshed graph")

            r1 = self._run_modmap("update", "--repo", tmp, "--fail-on-regression", "--baseline", "main")
            self.assertEqual(r1.returncode, 4, r1.stdout + r1.stderr)

            r2 = self._run_modmap("update", "--repo", tmp, "--fail-on-regression", "--baseline", "main")
            self.assertEqual(r2.returncode, 4, r2.stdout + r2.stderr)
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    def test_set_diff_swap_old_for_new_same_count_exits_4(self):
        tmp = self._make_business_repo(with_initial_obs=True)
        try:
            self._git(tmp, "checkout", "-b", "feat")
            # Fix old observation (LegacyBilling) and add 1 new observation (NewBilling): total count stays 1
            self._write(
                tmp,
                "App/Services/Orders/OrderService.cs",
                (
                    "using Demo.Billing;\n"
                    "namespace Demo.Orders;\n"
                    "public class OrderService\n"
                    "{\n"
                    "    private readonly NewBilling _b;\n"
                    "    public OrderService(NewBilling b) { _b = b; }\n"
                    "    public int Run() => _b.Calc();\n"
                    "}\n"
                ),
            )
            self._git(tmp, "add", ".")
            self._git(tmp, "commit", "-m", "swap observation")

            r1 = self._run_modmap("update", "--repo", tmp, "--fail-on-regression", "--baseline", "main")
            self.assertEqual(r1.returncode, 4, r1.stdout + r1.stderr)
            self.assertTrue(os.path.exists(os.path.join(tmp, "docs", "module-map", "changes.md")))

            # Run 2 immediately after Run 1 wrote docs/module-map/* must still exit 4 (idempotent)
            r2 = self._run_modmap("update", "--repo", tmp, "--fail-on-regression", "--baseline", "main")
            self.assertEqual(r2.returncode, 4, r2.stdout + r2.stderr)
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    def test_base_branch_self_comparison_head_tilde_1_and_missing_parent(self):
        tmp = self._make_business_repo(with_initial_obs=False)
        try:
            # Single commit on main (no HEAD~1): must exit 1
            r_no_parent = self._run_modmap("build", "--repo", tmp, "--fail-on-regression", "--baseline", "main")
            self.assertEqual(r_no_parent.returncode, 1, r_no_parent.stdout + r_no_parent.stderr)

            # Second commit on main introduces a regression, clean tree -> compares vs HEAD~1 -> exits 4
            self._write(
                tmp,
                "App/Services/Orders/OrderService.cs",
                (
                    "using Demo.Billing;\n"
                    "namespace Demo.Orders;\n"
                    "public class OrderService\n"
                    "{\n"
                    "    private readonly LegacyBilling _b;\n"
                    "    public OrderService(LegacyBilling b) { _b = b; }\n"
                    "    public int Run() => _b.Calc();\n"
                    "}\n"
                ),
            )
            self._git(tmp, "add", ".")
            self._git(tmp, "commit", "-m", "introduce regression on main")

            r1 = self._run_modmap("update", "--repo", tmp, "--fail-on-regression", "--baseline", "main")
            self.assertEqual(r1.returncode, 4, r1.stdout + r1.stderr)
            self.assertTrue(os.path.exists(os.path.join(tmp, "docs", "module-map", "changes.md")))

            # Run 2 immediately after Run 1 wrote docs/module-map/* must still exit 4 (idempotent)
            r2 = self._run_modmap("update", "--repo", tmp, "--fail-on-regression", "--baseline", "main")
            self.assertEqual(r2.returncode, 4, r2.stdout + r2.stderr)
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    def test_existing_violation_worsening_fan_out_and_intra_scc_edge(self):
        import query as qmod  # noqa: E402

        # (a) max-fan-out actual increases from 2 to 3
        base_fan = {
            "nodes": [],
            "edges": [],
            "cycleAnalysis": {},
            "architectureObservations": [],
            "customRuleFindings": [
                {
                    "ruleId": "MAX-OUT",
                    "severity": "error",
                    "kind": "max-fan-out",
                    "source": "csharp:App.BigSvc",
                    "target": None,
                    "sourceModule": "App",
                    "targetModule": None,
                    "actual": 2,
                }
            ],
            "limitationMonitor": {},
        }
        new_fan = {
            "nodes": [],
            "edges": [],
            "cycleAnalysis": {},
            "architectureObservations": [],
            "customRuleFindings": [
                {
                    "ruleId": "MAX-OUT",
                    "severity": "error",
                    "kind": "max-fan-out",
                    "source": "csharp:App.BigSvc",
                    "target": None,
                    "sourceModule": "App",
                    "targetModule": None,
                    "actual": 3,
                }
            ],
            "limitationMonitor": {},
        }
        res_fan = qmod.evaluate_regression(base_fan, new_fan)
        self.assertTrue(res_fan["regressed"])
        self.assertEqual(len(res_fan["worsenedFanOut"]), 1)
        self.assertEqual(res_fan["worsenedFanOut"][0]["ruleId"], "MAX-OUT")
        self.assertEqual(res_fan["worsenedFanOut"][0]["baseActual"], 2)
        self.assertEqual(res_fan["worsenedFanOut"][0]["newActual"], 3)

        # (b) new intra-SCC cross-module edge inside an existing 2-module cycle {ModA, ModB}
        nodes = [
            {"id": "module:ModA", "name": "ModA", "level": "L1", "module": "ModA"},
            {"id": "module:ModB", "name": "ModB", "level": "L1", "module": "ModB"},
            {"id": "csharp:ModA.A1", "name": "A1", "level": "L2", "module": "ModA"},
            {"id": "csharp:ModA.A2", "name": "A2", "level": "L2", "module": "ModA"},
            {"id": "csharp:ModB.B1", "name": "B1", "level": "L2", "module": "ModB"},
        ]
        base_scc_edges = [
            {"id": "edge:1", "source": "csharp:ModA.A1", "target": "csharp:ModB.B1", "type": "呼叫", "viaInterface": False},
            {"id": "edge:2", "source": "csharp:ModB.B1", "target": "csharp:ModA.A1", "type": "呼叫", "viaInterface": False},
        ]
        new_scc_edges = base_scc_edges + [
            {"id": "edge:3", "source": "csharp:ModA.A2", "target": "csharp:ModB.B1", "type": "呼叫", "viaInterface": False},
        ]
        sccs_block = {
            "concreteCodeDependencies": {"sccs": [{"modules": ["ModA", "ModB"], "size": 2}]},
            "codeDependenciesWithInterfaces": {"sccs": [{"modules": ["ModA", "ModB"], "size": 2}]},
        }
        base_cyc = {
            "nodes": nodes,
            "edges": base_scc_edges,
            "cycleAnalysis": sccs_block,
            "architectureObservations": [],
            "customRuleFindings": [],
            "limitationMonitor": {},
        }
        new_cyc = {
            "nodes": nodes,
            "edges": new_scc_edges,
            "cycleAnalysis": sccs_block,
            "architectureObservations": [],
            "customRuleFindings": [],
            "limitationMonitor": {},
        }
        res_cyc = qmod.evaluate_regression(base_cyc, new_cyc)
        self.assertTrue(res_cyc["regressed"])
        self.assertIn("concreteCodeDependencies", res_cyc["newIntraSccEdges"])
        self.assertTrue(len(res_cyc["newIntraSccEdges"]["concreteCodeDependencies"]) > 0)

    def test_monitor_only_increase_exits_0_with_warning(self):
        tmp = self._make_business_repo(with_initial_obs=False)
        try:
            self._git(tmp, "checkout", "-b", "feat")
            self._write(
                tmp,
                "App/Services/Orders/OrderService.cs",
                (
                    "namespace Demo.Orders;\n"
                    "public class OrderService\n"
                    "{\n"
                    "    public object Create() => Activator.CreateInstance(typeof(object));\n"
                    "}\n"
                ),
            )
            self._git(tmp, "add", ".")
            self._git(tmp, "commit", "-m", "add reflection only")

            r = self._run_modmap("update", "--repo", tmp, "--fail-on-regression", "--baseline", "main")
            self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
            self.assertIn("反射", r.stdout)

            changes_path = os.path.join(tmp, "docs", "module-map", "changes.md")
            self.assertTrue(os.path.exists(changes_path))
            with open(changes_path, encoding="utf-8") as fh:
                changes_txt = fh.read()
            self.assertIn("## 棘輪門檻檢查", changes_txt)
            self.assertIn("反射", changes_txt)
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    def test_missing_or_invalid_baseline_exits_1(self):
        tmp = self._make_business_repo(with_initial_obs=False)
        try:
            # No --baseline and empty baselineRef -> exit 1
            r_missing = self._run_modmap("build", "--repo", tmp, "--fail-on-regression")
            self.assertEqual(r_missing.returncode, 1, r_missing.stdout + r_missing.stderr)
            self.assertTrue(len(r_missing.stderr.strip()) > 0)

            # Nonexistent ref -> exit 1
            r_invalid = self._run_modmap(
                "build", "--repo", tmp, "--fail-on-regression", "--baseline", "refs/heads/nonexistent-ref-xyz"
            )
            self.assertEqual(r_invalid.returncode, 1, r_invalid.stdout + r_invalid.stderr)
            self.assertTrue(len(r_invalid.stderr.strip()) > 0)
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    def test_table_to_module_records_chained_batch_writes(self):
        cfg = json.loads(json.dumps(modmap.DEFAULT_CFG))
        cfg["modules"] = [
            {"name": "Report", "responsibility": ""},
            {"name": "Data", "responsibility": ""},
        ]
        cfg["rules"] = [
            {"pattern": "**/Data/**", "module": "Data"},
            {"pattern": "**/Report/**", "module": "Report"},
        ]
        files = {
            "Data/AppDbContext.cs": modmap.extract_file(
                "Data/AppDbContext.cs",
                "namespace Demo.Data;\npublic class RowEntity {}\npublic class AppDbContext : DbContext { public DbSet<RowEntity> Rows { get; set; } }\n",
            ),
            "Report/BatchCleaner.cs": modmap.extract_file(
                "Report/BatchCleaner.cs",
                "using Demo.Data;\nnamespace Demo.Report;\npublic class BatchCleaner {\n"
                "    private readonly AppDbContext _db;\n"
                "    public BatchCleaner(AppDbContext db) { _db = db; }\n"
                "    public async Task CleanAsync() {\n"
                "        await _db.Rows\n"
                "            .Where(r => r != null)\n"
                "            .ExecuteDeleteAsync();\n"
                "    }\n"
                "}\n",
            ),
        }
        graph, _ = modmap.link(files, cfg, [])
        tbl = {t["property"]: t for t in graph["tableToModule"]}
        self.assertIn("Rows", tbl)
        self.assertIn("Report", tbl["Rows"]["writes"])
        self.assertTrue(any("BatchCleaner.cs:" in ev for ev in tbl["Rows"]["evidence"]))

    def test_merged_scc_caught_by_max_scc_size(self):
        base_g = {
            "nodes": [],
            "edges": [],
            "architectureObservations": [],
            "customRuleFindings": [],
            "limitationMonitor": {},
            "cycleAnalysis": {
                "concreteCodeDependencies": {
                    "sccs": [
                        {"modules": ["A", "B"], "size": 2},
                        {"modules": ["C", "D"], "size": 2},
                    ]
                },
                "codeDependenciesWithInterfaces": {"sccs": []},
            },
        }
        new_g = {
            "nodes": [],
            "edges": [],
            "architectureObservations": [],
            "customRuleFindings": [],
            "limitationMonitor": {},
            "cycleAnalysis": {
                "concreteCodeDependencies": {
                    "sccs": [
                        {"modules": ["A", "B", "C", "D"], "size": 4},
                    ]
                },
                "codeDependenciesWithInterfaces": {"sccs": []},
            },
        }
        res = modmap.qmod.evaluate_regression(base_g, new_g)
        self.assertTrue(res["regressed"])
        self.assertIn("concreteCodeDependencies", res["newCycleModules"])

    def test_query_depends_and_deps_mutually_exclusive_exits_2(self):
        tmp = self._make_business_repo(with_initial_obs=False)
        try:
            r = self._run_modmap("query", "Report", "--repo", tmp, "--depends", "--deps")
            self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    def test_baseline_graph_cached_in_dot_cache(self):
        tmp = self._make_business_repo(with_initial_obs=False)
        try:
            cfg = modmap.load_cfg(tmp, "")
            commit = self._git(tmp, "rev-parse", "HEAD").strip()
            g1 = modmap.qmod.build_graph_at_commit(tmp, cfg, commit, [])
            cache_dir = os.path.join(tmp, cfg["outputDir"], ".cache")
            cached_files = [f for f in os.listdir(cache_dir) if f.startswith(f"baseline-{commit[:8]}-")]
            self.assertEqual(len(cached_files), 1)
            g2 = modmap.qmod.build_graph_at_commit(tmp, cfg, commit, [])
            self.assertEqual(g1["summary"], g2["summary"])
        finally:
            shutil.rmtree(tmp, ignore_errors=True)


class TestForbidPackageRule(unittest.TestCase):
    def _base_cfg(self, rules):
        return {
            "modules": [
                {"name": "Shared"},
                {"name": "Report"},
                {"name": "Infrastructure"},
            ],
            "customRules": rules,
        }

    def test_validate_rejects_missing_package(self):
        import rules as rmod
        cfg = self._base_cfg([
            {
                "id": "R-PKG-1",
                "kind": "forbid-package",
                "fromModule": "Shared",
                "severity": "error",
            }
        ])
        errs = rmod.validate_custom_rules(cfg)
        self.assertTrue(any("package" in e for e in errs), errs)

    def test_validate_rejects_unknown_from_module(self):
        import rules as rmod
        cfg = self._base_cfg([
            {
                "id": "R-PKG-2",
                "kind": "forbid-package",
                "fromModule": "NoSuchModule",
                "package": "ClosedXML",
                "severity": "error",
            }
        ])
        errs = rmod.validate_custom_rules(cfg)
        self.assertTrue(any("NoSuchModule" in e for e in errs), errs)

    def test_validate_accepts_wildcard_and_valid_package(self):
        import rules as rmod
        cfg = self._base_cfg([
            {
                "id": "R-PKG-3",
                "kind": "forbid-package",
                "fromModule": "*",
                "package": "ClosedXML",
                "severity": "observation",
            }
        ])
        self.assertEqual(rmod.validate_custom_rules(cfg), [])

    def test_evaluate_positive_match_global_and_dedup(self):
        import rules as rmod
        cfg = self._base_cfg([
            {
                "id": "R-PKG-1",
                "description": "Shared 不可引用 ClosedXML",
                "kind": "forbid-package",
                "fromModule": "Shared",
                "package": "ClosedXML",
                "severity": "error",
            }
        ])
        pkg_usages = [
            {"package": "ClosedXML", "path": "src/Shared/ExcelHelper.cs", "module": "Shared", "global": False},
            {"package": "ClosedXML", "path": "src/Shared/ExcelHelper.cs", "module": "Shared", "global": True},
            {"package": "ClosedXML", "path": "src/Shared/GlobalUsings.cs", "module": "Shared", "global": True},
            {"package": "ClosedXML", "path": "src/Report/Exporter.cs", "module": "Report", "global": False},
        ]
        findings = rmod.evaluate_custom_rules(cfg, [], [], [], modmap.glob_re, pkg_usages=pkg_usages)
        self.assertEqual(len(findings), 2)
        by_src = {f["source"]: f for f in findings}
        f_direct = by_src["src/Shared/ExcelHelper.cs"]
        self.assertEqual(f_direct["target"], "nuget:ClosedXML")
        self.assertEqual(f_direct["sourceModule"], "Shared")
        self.assertEqual(f_direct["targetModule"], "External")
        self.assertEqual(f_direct["evidence"], ["src/Shared/ExcelHelper.cs"])
        self.assertEqual(f_direct["severity"], "error")
        self.assertEqual(f_direct["kind"], "forbid-package")
        self.assertEqual(f_direct["detail"], "使用禁止套件 ClosedXML（global using）")

        f_global = by_src["src/Shared/GlobalUsings.cs"]
        self.assertEqual(f_global["detail"], "使用禁止套件 ClosedXML（global using）")

    def test_evaluate_exclude_patterns_and_no_false_positive(self):
        import rules as rmod
        cfg = self._base_cfg([
            {
                "id": "R-PKG-1",
                "kind": "forbid-package",
                "fromModule": "Shared",
                "package": "ClosedXML",
                "excludePatterns": ["**/Legacy/**"],
                "severity": "error",
            }
        ])
        pkg_usages = [
            {"package": "ClosedXML", "path": "src/Shared/Legacy/OldExcel.cs", "module": "Shared", "global": False},
            {"package": "Newtonsoft.Json", "path": "src/Shared/JsonHelper.cs", "module": "Shared", "global": False},
        ]
        findings = rmod.evaluate_custom_rules(cfg, [], [], [], modmap.glob_re, pkg_usages=pkg_usages)
        self.assertEqual(findings, [])

    def test_evaluate_backward_compatible_without_pkg_usages(self):
        import rules as rmod
        cfg = self._base_cfg([
            {
                "id": "R-PKG-1",
                "kind": "forbid-package",
                "fromModule": "Shared",
                "package": "ClosedXML",
                "severity": "error",
            }
        ])
        self.assertEqual(rmod.evaluate_custom_rules(cfg, [], [], [], modmap.glob_re), [])

    def test_link_integration_with_forbid_package_and_global_using(self):
        files = {
            "src/App.csproj": modmap.extract_csproj(
                '<Project><ItemGroup><PackageReference Include="ClosedXML" Version="0.104.2" /></ItemGroup></Project>'
            ),
            "src/Shared/GlobalUsings.cs": modmap.extract_cs("global using ClosedXML.Excel;\n"),
            "src/Shared/Legacy/Old.cs": modmap.extract_cs("using ClosedXML.Excel;\nnamespace Shared.Legacy { public class Old {} }\n"),
            "src/Report/Exporter.cs": modmap.extract_cs("using ClosedXML.Excel;\nnamespace Report { public class Exporter {} }\n"),
        }
        cfg = {
            "project": "TestPkg",
            "include": ["**/*.cs", "**/*.csproj"],
            "exclude": [],
            "modules": [
                {"name": "Shared", "responsibility": ""},
                {"name": "Report", "responsibility": ""},
                {"name": "Infrastructure", "responsibility": ""},
                {"name": "Data", "responsibility": ""},
            ],
            "rules": [
                {"pattern": "src/Shared/**", "module": "Shared"},
                {"pattern": "src/Report/**", "module": "Report"},
            ],
            "tags": {},
            "layers": {"base": ["Shared"], "data": ["Data"], "composition": ["Infrastructure"]},
            "dbContextOwners": {},
            "ambiguousMemberNames": [],
            "controllerAliases": {},
            "pairInterfaces": True,
            "ignoreTypeNames": [],
            "kinds": [],
            "customRules": [
                {
                    "id": "R-PKG-1",
                    "description": "Shared 不可引用 ClosedXML",
                    "kind": "forbid-package",
                    "fromModule": "Shared",
                    "package": "ClosedXML",
                    "excludePatterns": ["**/Legacy/**"],
                    "severity": "error",
                }
            ],
            "outputDir": "docs/module-map",
            "assignmentsFile": "docs/module-map/module-assignments.json",
        }
        graph, _ = modmap.link(files, cfg, [])
        findings = graph["customRuleFindings"]
        self.assertEqual(len(findings), 1)
        self.assertEqual(findings[0]["source"], "src/Shared/GlobalUsings.cs")
        self.assertEqual(findings[0]["target"], "nuget:ClosedXML")
        self.assertEqual(findings[0]["detail"], "使用禁止套件 ClosedXML（global using）")
        self.assertEqual(graph["summary"]["customRuleErrorCount"], 1)


class TestWave2HtmlContract(unittest.TestCase):
    def test_write_html_exposes_hooks_and_escapes_script_close(self):
        graph = {
            "schemaVersion": "2.0",
            "project": "Test</script>App",
            "layers": {"base": ["Shared"], "data": ["Data"], "composition": ["Infrastructure"]},
            "nodes": [
                {"id": "module:A", "name": "A", "level": "L1", "kind": "Module", "module": "A", "fileCount": 1, "loc": 10, "tags": []},
                {"id": "module:B", "name": "B", "level": "L1", "kind": "Module", "module": "B", "fileCount": 1, "loc": 10, "tags": []},
                {"id": "csharp:A.Svc", "name": "Svc", "level": "L2", "kind": "Service", "module": "A", "path": "A/Svc.cs", "loc": 10, "typeLoc": 10, "isInterface": False, "tags": []},
                {"id": "csharp:B.Repo", "name": "Repo", "level": "L2", "kind": "Service", "module": "B", "path": "B/Repo.cs", "loc": 10, "typeLoc": 10, "isInterface": False, "tags": []},
            ],
            "edges": [
                {"id": "edge:00001", "source": "csharp:A.Svc", "target": "csharp:B.Repo", "type": "呼叫", "viaInterface": False, "count": 1, "evidence": ["A/Svc.cs:1</script>"]},
            ],
            "cycleAnalysis": {"codeDependenciesWithInterfaces": {"sccs": [], "excludedModules": []}},
            "architectureObservations": [],
            "moduleMetrics": [
                {"module": "A", "layer": "business", "ca": 0, "ce": 1, "instability": 1.0, "abstractness": 0.0, "distance": 0.0, "zone": "main-sequence"},
            ],
            "coupling": {"fanInTop10": [], "fanOutTop10": [], "blastRadiusTop10": [], "pageRankTop10": []},
            "externalDependencies": {"packages": [{"name": "ClosedXML", "version": "0.104.2", "modules": ["A"], "global": True}], "byModule": {"A": ["ClosedXML"]}},
            "customRuleFindings": [{"ruleId": "R-PKG-1", "severity": "error", "kind": "forbid-package", "source": "A/Svc.cs", "target": "nuget:ClosedXML", "sourceModule": "A", "targetModule": "External", "evidence": ["A/Svc.cs"], "detail": "使用禁止套件 ClosedXML"}],
            "summary": {"typeNodeCount": 2, "edgeCount": 1},
        }
        tmp = tempfile.mkdtemp()
        try:
            out = os.path.join(tmp, "module-map.html")
            modmap.write_html(graph, out)
            html = open(out, encoding="utf-8").read()
            self.assertIn("window.__setView=setView", html)
            self.assertIn("window.__focusHops=focusHops", html)
            self.assertIn("window.__clearHl=clearHl", html)
            self.assertIn("window.__toggle=toggle", html)
            self.assertIn("window.__mapReady=true", html)
            self.assertNotIn('onclick="focus(', html)
            self.assertIn("A/Svc.cs:1<\\/script>", html)
            self.assertNotIn("A/Svc.cs:1</script>", html)
        finally:
            shutil.rmtree(tmp, ignore_errors=True)


if __name__ == "__main__":
    unittest.main()
