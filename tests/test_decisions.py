"""SLA-18 tests: decision entries are split from the map call and written in batched `decisions` calls.

The plain fake writes every pending file with the first heading it finds in the prompt, which cannot
tell repos apart in a batch. A small wrapper in front of it answers `decisions` prompts per repo section
(heading taken from that section), and is the plain fake for every other prompt.
"""
import json
import os
import re
import subprocess
import sys
import textwrap
from datetime import date
from pathlib import Path

import pytest

from conftest import FAKE_CLAUDE, REPO_ROOT, fake_calls

DIGEST = REPO_ROOT / "utils" / "digest.sh"
TODAY = date.today().isoformat()
THREE = ["alpha_api", "alpha_worker", "beta_web"]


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


WRAPPER = textwrap.dedent('''\
    #!{python}
    import os, re, sys
    sys.path.insert(0, {fakes!r})
    import fake_claude as fc

    o = fc.parse(sys.argv[1:])
    prompt = o["prompt"] or ""
    if not prompt.startswith("You are writing decision-log entries"):
        fc.main()
        sys.exit(0)
    if os.environ.get("DEC_FAIL"):
        fc.log_call(o, prompt, [], None, 3)
        sys.exit(3)
    root = os.environ["LIBRARIAN_ROOT"]
    skip = set(filter(None, os.environ.get("DEC_SKIP", "").split(",")))
    written = []
    for m in re.finditer(r"^Repo (\\S+) \\u2014 decision-log entry\\..*?^(## \\d{{4}}-\\d{{2}}-\\d{{2}} [^\\n]*)$",
                         prompt, re.M | re.S):
        repo, head = m.group(1), m.group(2)
        if repo in skip:
            continue
        rel = ".knowledge/%s/.pending-entry.md" % repo
        os.makedirs(os.path.dirname(os.path.join(root, rel)), exist_ok=True)
        open(os.path.join(root, rel), "w").write(head + "\\n- Fake change summary (" + repo + "/README.md:1).\\n")
        written.append(rel)
    usage = {{"input_tokens": 10, "output_tokens": 10, "cache_read_input_tokens": 0}}
    fc.emit(o, "wrote", usage, 2, 0.0001, written)
    fc.log_call(o, prompt, written, usage, 0)
''')


@pytest.fixture
def env(mirror, tmp_path, monkeypatch):
    wrapper = tmp_path / "claude_wrap.py"
    wrapper.write_text(WRAPPER.format(python=sys.executable, fakes=str(FAKE_CLAUDE.parent)))
    wrapper.chmod(0o755)
    e = {k: v for k, v in os.environ.items() if not k.startswith(("LIBRARIAN_", "FAKE_CLAUDE", "DIGEST_", "DEC_"))}
    e.update(LIBRARIAN_ROOT=str(mirror.root), LIBRARIAN_CLAUDE_BIN=str(wrapper),
             FAKE_CLAUDE_LOG=str(tmp_path / "fake_claude.log"), LIBRARIAN_NO_GRAPH="1", LIBRARIAN_NO_INDEX="1",
             LIBRARIAN_NO_BRANCHES="1", DIGEST_MAPS_ONLY="1", HOME=str(mirror.home))
    monkeypatch.setenv("FAKE_CLAUDE_LOG", e["FAKE_CLAUDE_LOG"])
    mirror.env_for_digest = e
    return mirror


def digest(m, *args, **extra):
    e = {**m.env_for_digest, **extra}
    r = subprocess.run(["bash", str(DIGEST), *args], env=e, cwd=str(m.root), capture_output=True, text=True,
                       timeout=300)
    assert r.returncode == 0, r.stdout + r.stderr
    return r.stdout


def ledger(m):
    f = m.root / ".logs" / "ledger.jsonl"
    return [json.loads(l) for l in f.read_text().splitlines()] if f.exists() else []


