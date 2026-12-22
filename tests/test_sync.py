"""SLA-08 sync hardening: loop.sh fetches before every skip decision, reports empty / dirty /
reset repos, and writes .knowledge/.changed.json (I-4) from the refs it fetched.

Each test drives ``bash loop.sh`` against a fresh deterministic fixture mirror (bare origins under
``.origins``, clones under ``.repositories``). Nothing touches the code repo or real remotes.
"""
import json
import os
import re
import subprocess
from pathlib import Path

import pytest

TESTS = Path(__file__).resolve().parent
REPO = TESTS.parent
LOOP = REPO / "loop.sh"
FAKE = TESTS / "fakes" / "fake_claude.py"

SUMMARY = re.compile(r"^cloned: (\d+)  pulled: (\d+)  skipped: (\d+)  empty: (\d+)  reset: (\d+)  failed: (\d+)$",
                     re.MULTILINE)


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


def run_sync(m, reset=None):
    """Run loop.sh against the mirror. ``reset`` sets LIBRARIAN_MIRROR_RESET_ON_DIVERGE (None = default)."""
    env = m.env()  # isolated HOME, GIT_CONFIG_GLOBAL=/dev/null; strips inherited GIT_* vars
    env.update({
        "LIBRARIAN_ROOT": str(m.root),
        "LIBRARIAN_NO_DIGEST": "1",
        "LIBRARIAN_CLAUDE_BIN": str(FAKE),
        # Bare local origins are file:// remotes; allow the protocol for this git invocation.
        "GIT_CONFIG_COUNT": "1",
        "GIT_CONFIG_KEY_0": "protocol.file.allow",
        "GIT_CONFIG_VALUE_0": "always",
    })
    env.pop("LIBRARIAN_MIRROR_RESET_ON_DIVERGE", None)
    if reset is not None:
        env["LIBRARIAN_MIRROR_RESET_ON_DIVERGE"] = str(reset)
    return subprocess.run(["bash", str(LOOP)], env=env, capture_output=True, text=True, timeout=300)


def summary(proc):
    found = SUMMARY.findall(proc.stdout)
    assert len(found) == 1, f"expected one summary line, got:\n{proc.stdout}\n{proc.stderr}"
    cloned, pulled, skipped, empty, reset, failed = map(int, found[0])
    return {"cloned": cloned, "pulled": pulled, "skipped": skipped, "empty": empty,
            "reset": reset, "failed": failed}


def changed(m):
    return json.loads((m.root / ".knowledge" / ".changed.json").read_text(encoding="utf-8"))


def git_out(m, repo, *args):
    return m.git(m.clone_path(repo), *args)


def test_SLA08_empty_repo_reported_empty_not_failed(mirror):
    proc = run_sync(mirror)
    print("SLA08 proves: an origin with no branches is reported `empty`, not FAIL; exit 0, failed: 0")
    assert "empty  empty_repo" in proc.stdout.splitlines()
    assert "FAIL   empty_repo" not in proc.stdout
    s = summary(proc)
    assert s["empty"] == 1 and s["failed"] == 0
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert not any(line.startswith("failed:") for line in proc.stdout.splitlines())
    assert changed(mirror)["empty"] == ["empty_repo"]
    assert changed(mirror)["failed"] == []


def test_SLA08_force_push_resets_clean_mirror(mirror):
    assert run_sync(mirror).returncode == 0  # establishes .refs.json
    prev = mirror.sha("alpha_api", "main")
    new = mirror.force_push("alpha_api", "main", fetch=False)
    proc = run_sync(mirror)
    print("SLA08 proves: a force-pushed clean mirror is reset to @{u}, counted as reset (not failed), "
          "and listed in changed.json reset")
    assert "reset  alpha_api" in proc.stdout.splitlines()
    assert git_out(mirror, "alpha_api", "rev-parse", "HEAD") == mirror.sha("alpha_api", "main") == new
    s = summary(proc)
    assert s["reset"] == 1 and s["failed"] == 0 and proc.returncode == 0, proc.stdout + proc.stderr
    doc = changed(mirror)
    assert doc["reset"] == ["alpha_api"]
    assert doc["repos"]["alpha_api"]["main"] == {"old": prev, "new": new}


def test_SLA08_changed_json_lists_exactly_the_moved_branches(mirror):
    assert run_sync(mirror).returncode == 0  # first run: establishes the .refs.json snapshot
    prev = {r: dict(b) for r, b in mirror.shas.items()}
    new_api = mirror.advance("alpha_api", "development", {"dev_note.txt": "dev change\n"}, fetch=False)
    new_web = mirror.advance("beta_web", "dev", {"dev_note.txt": "dev change\n"}, fetch=False)
    proc = run_sync(mirror)
    print("SLA08 proves: changed.json repos holds exactly the moved repo/branch pairs, "
          "with old = previous ref and new = origin sha")
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert changed(mirror)["repos"] == {
        "alpha_api": {"development": {"old": prev["alpha_api"]["development"], "new": new_api}},
        "beta_web": {"dev": {"old": prev["beta_web"]["dev"], "new": new_web}},
    }
    assert new_api == mirror.shas["alpha_api"]["development"]
    assert new_web == mirror.shas["beta_web"]["dev"]


