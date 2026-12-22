"""SLA-15: change planner (I-7) on the fixture mirror, plus `digest.sh --plan` and `replay`."""
import json
import os
import subprocess
import sys
from datetime import date, timedelta
from pathlib import Path

import pytest

from conftest import fake_call_count

TESTS = Path(__file__).resolve().parent
REPO = TESTS.parent
UTILS = REPO / "utils"
PLANNER = UTILS / "planner.py"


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


def run_plan(root, *extra, env_extra=None):
    env = {**os.environ, "LIBRARIAN_ROOT": str(root), **(env_extra or {})}
    r = subprocess.run([sys.executable, str(PLANNER), "plan", "--json", *extra], env=env,
                       capture_output=True, text=True)
    assert r.returncode == 0, r.stderr
    return json.loads(r.stdout)


def row(root, repo, **kw):
    rows = [x for x in run_plan(root, "--repo", repo, **kw) if x["target"] == "map"]
    assert len(rows) == 1
    return rows[0]


def stamp_map(m, repo, *, sha=None, indexed=None, chain=None, mode="full", body="# map\n", decisions=True):
    """Write a repo map as a digest would have left it, anchored at `sha` (default: origin tip)."""
    sha = sha or m.sha(repo, m.defaults[repo])
    fm = ["---", "type: repo-map", f"repo: {repo}", f"commit: {sha[:7]}",
          f"indexed: {indexed or date.today().isoformat()}", f"mode: {mode}"]
    if chain is not None:
        fm.append(f"patch_chain: {chain}")
    d = m.root / ".knowledge" / repo
    d.mkdir(parents=True, exist_ok=True)
    (d / f"{repo}.md").write_text("\n".join(fm) + "\n---\n" + body)
    if decisions:
        (d / f"{repo}.decisions.md").write_text("# decisions\n")


def code(m, repo, files, msg="code change"):
    return m.advance(repo, m.defaults[repo], {f: f"# {msg}\nx = 1\n" for f in files}, msg=msg)


R = "alpha_api"


def test_SLA15_unchanged_repo_is_skip(mirror):
    stamp_map(mirror, R)
    r = row(mirror.root, R)
    print(r)
    assert r["action"] == "skip" and r["changed_files"] == []


def test_SLA15_docs_only_commit_is_stamp(mirror):
    stamp_map(mirror, R)
    mirror.docs_only_commit(R)
    r = row(mirror.root, R)
    print(r)
    assert r["action"] == "stamp" and r["changed_files"] == ["docs/CHANGELOG.md"]


def test_SLA15_docs_file_cited_in_map_is_not_stamp(mirror):
    stamp_map(mirror, R, body="# map\nsee `alpha_api/docs/CHANGELOG.md:1`\n")
    mirror.docs_only_commit(R)
    r = row(mirror.root, R)
    print(r)
    assert r["action"] == "patch" and "cited in map" in r["reason"]


def test_SLA15_two_file_code_change_is_patch(mirror):
    stamp_map(mirror, R)
    code(mirror, R, ["app/orders.py", "app/refunds.py"])
    r = row(mirror.root, R)
    print(r)
    assert r["action"] == "patch" and r["changed_files"] == ["app/orders.py", "app/refunds.py"]


def test_SLA15_manifest_change_is_full(mirror):
    stamp_map(mirror, R)
    code(mirror, R, ["requirements.txt"])
    r = row(mirror.root, R)
    print(r)
    assert r["action"] == "full" and "manifest" in r["reason"]


def test_SLA15_entrypoint_from_facts_is_full(mirror):
    stamp_map(mirror, R)
    facts = mirror.root / ".knowledge" / ".facts"
    facts.mkdir(parents=True)
    (facts / f"{R}@main.json").write_text(json.dumps(
        {"repo": R, "branch": "main", "entrypoints": [{"path": "app/orders.py", "why": "x"}]}))
    code(mirror, R, ["app/orders.py"])
    r = row(mirror.root, R)
    print(r)
    assert r["action"] == "full" and "entrypoint" in r["reason"]


