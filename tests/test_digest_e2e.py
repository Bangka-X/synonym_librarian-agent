"""SLA-19 tests: the changed-set parallel digest, graph-driven aggregation and backfill stage E.

Every test runs digest.sh / backfill.sh against a scratch LIBRARIAN_ROOT fixture mirror with the fake
claude (tests/fakes/fake_claude.py); no real claude, nothing under the code repo is written.
"""
import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path

import pytest

from conftest import FAKE_CLAUDE, REPO_ROOT

DIGEST = REPO_ROOT / "utils" / "digest.sh"
BACKFILL = REPO_ROOT / "utils" / "backfill.sh"
sys.path.insert(0, str(REPO_ROOT / "utils"))
from build_mirror import build_mirror  # noqa: E402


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
    watched = [REPO_ROOT / ".logs", REPO_ROOT / ".knowledge", REPO_ROOT / ".repositories"]
    before = tree_state(*watched)
    yield
    assert tree_state(*watched) == before, "a test wrote into the code repo"


def script_env(m, log, **extra):
    e = {k: v for k, v in os.environ.items() if not k.startswith(("LIBRARIAN_", "FAKE_CLAUDE", "DIGEST_", "BACKFILL_"))}
    e.update(LIBRARIAN_ROOT=str(m.root), LIBRARIAN_CLAUDE_BIN=str(FAKE_CLAUDE), FAKE_CLAUDE_LOG=str(log),
             HOME=str(m.home), LIBRARIAN_NO_BRANCHES="1")
    e.update(extra)
    return e


class Run:
    """A fixture mirror plus the env its scripts run with."""

    def __init__(self, tmp, name="root", **extra):
        self.tmp = Path(tmp)
        self.m = build_mirror(self.tmp / name)
        self.log = self.tmp / f"{name}.fake_claude.log"
        self.env = script_env(self.m, self.log, **extra)
        self.root = self.m.root

    def digest(self, *args, **extra):
        r = subprocess.run(["bash", str(DIGEST), *args], env={**self.env, **extra}, cwd=str(self.root),
                           capture_output=True, text=True, timeout=300)
        assert r.returncode == 0, r.stdout + r.stderr
        return r.stdout

    def ledger(self):
        f = self.root / ".logs" / "ledger.jsonl"
        return [json.loads(l) for l in f.read_text().splitlines()] if f.exists() else []

    def calls(self):
        return len(self.log.read_text().splitlines()) if self.log.exists() else 0

    def pyval(self, code):
        r = subprocess.run([sys.executable, "-c", f"import sys; sys.path.insert(0, {str(REPO_ROOT / 'utils')!r})\n{code}"],
                           env=self.env, capture_output=True, text=True)
        assert r.returncode == 0, r.stderr
        return r.stdout

    def state(self):
        f = self.root / ".knowledge" / ".agg-state.json"
        return json.loads(f.read_text()) if f.exists() else {}

    def sync_head(self, repo):
        self.m.git(self.m.repositories / repo, "reset", "-q", "--hard", f"origin/{self.m.defaults[repo]}")


@pytest.fixture
def run(tmp_path):
    return Run(tmp_path)


def pairs(lines):
    return [(l["kind"], l["repo"]) for l in lines]


def test_SLA19_unchanged_rerun_makes_zero_claude_calls(run):
    """SLA-19: full digest of the fixture, then an unchanged re-run -> 0 new Claude calls and 0 new ledger lines."""
    out = run.digest()
    first = run.ledger()
    kinds = sorted({l["kind"] for l in first})
    assert {"map_full", "decisions", "overview", "connections"} <= set(kinds), kinds
    calls, lines = run.calls(), len(first)
    out2 = run.digest()
    assert run.calls() == calls and len(run.ledger()) == lines, out2
    assert "skip    project alpha (overview current)" in out2, out2
    print(f"first digest: {lines} ledger lines {kinds}; unchanged re-run: +{run.calls() - calls} calls, "
          f"+{len(run.ledger()) - lines} ledger lines (workspace ingest included)")


