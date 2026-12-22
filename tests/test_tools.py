"""MCP tool tests. Each backlog item owns one `# --- section ---`; add yours below."""
import importlib
import os
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))

REPO = Path(__file__).resolve().parent.parent


def tree_state(*dirs):
    out = {}
    for d in dirs:
        for p in sorted(Path(d).rglob("*")) if Path(d).exists() else []:
            if p.is_file():
                out[str(p)] = (p.stat().st_size, p.stat().st_mtime_ns)
    return out


@pytest.fixture(autouse=True)
def code_repo_untouched():
    """No test in this file may write runtime data into the code repo."""
    watched = [REPO / ".logs", REPO / ".knowledge", REPO / ".repositories"]
    before = tree_state(*watched)
    yield
    assert tree_state(*watched) == before, "a test wrote into the code repo"


def core_for(root):
    import librarian_core
    assert os.environ.get("LIBRARIAN_ROOT") == str(root)
    return importlib.reload(librarian_core)


# --- search_code ---

TOKEN = "zq_unique_token_77"


def _advance(mirror, repo, files, branch=None):
    """Commit to the origin, then fast-forward the clone's HEAD like loop.sh's `merge --ff-only`."""
    mirror.advance(repo, branch or mirror.defaults[repo], files)
    mirror.git(mirror.clone_path(repo), "merge", "--ff-only", "-q", "@{u}")


def _write(path, text):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)


def test_SLA21_search_untracked_node_modules_and_dist_never_hit(mirror):
    core = core_for(mirror.root)
    clone = mirror.clone_path("alpha_api")
    _write(clone / "node_modules/x.js", f"// {TOKEN}\n")
    _write(clone / "dist/y.js", f"// {TOKEN}\n")
    # untracked on disk, but the mirror's index/tree does not know them
    assert mirror.git(clone, "status", "--porcelain").count("??") >= 1
    _advance(mirror, "alpha_api", {"app/tok.py": f"X = '{TOKEN}'\n"})
    out = core.search_code(TOKEN)
    assert "alpha_api/app/tok.py:1:" in out
    assert "node_modules" not in out and "dist" not in out
    assert out.startswith("1 match(es)")


def test_SLA21_search_tracked_vendored_and_lock_files_excluded(mirror):
    core = core_for(mirror.root)
    _advance(mirror, "alpha_api", {
        "web/node_modules/a.js": TOKEN + "\n", "web/dist/d.js": TOKEN + "\n",
        "package-lock.json": TOKEN + "\n", "ui/a.min.js": TOKEN + "\n",
        "poetry.lock": TOKEN + "\n", "app/ok.py": TOKEN + "\n"})
    out = core.search_code(TOKEN, repos=["alpha_api"])
    assert out.splitlines()[1:] == [f"alpha_api/app/ok.py:1:{TOKEN}"]


def test_SLA21_search_build_and_vendor_dirs_are_searched(mirror):
    core = core_for(mirror.root)
    _advance(mirror, "alpha_api", {"build/gen.py": TOKEN + "\n", "vendor/b.go": TOKEN + "\n"})
    out = core.search_code(TOKEN, repos=["alpha_api"])
    assert sorted(out.splitlines()[1:]) == [f"alpha_api/build/gen.py:1:{TOKEN}",
                                            f"alpha_api/vendor/b.go:1:{TOKEN}"]


def test_SLA21_search_path_glob_filters_at_any_depth(mirror):
    core = core_for(mirror.root)
    _advance(mirror, "alpha_api", {"app/g.py": TOKEN + "\n", "docs/g.md": TOKEN + "\n",
                                         "top.py": TOKEN + "\n"})
    out = core.search_code(TOKEN, path_glob="*.py")
    paths = sorted(ln.split(":")[0] for ln in out.splitlines()[1:])
    assert paths == ["alpha_api/app/g.py", "alpha_api/top.py"]
    out = core.search_code(TOKEN, path_glob="docs/*.md")
    assert out.splitlines()[1:] == [f"alpha_api/docs/g.md:1:{TOKEN}"]


