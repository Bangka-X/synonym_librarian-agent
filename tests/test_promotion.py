"""SLA-07 tests: promotion ledger (status/contains/brief/build) on the fixture mirror."""
import importlib
import json
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))
from conftest import fake_call_count  # noqa: E402
from test_branches import tree_state, REPO, UTILS  # noqa: E402,F401
from fixtures.build_mirror import EXPECTED_AHEAD_BEHIND  # noqa: E402,F401


@pytest.fixture(autouse=True)
def code_repo_untouched():
    watched = [REPO / ".logs", REPO / ".knowledge", REPO / ".repositories"]
    before = tree_state(*watched)
    yield
    assert tree_state(*watched) == before, "a test wrote into the code repo"


def load(mirror):
    import vault
    import branches
    import promotion
    assert os.environ.get("LIBRARIAN_ROOT") == str(mirror.root)
    v = importlib.reload(vault)
    b = importlib.reload(branches)
    return importlib.reload(promotion), v


def counts(st):
    return {(p["from"], p["to"]): (p["ahead"], p["behind"]) for p in st["pairs"]}


def cli(mirror, *args):
    env = {**mirror.env(), "LIBRARIAN_ROOT": str(mirror.root), "PATH": os.environ["PATH"]}
    return subprocess.run([sys.executable, str(UTILS / "promotion.py"), *args],
                          env=env, capture_output=True, text=True)


def make_maps(mirror, v):
    for r in sorted(p.name for p in v.REPOS.iterdir()):
        f = v.map_file(r)
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_text(f"---\ntype: repo-map\nrepo: {r}\n---\n# {r}\n\nBody.\n", encoding="utf-8")


def test_SLA07_pair_counts_match_fixture_truth(mirror):
    promotion, _ = load(mirror)
    # hand-derived from EXPECTED_AHEAD_BEHIND (see fixture): alpha_api production is 5 behind
    # development, 2 behind main; staging = development + 1; alpha_worker production = main + 1
    a = counts(promotion.status("alpha_api"))
    assert a == {("development", "staging"): (0, 1), ("staging", "production"): (6, 0),
                 ("main", "production"): (2, 0)}
    assert counts(promotion.status("alpha_worker")) == {("main", "production"): (0, 1)}
    b = counts(promotion.status("beta_web"))
    assert b == {("development", "production"): (3, 0), ("main", "production"): (1, 0)}
    assert promotion.status("alpha_common")["pairs"] == []
    assert promotion.status("empty_repo")["pairs"] == []
    # cross-check against the fixture table for the direct production relations
    assert EXPECTED_AHEAD_BEHIND[("alpha_api", "production", "development")] == (5, 0)
    print("PROVED: env pair ahead/behind equal hand-derived numbers; non-env repos have no pairs")


def test_SLA07_pending_matches_git_log_newest_first(mirror):
    promotion, _ = load(mirror)
    st = promotion.status("beta_web")
    p = next(x for x in st["pairs"] if x["from"] == "development")
    origin = mirror.origin_path("beta_web")
    want = mirror.git(origin, "log", "production..dev", "--no-merges", "--format=%h %s").splitlines()
    assert [f"{c['sha']} {c['subject']}" for c in p["pending"]] == want
    assert len(want) == 3 and all(len(c["sha"]) == 7 and c["author"] and c["date"] for c in p["pending"])
    assert p["last_advanced"] and st["watched"]["development"] == mirror.sha("beta_web", "dev")
    print("PROVED: pending equals git log of origin, newest first, with sha/author/date")


def test_SLA07_pending_capped_at_20(mirror):
    promotion, _ = load(mirror)
    for i in range(22):
        mirror.advance("beta_web", "dev", {f"f{i}.txt": "x"}, msg=f"c{i}", fetch=False)
    mirror.git(mirror.clone_path("beta_web"), "fetch", "-q", "origin")
    p = next(x for x in promotion.status("beta_web")["pairs"] if x["from"] == "development")
    assert p["ahead"] == 25 and len(p["pending"]) == 20 and p["pending"][0]["subject"] == "c21"
    print("PROVED: ahead counts all commits, pending list capped at 20")


def test_SLA07_contains_sha_ticket_and_unknown(mirror):
    promotion, _ = load(mirror)
    old = mirror.sha("alpha_api", "development")
    hits = {h["repo"]: h for h in promotion.contains(old[:10])}
    assert hits["alpha_api"]["branches"] == ["development", "staging"]
    assert hits["alpha_api"]["sha"] == old
    new = mirror.advance("alpha_api", "development", {"x.txt": "1"}, msg="feat: C-123 add x")
    r = promotion.contains("c-123")
    assert r == [{"repo": "alpha_api", "sha": new, "branches": ["development"]}]
    assert promotion.contains("zzz-no-such-text") == []
    print("PROVED: sha lookup lists containing envs; ticket text found case-insensitively; unknown -> []")