def test_SLA19_one_repo_change_only_that_repos_work_plus_aggregation_if_hash_changed(run):
    """SLA-19: a one-repo change -> only that repo's map/patch/stamp + decisions; aggregation only if its hash changed."""
    run.digest()
    base = len(run.ledger())

    # (1) a change that leaves the interface alone: the repo is patched, nothing aggregates.
    run.m.advance("alpha_worker", "main", {"worker/notes.py": "# notes\nX = 1\n",
                                           "worker/more.py": "# more\nY = 2\n"}, msg="chore: internal")
    run.sync_head("alpha_worker")
    before = run.state()
    out = run.digest()
    new = run.ledger()[base:]
    assert {r for k, r in pairs(new) if k.startswith("map_")} == {"alpha_worker"}, pairs(new)
    assert {k for k, _ in pairs(new)} <= {"map_patch", "map_full", "decisions"}, pairs(new)
    assert not any(k in ("overview", "connections") for k, _ in pairs(new)), pairs(new)
    assert run.state() == before
    assert "skip    project alpha (overview current)" in out, out
    print("internal change ledger:", pairs(new))
    base = len(run.ledger())

    # (2) a new route on alpha_api: the interface hash moves -> its project overview (and the flows) refresh.
    run.m.advance("alpha_api", "main", {"app/extra.py": 'from fastapi import APIRouter\n\nrouter = APIRouter()\n\n\n'
                                                        '@router.get("/extra")\ndef extra():\n    return 1\n'},
                  msg="feat: add /extra")
    run.sync_head("alpha_api")
    before = run.state()
    run.digest()
    new = run.ledger()[base:]
    assert {r for k, r in pairs(new) if k.startswith("map_")} == {"alpha_api"}, pairs(new)
    after = run.state()
    moved = after["projects"]["alpha"] != before["projects"]["alpha"]
    assert moved, "the new route must change alpha's interface/edge hash"
    assert [k for k, _ in pairs(new)].count("overview") == 1, pairs(new)
    assert [r for k, r in pairs(new) if k == "overview"] == [None]
    conn_moved = after["connections"] != before["connections"]
    assert [k for k, _ in pairs(new)].count("connections") == (1 if conn_moved else 0), pairs(new)
    print("route change ledger:", pairs(new), "alpha hash moved:", moved, "global hash moved:", conn_moved)


def test_SLA19_concurrency_4_is_faster_than_1(tmp_path):
    """SLA-19: wall time of the first digest with DIGEST_CONCURRENCY=4 is lower than with 1 (fake claude sleeps 0.2 s)."""
    times = {}
    for n in (1, 4):
        r = Run(tmp_path, name=f"c{n}", FAKE_CLAUDE_SLEEP="0.2", DIGEST_CONCURRENCY=str(n))
        t0 = time.monotonic()
        r.digest()
        times[n] = time.monotonic() - t0
        assert len([l for l in r.ledger() if l["kind"] == "map_full"]) == 6
    print(f"first digest wall time: DIGEST_CONCURRENCY=1 -> {times[1]:.2f}s, DIGEST_CONCURRENCY=4 -> {times[4]:.2f}s")
    assert times[4] < times[1], times


def test_SLA19_connections_edge_lines_match_graph_render(run):
    """SLA-19: connections.md edge lines equal graph.render_edges_md() exactly (and no Claude wrote them)."""
    run.digest()
    expect = run.pyval("import graph; print(graph.render_edges_md(), end='')").splitlines()
    assert expect, "the fixture graph must have repo-to-repo edges"
    text = (run.root / ".knowledge" / "connections.md").read_text()
    sec = re.search(r"^## Cross-project edges\n(.*?)(?=^## |\Z)", text, re.M | re.S).group(1)
    got = [l for l in sec.splitlines() if l.startswith("- [[")]
    assert got == expect
    # the roster is graph-independent text from the notes; flows is the only Claude-written section
    assert "## Roster" in text and "## End-to-end flows" in text
    conn_calls = [l for l in run.ledger() if l["kind"] == "connections"]
    assert len(conn_calls) == 1
    print("connections.md edge lines == render_edges_md():", len(got), "lines")