def test_SLA21_branch_option_searches_origin_branch(mirror):
    core = core_for(mirror.root)
    out = core.search_code("publish", branch="production")
    lines = out.splitlines()
    assert "on branch 'production'" in lines[0]
    assert all(ln.startswith("alpha_api@production/app/") for ln in lines[1:])
    assert any("alpha_api@production/app/orders.py:" in ln for ln in lines)
    # development-only file is not on production
    assert core.search_code("def refund", branch="production").startswith("No matches for: def refund")
    assert "alpha_api@development/app/refunds.py" in core.search_code("def refund", branch="development")


def test_SLA21_search_branch_missing_and_invalid(mirror):
    core = core_for(mirror.root)
    assert core.search_code("publish", branch="nope").startswith("No searched repo has a branch named 'nope'")
    assert core.search_code("publish", branch="a..b").startswith("error: invalid branch")


def test_SLA21_search_cap_note(mirror):
    core = core_for(mirror.root)
    _advance(mirror, "alpha_api", {"many.txt": "".join(f"{TOKEN} {i}\n" for i in range(60))})
    out = core.search_code(TOKEN)
    lines = out.splitlines()
    assert lines[0].startswith("60 matches (showing 50) for ")
    assert len(lines) == 1 + core.SEARCH_CAP


def test_SLA21_search_deterministic_order_by_repo_then_path(mirror):
    core = core_for(mirror.root)
    for repo in ("beta_web", "alpha_api"):
        _advance(mirror, repo, {"z.txt": TOKEN + "\n", "a.txt": TOKEN + "\n"})
    out = core.search_code(TOKEN)
    paths = [ln.split(":")[0] for ln in out.splitlines()[1:]]
    assert paths == ["alpha_api/a.txt", "alpha_api/z.txt", "beta_web/a.txt", "beta_web/z.txt"]


def test_SLA21_search_no_match(mirror):
    core = core_for(mirror.root)
    assert core.search_code("no_such_string_zzz") == "No matches for: no_such_string_zzz"


def test_SLA21_search_bad_repos_and_empty_pattern(mirror):
    core = core_for(mirror.root)
    assert core.search_code("x", repos=["nope", "../etc"]) == "error: none of the named repos exist in the mirror."
    assert core.search_code("  ") == "error: 'pattern' is required."


def test_SLA21_search_bad_regex_is_error(mirror):
    core = core_for(mirror.root)
    assert core.search_code("foo\\(", repos=["alpha_api"]).startswith("error: invalid pattern")
    assert core.search_code("a[", branch="production").startswith("error: invalid pattern")


def test_SLA21_search_empty_repo_is_not_an_error(mirror):
    core = core_for(mirror.root)
    out = core.search_code("publish")      # empty_repo has no HEAD commit; others still answer
    assert "alpha_api/app/bus.py:" in out
    assert core.search_code("publish", repos=["empty_repo"]) == "No matches for: publish"


# --- new tools (SLA-22: find / graph / impact / branch_status / workspace) ---

import json  # noqa: E402
import sqlite3  # noqa: E402

sys.path.insert(0, str(REPO / "utils"))
sys.path.insert(0, str(REPO / "mcp"))

GRAPH_SCHEMA = """
CREATE TABLE nodes(id TEXT PRIMARY KEY, type TEXT NOT NULL, name TEXT, repo TEXT, branch TEXT, attrs TEXT);
CREATE TABLE edges(src TEXT NOT NULL, dst TEXT NOT NULL, type TEXT NOT NULL, repo TEXT, branch TEXT,
                   evidence TEXT NOT NULL DEFAULT '', sha TEXT, origin TEXT NOT NULL, confidence REAL,
                   PRIMARY KEY(src,dst,type,evidence));
"""
EP = "endpoint:POST /v1/orders"


