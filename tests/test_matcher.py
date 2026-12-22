"""SLA-12: contract matcher."""
import importlib
import json
import sys
from pathlib import Path

import pytest

TESTS = Path(__file__).resolve().parent
REPO = TESTS.parent
sys.path.insert(0, str(REPO / "utils"))
import citecheck  # noqa: E402
import extract  # noqa: E402
import graph  # noqa: E402
import matcher  # noqa: E402
import vault  # noqa: E402


def tree_state(*dirs):
    out = {}
    for d in dirs:
        for p in sorted(Path(d).rglob("*")) if Path(d).exists() else []:
            if p.is_file():
                out[str(p)] = (p.stat().st_size, p.stat().st_mtime_ns)
    return out


@pytest.fixture(autouse=True)
def code_repo_untouched():
    watched = [REPO / ".logs", REPO / ".knowledge", REPO / ".repositories"]
    before = tree_state(*watched)
    yield
    assert tree_state(*watched) == before, "a test wrote into the code repo"


@pytest.fixture(autouse=True)
def _env(monkeypatch):
    monkeypatch.delenv("LIBRARIAN_NO_GRAPH", raising=False)


def extract_all(m):
    importlib.reload(vault)   # vault binds the root at import; the mirror fixture moves it
    for r in ("alpha_api", "alpha_worker", "alpha_common", "beta_web"):
        extract.write_facts(extract.extract(r))


def keys(edges):
    return sorted((e["src"], e["dst"], e["type"]) for e in edges)


def test_sla12_fixture_edges_exact(mirror):
    extract_all(mirror)
    edges = matcher.match()
    print(keys(edges))
    assert keys(edges) == [
        ("repo:alpha_worker", "repo:alpha_api", "calls_http"),
        ("repo:alpha_worker", "repo:alpha_api", "consumes"),
        ("repo:alpha_worker", "repo:alpha_common", "depends_on"),
        ("repo:beta_web", "repo:alpha_api", "calls_http"),
    ]
    for e in edges:
        assert e["branch"] == "" and e["origin"] == "extracted" and e["sha"]
        assert set(graph.EDGE_COLS) <= set(e)
        assert e["attrs"]["producer_evidence"]
        assert citecheck.parse(e["evidence"])
    web = [e for e in edges if e["src"] == "repo:beta_web"][0]
    assert web["confidence"] == matcher.CONF_EXACT


def test_sla12_evidence_resolves_via_citecheck(mirror):
    extract_all(mirror)
    for e in matcher.match():
        res = citecheck.check(e["evidence"])
        print(e["evidence"], res["results"])
        assert res["total"] == 1 and res["invalid"] == 0


def test_sla12_graph_rollup_and_idempotent(mirror):
    extract_all(mirror)
    assert matcher.main(["run"]) == 0
    graph.main(["build"])
    assert matcher.main(["run"]) == 0
    h1 = graph.edge_set_hash()
    assert matcher.main(["run"]) == 0
    assert graph.edge_set_hash() == h1
    out = graph.edges_for("alpha_worker")
    repos = {d["repo"] for d in out["depends_on"]}
    print(out)
    assert {"alpha_api", "alpha_common"} <= repos
    assert {d["via"] for d in out["depends_on"] if d["repo"] == "alpha_api"} == {"http", "topic"}


def test_sla12_no_graph_flag_and_no_facts(mirror, monkeypatch, capsys):
    importlib.reload(vault)
    assert matcher.main(["run"]) == 0
    assert "matcher: 0 edges" in capsys.readouterr().out
    extract_all(mirror)
    monkeypatch.setenv("LIBRARIAN_NO_GRAPH", "1")
    assert matcher.main(["run"]) == 0
    assert "matcher: 4 edges" in capsys.readouterr().out
    assert not graph.db_path().exists()


def test_sla12_repo_filter(mirror):
    extract_all(mirror)
    assert {e["src"] for e in matcher.match("beta_web")} == {"repo:beta_web"}
    assert len(matcher.match("alpha_api")) == 3   # touches as producer
    assert matcher.match("alpha_common") != []


def test_sla12_generic_health_dropped(mirror):
    extract_all(mirror)
    mirror.advance("alpha_worker", "main", {"worker/h.py": 'import httpx\nhttpx.get("http://x/health")\nhttpx.get("/v1/ping/health")\n'})
    extract.write_facts(extract.extract("alpha_worker"))
    f = json.loads(extract.facts_path("alpha_worker", "main").read_text())
    print(f["http_clients"])
    assert any("health" in c["target"] for c in f["http_clients"])
    assert not [e for e in matcher.match() if "worker/h.py" in e["evidence"]]


def test_sla12_method_mismatch_and_single_segment(mirror):
    extract_all(mirror)
    mirror.advance("alpha_common", "main", {"alpha_common/c.py": 'import httpx\nhttpx.get("/v1/orders")\nhttpx.post("/orders")\n'})
    extract.write_facts(extract.extract("alpha_common"))
    f = json.loads(extract.facts_path("alpha_common", "main").read_text())
    print(f["http_clients"])
    assert f["http_clients"]
    assert not [e for e in matcher.match() if e["src"] == "repo:alpha_common"]


def mk(repo, **kw):
    f = {"repo": repo, "branch": "main", "sha": "s" * 7, "packages": {"publishes": [], "depends": []},
         "images": {"builds": [], "deploys": []}, "services": [], "env": [], "routes": [],
         "http_clients": [], "topics": {"publish": [], "subscribe": []}, "tables": []}
    f.update(kw)
    return f