def test_SLA19_overview_roles_and_edges_come_from_the_graph(run):
    """SLA-19: the overview's Repos and roles + flow edge lines are generated from the graph; state file written."""
    run.digest()
    text = (run.root / ".knowledge" / "alpha" / "alpha.overview.md").read_text()
    assert "- [[alpha_worker]] — " in text and "depends on [[alpha_api]]" in text
    assert "- [[alpha_worker]] → [[alpha_api]] — calls_http" in text
    st = run.state()
    assert set(st["projects"]["alpha"]["iface"]) == {"alpha_api", "alpha_common", "alpha_worker"}
    assert st["connections"]["edge"]
    # --force rebuilds regardless of the state
    base = len(run.ledger())
    run.digest("--force", "alpha_common")
    assert "overview" in [l["kind"] for l in run.ledger()[base:]]


def test_SLA19_no_graph_keeps_the_old_member_digested_rule(tmp_path):
    """SLA-19: with LIBRARIAN_NO_GRAPH the overview is rebuilt when a member was digested, otherwise left alone."""
    r = Run(tmp_path, LIBRARIAN_NO_GRAPH="1", LIBRARIAN_NO_INDEX="1")
    r.digest()
    base = len(r.ledger())
    r.digest()
    assert len(r.ledger()) == base
    r.m.advance("alpha_worker", "main", {"worker/notes.py": "# n\n", "worker/more.py": "# m\n"}, msg="chore: x")
    r.sync_head("alpha_worker")
    r.digest()
    kinds = [k for k, _ in pairs(r.ledger()[base:])]
    assert "overview" in kinds and "connections" in kinds, kinds
    assert not (r.root / ".knowledge" / ".agg-state.json").exists()


def test_SLA19_no_maps_does_not_trip_set_u(tmp_path):
    """SLA-19: a mirror where no repo has a map (all failed) does not die with 'unbound variable' under set -u."""
    r = Run(tmp_path, FAKE_CLAUDE_EXIT="1", LIBRARIAN_NO_GRAPH="1", LIBRARIAN_NO_INDEX="1")
    p = subprocess.run(["bash", str(DIGEST)], env=r.env, cwd=str(r.root), capture_output=True, text=True, timeout=300)
    assert "unbound variable" not in p.stdout + p.stderr, p.stdout + p.stderr
    assert "digested: 0" in p.stdout


def test_SLA19_backfill_stage_e_builds_graph_and_index_without_claude(run):
    """SLA-19: backfill stage E (extract + graph + matcher + promotion + index) makes 0 Claude calls."""
    p = subprocess.run(["bash", str(BACKFILL)], env={**run.env, "BACKFILL_STAGE_E_ONLY": "1"}, cwd=str(run.root),
                       capture_output=True, text=True, timeout=300)
    assert p.returncode == 0, p.stdout + p.stderr
    k = run.root / ".knowledge"
    assert run.calls() == 0 and not run.ledger()
    assert (k / ".graph" / "graph.db").is_file() and (k / ".index" / "search.db").is_file()
    assert len(list((k / ".facts").glob("*.json"))) >= 4
    assert (k / ".promotion.json").is_file()
    assert "Stage E" in p.stdout
    print("stage E: 0 Claude calls; facts", len(list((k / ".facts").glob("*.json"))), "graph.db + search.db built")


def test_SLA19_backfill_stage_e_respects_no_graph_and_no_index(tmp_path):
    """SLA-19: stage E skips the graph under LIBRARIAN_NO_GRAPH and the index under LIBRARIAN_NO_INDEX."""
    r = Run(tmp_path, LIBRARIAN_NO_GRAPH="1", LIBRARIAN_NO_INDEX="1")
    p = subprocess.run(["bash", str(BACKFILL)], env={**r.env, "BACKFILL_STAGE_E_ONLY": "1"}, cwd=str(r.root),
                       capture_output=True, text=True, timeout=300)
    assert p.returncode == 0, p.stdout + p.stderr
    k = r.root / ".knowledge"
    assert not (k / ".graph" / "graph.db").exists() and not (k / ".index" / "search.db").exists()
    assert not (k / ".facts").exists() or not list((k / ".facts").glob("*.json"))
    assert r.calls() == 0