def build_graph(root, extra_edges=()):
    """graph.db shaped from the fixture facts (I-6 schema created here, not via graph.py)."""
    d = Path(root) / ".knowledge" / ".graph"
    d.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(d / "graph.db")
    db.executescript(GRAPH_SCHEMA)
    for repo in ("alpha_api", "alpha_worker", "alpha_common", "beta_web"):
        db.execute("INSERT INTO nodes VALUES(?,?,?,?,?,?)", (f"repo:{repo}", "repo", repo, repo, None, "{}"))
    db.execute("INSERT INTO nodes VALUES(?,?,?,?,?,?)", (EP, "endpoint", "POST /v1/orders", "alpha_api", "main", "{}"))
    db.execute("INSERT INTO nodes VALUES(?,?,?,?,?,?)", ("topic:bus/orders.created", "topic", "orders.created",
                                                          "alpha_api", "main", "{}"))
    edges = [
        ("repo:alpha_api", EP, "exposes", "alpha_api", "alpha_api/app/orders.py:10", "extracted"),
        ("repo:alpha_api", "topic:bus/orders.created", "publishes", "alpha_api", "alpha_api/app/bus.py:3", "extracted"),
        ("repo:alpha_worker", "topic:bus/orders.created", "consumes", "alpha_worker", "alpha_worker/w.py:5", "extracted"),
        ("repo:alpha_worker", "repo:alpha_api", "calls_http", "alpha_worker", "alpha_worker/w.py:9", "extracted"),
        ("repo:beta_web", EP, "calls_http", "beta_web", "beta_web/src/api.js:4", "extracted"),
        ("repo:alpha_worker", "repo:alpha_common", "depends_on", "alpha_worker", "alpha_worker/req.txt:1", "declared"),
        ("repo:alpha_common", "repo:alpha_api", "mentions", "alpha_common", "alpha_common/README.md:2", "llm"),
    ] + list(extra_edges)
    for src, dst, typ, repo, ev, origin in edges:
        db.execute("INSERT INTO edges VALUES(?,?,?,?,?,?,?,?,?)", (src, dst, typ, repo, None, ev, "s", origin, 1.0))
    db.commit()
    db.close()


def test_SLA22_impact_repo_rolls_up_endpoint_and_direct_callers(mirror):
    core = core_for(mirror.root)
    build_graph(mirror.root)
    out = core.impact("repo:alpha_api")
    print("proves: impact(alpha_api) lists worker (repo->repo) and beta_web (via exposed endpoint) ->\n" + out)
    assert "alpha_worker:" in out and "beta_web:" in out
    assert "calls_http: repo:alpha_worker → repo:alpha_api (alpha_worker/w.py:9, extracted)" in out
    assert f"calls_http: repo:beta_web → {EP} (beta_web/src/api.js:4, extracted)" in out
    assert "consumes: repo:alpha_worker → topic:bus/orders.created" in out   # topic roll-up
    assert "exposes" not in out and "publishes" not in out                    # ownership isn't dependence


def test_SLA22_impact_is_transitive_and_depth_capped(mirror):
    core = core_for(mirror.root)
    build_graph(mirror.root)
    d1 = core.impact("alpha_common", depth=1)
    d2 = core.impact("alpha_common", depth=2)
    print("proves: bare name resolves; worker is hop 1, nothing else at depth 1; depth coerced ->\n" + d2)
    assert "repo:alpha_worker" in d1 and "hop 1 depends_on" in d1
    assert "alpha_api" not in d1.replace("alpha_common", "")        # no hop-2 dependents yet
    assert core.impact("alpha_common", depth="1") == d1             # string int coerced
    assert core.impact("alpha_common", depth="x").startswith("error:")
    assert core.impact("repo:beta_web").startswith("Nothing depends on repo:beta_web")