def put(root, *facts):
    d = root / ".knowledge" / ".facts"
    d.mkdir(parents=True, exist_ok=True)
    for f in facts:
        (d / f"{f['repo']}@{vault.slug(f['branch'])}.json").write_text(json.dumps(f))


@pytest.fixture
def root(tmp_path, monkeypatch):
    monkeypatch.setenv("LIBRARIAN_ROOT", str(tmp_path))
    return tmp_path


def test_sla12_table_join(root):
    put(root,
        mk("w", tables=[{"name": "public.invoices", "op": "ddl", "evidence": "w/a.sql:1"},
                        {"name": "users", "op": "write", "evidence": "w/a.sql:2"},
                        {"name": "invoices", "op": "read", "evidence": "w/self.py:3"}]),
        mk("r", tables=[{"name": "invoices", "op": "read", "evidence": "r/q.py:5"},
                        {"name": "users", "op": "read", "evidence": "r/q.py:6"},
                        {"name": "django_session", "op": "read", "evidence": "r/q.py:7"}]))
    e = matcher.match()
    print(e)
    assert keys(e) == [("repo:r", "repo:w", "depends_on")]
    assert e[0]["evidence"] == "r/q.py:5" and e[0]["attrs"]["via"] == "table"
    assert e[0]["attrs"]["producer_evidence"] == "w/a.sql:1"


def test_sla12_image_join(root):
    put(root,
        mk("builder", images={"builds": [{"name": "acme/svc", "evidence": "builder/Dockerfile:1"},
                                          {"name": "nginx", "evidence": "builder/Dockerfile:9"}], "deploys": []}),
        mk("deploy", images={"builds": [], "deploys": [
            {"name": "registry.io/acme/svc:1.2", "evidence": "deploy/k.yaml:4"},
            {"name": "nginx:1", "evidence": "deploy/k.yaml:8"}]}))
    e = matcher.match()
    print(e)
    assert keys(e) == [("repo:deploy", "repo:builder", "depends_on")]
    assert e[0]["evidence"] == "deploy/k.yaml:4" and e[0]["confidence"] == matcher.CONF_SUFFIX


def test_sla12_package_topic_env(root):
    put(root,
        mk("lib", packages={"publishes": [{"name": "My_Lib", "ecosystem": "pypi", "evidence": "lib/p.toml:1"}], "depends": []},
           topics={"publish": [{"name": "a.b", "system": "kafka", "evidence": "lib/t.py:1"}], "subscribe": []},
           services=[{"name": "libsvc", "port": 1, "evidence": "lib/c.yml:1"}]),
        mk("app", packages={"publishes": [], "depends": [{"name": "my-lib", "ecosystem": "pypi", "version": "1", "evidence": "app/r.txt:1"}]},
           topics={"publish": [], "subscribe": [{"name": "a.b", "system": "generic", "evidence": "app/t.py:2"}]},
           env=[{"name": "LIBSVC_URL", "evidence": "app/.env.example:1"}, {"name": "LIB_X", "evidence": "app/.env.example:2"}]))
    e = {(x["type"], x["attrs"]["via"]): x for x in matcher.match()}
    print(e)
    assert e[("depends_on", "package")]["confidence"] == 0.9
    assert e[("consumes", "topic")]["confidence"] == 0.7
    assert e[("depends_on", "env")]["confidence"] == 0.5
    assert len(e) == 3


def test_sla12_http_suffix_url_and_methods(root):
    put(root,
        mk("prod", routes=[{"method": "POST", "path": "/api/v1/orders/{}", "evidence": "prod/r.py:1"},
                           {"method": "GET", "path": "/health", "evidence": "prod/r.py:2"}]),
        mk("cons", http_clients=[{"method": "POST", "target": "http://prod.svc/v1/orders/{}", "evidence": "cons/c.py:1"},
                                 {"method": "GET", "target": "/v1/orders/{}", "evidence": "cons/c.py:2"},
                                 {"method": "GET", "target": "/health", "evidence": "cons/c.py:3"}]))
    e = matcher.match()
    print(e)
    assert [(x["evidence"], x["confidence"]) for x in e] == [("cons/c.py:1", 0.7)]


def test_sla12_vanished_client_removes_edge_and_empty_result_still_clears(mirror):
    import extract
    importlib.reload(vault)
    import subprocess
    for r in ("alpha_api", "alpha_worker", "alpha_common", "beta_web"):
        extract.write_facts(extract.extract(r))
    graph.main(["build"])
    assert matcher.main(["run"]) == 0
    db = graph.open_db()
    n1 = db.execute("SELECT count(*) FROM edges WHERE type='calls_http' AND src LIKE 'repo:%' AND dst LIKE 'repo:%'").fetchone()[0]
    db.close()
    assert n1 >= 2
    for r in ("alpha_worker", "beta_web"):
        f = extract.facts_path(r, vault.default_branch(r))
        d = json.loads(f.read_text())
        d["http_clients"] = []
        f.write_text(json.dumps(d))
    assert matcher.main(["run"]) == 0
    db = graph.open_db()
    n2 = db.execute("SELECT count(*) FROM edges WHERE type='calls_http' AND src LIKE 'repo:%' AND dst LIKE 'repo:%'").fetchone()[0]
    db.close()
    print(n1, "->", n2)
    assert n2 == 0
