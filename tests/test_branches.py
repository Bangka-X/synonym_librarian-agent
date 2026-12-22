"""SLA-05 tests: watched-branch resolution (BRANCH_WATCH) and plan() env/feature rows.

Fixture commits are dated 2023, so tests that need a "fresh" feature branch set a huge
BRANCH_MAX_AGE_DAYS and the "old feature" test sets it to 1.
"""
import importlib
import os
import subprocess
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
UTILS = REPO / "utils"
sys.path.insert(0, str(UTILS))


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


def load(mirror):
    """(branches, vault) bound to the mirror root (vault reads LIBRARIAN_ROOT at import)."""
    import vault
    import branches
    assert os.environ.get("LIBRARIAN_ROOT") == str(mirror.root)
    v = importlib.reload(vault)
    return importlib.reload(branches), v


def add_branch(mirror, repo, branch, start="origin/main", commit=True):
    """Create `branch` on origin (optionally with one commit) and fetch it into the mirror clone."""
    wd = mirror.work / repo
    mirror.git(wd, "checkout", "-q", "-B", branch, start)
    if commit:
        mirror._commit(repo, {f"{branch.replace('/', '_')}.txt": branch + "\n"}, f"work on {branch}")
    mirror._push(repo, branch)
    mirror.git(mirror.clone_path(repo), "fetch", "-q", "origin")


def rows(tasks):
    return {t.branch: t for t in tasks}


def test_SLA05_beta_web_main_and_dev_notes_production_baseline(mirror):
    br, _ = load(mirror)
    w = {x.canonical: x for x in br.watched("beta_web")}
    assert w["main"].ref == "origin/main"
    assert w["development"].ref == "origin/dev"
    assert w["production"].ref == "origin/production"
    assert w["main"].sha == mirror.sha("beta_web", "main")
    assert len(w["main"].tree) == 40
    plan = br.plan("beta_web")
    r = rows(plan)
    assert sorted(r) == ["dev", "main"]
    assert r["main"].canonical == "main" and r["dev"].canonical == "development"
    assert all(t.kind == "env" and t.base == "production" for t in plan)
    assert "production" not in r
    print("PROVED: beta_web watched main/dev/production; plan = env main + dev, production is baseline")


def test_SLA05_alpha_api_env_rows_canonical_and_no_main_task(mirror):
    br, _ = load(mirror)
    plan = br.plan("alpha_api")
    assert [t.branch for t in plan] == ["development", "production", "staging"]
    canon = {t.branch: t.canonical for t in plan}
    assert canon == {"development": "development", "staging": "staging", "production": "production"}
    assert all(t.kind == "env" and t.mode in ("full", "identical", "alias", "delta") for t in plan)
    assert "main" not in rows(plan)
    assert all(len(t.row()) == 8 for t in plan)
    print("PROVED: alpha_api env rows", [(t.branch, t.canonical, t.mode) for t in plan], "no main row")


def test_SLA05_watched_branch_outside_env_pattern_becomes_env_task(mirror):
    br, _ = load(mirror)
    add_branch(mirror, "alpha_api", "stg")
    mirror.git(mirror.work / "alpha_api", "push", "-q", "origin", ":staging")
    mirror.git(mirror.clone_path("alpha_api"), "fetch", "-q", "--prune", "origin")
    r = rows(br.plan("alpha_api"))
    assert r["stg"].kind == "env" and r["stg"].canonical == "staging"
    assert "staging" not in r
    print("PROVED: `stg` (not in BRANCH_ENV_PATTERN) is an env task with canonical staging")


def test_SLA05_env_pattern_branch_outside_watch_keeps_old_behaviour(mirror):
    br, _ = load(mirror)
    add_branch(mirror, "alpha_api", "release/1.0")
    r = rows(br.plan("alpha_api"))
    assert r["release/1.0"].kind == "env" and r["release/1.0"].canonical is None
    print("PROVED: release/1.0 stays env with canonical None")


def test_SLA05_feature_rules_unchanged(mirror, monkeypatch):
    monkeypatch.setenv("BRANCH_MAX_AGE_DAYS", "100000")
    br, _ = load(mirror)
    add_branch(mirror, "alpha_api", "feature/x")
    add_branch(mirror, "alpha_api", "feature/merged", commit=False)   # points at main
    plan = br.plan("alpha_api")
    r = rows(plan)
    assert r["feature/x"].kind == "feature" and r["feature/x"].canonical is None
    assert r["feature/x"].mode == "full"
    assert "feature/merged" not in r
    assert plan[-1].branch == "feature/x" and all(t.kind == "env" for t in plan[:-1])
    print("PROVED: feature/x is a feature row (last); merged feature skipped; env rows first")