def test_SLA22_graph_neighbors_filter_depth_and_inferred(mirror):
    core = core_for(mirror.root)
    build_graph(mirror.root)
    out = core.graph("alpha_api")
    print("proves: graph renders `type: a → b (evidence, origin)` and marks llm edges (inferred) ->\n" + out)
    assert "exposes: repo:alpha_api → endpoint:POST /v1/orders (alpha_api/app/orders.py:10, extracted)" in out
    assert "mentions: repo:alpha_common → repo:alpha_api (alpha_common/README.md:2, llm) (inferred)" in out
    assert "alpha_worker → repo:alpha_common" not in out        # depth 1 only
    assert "depends_on: repo:alpha_worker → repo:alpha_common" in core.graph("repo:alpha_api", depth=3)
    only = core.graph("repo:alpha_api", edge_types=["calls_http"])
    assert only.count("\n") == 1 and "calls_http: repo:alpha_worker → repo:alpha_api" in only
    assert core.graph("repo:alpha_api", edge_types=["uses_env"]).startswith("No edges around")


def test_SLA22_graph_name_resolution_and_ambiguity(mirror):
    core = core_for(mirror.root)
    build_graph(mirror.root)
    db = sqlite3.connect(mirror.root / ".knowledge/.graph/graph.db")
    db.execute("INSERT INTO nodes VALUES('service:alpha_api/alpha_api','service','alpha_api','alpha_api','main','{}')")
    db.commit()
    db.close()
    out = core.graph("alpha_api")           # repo:<name> wins even though another node has that name
    assert out.startswith("graph around repo:alpha_api")
    amb = core.graph("orders.created")      # unique by name
    assert amb.startswith("graph around topic:bus/orders.created")
    assert core.graph("nope").startswith("node not found: nope")
    db = sqlite3.connect(mirror.root / ".knowledge/.graph/graph.db")
    db.execute("INSERT INTO nodes VALUES('topic:kafka/orders.created','topic','orders.created','x','main','{}')")
    db.commit()
    db.close()
    amb = core.graph("orders.created")
    print("proves: ambiguous bare name lists candidates ->", amb)
    assert amb.startswith("ambiguous node") and "topic:kafka/orders.created" in amb and "topic:bus/orders.created" in amb
    assert core.graph("").startswith("error:") and core.graph(None).startswith("error:")


def test_SLA22_graph_degrades_when_missing_or_disabled(mirror, monkeypatch):
    core = core_for(mirror.root)
    for fn in (lambda: core.graph("repo:alpha_api"), lambda: core.impact("repo:alpha_api")):
        out = fn()
        print("proves: no graph.db -> clear message ->", out)
        assert out == "graph not built yet: run python3 utils/graph.py build"
    build_graph(mirror.root)
    monkeypatch.setenv("LIBRARIAN_NO_GRAPH", "1")
    assert "graph disabled" in core.graph("repo:alpha_api") and "graph disabled" in core.impact("repo:alpha_api")
    monkeypatch.delenv("LIBRARIAN_NO_GRAPH")
    (mirror.root / ".knowledge/.graph/graph.db").write_bytes(b"not sqlite at all, garbage garbage")
    assert core.graph("repo:alpha_api").startswith("graph not built yet")


def _index_vault(mirror):
    import index
    k = mirror.root / ".knowledge"
    (k / "alpha_api").mkdir(parents=True)
    (k / ".facts").mkdir()
    (k / "alpha_api" / "alpha_api.md").write_text(
        "---\ntype: repo-map\nrepo: alpha_api\ndefault-branch: main\nsummary: Orders API.\n---\n# alpha_api\n\n"
        "## Messaging\nPublishes orders.created; the zebra-crossing reconciler consumes refunds.\n")
    (k / ".facts" / "alpha_api@main.json").write_text(json.dumps({
        "repo": "alpha_api", "branch": "main", "sha": "s", "generated": "g",
        "blobs": {"src/orders/routes.py": "b" * 40},
        "symbols": [{"name": "create_order", "kind": "function", "path": "src/orders/routes.py", "line": 12}]}))
    index.build()