def decisions_calls(m):
    return [r for r in ledger(m) if r["kind"] == "decisions"]


def log_text(m, repo):
    return (m.root / ".knowledge" / repo / f"{repo}.decisions.md").read_text()


def headings(m, repo):
    return [l for l in log_text(m, repo).splitlines() if l.startswith("## ")]


def map_sha(m, repo):
    t = (m.root / ".knowledge" / repo / f"{repo}.md").read_text()
    return re.search(r"^commit: (\S+)$", t, re.M).group(1)


def head_sha(m, repo):
    return m.git(m.repositories / repo, "rev-parse", "--short", "HEAD")


def sync_head(m, repo):
    m.git(m.repositories / repo, "reset", "-q", "--hard", f"origin/{m.defaults[repo]}")


def seeded(m):
    """First digest of every repo: each gets an 'initial history' entry (its own call, it is a seed)."""
    digest(m)
    return len(ledger(m))


def code_change(m, repo, tag="1", n_files=1):
    files = {f"src_{tag}_{i}.py": f"X = {tag}{i}\n" for i in range(n_files)}
    m.advance(repo, m.defaults[repo], files, msg=f"feat: change {tag}")
    sync_head(m, repo)


def expected_head(m, repo, old):
    return f"## {TODAY} — {head_sha(m, repo)} (updated from {old})"


def test_SLA18_three_small_ranges_one_call_three_entries(env):
    """SLA-18: 3 repos with small ranges -> exactly 1 `decisions` ledger line, 3 entries prepended newest first."""
    seeded(env)
    olds = {r: map_sha(env, r) for r in THREE}
    n0 = len(ledger(env))
    for r in THREE:
        code_change(env, r)
    digest(env)
    new = ledger(env)[n0:]
    dec = [r for r in new if r["kind"] == "decisions"]
    assert len(dec) == 1, [r["kind"] for r in new]
    assert dec[0]["repo"] is None
    for r in THREE:
        hs = headings(env, r)
        assert hs[0] == expected_head(env, r, olds[r]), hs
        assert hs[1].endswith("(initial history)"), hs      # the previous (seed) entry stays below
        assert not (env.root / ".knowledge" / r / ".pending-entry.md").exists()
    print("decisions ledger lines:", len(dec), [headings(env, r)[0] for r in THREE])


def test_SLA18_map_prompts_no_longer_ask_for_an_entry(env):
    """SLA-18: map_full / map_patch prompts carry no decision-entry task and name only the map file."""
    seeded(env)
    code_change(env, "alpha_api", n_files=2)
    digest(env, "alpha_api")
    maps = [c for c in fake_calls() if not Path(c["prompt_file"]).read_text().startswith("You are writing decision")]
    assert maps
    for c in maps:
        p = Path(c["prompt_file"]).read_text()
        assert "pending-entry" not in p and "decision-log entry" not in p.lower() and "TASK 2" not in p
        assert ".knowledge/alpha_api/.pending-entry.md" not in c["written"]
    print("map prompts checked:", len(maps))


def test_SLA18_big_range_gets_its_own_call(env):
    """SLA-18: a range of > 10 commits is its own decisions call; <= 10 commits stay batched."""
    seeded(env)
    n0, k0 = len(ledger(env)), len(fake_calls())
    for i in range(11):
        code_change(env, "alpha_api", tag=str(i))
    for i in range(10):                       # exactly 10 is still "small"
        code_change(env, "alpha_worker", tag=str(i))
    code_change(env, "beta_web")
    digest(env)
    dec = [r for r in ledger(env)[n0:] if r["kind"] == "decisions"]
    assert len(dec) == 2, dec
    prompts = {Path(c["prompt_file"]).read_text() for c in fake_calls()[k0:]
               if c["prompt_head"].startswith("You are writing decision-log entries")}
    solo = [p for p in prompts if "Repo alpha_api " in p]
    batch = [p for p in prompts if "Repo alpha_worker " in p]
    assert len(solo) == 1 and "Repo alpha_worker " not in solo[0] and "Repo beta_web " not in solo[0]
    assert len(batch) == 1 and "Repo beta_web " in batch[0] and "Repo alpha_api " not in batch[0]
    for r in ("alpha_api", "alpha_worker", "beta_web"):
        assert "(updated from" in headings(env, r)[0]
    print("big range calls:", [r["repo"] for r in dec])