def test_SLA07_build_outputs_idempotent_and_vault_ok(mirror):
    promotion, v = load(mirror)
    make_maps(mirror, v)
    v.sync_all()
    t0 = time.perf_counter()
    promotion.build()
    dt = time.perf_counter() - t0
    print(f"build took {dt:.3f}s")
    assert dt < 1.0
    doc = json.loads((v.K / ".promotion.json").read_text())
    assert set(doc) == {"generated", "repos"} and "alpha_api" in doc["repos"]
    note = (v.K / "promotion.md").read_text()
    assert "type: promotion" in note and "tags: [type/promotion]" in note
    for r in ("alpha_api", "beta_web"):
        assert f"[[{r}]]" in note
    assert "[[alpha_worker]]" not in note, "0 ahead (main->production behind only): not listed"
    assert "[[alpha_common]]" not in note and "[[empty_repo]]" not in note
    dates = [ln.split("|")[5].strip() for ln in note.splitlines() if ln.startswith("| [[")]
    dated = [d for d in dates if d != "-"]
    assert dates[:len(dated)] == dated == sorted(dated), "oldest pending first, undated last"
    before = (v.K / "promotion.md").read_bytes(), (v.K / "promotion.md").stat().st_mtime_ns
    promotion.build()
    assert ((v.K / "promotion.md").read_bytes(), (v.K / "promotion.md").stat().st_mtime_ns) == before
    mp = v.map_file("alpha_api")
    text = mp.read_text()
    assert text.count("<!-- vault:promotion -->") == 1
    assert "- development -> staging: 0 ahead, 1 behind" in text
    assert "<!-- vault:promotion -->" not in v.map_file("alpha_common").read_text()
    # survives sync, stays single and before the connections block
    subprocess.run([sys.executable, str(UTILS / "vault.py"), "sync"], check=True, capture_output=True,
                   env={**os.environ, "LIBRARIAN_ROOT": str(mirror.root)})
    promotion.build()
    text2 = mp.read_text()
    assert text2.count("<!-- vault:promotion -->") == 1
    r = subprocess.run(["bash", str(UTILS / "check-vault.sh")], capture_output=True, text=True,
                       env={**os.environ, "LIBRARIAN_ROOT": str(mirror.root)})
    assert r.returncode == 0, r.stdout + r.stderr
    assert fake_call_count() == 0
    print("PROVED: build writes json/note/blocks idempotently, <1s, vault check passes, no claude calls")


def test_SLA07_block_before_connections_and_removal(mirror):
    _, v = load(mirror)
    make_maps(mirror, v)
    f = v.map_file("alpha_api")
    f.write_text(f.read_text() + "\n<!-- vault:connections -->\n## Connections\n\nUsed by: [[beta_web]]\n"
                 "<!-- /vault:connections -->\n")
    st = {"pairs": [{"from": "development", "to": "production", "ahead": 2, "behind": 0,
                     "pending": [{"sha": "abc1234", "subject": "s", "author": "a", "date": "2023-01-01"}]}]}
    blk = v.promotion_block("alpha_api", st)
    assert v.apply_promotion_block("alpha_api", blk) is True
    assert v.apply_promotion_block("alpha_api", blk) is False
    t = f.read_text()
    assert t.index("vault:promotion") < t.index("vault:connections")
    v.sync_all()
    t = f.read_text()
    assert t.count("<!-- vault:promotion -->") == 1      # sync drops connections (no edges), keeps block
    f.write_text(t + "\n<!-- vault:connections -->\nx\n<!-- /vault:connections -->\n")
    assert v.apply_promotion_block("alpha_api", blk) is False     # already in place
    t = f.read_text()
    assert t.count("<!-- vault:promotion -->") == 1 and t.index("vault:promotion") < t.index("vault:connections")
    v.apply_promotion_block("alpha_api", "")
    assert "vault:promotion" not in f.read_text() and "vault:connections" in f.read_text()
    print("PROVED: block sits before connections, survives sync, idempotent, removable")


def test_SLA07_cli_brief_and_status(mirror):
    load(mirror)
    r = cli(mirror, "brief", "alpha_api", "production")
    assert r.returncode == 0 and "main -> production: 2 ahead, 0 behind" in r.stdout
    subj = mirror.git(mirror.origin_path("alpha_api"), "log", "-1", "--format=%s", "main")
    assert subj in r.stdout
    assert cli(mirror, "brief", "alpha_api", "feature/none").stdout == ""
    assert cli(mirror, "brief", "empty_repo", "main").stdout == ""
    s = cli(mirror, "status", "alpha_api")
    assert s.returncode == 0 and json.loads(s.stdout)["repo"] == "alpha_api"
    c = cli(mirror, "contains", mirror.sha("alpha_api", "development")[:9])
    assert json.loads(c.stdout)[0]["branches"] == ["development", "staging"]
    print("PROVED: CLI brief/status/contains work; unknown branch and empty repo give empty brief")


def test_SLA07_fully_promoted_pair_listed_with_zero_counts(mirror):
    promotion, v = load(mirror)
    origin = mirror.origin_path("alpha_worker")
    mirror.git(origin, "update-ref", "refs/heads/production", mirror.sha("alpha_worker", "main"))
    mirror.git(mirror.clone_path("alpha_worker"), "fetch", "-q", "--force", "origin")
    pair = promotion.status("alpha_worker")["pairs"]
    print("PROVED:", pair)
    assert [(p["from"], p["to"], p["ahead"], p["behind"], p["pending"]) for p in pair] == \
        [("main", "production", 0, 0, [])]
    make_maps(mirror, v)
    promotion.build()
    assert "[[alpha_worker]]" not in (v.K / "promotion.md").read_text()
