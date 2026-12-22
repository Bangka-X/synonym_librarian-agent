"""SLA-06 tests: divergence-based branch modes (identical | alias | delta | full | update)."""
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))
from conftest import fake_calls  # noqa: E402
from test_branches import add_branch, load, rows, tree_state, REPO, UTILS  # noqa: E402,F401


@pytest.fixture(autouse=True)
def code_repo_untouched():
    watched = [REPO / ".logs", REPO / ".knowledge", REPO / ".repositories"]
    before = tree_state(*watched)
    yield
    assert tree_state(*watched) == before, "a test wrote into the code repo"


def test_SLA06_alpha_api_staging_alias_production_and_development_delta(mirror):
    br, _ = load(mirror)
    r = rows(br.plan("alpha_api"))
    assert r["staging"].mode == "alias" and r["staging"].alias_of == "development"
    assert r["development"].mode == "delta" and r["development"].alias_of is None
    assert r["production"].mode == "delta"          # behind main: three-dot diff is empty
    assert br.divergence_size(str(mirror.clone_path("alpha_api")), "main", "production") == (0, 0)
    assert br.divergence_size("alpha_api", "main", "development")[0] == 3
    print("PROVED: staging aliases development; development (3 files) and production (behind) are delta")


def test_SLA06_alias_of_default_branch_when_tree_equals_main(mirror):
    br, _ = load(mirror)
    add_branch(mirror, "alpha_api", "release-a", start="origin/main", commit=False)
    mirror.git(mirror.work / "alpha_api", "commit", "-q", "--allow-empty", "-m", "empty", date=True)
    mirror._push("alpha_api", "release-a")
    mirror.git(mirror.clone_path("alpha_api"), "fetch", "-q", "origin")
    r = rows(br.plan("alpha_api"))
    assert r["staging"].alias_of == "development"            # unchanged
    assert r["release-a"].mode == "alias" or r["release-a"].mode == "identical"
    assert r["release-a"].mode == "alias" and r["release-a"].alias_of == "main"
    print("PROVED: a branch with main's tree but a different commit aliases the default branch")


def test_SLA06_large_divergence_is_full_and_lockfiles_are_ignored(mirror, monkeypatch):
    monkeypatch.setenv("BRANCH_DELTA_MAX_FILES", "2")
    br, _ = load(mirror)
    assert rows(br.plan("alpha_api"))["development"].mode == "full"      # 3 files > 2
    monkeypatch.setenv("BRANCH_DELTA_MAX_FILES", "40")
    monkeypatch.setenv("BRANCH_DELTA_MAX_LINES", "1")
    assert rows(br.plan("alpha_api"))["development"].mode == "full"      # more than 1 line
    # lockfile/minified-only diff counts as 0 files / 0 lines, yet the tree differs: delta, not alias
    monkeypatch.setenv("BRANCH_DELTA_MAX_FILES", "0")
    monkeypatch.setenv("BRANCH_DELTA_MAX_LINES", "0")
    add_branch(mirror, "alpha_api", "release-b", start="origin/main", commit=False)
    mirror._commit("alpha_api", {"package-lock.json": "{}\n", "static/app.min.js": "x\n"}, "lock")
    mirror._push("alpha_api", "release-b")
    mirror.git(mirror.clone_path("alpha_api"), "fetch", "-q", "origin")
    assert br.divergence_size("alpha_api", "main", "release-b") == (0, 0)
    assert rows(br.plan("alpha_api"))["release-b"].mode == "delta"
    print("PROVED: file/line limits (env-overridable) select full; lock/minified files do not count")


def test_SLA06_feature_branches_never_alias_or_delta(mirror, monkeypatch):
    monkeypatch.setenv("BRANCH_MAX_AGE_DAYS", "100000")
    br, _ = load(mirror)
    add_branch(mirror, "alpha_api", "feature/x")
    t = rows(br.plan("alpha_api"))["feature/x"]
    assert t.kind == "feature" and t.mode == "full" and t.alias_of is None
    print("PROVED: feature branch stays full")


def test_SLA06_alias_body_and_check_vault(mirror):
    _, v = load(mirror)
    body = v.alias_body("alpha_api", "development")
    assert body.startswith("## Status\nSame tree as [[alpha_api@development]]")
    assert "This branch is an alias: content, config and code are identical; see the linked map." in body
    assert v.alias_body("alpha_api", "main").startswith("## Status\nSame tree as [[alpha_api]] (default branch `main`)")
    assert body == v.alias_body("alpha_api", "development")
    print("PROVED: alias body is deterministic and links the target map")