def test_SLA18_batches_hold_at_most_eight_repos(env):
    """SLA-18: a batch holds at most 8 repos (9 queued small ranges -> calls of 8 and 1)."""
    seeded(env)
    names = [f"gamma_r{i}" for i in range(9)]
    for n in names:                            # extra repos: own origin + mirror clone, copied from alpha_api
        env.git(env.root, "clone", "-q", "--bare", str(env.origins / "alpha_api.git"), str(env.origins / f"{n}.git"))
        env.git(env.root, "clone", "-q", str(env.origins / f"{n}.git"), str(env.repositories / n))
        env.defaults[n] = "main"
    digest(env)                                # seeds the 9 new repos
    n0, k0 = len(ledger(env)), len(fake_calls())
    for i, n in enumerate(names):
        wd = env.work / n
        env.git(env.root, "clone", "-q", str(env.origins / f"{n}.git"), str(wd))
        (wd / f"f{i}.py").write_text(f"X={i}\n")
        env.git(wd, "add", "-A"); env.git(wd, "commit", "-q", "-m", f"feat: {i}", date=True)
        env.git(wd, "push", "-q", "origin", "main:main")
        env.git(env.repositories / n, "fetch", "-q", "origin")
        sync_head(env, n)
    digest(env)
    dec = [r for r in ledger(env)[n0:] if r["kind"] == "decisions"]
    assert len(dec) == 2, dec
    sizes = sorted(len(re.findall(r"^Repo \S+ ", Path(c["prompt_file"]).read_text(), re.M))
                   for c in fake_calls()[k0:] if c["prompt_head"].startswith("You are writing decision-log"))
    assert sizes == [1, 8], sizes
    print("batch sizes:", sizes)


def test_SLA18_stamp_repo_still_gets_an_entry(env):
    """SLA-18: a docs-only (stamp) repo gets its decision entry through the batch, with no map call."""
    seeded(env)
    old = map_sha(env, "alpha_api")
    env.docs_only_commit("alpha_api")
    sync_head(env, "alpha_api")
    n0 = len(ledger(env))
    out = digest(env, "alpha_api")
    assert "stamp   alpha_api" in out, out
    kinds = [r["kind"] for r in ledger(env)[n0:]]
    assert kinds == ["decisions"], kinds
    assert headings(env, "alpha_api")[0] == expected_head(env, "alpha_api", old)
    assert map_sha(env, "alpha_api") == head_sha(env, "alpha_api")
    print("stamp:", kinds, headings(env, "alpha_api")[0])


def test_SLA18_merge_only_range_gets_no_entry(env):
    """SLA-18: a range holding only a merge commit produces no decision entry (and no decisions call)."""
    seeded(env)
    repo = "alpha_api"
    before = headings(env, repo)
    wd = env.work / repo
    env.git(wd, "fetch", "-q", "origin")
    env.git(wd, "checkout", "-q", "-B", "main", "origin/main")
    env.git(wd, "checkout", "-q", "-b", "scratch")
    (wd / "merged.py").write_text("M = 1\n")
    env.git(wd, "add", "-A"); env.git(wd, "commit", "-q", "-m", "scratch", date=True)
    tree = env.git(wd, "rev-parse", "scratch^{tree}")
    env.git(wd, "checkout", "-q", "main")
    merge = env.git(wd, "commit-tree", tree, "-p", "main", "-p", "main~1", "-m", "Merge side", date=True)
    env.git(wd, "reset", "-q", "--hard", merge)
    env.git(wd, "push", "-q", "origin", "main:main")
    env.git(env.repositories / repo, "fetch", "-q", "origin")
    sync_head(env, repo)
    old = map_sha(env, repo)
    assert env.git(wd, "rev-list", "--no-merges", "--count", f"{old}..{merge}") == "0"
    n0 = len(ledger(env))
    digest(env, repo)
    assert map_sha(env, repo) == head_sha(env, repo)           # the map step ran for the new HEAD
    assert not [r for r in ledger(env)[n0:] if r["kind"] == "decisions"]
    assert headings(env, repo) == before
    print("merge-only: no decisions call, log unchanged:", before)