def test_SLA05_old_feature_skipped(mirror, monkeypatch):
    monkeypatch.setenv("BRANCH_MAX_AGE_DAYS", "1")
    br, _ = load(mirror)
    add_branch(mirror, "alpha_api", "feature/x")
    assert "feature/x" not in rows(br.plan("alpha_api"))
    print("PROVED: feature older than BRANCH_MAX_AGE_DAYS is skipped")


def test_SLA05_alpha_worker_and_empty_repo(mirror):
    br, _ = load(mirror)
    assert [t.branch for t in br.plan("alpha_worker")] == ["production"]
    assert [w.canonical for w in br.watched("alpha_worker")] == ["main", "production"]
    assert br.watched("empty_repo") == []
    assert br.plan("empty_repo") == []
    print("PROVED: alpha_worker -> production env only; empty_repo -> [] and []")


def test_SLA05_watch_aliases_first_existing_wins(mirror, monkeypatch):
    monkeypatch.setenv("BRANCH_WATCH", "production=prod|production")
    br, _ = load(mirror)
    assert br.watched("alpha_worker")[0].ref == "origin/production"      # prod absent: skipped
    add_branch(mirror, "alpha_worker", "prod")
    assert [w.ref for w in br.watched("alpha_worker")] == ["origin/prod"]  # both exist: first wins
    t = rows(br.plan("alpha_worker"))
    assert t["prod"].canonical == "production"
    print("PROVED: unknown alias skipped; first existing alias wins")


def test_SLA05_watch_prod_only(mirror, monkeypatch):
    monkeypatch.setenv("BRANCH_WATCH", "production=prod|production")
    br, _ = load(mirror)
    add_branch(mirror, "alpha_worker", "prod", start="origin/production")
    mirror.git(mirror.clone_path("alpha_worker"), "update-ref", "-d", "refs/remotes/origin/production")
    assert [w.ref for w in br.watched("alpha_worker") if w.canonical == "production"] == ["origin/prod"]
    print("PROVED: only `prod` exists -> picked")


@pytest.mark.parametrize("bad", ["garbage", "a=", "=b", "x=a;x=b"])
def test_SLA05_invalid_watch_raises_and_cli_exits_nonzero(mirror, monkeypatch, bad):
    monkeypatch.setenv("BRANCH_WATCH", bad)
    br, _ = load(mirror)
    with pytest.raises(ValueError, match="BRANCH_WATCH"):
        br.watched("alpha_api")
    with pytest.raises(ValueError, match="BRANCH_WATCH"):
        br.plan("alpha_api")
    r = subprocess.run([sys.executable, str(UTILS / "branches.py"), "plan", "alpha_api"],
                       env=dict(os.environ), capture_output=True, text=True)
    assert r.returncode == 2 and "BRANCH_WATCH" in r.stderr and "Traceback" not in r.stderr
    print("PROVED: invalid", repr(bad), "-> ValueError + CLI exit 2:", r.stderr.strip())


def test_SLA05_vault_branches_plan_equals_branches_plan_cli(mirror):
    env = dict(os.environ)
    a = subprocess.run([sys.executable, str(UTILS / "vault.py"), "branches-plan", "alpha_api"],
                       env=env, capture_output=True, text=True)
    b = subprocess.run([sys.executable, str(UTILS / "branches.py"), "plan", "alpha_api"],
                       env=env, capture_output=True, text=True)
    assert a.returncode == 0 and b.returncode == 0, (a.stderr, b.stderr)
    assert a.stdout == b.stdout and a.stdout.strip()
    assert all(len(l.split("\t")) == 8 for l in a.stdout.splitlines())
    print("PROVED: vault branches-plan == branches plan, 8 columns:\n" + a.stdout)


def test_SLA05_branches_line_lists_default_baseline_without_note(mirror):
    _, v = load(mirror)
    v.branch_write("beta_web", "main", "env", "## Status\nbody\n", summary="main env")
    line = v.branches_line("beta_web")
    print(line)
    assert "baseline: production (default)" in line and "[[beta_web@main|main]]" in line
    assert "[[beta_web@production" not in line, "the default branch has no note"
