"""SLA-09: graph store (I-6). Facts are hand-made inline; no extractor needed."""
import copy
import hashlib
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

TESTS = Path(__file__).resolve().parent
REPO = TESTS.parent
UTILS = REPO / "utils"
sys.path.insert(0, str(UTILS))
import graph  # noqa: E402


def tree_state(*dirs):
    out = {}
    for d in dirs:
        for p in sorted(Path(d).rglob("*")) if Path(d).exists() else []:
            if p.is_file():
                out[str(p)] = (p.stat().st_size, p.stat().st_mtime_ns)
    return out


@pytest.fixture(autouse=True)
def code_repo_untouched():
    """No test in this file may write runtime data into the code repo (.logs, .knowledge, ...)."""
    watched = [REPO / ".logs", REPO / ".knowledge", REPO / ".repositories"]
    before = tree_state(*watched)
    yield
    assert tree_state(*watched) == before, "a test wrote into the code repo"


@pytest.fixture
def root(tmp_path, monkeypatch):
    monkeypatch.setenv("LIBRARIAN_ROOT", str(tmp_path))
    monkeypatch.delenv("LIBRARIAN_NO_GRAPH", raising=False)
    return tmp_path


def facts(repo, **kw):
    f = {"repo": repo, "branch": "main", "sha": "abc123", "generated": "x", "blobs": {},
         "packages": {"publishes": [], "depends": []}, "images": {"builds": [], "deploys": []},
         "services": [], "env": [], "routes": [], "http_clients": [],
         "topics": {"publish": [], "subscribe": []}, "tables": [], "mcp_servers": []}
    f.update(kw)
    return f


def api_facts(extra_routes=True):
    routes = [{"method": "post", "path": "/v1/orders/", "evidence": "alpha_api/app.py:10"},
              {"method": "GET", "path": "/v1/orders/{id}", "evidence": "alpha_api/app.py:20"}]
    if not extra_routes:
        routes = routes[:1]
    return facts("alpha_api", routes=routes,
                 packages={"publishes": [{"name": "alpha-api", "ecosystem": "pypi", "evidence": "alpha_api/pyproject.toml:2"}],
                           "depends": [{"name": "fastapi", "ecosystem": "pypi", "version": "1", "evidence": "alpha_api/pyproject.toml:5"}]},
                 images={"builds": [{"name": "alpha-api", "evidence": "alpha_api/Dockerfile:1"}],
                         "deploys": [{"name": "alpha-api", "evidence": "alpha_api/k8s.yaml:3"}]},
                 services=[{"name": "web", "port": 8000, "evidence": "alpha_api/compose.yml:4"}],
                 env=[{"name": "ALPHA_DB_URL", "evidence": "alpha_api/.env.example:1"}],
                 topics={"publish": [{"name": "orders.created", "system": "kafka", "evidence": "alpha_api/app.py:30"}],
                         "subscribe": []},
                 tables=[{"name": "orders", "op": "ddl", "evidence": "alpha_api/m.sql:1"},
                         {"name": "users", "op": "read", "evidence": "alpha_api/app.py:40"}],
                 mcp_servers=[{"name": "alpha-mcp", "evidence": "alpha_api/mcp.py:1"}])


def worker_facts():
    return facts("alpha_worker",
                 packages={"publishes": [], "depends": [{"name": "alpha-common", "ecosystem": "pypi", "version": "0.1", "evidence": "alpha_worker/pyproject.toml:3"}]},
                 topics={"publish": [], "subscribe": [{"name": "orders.created", "system": "kafka", "evidence": "alpha_worker/c.py:5"}]})


def common_facts():
    return facts("alpha_common", packages={"publishes": [{"name": "alpha-common", "ecosystem": "pypi", "evidence": "alpha_common/pyproject.toml:2"}], "depends": []})


def matcher_edges():
    base = {"repo": "alpha_worker", "branch": "", "sha": "s", "origin": "extracted", "confidence": 0.9}
    return [dict(base, src="repo:alpha_worker", dst="repo:alpha_api", type="calls_http", evidence="alpha_worker/c.py:9"),
            dict(base, src="repo:alpha_worker", dst="repo:alpha_api", type="consumes", evidence="topic kafka/orders.created"),
            dict(base, src="repo:alpha_worker", dst="repo:alpha_common", type="depends_on", evidence="alpha_worker/pyproject.toml:3")]


def dump(db):
    return (db.execute("SELECT * FROM nodes ORDER BY id").fetchall(),
            db.execute("SELECT * FROM edges ORDER BY src,dst,type,evidence").fetchall())