def test_SLA22_find_renders_cites_and_validates(mirror, monkeypatch):
    core = core_for(mirror.root)
    assert core.find("create_order") == "search index not built: run python3 utils/index.py build"
    _index_vault(mirror)
    sym = core.find("create_order", kind="symbol")
    note = core.find("zebra-crossing reconciler", kind="note")
    print("proves: find renders `[kind] cite — ...`; notes marked locate only ->\n" + sym + "\n" + note)
    assert "[symbol] alpha_api/src/orders/routes.py:12 — " in sym
    assert "[note] .knowledge/alpha_api/alpha_api.md — Messaging: (locate only" in note
    assert "[path] alpha_api/src/orders/routes.py" in core.find("orders", kind="path", repos=["alpha_api"], limit="5")
    assert core.find("zzzqqq").startswith("No matches for: zzzqqq")
    assert core.find("x", kind="bogus").startswith("error: invalid kind")
    assert core.find("x", limit="many").startswith("error:")
    assert core.find("x", repos=5).startswith("error:") and core.find("  ").startswith("error:")
    assert core.find("create_order", kind="symbol", limit=0).count("\n") == 1      # clamped up to 1
    monkeypatch.setenv("LIBRARIAN_NO_INDEX", "1")
    assert core.find("create_order").startswith("index disabled")


FAKE_STATUS = {"repo": "alpha_api", "watched": {"development": "a" * 40, "staging": "b" * 40, "production": "c" * 40},
               "pairs": [
                   {"from": "development", "to": "staging", "ahead": 3, "behind": 0,
                    "pending": [{"sha": "1234567890ab", "subject": "feat: refunds", "author": "Ann", "date": "2026-01-02"}]},
                   {"from": "staging", "to": "production", "ahead": 4, "behind": 0, "pending": []},
                   {"from": "production", "to": "development", "ahead": 0, "behind": 2, "pending": []}]}


def test_SLA22_branch_status_renders_promotion_data(mirror, monkeypatch):
    import promotion
    core = core_for(mirror.root)
    (mirror.root / ".knowledge/alpha_api").mkdir(parents=True)
    (mirror.root / ".knowledge/alpha_api/alpha_api.md").write_text("---\ntype: repo-map\n---\n# a\n")
    monkeypatch.setattr(promotion, "status", lambda r: dict(FAKE_STATUS, repo=r))
    monkeypatch.setattr(promotion, "contains", lambda t: [{"repo": "alpha_api", "sha": "1234567890abcdef",
                                                            "branches": ["development", "staging"]}])
    by_repo = core.branch_status(repo="alpha_api")
    print("proves: per-pair ahead/behind and pending commits ->\n" + by_repo)
    assert "development → staging: ahead 3, behind 0" in by_repo
    assert "production → development: ahead 0, behind 2" in by_repo
    assert "  1234567 feat: refunds — Ann, 2026-01-02" in by_repo
    assert core.branch_status(text="1234567") == "alpha_api 1234567890ab: development, staging"
    summary = core.branch_status()
    assert summary.startswith("repos with pending promotion work:") and "alpha_api:" in summary
    assert core.branch_status(repo="../x").startswith("error: invalid repo")
    assert core.branch_status(repo=3).startswith("error:")
    monkeypatch.setattr(promotion, "status", lambda r: (_ for _ in ()).throw(OSError("ledger unreadable")))
    assert core.branch_status(repo="alpha_api").startswith("promotion not available: ledger unreadable")


def test_SLA22_branch_status_empty_promotion_degrades(mirror, monkeypatch):
    import promotion
    core = core_for(mirror.root)
    monkeypatch.setattr(promotion, "status", lambda r: {"repo": r, "pairs": [], "watched": {}})
    monkeypatch.setattr(promotion, "contains", lambda t: [])
    (mirror.root / ".knowledge/alpha_api").mkdir(parents=True)
    (mirror.root / ".knowledge/alpha_api/alpha_api.md").write_text("---\ntype: repo-map\n---\n# a\n")
    out = [core.branch_status(repo="alpha_api"), core.branch_status(), core.branch_status(text="deadbeef")]
    print("proves: empty promotion data gives messages, not crashes ->", out)
    assert out[0] == "no promotion data (run python3 utils/promotion.py build)" == out[1]
    assert out[2].startswith("No watched branch contains")


