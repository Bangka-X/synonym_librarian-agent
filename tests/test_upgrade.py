"""SLA-25 upgrade path: utils/upgrade.sh on the fixture mirror.

(a) two runs leave .knowledge unchanged and make no Claude call; (b) the printed next-backfill
estimate equals counts recomputed here from `planner.py plan --json` and `branches.py plan`;
(c) the tmux guard refuses for this root only (read-only stub tmux on PATH); (d) bash -n on the
four scripts this item or R8 touches. Only the fake claude is ever reachable.
"""
import json
import os
import re
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest

from conftest import fake_call_count, fake_calls

TESTS = Path(__file__).resolve().parent
REPO = TESTS.parent
UTILS = REPO / "utils"
UPGRADE = UTILS / "upgrade.sh"

TMUX_STUB = """#!/usr/bin/env bash
# Read-only tmux stub: logs every call, answers list-sessions and display-message only.
printf '%s\\n' "$*" >> "$STUB_TMUX_LOG"
case "$1" in
  list-sessions) for s in ${STUB_TMUX_SESSIONS:-}; do printf '%s\\n' "$s"; done ;;
  display-message) printf '%s\\n' "${STUB_TMUX_PANE:-}" ;;
  *) exit 1 ;;
esac
"""


@pytest.fixture(autouse=True)
def code_repo_untouched():
    """No test in this file may write runtime data into the code repo (.logs, .knowledge, ...)."""
    watched = [REPO / ".logs", REPO / ".knowledge", REPO / ".repositories"]
    before = tree_state(*watched)
    yield
    assert tree_state(*watched) == before, "a test wrote into the code repo"


def tree_state(*dirs):
    out = {}
    for d in dirs:
        for p in sorted(Path(d).rglob("*")) if Path(d).exists() else []:
            if p.is_file():
                out[str(p)] = (p.stat().st_size, p.stat().st_mtime_ns)
    return out


@pytest.fixture
def tmux_stub(tmp_path, monkeypatch):
    """A tmux on PATH that never touches a real server; sessions/pane come from env."""
    bindir = tmp_path / "stubbin"
    bindir.mkdir()
    stub = bindir / "tmux"
    stub.write_text(TMUX_STUB)
    stub.chmod(0o755)
    log = tmp_path / "tmux.log"
    monkeypatch.setenv("STUB_TMUX_LOG", str(log))
    monkeypatch.delenv("STUB_TMUX_SESSIONS", raising=False)
    monkeypatch.delenv("STUB_TMUX_PANE", raising=False)
    monkeypatch.setenv("PATH", f"{bindir}{os.pathsep}{os.environ['PATH']}")
    return log


def run_upgrade(m, *args, extra_env=None):
    env = dict(os.environ, LIBRARIAN_ROOT=str(m.root), LIBRARIAN_CLAUDE_BIN=os.environ["LIBRARIAN_CLAUDE_BIN"])
    env.update(extra_env or {})
    return subprocess.run(["bash", str(UPGRADE), *args], env=env, capture_output=True, text=True,
                          timeout=600, cwd=str(m.root))


def knowledge_snapshot(root):
    """Content of .knowledge with the two known run-dependent details normalised:
    promotion.json's `generated` stamp, and graph.db compared as its sorted SQL dump (the
    rows are identical, but the file's byte layout follows insertion order)."""
    snap = {}
    know = Path(root) / ".knowledge"
    for p in sorted(know.rglob("*")):
        if not p.is_file():
            continue
        rel = p.relative_to(root).as_posix()
        if p.name == "graph.db":
            con = sqlite3.connect(str(p))
            snap[rel] = sorted(con.iterdump())
            con.close()
        elif p.name.endswith("promotion.json"):
            doc = json.loads(p.read_text())
            doc.pop("generated", None)
            snap[rel] = doc
        else:
            snap[rel] = p.read_bytes()
    return snap


def backups(root):
    return sorted(Path(root).glob(".knowledge.bak-*.tar.gz"))


def planner_rows(root):
    r = subprocess.run([sys.executable, str(UTILS / "planner.py"), "plan", "--json"],
                       capture_output=True, text=True, env=dict(os.environ, LIBRARIAN_ROOT=str(root)), check=True)
    return json.loads(r.stdout)


def branch_rows(root):
    repos = sorted(d.name for d in (Path(root) / ".repositories").iterdir() if (d / ".git").exists())
    rows = []
    for repo in repos:
        r = subprocess.run([sys.executable, str(UTILS / "branches.py"), "plan", repo], capture_output=True,
                           text=True, env=dict(os.environ, LIBRARIAN_ROOT=str(root)), check=True)
        rows += [line.split("\t") for line in r.stdout.splitlines() if line.strip()]
    return rows


# ---------------------------------------------------------------- (a) idempotent, zero Claude calls

def test_upgrade_twice_is_idempotent_and_calls_no_claude(mirror, tmux_stub):
    first = run_upgrade(mirror)
    assert first.returncode == 0, first.stdout + first.stderr
    after_first = knowledge_snapshot(mirror.root)
    assert after_first, "stage E should have written facts/graph/promotion/index"

    second = run_upgrade(mirror)
    assert second.returncode == 0, second.stdout + second.stderr
    assert knowledge_snapshot(mirror.root) == after_first

    assert fake_call_count() == 0, fake_calls()
    assert "stage E: done" in second.stdout