def test_sla09_load_twice_idempotent(root):
    db = graph.open_db()
    for f in (api_facts(), worker_facts(), common_facts()):
        graph.load_facts(f)
    first, h1 = dump(db), graph.edge_set_hash()
    for f in (api_facts(), worker_facts(), common_facts()):
        graph.load_facts(f)
    second, h2 = dump(db), graph.edge_set_hash()
    print(f"SLA-09: {len(first[0])} nodes, {len(first[1])} edges; hash {h1[:12]} == {h2[:12]}")
    assert first == second and h1 == h2 and h1 != hashlib.sha256(b"").hexdigest()
    nodes = {n[0] for n in first[0]}
    assert {"repo:alpha_api", "branch:alpha_api@main", "package:pypi/fastapi", "image:alpha-api",
            "service:alpha_api/web", "endpoint:POST /v1/orders", "endpoint:GET /v1/orders/{}",
            "topic:kafka/orders.created", "table:orders", "env:ALPHA_DB_URL", "mcp_server:alpha-mcp"} <= nodes
    types = {(e[0], e[1], e[2]) for e in first[1]}
    assert ("repo:alpha_api", "table:orders", "writes_table") in types       # ddl counts as write
    assert ("repo:alpha_api", "table:users", "reads_table") in types
    assert ("repo:alpha_worker", "topic:kafka/orders.created", "consumes") in types
    assert ("branch:alpha_api@main", "repo:alpha_api", "branch_of") in types
    e = [e for e in first[1] if e[2] == "uses_env"][0]
    assert (e[3], e[4], e[6], e[7], e[8]) == ("alpha_api", "main", "abc123", "extracted", 1.0)
    db.close()


def test_sla09_edges_for_rollup(root):
    for f in (api_facts(), worker_facts(), common_facts()):
        graph.load_facts(f)
    graph.add_edges(matcher_edges())
    graph.add_edges(matcher_edges())     # upsert, no duplicates
    r = graph.edges_for("alpha_worker")
    print("SLA-09: depends_on =", r["depends_on"])
    assert [(x["repo"], x["via"]) for x in r["depends_on"]] == [
        ("alpha_api", "calls_http"), ("alpha_api", "consumes"), ("alpha_common", "depends_on")]
    assert r["used_by"] == []
    assert [(x["repo"], x["via"]) for x in graph.edges_for("alpha_api")["used_by"]] == [
        ("alpha_worker", "calls_http"), ("alpha_worker", "consumes")]
    md = graph.render_edges_md()
    assert md.splitlines() == sorted(md.splitlines()) and len(md.splitlines()) == 3
    assert "- [[alpha_worker]] → [[alpha_common]] — depends_on (alpha_worker/pyproject.toml:3)" in md
    assert graph.render_edges_md("nomatch") == ""


def test_sla09_d5_precedence_and_inferred(root):
    mk = lambda o, ev: {"src": "repo:a", "dst": "repo:b", "type": "calls_http", "evidence": ev, "origin": o}
    graph.add_edges([mk("llm", "prose")])
    assert graph.render_edges_md().strip().endswith("(prose) (inferred)")
    graph.add_edges([mk("extracted", "code:1"), mk("declared", "contract C1")])
    assert graph.render_edges_md() == "- [[a]] → [[b]] — calls_http (contract C1)\n"
    e = graph.edges_for("a")["depends_on"]
    assert e == [{"repo": "b", "via": "calls_http", "evidence": "contract C1", "origin": "declared"}]
    graph.add_edges([mk("extracted", "code:1")])
    assert len(graph.neighbors("repo:a")) == 3                     # all rows kept


def test_sla09_non_default_branch_excluded(root):
    graph.add_edges([{"src": "repo:a", "dst": "repo:b", "type": "depends_on", "evidence": "e",
                      "origin": "extracted", "branch": "feature/x", "repo": "a"}])
    assert graph.edges_for("a")["depends_on"] == []
    assert graph.render_edges_md() == ""


def test_sla09_project_of_precedence(root):
    assert graph.project_of("alpha_api") == "alpha"          # no db: prefix
    assert not (root / ".knowledge" / ".graph" / "graph.db").exists()   # readers never create it
    (root / ".knowledge").mkdir()
    (root / ".knowledge" / "projects.override").write_text("# c\nalpha_api = pinned  # why\nbeta-web=bw\n")
    assert graph.project_of("alpha_api") == "pinned"
    assert graph.project_of("beta-web") == "bw"
    assert graph.project_of("gamma_x") == "gamma"
    graph.add_edges([{"src": "workspace:ws_workspace", "dst": "repo:alpha_api", "type": "includes",
                      "evidence": "ws", "origin": "declared"}])
    graph.open_db().execute("UPDATE nodes SET name='alpha-ws' WHERE id='workspace:ws_workspace'").connection.commit()
    assert graph.project_of("alpha_api") == "alpha-ws"       # workspace > override
    assert graph.project_of("beta-web") == "bw"
    print("SLA-09: project_of precedence ok")
    graph.add_edges([{"src": "repo:alpha_api", "dst": "repo:z", "type": "depends_on", "evidence": "e", "origin": "extracted"}])
    assert graph.edge_set_hash("alpha-ws") != graph.edge_set_hash("bw")
    assert graph.edge_set_hash("nobody") == hashlib.sha256(b"").hexdigest()