def test_SLA22_branch_status_real_promotion_module_never_crashes(mirror):
    core = core_for(mirror.root)
    (mirror.root / ".knowledge/alpha_api").mkdir(parents=True)
    (mirror.root / ".knowledge/alpha_api/alpha_api.md").write_text("---\ntype: repo-map\n---\n# a\n")
    out = [core.branch_status(repo="alpha_api"), core.branch_status(), core.branch_status(text="deadbeef")]
    print("proves: the real promotion module (stub or real) yields plain text, no exception ->", [o[:60] for o in out])
    assert all(isinstance(o, str) and o and not o.startswith("error: branch_status failed") for o in out)


def test_SLA22_workspace_lists_reads_and_validates(mirror):
    core = core_for(mirror.root)
    assert core.workspace() == "No workspace notes yet."
    d = mirror.root / ".knowledge" / "acme"
    d.mkdir(parents=True)
    body = "---\ntype: workspace\nsummary: Acme order platform.\n---\n# acme\n\n## Members\n- alpha_api\n"
    (d / "acme.workspace.md").write_text(body)
    (d / "other.workspace.md").write_text("---\ntype: repo-map\n---\nnot a workspace\n")
    listing = core.workspace()
    print("proves: listing shows name + summary; name returns the note verbatim ->", listing)
    assert listing == "1 workspace(s):\nacme: Acme order platform."
    assert core.workspace("acme") == body
    assert core.workspace("../acme").startswith("error: invalid workspace name")
    assert core.workspace(".hidden").startswith("error: invalid")
    assert core.workspace("nope").startswith("No workspace note named 'nope'") and "acme" in core.workspace("nope")


def test_SLA22_tools_log_to_librarian_log(mirror):
    core = core_for(mirror.root)
    core.workspace()
    core.graph("repo:x")
    log = (mirror.root / ".logs" / "librarian.log").read_text()
    assert "\tworkspace\tok\t" in log and "\tgraph\tok\t" in log


NEW_TOOLS = {"find": ["query", "kind", "repos", "branch", "limit"], "graph": ["node", "depth", "edge_types"],
             "impact": ["node", "depth"], "branch_status": ["repo", "text"], "workspace": ["name"]}