def test_SLA15_new_top_level_dir_is_full(mirror):
    stamp_map(mirror, R)
    code(mirror, R, ["newpkg/thing.py"])
    r = row(mirror.root, R)
    print(r)
    assert r["action"] == "full" and "top-level directory added" in r["reason"]


def test_SLA15_patch_chain_at_cap_is_full(mirror):
    stamp_map(mirror, R, chain=8, mode="patch")
    code(mirror, R, ["app/orders.py"])
    r = row(mirror.root, R)
    print(r)
    assert r["action"] == "full" and "chain" in r["reason"]
    stamp_map(mirror, R, chain=7, mode="patch", sha=mirror.sha(R, "main"))  # re-anchor below cap
    code(mirror, R, ["app/orders.py"], msg="again")
    assert row(mirror.root, R)["action"] == "patch"


def test_SLA15_stale_full_age_is_full(mirror):
    stamp_map(mirror, R, indexed=(date.today() - timedelta(days=40)).isoformat())
    code(mirror, R, ["app/orders.py"])
    r = row(mirror.root, R)
    print(r)
    assert r["action"] == "full" and "ago" in r["reason"]


def test_SLA15_force_push_listed_in_changed_is_full(mirror):
    old = mirror.sha(R, "main")
    stamp_map(mirror, R, sha=old)
    new = mirror.force_push(R, "main")
    (mirror.root / ".knowledge" / ".changed.json").write_text(json.dumps(
        {"generated": "2026-01-01T00:00:00Z", "repos": {R: {"main": {"old": old, "new": new}}},
         "empty": [], "failed": [], "reset": [R]}))
    r = row(mirror.root, R)
    print(r)
    assert r["action"] == "full" and "reset" in r["reason"]


def test_SLA15_force_push_without_changed_file_is_full(mirror):
    stamp_map(mirror, R)
    mirror.force_push(R, "main")
    r = row(mirror.root, R)
    print(r)
    assert r["action"] == "full" and "rewritten" in r["reason"]


def test_SLA15_missing_map_is_full(mirror):
    r = row(mirror.root, R)
    print(r)
    assert r["action"] == "full" and r["reason"] == "full: no map"


def test_SLA15_stub_changed_json_ignored_real_one_used(mirror):
    stamp_map(mirror, R)
    f = mirror.root / ".knowledge" / ".changed.json"
    body = {"generated": "2026-01-01T00:00:00Z", "repos": {}, "empty": [], "failed": [], "reset": [R]}
    f.write_text(json.dumps({**body, "stub": True}))
    assert row(mirror.root, R)["action"] == "skip"          # stub == absent (R5)
    f.write_text(json.dumps(body))
    assert row(mirror.root, R)["action"] == "full"          # real file: reset is honoured
    f.write_text(json.dumps({**body, "reset": [], "failed": [R]}))
    assert row(mirror.root, R)["action"] == "skip"


def test_SLA15_stamp_globs_configurable(mirror):
    stamp_map(mirror, R)
    code(mirror, R, ["app/orders.py"])
    assert row(mirror.root, R)["action"] == "patch"
    assert row(mirror.root, R, env_extra={"DIGEST_STAMP_GLOBS": "app/*"})["action"] == "stamp"


def test_SLA15_digest_plan_makes_zero_claude_calls(mirror):
    stamp_map(mirror, R)
    env = {**os.environ, "LIBRARIAN_ROOT": str(mirror.root),
           "LIBRARIAN_CLAUDE_BIN": str(TESTS / "fakes" / "fake_claude.py")}
    r = subprocess.run(["bash", str(UTILS / "digest.sh"), "--plan"], env=env, capture_output=True, text=True)
    assert r.returncode == 0, r.stderr
    rows = json.loads(r.stdout)
    print({(x["repo"], x["target"]): x["action"] for x in rows if x["target"] == "map"})
    assert {x["repo"]: x["action"] for x in rows if x["target"] == "map"}[R] == "skip"
    assert fake_call_count() == 0
    assert not (mirror.root / ".logs" / "ledger.jsonl").exists()


