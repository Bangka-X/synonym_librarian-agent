"""SLA-20: FTS5 search index (I-8) over notes, symbols and paths.

Each test builds on the fixture mirror (alpha_api default main; POST /v1/orders; topic
orders.created; table orders), writes notes and I-5 facts files into the mirror's .knowledge
and proves one claim through utils/index.py.
"""
import json
import os
import sqlite3
import sys
import time
from pathlib import Path

import pytest

TESTS = Path(__file__).resolve().parent
REPO = TESTS.parent
sys.path.insert(0, str(REPO / "utils"))

import index  # noqa: E402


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


MAP = """---
type: repo-map
repo: alpha_api
project: alpha
default-branch: main
summary: Orders API of the alpha project.
---
# alpha_api

## Purpose
Accepts customer orders over POST /v1/orders and announces them on the bus.

## Messaging
Publishes the topic orders.created; the zebra-crossing reconciler consumes refunds.

## Data
Table orders holds one row per order.
"""
BRANCH = """---
type: branch
repo: alpha_api
branch: development
---
# alpha_api@development

## Delta
Adds the refund flow and the list_orders helper on development.
"""
DECISIONS = """---
type: decisions
repo: alpha_api
---
# decisions

## 2026-01-01 queue choice
We picked the message bus over direct http for orders.
"""
WORKER_MAP = """---
type: repo-map
repo: alpha_worker
default-branch: main
---
# alpha_worker

## Purpose
Consumes orders.created and sends receipts.
"""


def facts(repo, branch, symbols, paths, sha="s1", generated="g1"):
    return {"repo": repo, "branch": branch, "sha": sha, "generated": generated,
            "blobs": {p: "b" * 40 for p in paths},
            "symbols": [{"name": n, "kind": k, "path": p, "line": ln} for n, k, p, ln in symbols]}


@pytest.fixture
def vault(mirror):
    k = mirror.root / ".knowledge"
    (k / "alpha_api" / "branches").mkdir(parents=True)
    (k / "alpha_worker").mkdir()
    (k / ".facts").mkdir()
    (k / "alpha_api" / "alpha_api.md").write_text(MAP)
    (k / "alpha_api" / "branches" / "alpha_api@development.md").write_text(BRANCH)
    (k / "alpha_api" / "alpha_api.decisions.md").write_text(DECISIONS)
    (k / "alpha_worker" / "alpha_worker.md").write_text(WORKER_MAP)
    write_facts(k, "alpha_api@main", facts(
        "alpha_api", "main",
        [("create_order", "function", "src/orders/routes.py", 12), ("publish", "function", "src/bus.py", 3)],
        ["src/orders/routes.py", "src/bus.py", "node_modules/x/orders.js", "static/app.min.js"]))
    write_facts(k, "alpha_api@development", facts(
        "alpha_api", "development", [("refund", "function", "src/refunds.py", 5)],
        ["src/refunds.py", "src/orders/routes.py"]))
    write_facts(k, "alpha_worker@main", facts(
        "alpha_worker", "main", [("send_receipt", "function", "worker/receipts.py", 8)],
        ["worker/receipts.py"]))
    return mirror


def write_facts(k, stem, doc):
    (k / ".facts" / f"{stem}.json").write_text(json.dumps(doc))


def test_SLA20_symbol_query_finds_definition_with_cite(vault):
    index.build()
    hits = index.search("create_order", kind="symbol")
    print("proves: symbol query ranks the definition first with a repo/path:line cite ->", hits[0])
    assert hits[0]["kind"] == "symbol" and hits[0]["repo"] == "alpha_api"
    assert hits[0]["path"] == "src/orders/routes.py" and hits[0]["line"] == 12
    assert hits[0]["cite"] == "alpha_api/src/orders/routes.py:12"


def test_SLA20_partial_path_matches_and_cites_non_default_branch(vault):
    index.build()
    hits = index.search("order", kind="path")
    print("proves: partial path `order` finds src/orders/routes.py ->", [h["cite"] for h in hits])
    cites = [h["cite"] for h in hits]
    assert "alpha_api/src/orders/routes.py" in cites
    assert "alpha_api@development/src/orders/routes.py" in cites  # @branch only when not default
    assert all(h["line"] == 0 for h in hits)


def test_SLA20_note_phrase_first_hit_is_locate_only(vault):
    index.build()
    hits = index.search("zebra-crossing reconciler", kind="note")
    print("proves: a distinctive note phrase returns the note section first ->", hits[0])
    h = hits[0]
    assert h["kind"] == "note" and h["cite"] == ".knowledge/alpha_api/alpha_api.md"
    assert h["path"] == h["cite"] and h["heading"] == "Messaging"
    assert h["repo"] == "alpha_api" and h["branch"] == "main"
    assert "locate only" in h["snippet"] and "zebra" in h["snippet"]


def test_SLA20_map_outranks_decisions_and_branch_notes_for_same_term(vault):
    index.build()
    hits = index.search("orders", kind="note")
    print("proves: type boost puts the repo map before the decisions note ->",
          [(h["path"], h["score"]) for h in hits])
    paths = [h["path"] for h in hits]
    assert paths.index(".knowledge/alpha_api/alpha_api.md") < paths.index(".knowledge/alpha_api/alpha_api.decisions.md")