def run_digest(extra=None):
    env = {**os.environ, "LIBRARIAN_NO_GRAPH": "1", "LIBRARIAN_NO_INDEX": "1", **(extra or {})}
    r = subprocess.run(["bash", str(UTILS / "digest.sh"), "alpha_api"], env=env, capture_output=True, text=True,
                       timeout=300)
    assert r.returncode == 0, r.stdout + r.stderr
    return r


def ledger_branch_lines(root):
    p = Path(root) / ".logs" / "ledger.jsonl"
    if not p.exists():
        return []
    return [json.loads(x) for x in p.read_text().splitlines() if x.strip() and "branch_" in json.loads(x)["kind"]]


def test_SLA06_end_to_end_digest_calls_notes_and_rerun(mirror):
    root = mirror.root
    (root / ".knowledge").mkdir(parents=True, exist_ok=True)
    (root / ".knowledge" / ".branches-enabled").write_text("")
    run_digest()
    kinds = [l["kind"] for l in ledger_branch_lines(root)]
    assert sorted(kinds) == ["branch_delta", "branch_delta"], kinds      # development + production
    notes = root / ".knowledge" / "alpha_api" / "branches"
    for n in ("development", "staging", "production"):
        assert (notes / f"alpha_api@{n}.md").is_file(), n
    staging = (notes / "alpha_api@staging.md").read_text()
    assert "Same tree as [[alpha_api@development]] (branch `development`)" in staging, staging
    dev_prompt = next(Path(c["prompt_file"]).read_text() for c in fake_calls() if "'development'" in c["prompt_head"])
    assert "{{" not in dev_prompt and "PLACEHOLDER" not in dev_prompt
    check = subprocess.run(["bash", str(UTILS / "check-vault.sh")], env=os.environ.copy(), capture_output=True, text=True)
    assert check.returncode == 0, check.stdout + check.stderr
    header = (root / ".knowledge" / "alpha_api" / "alpha_api.md").read_text()
    assert any(l.startswith("Branches") and "[[alpha_api@staging|staging]]" in l
               and "baseline: main (default)" in l for l in header.splitlines()), header
    n_calls, n_ledger = len(fake_calls()), len(ledger_branch_lines(root))
    run_digest()
    assert len(ledger_branch_lines(root)) == n_ledger
    assert not [c for c in fake_calls()[n_calls:] if "branch" in c["prompt_head"].lower()]
    print("PROVED: alias staging 0 calls, delta x2 calls, notes + check-vault + Branches line, rerun is free")


def test_SLA06_force_push_regenerates_and_staging_stops_aliasing(mirror):
    root = mirror.root
    (root / ".knowledge").mkdir(parents=True, exist_ok=True)
    (root / ".knowledge" / ".branches-enabled").write_text("")
    run_digest()
    mirror.force_push("alpha_api", "development", back=1, fetch=True)
    br, _ = load(mirror)
    r = rows(br.plan("alpha_api"))
    assert r["development"].mode == "delta" and r["development"].old
    assert r["staging"].mode in ("delta", "full") and r["staging"].alias_of is None
    n = len(ledger_branch_lines(root))
    run_digest()
    assert len(ledger_branch_lines(root)) == n + 2        # development + staging regenerated, no alias
    print("PROVED: force-push regenerates development; staging is re-evaluated and no longer an alias")


def test_SLA06_full_with_ancestor_stamp_is_update(mirror, monkeypatch):
    monkeypatch.setenv("BRANCH_DELTA_MAX_FILES", "0")
    root = mirror.root
    (root / ".knowledge").mkdir(parents=True, exist_ok=True)
    (root / ".knowledge" / ".branches-enabled").write_text("")
    run_digest()
    mirror.advance("alpha_api", "development", {"x.txt": "1\n"})
    br, _ = load(mirror)
    assert rows(br.plan("alpha_api"))["development"].mode == "update"
    print("PROVED: selected class full + ancestor stamp -> update")


def test_SLA06_branches_plan_cli_emits_eight_columns(mirror):
    r = subprocess.run([sys.executable, str(UTILS / "vault.py"), "branches-plan", "alpha_api"], env=os.environ.copy(),
                       capture_output=True, text=True)
    cols = [l.split("\t") for l in r.stdout.splitlines()]
    assert cols and all(len(c) == 8 for c in cols)
    assert next(c for c in cols if c[0] == "staging")[4] == "alias"
    assert next(c for c in cols if c[0] == "staging")[7] == "development"
    print("PROVED: branches-plan emits 8 columns incl. alias_of")