def test_SLA22_stdio_lists_and_dispatches_new_tools(mirror):
    core = core_for(mirror.root)
    import librarian_mcp
    librarian_mcp.core = core
    resp = librarian_mcp.handle({"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
    tools = {t["name"]: t for t in resp["result"]["tools"]}
    for name, params in NEW_TOOLS.items():
        assert list(tools[name]["inputSchema"]["properties"]) == params, name
    assert tools["find"]["inputSchema"]["properties"]["kind"]["enum"] == ["any", "note", "symbol", "path"]
    assert tools["find"]["inputSchema"]["required"] == ["query"]
    sch = {n: tools[n]["inputSchema"]["properties"] for n in NEW_TOOLS}
    assert sch["find"]["kind"]["default"] == "any" and sch["find"]["limit"]["default"] == 20
    assert sch["graph"]["depth"]["default"] == 1 and sch["impact"]["depth"]["default"] == 2
    assert sch["graph"]["edge_types"]["type"] == "array"
    assert tools["graph"]["inputSchema"]["required"] == ["node"] and tools["impact"]["inputSchema"]["required"] == ["node"]
    assert not tools["branch_status"]["inputSchema"].get("required") and not tools["workspace"]["inputSchema"].get("required")
    print("proves: stdio schema defaults find kind=any limit=20, graph depth=1, impact depth=2")
    build_graph(mirror.root)

    def call(name, args):
        r = librarian_mcp.handle({"jsonrpc": "2.0", "id": 2, "method": "tools/call",
                                  "params": {"name": name, "arguments": args}})["result"]
        return r["content"][0]["text"], r["isError"]

    text, err = call("impact", {"node": "repo:alpha_api"})          # default depth
    print("proves: stdio tools/call dispatches impact with defaults ->", text.splitlines()[0])
    assert "beta_web:" in text and not err
    assert call("graph", {"node": "alpha_api", "depth": "2"})[0].startswith("graph around repo:alpha_api (depth 2)")
    assert call("workspace", {})[0] == "No workspace notes yet."
    assert call("find", {"query": "x", "kind": "zzz"}) == ("error: invalid kind 'zzz'; use one of: any, note, symbol, path.", True)
    assert call("graph", {"node": ["a"]})[1] is True                  # bad type -> error text, no exception
    assert call("branch_status", {"repo": "alpha_api"})[1] is False


def test_SLA22_http_lists_new_tools_with_schemas(mirror, monkeypatch):
    import asyncio
    monkeypatch.setenv("LIBRARIAN_TOKEN", "dummy")
    sys.modules.pop("librarian_http", None)
    http = importlib.import_module("librarian_http")      # builds the app; binds no port
    core = core_for(mirror.root)
    http.core = core
    tools = {t.name: t for t in asyncio.run(http.mcp.list_tools())}
    for name, params in NEW_TOOLS.items():
        props = tools[name].inputSchema["properties"]
        assert list(props) == params, name
        print(f"proves: HTTP tool {name} has params", list(props))
    assert tools["find"].inputSchema["required"] == ["query"]
    assert tools["graph"].inputSchema["properties"]["depth"]["default"] == 1
    assert tools["impact"].inputSchema["properties"]["depth"]["default"] == 2
    build_graph(mirror.root)
    res = asyncio.run(http.mcp.call_tool("impact", {"node": "repo:alpha_api"}))
    blocks = res[0] if isinstance(res, tuple) else res
    text = blocks[0].text
    assert "beta_web:" in text
    sys.modules.pop("librarian_http", None)


# --- real-module acceptance on the fixture mirror (no mocks) ---

def _run_pipeline(root):
    import subprocess
    env = dict(os.environ, LIBRARIAN_ROOT=str(root), PYTHONPATH=str(REPO / "utils"))
    for repo in ("alpha_api", "alpha_worker", "alpha_common", "beta_web"):
        subprocess.run([sys.executable, "-m", "extract", repo], env=env, check=True, capture_output=True, cwd=REPO)
    for cmd in (["utils/graph.py", "build"], ["utils/matcher.py", "run"]):
        subprocess.run([sys.executable, *cmd], env=env, check=True, capture_output=True, cwd=REPO)


def test_SLA22_impact_on_graph_built_by_real_pipeline(mirror):
    _run_pipeline(mirror.root)
    core = core_for(mirror.root)
    out = core.impact("repo:alpha_api")
    print("proves: real extract -> graph -> matcher graph; impact(repo:alpha_api) lists\n" + out)
    assert "alpha_worker:" in out and "beta_web:" in out


def test_SLA22_branch_status_real_promotion_matches_fixture_truth(mirror):
    from build_mirror import EXPECTED_AHEAD_BEHIND
    import promotion
    core = core_for(mirror.root)
    out = core.branch_status("alpha_api")
    print("proves: branch_status via the real promotion module:\n" + out)
    pairs = {(p["from"], p["to"]): (p["ahead"], p["behind"]) for p in promotion.status("alpha_api")["pairs"]}
    assert pairs, "real promotion returned no pairs"
    checked = 0
    for (frm, to), (ahead, behind) in pairs.items():
        # EXPECTED[(repo, base, branch)] = (on branch not base, on base not branch);
        # promotion's pair from->to is (on from not to, on to not from) = EXPECTED[(from, to)] swapped
        if ("alpha_api", frm, to) in EXPECTED_AHEAD_BEHIND:
            assert (ahead, behind) == EXPECTED_AHEAD_BEHIND[("alpha_api", frm, to)][::-1], (frm, to)
            checked += 1
    assert checked and pairs[("main", "production")] == (2, 0)   # fixture: production is (0, 2) vs main
    assert f"main → production: ahead 2, behind 0" in out
