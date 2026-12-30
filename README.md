# dotnet-module-map

Zero-build, offline, deterministic module dependency graph, DSM matrix, circular dependency solver, and ratchet gate for ASP.NET Core MVC / .NET projects. Packaged as an AI Agent Skill (Python 3.9+ stdlib only) and standalone CLI tool.

為 ASP.NET Core MVC / .NET 專案產生、驗證並增量更新互動式模組關聯地圖（`module-graph.json` + 離線單檔 `module-map.html`），內建循環依賴破環、DI 感知影響半徑、DSM 依賴結構矩陣、NuGet 相依彙整與棘輪式 CI 守門。

## Key Features (v2.0.0)

- **Zero build & zero Python dependencies**: Runs with Python 3.9+ standard library and `git` only (Playwright is optional for automated HTML screenshot checks).
- **Incremental updates & low token cost**: Content-hashed single-file fact caching (`modmap.py update`) re-parses only changed files.
- **Full-stack ASP.NET Core MVC edges**: DI injection, inheritance, calls, EF Core `DbContext` reads/writes, Razor `@model`/`@inject`/routes, View rendering, JS references, `.csproj`/CPM NuGet dependencies.
- **DI-aware impact analysis**: Propagates callers through interfaces (including same-file implementations) without sibling-implementation leakage (`blastRadiusTop10`, `pageRankTop10`, `query --changed`, `query --orphans`).
- **Martin module metrics**: Symmetric $Ca / Ce$, Instability ($I$), Abstractness ($A$, including `abstract class` and excluding `enum`), Distance ($D$), and Pain/Uselessness zones.
- **Cycle solver (`cycles.py`)**: SCC member counts, pairwise mutual dependencies, DP minimum feedback edge set with evidence lines across 4+1 scenarios.
- **Declarative custom rules (`rules.py`)**: `forbid-edge`, `forbid-dbcontext` (including multiline chained EF Core writes like `.Where(...).ExecuteDeleteAsync()` and direct `SaveChangesAsync()`), and `max-fan-out`.
- **Immutable-baseline ratchet gate**: `--fail-on-regression` rebuilds the baseline commit via `git archive` and checks set-diff regressions (exit code `4`).
- **Offline single-file interactive HTML**: Layered Cytoscape graph + **DSM matrix view** + **$N$-hop subgraph focus** + dark mode + PNG/SVG export, with zero external network requests.

## Quick Start

```bash
# 1. Initialize discovery report and config skeleton
python scripts/modmap.py init --repo /path/to/your-dotnet-repo

# 2. Full build (generates docs/module-map/module-graph.json, module-map.html, changes.md)
python scripts/modmap.py build --repo /path/to/your-dotnet-repo

# 3. Incremental update (git diff + content-hash cache)
python scripts/modmap.py update --repo /path/to/your-dotnet-repo

# 4. Query branch blast radius or single target
python scripts/modmap.py query --changed origin/develop --repo /path/to/your-dotnet-repo
python scripts/modmap.py query ReportService --repo /path/to/your-dotnet-repo

# 5. Ratchet CI gate (exit code 4 on regression, 10 on pending decisions)
python scripts/modmap.py update --fail-on-regression --baseline origin/develop --repo /path/to/your-dotnet-repo
```

## Validation & Self-Tests

```bash
python scripts/test_v2_wave1.py -v
python scripts/check_fixtures.py
python scripts/validate_graph.py path/to/module-graph.json
python scripts/check_html.py path/to/module-map.html --graph path/to/module-graph.json --out shots/
```

## License

This project is licensed under the [MIT License](LICENSE).

### Third-Party Notices

- `assets/cytoscape.min.js` bundles Cytoscape.js (Copyright (c) 2016-2024, The Cytoscape Consortium), distributed under the MIT License.