def test_SLA20_kind_repos_and_branch_filters(vault):
    index.build()
    anykinds = {h["kind"] for h in index.search("orders")}
    only_sym = {h["kind"] for h in index.search("create_order", kind="symbol")}
    in_worker = index.search("orders", repos=["alpha_worker"])
    dev = index.search("refund", kind="symbol", branch="development")
    main_ref = index.search("refund", kind="symbol", branch="main")
    print("proves: filters narrow kind, repo and branch ->", anykinds, only_sym, len(in_worker), dev, main_ref)
    assert {"note", "path"} <= anykinds and only_sym == {"symbol"}
    assert in_worker and all(h["repo"] == "alpha_worker" for h in in_worker)
    assert [h["cite"] for h in dev] == ["alpha_api@development/src/refunds.py:5"]
    assert main_ref == []
    assert index.search("orders", kind="note", branch="development")[0]["path"].endswith("alpha_api@development.md")


def test_SLA20_incremental_rebuild_touches_only_changed_note(vault):
    k = vault.root / ".knowledge"
    index.build()
    assert index.LAST_STATS["notes"] == 4 and index.LAST_STATS["facts"] == 3
    index.build()
    print("proves: second build with no change does no work ->", index.LAST_STATS)
    assert index.LAST_STATS == {"notes": 0, "facts": 0, "removed": 0}
    m = k / "alpha_worker" / "alpha_worker.md"
    time.sleep(0.01)
    m.write_text(WORKER_MAP + "\n## Extra\nquokka-handling lives here.\n")
    os.utime(m, ns=(time.time_ns(), time.time_ns() + 10**9))
    index.build([str(m)])
    print("proves: touching one note re-indexes only that note ->", index.LAST_STATS)
    assert index.LAST_STATS["notes"] == 1 and index.LAST_STATS["facts"] == 0
    assert index.search("quokka-handling", kind="note")[0]["repo"] == "alpha_worker"
    # a full build afterwards finds nothing else to do, and the old text of other notes survives
    index.build()
    assert index.LAST_STATS == {"notes": 0, "facts": 0, "removed": 0}
    assert index.search("zebra", kind="note")


def test_SLA20_changed_facts_replace_old_rows_and_deleted_note_is_dropped(vault):
    k = vault.root / ".knowledge"
    index.build()
    write_facts(k, "alpha_api@main", facts(
        "alpha_api", "main", [("cancel_order", "function", "src/orders/cancel.py", 1)],
        ["src/orders/cancel.py"], sha="s2", generated="g2"))
    (k / "alpha_api" / "alpha_api.decisions.md").unlink()
    index.build()
    print("proves: new facts replace the old rows; a deleted note leaves the index ->", index.LAST_STATS)
    assert index.LAST_STATS["facts"] == 1 and index.LAST_STATS["removed"] == 1
    assert index.search("create_order", kind="symbol") == []
    assert index.search("cancel_order", kind="symbol")[0]["line"] == 1
    assert not [h for h in index.search("message bus direct http", kind="note")
                if h["path"].endswith("decisions.md")]


@pytest.mark.parametrize("q", ['a"b (c*', '"', "*", "AND OR NOT", "NEAR(", "a:b", "'; DROP TABLE notes;--", "", "   ", "ab", "é\x00ü"])
def test_SLA20_weird_queries_never_raise(vault, q):
    index.build()
    for kind in ("any", "note", "symbol", "path"):
        out = index.search(q, kind=kind)
        assert isinstance(out, list)
    print("proves: user text is quoted, never an FTS syntax error ->", repr(q))


def test_SLA20_missing_db_returns_empty_and_is_not_created(mirror):
    db = mirror.root / ".knowledge" / ".index" / "search.db"
    assert index.search("anything") == [] and index.search("x", kind="symbol") == []
    assert not db.exists() and not index.is_built()
    print("proves: missing db -> [] / is_built False, search creates nothing")


def test_SLA20_is_built_after_build_and_no_facts_dir_is_fine(mirror):
    k = mirror.root / ".knowledge"
    (k / "alpha_api").mkdir(parents=True)
    (k / "alpha_api" / "alpha_api.md").write_text(MAP)
    assert not k.joinpath(".facts").exists()
    index.build()
    print("proves: notes are indexed without any .facts dir; symbols/paths just return nothing")
    assert index.is_built()
    assert index.search("zebra-crossing", kind="note")
    assert index.search("create_order", kind="symbol") == [] and index.search("orders", kind="path") == []


def test_SLA20_vendored_and_minified_paths_excluded(vault):
    index.build()
    paths = [h["path"] for h in index.search("orders", kind="path")]
    print("proves: node_modules / *.min.* paths never enter the index ->", paths)
    assert paths and not any("node_modules" in p for p in paths)
    assert index.search("app.min", kind="path") == []
    db = sqlite3.connect(vault.root / ".knowledge" / ".index" / "search.db")
    assert db.execute("SELECT count(*) FROM paths WHERE path LIKE '%node_modules%' OR path LIKE '%.min.%'").fetchone()[0] == 0


def test_SLA20_cli_build_and_search(vault, capsys):
    assert index.main(["build"]) == 0
    assert index.main(["search", "create_order", "--kind", "symbol", "--limit", "1"]) == 0
    out = json.loads(capsys.readouterr().out)
    print("proves: CLI build + search round-trip ->", out)
    assert len(out) == 1 and out[0]["cite"].endswith("routes.py:12")


def test_SLA20_code_repo_untouched_by_build_and_search(vault):
    before = tree_state(REPO / ".knowledge", REPO / ".logs")
    index.build()
    index.search("orders")
    assert tree_state(REPO / ".knowledge", REPO / ".logs") == before
    assert (vault.root / ".knowledge" / ".index" / "search.db").is_file()
    print("proves: the db lives under LIBRARIAN_ROOT, never in the code repo")