def test_sla09_atomic_replace_drops_stale(root):
    db = graph.open_db()
    graph.load_facts(api_facts())
    graph.load_facts(worker_facts())
    assert db.execute("SELECT COUNT(*) FROM edges WHERE dst='endpoint:GET /v1/orders/{}'").fetchone()[0] == 1
    graph.load_facts(api_facts(extra_routes=False))
    assert db.execute("SELECT COUNT(*) FROM edges WHERE dst='endpoint:GET /v1/orders/{}'").fetchone()[0] == 0
    assert db.execute("SELECT COUNT(*) FROM nodes WHERE id='endpoint:GET /v1/orders/{}'").fetchone()[0] == 0
    # the shared topic stays (worker consumes it) and other repo rows are untouched
    assert db.execute("SELECT COUNT(*) FROM nodes WHERE id='topic:kafka/orders.created'").fetchone()[0] == 1
    assert db.execute("SELECT COUNT(*) FROM edges WHERE repo='alpha_worker'").fetchone()[0] > 0
    # a failing load rolls back and keeps the previous rows
    bad = api_facts()
    before = dump(db)
    bad["routes"] = [{"method": "GET", "path": "/x", "evidence": "e"}]
    orig = graph._insert_edge
    n = {"i": 0}

    def boom(d, e):
        n["i"] += 1
        if n["i"] == 3:
            raise RuntimeError("boom")
        return orig(d, e)
    graph._insert_edge = boom
    try:
        with pytest.raises(RuntimeError):
            graph.load_facts(bad)
    finally:
        graph._insert_edge = orig
    assert dump(db) == before
    print("SLA-09: stale edges/nodes removed, failed load rolled back")


def test_sla09_unknown_types_rejected(root):
    ok = {"src": "repo:a", "dst": "repo:b", "type": "depends_on", "evidence": "e", "origin": "extracted"}
    for bad in (dict(ok, type="frobnicates"), dict(ok, origin="guess"), dict(ok, dst="widget:x")):
        with pytest.raises(ValueError):
            graph.add_edges([bad])
    assert graph.open_db().execute("SELECT COUNT(*) FROM edges").fetchone()[0] == 0
    assert "includes" in graph.EDGE_TYPES and "mcp_server" in graph.NODE_TYPES
    assert len(graph.NODE_TYPES) == 15 and len(graph.EDGE_TYPES) == 18


def test_sla09_neighbors_and_impact(root):
    for f in (api_facts(), worker_facts(), common_facts()):
        graph.load_facts(f)
    graph.add_edges(matcher_edges())
    n1 = graph.neighbors("repo:alpha_api")
    assert all("repo:alpha_api" in (e["src"], e["dst"]) for e in n1) and n1 == graph.neighbors("repo:alpha_api")
    assert set(n1[0]) == {"src", "dst", "type", "evidence", "origin", "confidence"}
    assert len(graph.neighbors("repo:alpha_api", 2)) > len(n1)
    assert {e["type"] for e in graph.neighbors("repo:alpha_api", 1, types=["exposes"])} == {"exposes"}
    imp = graph.impact("package:pypi/alpha-common", 2)
    print("SLA-09: impact", imp)
    assert {"node": "repo:alpha_common", "depth": 1, "via": "publishes_pkg"} in imp
    assert {"node": "repo:alpha_worker", "depth": 1, "via": "depends_on"} in imp
    assert {e["node"] for e in graph.impact("repo:alpha_common", 1)} == {"repo:alpha_worker", "branch:alpha_common@main"}


def test_sla09_export_and_cli(root):
    env = {**os.environ, "LIBRARIAN_ROOT": str(root)}
    run = lambda *a, e=env: subprocess.run([sys.executable, str(UTILS / "graph.py"), *a], env=e,
                                           capture_output=True, text=True)
    r = run("build")                       # no facts dir at all
    assert r.returncode == 0 and r.stdout.strip() == "graph: 0 nodes, 0 edges", r
    assert (root / ".knowledge/.graph/graph.db").is_file()
    fd = root / ".knowledge" / ".facts"
    fd.mkdir()
    (fd / "alpha_api@main.json").write_text(json.dumps(api_facts()))
    (fd / "alpha_worker@main.json").write_text(json.dumps(worker_facts()))
    r = run("build", "--repo", "alpha_worker")
    assert r.stdout.startswith("graph: ") and "alpha_api" not in graph_names(root)
    r = run("build")
    print(r.stdout.strip())
    assert "alpha_api" in graph_names(root)
    q = run("query", "repo:alpha_worker", "--depth", "1")
    assert q.returncode == 0 and "topic:kafka/orders.created" in q.stdout
    assert run("export").returncode == 0
    g = json.loads((root / ".knowledge/.graph/graph.json").read_text())
    assert [n["id"] for n in g["nodes"]] == sorted(n["id"] for n in g["nodes"]) and g["edges"]
    r = run("build", e={**env, "LIBRARIAN_NO_GRAPH": "1"})
    assert r.returncode == 0 and "NO_GRAPH" in r.stdout