def test_SLA15_replay_prints_split_and_writes_nothing(mirror):
    code(mirror, R, ["app/orders.py", "app/refunds.py"])      # patch
    mirror.docs_only_commit(R)                                # stamp
    code(mirror, R, ["newpkg/x.py"])                          # full
    before = tree_state(mirror.root)
    env = {**os.environ, "LIBRARIAN_ROOT": str(mirror.root)}
    r = subprocess.run([sys.executable, str(PLANNER), "replay", "--days", "20000", "--root", str(mirror.root)],
                       env=env, capture_output=True, text=True)
    print(r.stdout)
    assert r.returncode == 0, r.stderr
    assert "change events" in r.stdout and "wall time" in r.stdout
    assert "full" in r.stdout and "patch" in r.stdout and "stamp" in r.stdout and "%" in r.stdout
    assert tree_state(mirror.root) == before
    # in the fixture every commit shares one UTC day, so the day's bucket is a single event; a
    # window that excludes all of 2023 sees none
    r0 = subprocess.run([sys.executable, str(PLANNER), "replay", "--days", "3", "--root", str(mirror.root)],
                        env=env, capture_output=True, text=True)
    assert r0.returncode == 0 and "change events=0" in r0.stdout


def test_SLA15_replay_classifies_daily_buckets(mirror):
    """Drive the sequential simulation directly with real timestamps on a scratch repo."""
    import planner
    root = mirror.root
    g = root / ".repositories" / R
    env = {**mirror.env(), "GIT_COMMITTER_DATE": "", "GIT_AUTHOR_DATE": ""}
    now = int(__import__("time").time())

    def commit(day_ago, path, text):
        ts = f"{now - day_ago * 86400} +0000"
        e = {**mirror.env(), "GIT_COMMITTER_DATE": ts, "GIT_AUTHOR_DATE": ts}
        full = g / path
        full.parent.mkdir(parents=True, exist_ok=True)
        full.write_text(text)
        subprocess.run(["git", "-C", str(g), "add", "-A"], env=e, check=True)
        subprocess.run(["git", "-C", str(g), "commit", "-qm", path], env=e, check=True)

    # the clone's origin/main is the fixture tip; build new history on a detached local branch
    subprocess.run(["git", "-C", str(g), "checkout", "-q", "-B", "main", "origin/main"], env=mirror.env(), check=True)
    subprocess.run(["git", "-C", str(g), "update-ref", "-d", "refs/remotes/origin/HEAD"], env=mirror.env())
    subprocess.run(["git", "-C", str(g), "remote", "remove", "origin"], env=mirror.env(), check=True)
    commit(9, "app/a.py", "a = 1\n")        # before window of 5 days: baseline
    commit(4, "docs/x.md", "x\n")           # stamp
    commit(3, "app/b.py", "b = 1\n")        # patch
    commit(2, "newdir/c.py", "c = 1\n")     # full (new top-level dir)
    commit(1, "app/d.py", "d = 1\n")        # patch
    ev = planner._replay_repo(root, R, 5, now, planner.stamp_globs())
    print(ev)
    assert [a for a, _ in ev] == ["stamp", "patch", "full", "patch"]


def test_SLA15_rename_counts_once_toward_the_patch_file_cap(mirror):
    """SLA-15: a rename is one changed file (the new path), so rename + 1 edit fits DIGEST_PATCH_MAX_FILES=2."""
    body = "".join(f"line {i}\n" for i in range(30))
    mirror.advance(R, "main", {"app/ren.py": body})
    stamp_map(mirror, R)
    mirror.advance(R, "main", {"app/ren.py": None, "app/ren2.py": body, "app/orders.py": "# edited\nx = 2\n"})
    r = row(mirror.root, R, env_extra={"DIGEST_PATCH_MAX_FILES": "2"})
    print(r)
    assert r["action"] == "patch", r
    assert "patch: 2 files" in r["reason"]