def test_SLA08_second_sync_without_change_has_empty_repos(mirror):
    assert run_sync(mirror).returncode == 0
    proc = run_sync(mirror)
    print("SLA08 proves: a sync with no upstream movement writes repos == {} and no stub key")
    assert proc.returncode == 0, proc.stdout + proc.stderr
    doc = changed(mirror)
    assert doc["repos"] == {}
    assert "stub" not in doc


def test_SLA08_dirty_tree_still_fetches_and_is_recorded(mirror):
    assert run_sync(mirror).returncode == 0  # establishes .refs.json
    prev = mirror.sha("alpha_common", "main")
    readme = mirror.clone_path("alpha_common") / "README.md"
    readme.write_text(readme.read_text() + "local edit\n")
    new = mirror.advance("alpha_common", "main", {"CHANGE.md": "moved upstream\n"}, fetch=False)
    proc = run_sync(mirror)
    print("SLA08 proves: a dirty tree is fetched before the skip, so origin/main moves and "
          "changed.json records it, while the merge is skipped")
    assert "skip   alpha_common (dirty)" in proc.stdout.splitlines()
    assert git_out(mirror, "alpha_common", "rev-parse", "origin/main") == new
    assert summary(proc)["skipped"] == 1
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert changed(mirror)["repos"]["alpha_common"]["main"] == {"old": prev, "new": new}
    assert readme.read_text().endswith("local edit\n")  # local work is never clobbered


def test_SLA08_reset_disabled_force_push_fails(mirror):
    print("SLA08 proves: with LIBRARIAN_MIRROR_RESET_ON_DIVERGE=0 a diverged clone is still FAIL, exit 1")
    assert run_sync(mirror, reset=0).returncode == 0  # clean baseline run
    mirror.force_push("alpha_api", "main", fetch=False)
    proc = run_sync(mirror, reset=0)
    assert "FAIL   alpha_api (fast-forward failed — diverged)" in proc.stdout
    s = summary(proc)
    assert s["failed"] == 1 and s["reset"] == 0
    assert proc.returncode == 1
    assert changed(mirror)["failed"] == ["alpha_api"]
    assert changed(mirror)["reset"] == []


def test_SLA08_changed_json_has_contract_keys(mirror):
    assert run_sync(mirror).returncode == 0
    doc = changed(mirror)
    print("SLA08 proves: .changed.json is valid JSON with keys generated, repos, empty, failed, reset")
    assert set(doc) == {"generated", "repos", "empty", "failed", "reset"}
    assert isinstance(doc["generated"], str) and re.fullmatch(
        r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}[+-]\d{2}:\d{2}", doc["generated"])
    assert not (mirror.root / ".knowledge" / ".changed.json.tmp").exists()
    assert not list((mirror.root / ".knowledge").glob("*.tmp"))
    assert (mirror.root / ".knowledge" / ".refs.json").exists()
    assert "stub" not in doc


def _run_with_tmux_stub(m, tmp_path, pane):
    """loop.sh with a fake `tmux` on PATH: has-session succeeds, display-message prints `pane`."""
    bindir = tmp_path / "stubbin"
    bindir.mkdir()
    stub = bindir / "tmux"
    stub.write_text('#!/bin/sh\ncase "$1" in has-session) exit 0;; display-message) echo "$STUB_PANE";; esac\n')
    stub.chmod(0o755)
    env = m.env()
    env.update({"LIBRARIAN_ROOT": str(m.root), "LIBRARIAN_NO_DIGEST": "1", "LIBRARIAN_CLAUDE_BIN": str(FAKE),
                "PATH": f"{bindir}:{os.environ['PATH']}", "STUB_PANE": str(pane),
                "GIT_CONFIG_COUNT": "1", "GIT_CONFIG_KEY_0": "protocol.file.allow",
                "GIT_CONFIG_VALUE_0": "always"})
    return subprocess.run(["bash", str(LOOP)], env=env, capture_output=True, text=True, timeout=300)


def test_SLA08_foreign_backfill_session_does_not_defer(mirror, tmp_path):
    p = _run_with_tmux_stub(mirror, tmp_path, tmp_path / "somewhere_else")
    print("PROVED: a librarian-backfill session whose pane is in another root is ignored")
    assert "cold-start backfill in progress" not in p.stdout, p.stdout


def test_SLA08_own_backfill_session_defers(mirror, tmp_path):
    p = _run_with_tmux_stub(mirror, tmp_path, mirror.root)
    print("PROVED: a librarian-backfill session running in this root defers the digest")
    assert "cold-start backfill in progress" in p.stdout, p.stdout