def graph_names(root):
    import sqlite3
    c = sqlite3.connect(root / ".knowledge/.graph/graph.db")
    return " ".join(r[0] for r in c.execute("SELECT id FROM nodes"))


def test_sla09_vault_sync_connections_from_graph(root):
    k = root / ".knowledge"
    for r in ("alpha_api", "alpha_worker", "alpha_common"):
        (k / r).mkdir(parents=True)
        (k / r / f"{r}.md").write_text(f"---\ntype: repo-map\nrepo: {r}\nsummary: s\n---\n# {r}\n\nBody.\n")
    for f in (api_facts(), worker_facts(), common_facts()):
        graph.load_facts(f)
    graph.add_edges(matcher_edges())
    env = {**os.environ, "LIBRARIAN_ROOT": str(root)}
    r = subprocess.run([sys.executable, str(UTILS / "vault.py"), "sync"], env=env, capture_output=True, text=True)
    assert r.returncode == 0, r.stderr
    w = (k / "alpha_worker" / "alpha_worker.md").read_text()
    a = (k / "alpha_api" / "alpha_api.md").read_text()
    print(w[w.index("<!-- vault:connections"):])
    assert "Depends on: [[alpha_api]], [[alpha_common]]" in w
    assert "Used by: [[alpha_worker]]" in a
    c = subprocess.run(["bash", str(UTILS / "check-vault.sh")], env=env, capture_output=True, text=True)
    assert c.returncode == 0, c.stdout + c.stderr


def test_sla09_cg1_attrs_stored_and_via_rollup(mirror):
    import graph
    graph.add_edges([{"src": "repo:alpha_worker", "dst": "repo:alpha_api", "type": "depends_on", "repo": "alpha_worker",
                      "branch": "", "evidence": "alpha_worker/worker/consumer.py:8", "sha": "x", "origin": "extracted",
                      "confidence": 0.7, "attrs": {"via": "table", "producer": "alpha_api",
                                                   "producer_evidence": "alpha_api/migrations/001_create_orders.sql:1"}}])
    db = graph.open_db()
    raw = db.execute("SELECT attrs FROM edges").fetchone()[0]
    db.close()
    assert json.loads(raw)["producer_evidence"].startswith("alpha_api/migrations")
    got = graph.edges_for("alpha_worker")["depends_on"]
    print(got)
    assert [(g["repo"], g["via"]) for g in got] == [("alpha_api", "table")]


def test_sla09_cg1_old_db_upgrades_in_place(mirror, tmp_path):
    import graph
    import sqlite3
    p = tmp_path / "old.db"
    c = sqlite3.connect(p)
    c.executescript("""CREATE TABLE nodes(id TEXT PRIMARY KEY, type TEXT NOT NULL, name TEXT, repo TEXT, branch TEXT, attrs TEXT);
        CREATE TABLE edges(src TEXT NOT NULL, dst TEXT NOT NULL, type TEXT NOT NULL, repo TEXT, branch TEXT,
        evidence TEXT NOT NULL DEFAULT '', sha TEXT, origin TEXT NOT NULL, confidence REAL, PRIMARY KEY(src,dst,type,evidence));
        INSERT INTO edges VALUES('repo:a','repo:b','calls_http','a','','a/x.py:1','s','extracted',0.9);""")
    c.commit(); c.close()
    db = graph.open_db(p)
    cols = [r[1] for r in db.execute("PRAGMA table_info(edges)")]
    print(cols)
    assert cols[-1] == "attrs" and db.execute("SELECT count(*) FROM edges").fetchone()[0] == 1
    db.close()


def test_sla09_workspace_nodes_survive_rebuild_without_edges(mirror):
    db = graph.open_db()
    with db:
        db.execute("INSERT INTO nodes(id,type,name,repo,branch,attrs) VALUES ('contract:ws/C9','contract','C9','ws_workspace','main','{}')")
    db.close()
    facts = {"repo": "ws_workspace", "branch": "main", "sha": "x"}
    graph.load_facts(facts)
    db = graph.open_db()
    assert db.execute("SELECT count(*) FROM nodes WHERE id='contract:ws/C9'").fetchone()[0] == 1
    db.close()