def test_backup_written_only_when_knowledge_has_content(mirror, tmux_stub):
    assert run_upgrade(mirror).returncode == 0
    assert backups(mirror.root) == [], "an empty .knowledge must not be backed up"

    assert run_upgrade(mirror).returncode == 0
    found = backups(mirror.root)
    assert len(found) == 1
    listing = subprocess.run(["tar", "-tzf", str(found[0])], capture_output=True, text=True, check=True).stdout
    assert ".knowledge/.vault-version" in listing


# ---------------------------------------------------------------- (b) estimate equals plan counts

def test_estimate_matches_planner_and_branch_counts(mirror, tmux_stub):
    r = run_upgrade(mirror)
    assert r.returncode == 0, r.stdout + r.stderr

    rows = planner_rows(mirror.root)
    maps = [x for x in rows if x["target"] == "map"]
    full = sum(x["action"] == "full" for x in maps)
    patch = sum(x["action"] == "patch" for x in maps)
    stamp = sum(x["action"] == "stamp" for x in maps)
    skip = sum(x["action"] == "skip" for x in maps)
    modes = {m: 0 for m in ("alias", "delta", "full", "update", "identical")}
    for cols in branch_rows(mirror.root):
        modes[cols[4]] += 1

    sys.path.insert(0, str(UTILS))
    import workspace  # noqa: E402  (stdlib-only module, imported after LIBRARIAN_ROOT is set)
    os.environ["LIBRARIAN_ROOT"] = str(mirror.root)
    workspaces = len(workspace.detect())
    decision_repos = full + patch + stamp
    dec_batches = -(-decision_repos // 8)  # DEC_BATCH_MAX=8 in digest.sh
    calls = full + patch + modes["delta"] + modes["full"] + modes["update"] + workspaces + dec_batches

    out = r.stdout
    assert f"maps by planner action: full={full} patch={patch} stamp={stamp} skip={skip}" in out
    assert (f"branch notes by mode:   alias={modes['alias']} delta={modes['delta']} full={modes['full']} "
            f"update={modes['update']} identical={modes['identical']}") in out
    assert f"workspace notes:        {workspaces}" in out
    assert f"decision repos:         {decision_repos} -> {dec_batches} batch(es)" in out
    assert re.search(rf"calls = .* = {calls}$", out, re.M), out
    assert full + modes["delta"] > 0, "fixture should exercise a non-zero estimate"
    assert fake_call_count() == 0


# ---------------------------------------------------------------- (c) tmux guard

def test_refuses_when_librarian_session_runs_for_this_root(mirror, tmux_stub, monkeypatch):
    before = tree_state(mirror.root)
    monkeypatch.setenv("STUB_TMUX_SESSIONS", "librarian-backfill")
    monkeypatch.setenv("STUB_TMUX_PANE", str(mirror.root))
    r = run_upgrade(mirror)
    assert r.returncode == 2, r.stdout + r.stderr
    assert "librarian-backfill" in r.stderr and "--force" in r.stderr
    assert tree_state(mirror.root) == before, "a refused upgrade must write nothing"
    assert fake_call_count() == 0
    used = {line.split()[0] for line in tmux_stub.read_text().splitlines() if line.strip()}
    assert used <= {"list-sessions", "display-message"}, "only read-only tmux queries are allowed"


def test_proceeds_when_session_runs_in_another_root(mirror, tmux_stub, monkeypatch, tmp_path):
    foreign = tmp_path / "elsewhere"
    foreign.mkdir()
    monkeypatch.setenv("STUB_TMUX_SESSIONS", "librarian-backfill")
    monkeypatch.setenv("STUB_TMUX_PANE", str(foreign))
    r = run_upgrade(mirror)
    assert r.returncode == 0, r.stdout + r.stderr


def test_ignores_non_librarian_session_even_in_this_root(mirror, tmux_stub, monkeypatch):
    monkeypatch.setenv("STUB_TMUX_SESSIONS", "other-work")
    monkeypatch.setenv("STUB_TMUX_PANE", str(mirror.root))
    assert run_upgrade(mirror).returncode == 0


def test_force_overrides_the_tmux_guard(mirror, tmux_stub, monkeypatch):
    monkeypatch.setenv("STUB_TMUX_SESSIONS", "librarian")
    monkeypatch.setenv("STUB_TMUX_PANE", str(mirror.root))
    r = run_upgrade(mirror, "--force")
    assert r.returncode == 0, r.stdout + r.stderr
    assert "--force" in r.stdout + r.stderr


def test_refuses_while_a_backfill_holds_the_lock(mirror, tmux_stub):
    (mirror.root / ".knowledge").mkdir(parents=True, exist_ok=True)
    (mirror.root / ".knowledge" / ".backfill.lock").write_text(f"{os.getpid()}\n")
    r = run_upgrade(mirror)
    assert r.returncode == 2, r.stdout + r.stderr
    assert "backfill" in r.stderr


# ---------------------------------------------------------------- (d) syntax of the scripts

@pytest.mark.parametrize("rel", ["utils/upgrade.sh", "init.sh", "stop.sh", "mcp/watch.sh"])
def test_scripts_pass_bash_syntax_check(rel):
    r = subprocess.run(["bash", "-n", str(REPO / rel)], capture_output=True, text=True)
    assert r.returncode == 0, r.stderr