@pytest.mark.parametrize("configured, expect", [(None, "haiku"), ("sonnet", "sonnet"), ("opus", "sonnet")])
def test_SLA18_decisions_model_is_configured_and_never_opus(env, configured, expect):
    """SLA-18: the decisions call uses LIBRARIAN_DECISIONS_MODEL (default haiku); opus is downgraded; no opus anywhere."""
    extra = {"LIBRARIAN_DECISIONS_MODEL": configured} if configured else {}
    digest(env, **extra)                                         # seeds -> decisions calls
    for r in THREE:
        code_change(env, r)
    digest(env, **extra)
    dec = decisions_calls(env)
    assert dec and {r["model"] for r in dec} == {expect}, [r["model"] for r in dec]
    assert not [r for r in ledger(env) if "opus" in str(r["model"]).lower()]
    assert {r["model"] for r in ledger(env) if r["kind"].startswith("map_")} == {"sonnet"}
    print("decisions models:", sorted({r["model"] for r in dec}), "configured:", configured)


def test_SLA18_failed_or_silent_decisions_call_does_not_fail_the_map(env):
    """SLA-18: a failing decisions call, or one that skips a repo, leaves the maps ok and just omits the entry."""
    seeded(env)
    for r in THREE:
        code_change(env, r)
    olds_head = {r: headings(env, r) for r in THREE}
    digest(env, DEC_SKIP="alpha_worker")
    assert headings(env, "alpha_worker") == olds_head["alpha_worker"]       # no pending file -> no entry
    assert "(updated from" in headings(env, "alpha_api")[0]
    assert map_sha(env, "alpha_worker") == head_sha(env, "alpha_worker")
    for r in THREE:
        code_change(env, r, tag="2")
    out = digest(env, DEC_FAIL="1")                                           # exit 0 asserted by digest()
    assert "decisions call failed" in out, out
    for r in THREE:
        assert map_sha(env, r) == head_sha(env, r)


def test_SLA18_failed_decisions_call_is_retried_on_the_next_run(env):
    """SLA-18: a failed decisions call keeps a pending marker per repo; the next run writes the entry, then consumes it."""
    seeded(env)
    olds = {r: headings(env, r) for r in THREE}
    old_sha = {r: map_sha(env, r) for r in THREE}
    for r in THREE:
        code_change(env, r)
    out = digest(env, DEC_FAIL="1")
    assert "decisions call failed" in out, out
    pend = env.root / ".knowledge" / ".decisions-pending"
    assert sorted(p.name for p in pend.glob("*.n")) == sorted(f"{r}.n" for r in THREE)
    assert {r: headings(env, r) for r in THREE} == olds          # nothing written yet; the maps are already current
    before = len(decisions_calls(env))
    out = digest(env)                                            # maps are current: only the retry runs
    assert "digest  " not in out and len(decisions_calls(env)) == before + 1, out    # the 3 small ranges batch in one call
    for r in THREE:
        assert headings(env, r)[0] == expected_head(env, r, old_sha[r])
    assert not list(pend.glob("*.n"))
    n = len(ledger(env))
    digest(env)
    assert len(ledger(env)) == n                                 # consumed: nothing left to retry