def test_SLA19_watched_branches_get_facts_and_notes_and_rerun_is_free(tmp_path):
    """SLA-19: with branches enabled the first digest writes the watched-branch notes (staging is an alias, no
    Claude), extracts branch facts, and an unchanged re-run makes 0 Claude calls."""
    r = Run(tmp_path)
    r.env.pop("LIBRARIAN_NO_BRANCHES")
    k = r.root / ".knowledge"
    k.mkdir(exist_ok=True)
    (k / ".branches-enabled").write_text("")
    r.digest()
    for repo, branch in [("alpha_api", "development"), ("alpha_api", "staging"), ("alpha_api", "production"),
                         ("beta_web", "main"), ("beta_web", "dev")]:
        assert (k / repo / "branches" / f"{repo}@{branch}.md").is_file(), (repo, branch)
        assert (k / ".facts" / f"{repo}@{branch}.json").is_file(), (repo, branch)
    assert "Same tree as" in (k / "alpha_api" / "branches" / "alpha_api@staging.md").read_text() \
        or "alias" in (k / "alpha_api" / "branches" / "alpha_api@staging.md").read_text().lower()
    ledger = r.ledger()
    assert not [l for l in ledger if l["kind"].startswith("branch_") and l["branch"] == "staging"]
    counts = {}
    for l in ledger:
        counts[l["kind"]] = counts.get(l["kind"], 0) + 1
    calls = r.calls()
    r.digest()
    assert r.calls() == calls and len(r.ledger()) == len(ledger)
    print("branches enabled, first digest Claude calls per ledger kind:", dict(sorted(counts.items())), "| re-run: +0")


def test_SLA19_backfill_stage_e_needs_no_claude_binary(run):
    """SLA-19: Stage E works with no claude on PATH and a missing LIBRARIAN_CLAUDE_BIN; later stages fail clearly."""
    env = {**run.env, "LIBRARIAN_CLAUDE_BIN": str(run.tmp / "no-such-claude"), "BACKFILL_STAGE_E_ONLY": "1"}
    env["PATH"] = os.pathsep.join(d for d in env["PATH"].split(os.pathsep) if not os.path.exists(os.path.join(d, "claude")))
    p = subprocess.run(["bash", str(BACKFILL)], env=env, cwd=str(run.root), capture_output=True, text=True, timeout=300)
    assert p.returncode == 0, p.stdout + p.stderr
    k = run.root / ".knowledge"
    assert list((k / ".facts").glob("*.json")) and (k / ".graph" / "graph.db").is_file() \
        and (k / ".index" / "search.db").is_file()
    assert run.calls() == 0 and not run.ledger()
    env.pop("BACKFILL_STAGE_E_ONLY")
    p = subprocess.run(["bash", str(BACKFILL)], env=env, cwd=str(run.root), capture_output=True, text=True, timeout=300)
    assert p.returncode == 1 and "CLI (LIBRARIAN_CLAUDE_BIN) is not on PATH" in p.stdout + p.stderr, p.stdout + p.stderr
    assert run.calls() == 0


def test_SLA19_digest_auto_enrolls_missing_workspace_members_once(tmp_path):
    """SLA-19 (R23): the digest's workspace step appends the missing member to .repos.input inside the marked
    block, a second run adds nothing, and WORKSPACE_AUTO_ENROLL=0 leaves the file alone."""
    r = Run(tmp_path)
    r.digest()
    f = r.root / ".repos.input"
    text = f.read_text()
    assert "# --- auto: workspace ws_workspace ---" in text and "gamma_missing" in text, text
    r.digest()
    assert f.read_text() == text and text.count("gamma_missing") == 1
    off = Run(tmp_path / "off", WORKSPACE_AUTO_ENROLL="0")
    off.digest()
    assert "gamma_missing" not in (off.root / ".repos.input").read_text() if (off.root / ".repos.input").exists() else True


def test_SLA19_backfill_stage_e_auto_enrolls(run):
    """SLA-19 (R23): backfill Stage E enrolls missing workspace members too, with 0 Claude calls."""
    p = subprocess.run(["bash", str(BACKFILL)], env={**run.env, "BACKFILL_STAGE_E_ONLY": "1"}, cwd=str(run.root),
                       capture_output=True, text=True, timeout=300)
    assert p.returncode == 0, p.stdout + p.stderr
    assert "gamma_missing" in (run.root / ".repos.input").read_text()
    assert run.calls() == 0
