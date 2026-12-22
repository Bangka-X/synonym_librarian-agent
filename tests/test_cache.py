"""SLA-24 answer cache v2: dependency-based invalidation, normalised keys, age limit."""
import importlib
import json
import os
import sys
from datetime import datetime, timedelta
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))
from conftest import fake_call_count  # noqa: E402

REPO = Path(__file__).resolve().parent.parent
CITE_API = "The orders API is described in alpha_api/README.md:1."
HEADER = "(cached answer; sources unchanged since"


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


def core_for(root):
    import librarian_core
    assert os.environ.get("LIBRARIAN_ROOT") == str(root)
    return importlib.reload(librarian_core)


@pytest.fixture
def core(mirror, monkeypatch):
    monkeypatch.delenv("LIBRARIAN_NO_CACHE", raising=False)
    monkeypatch.delenv("ASK_CACHE_MAX_AGE_DAYS", raising=False)
    monkeypatch.setenv("FAKE_CLAUDE_REPLY", CITE_API)
    return core_for(mirror.root)


def entries(core):
    return sorted(core.CACHE_DIR.rglob("*.json")) if core.CACHE_DIR.exists() else []


def test_SLA24_unrelated_repo_move_hits_cited_repo_move_misses(core, mirror):
    a = core.ask_librarian("How do orders work?")
    n = fake_call_count()
    mirror.docs_only_commit("beta_web")
    b = core.ask_librarian("How do orders work?")
    assert fake_call_count() == n and b.startswith(HEADER) and b.endswith(a)
    mirror.docs_only_commit("alpha_api")
    core.ask_librarian("How do orders work?")
    assert fake_call_count() == n + 1
    print("unscoped answer citing alpha_api survives beta_web moving; alpha_api moving is a miss")


def test_SLA24_key_normalisation_and_depth(core):
    core.ask_librarian("How do orders work?")
    n = fake_call_count()
    for v in ["  how   DO orders\twork ", "How do orders work", "how do orders work?!.  "]:
        core.ask_librarian(v)
    assert fake_call_count() == n
    core.ask_librarian("How do orders work?", depth="deep")
    assert fake_call_count() == n + 1
    core.ask_librarian("How do orders work?", depth="")  # empty == standard
    assert fake_call_count() == n + 1
    print("case/whitespace/trailing-punctuation variants hit; other depth misses; empty depth == standard")


def _backdate(core, days):
    (p,) = entries(core)
    e = json.loads(p.read_text())
    e["cached_at"] = (datetime.now().astimezone() - timedelta(days=days)).isoformat(timespec="seconds")
    p.write_text(json.dumps(e))


def test_SLA24_age_limit(core, monkeypatch):
    core.ask_librarian("q age")
    n = fake_call_count()
    _backdate(core, 3)
    assert core._cache_lookup("q age", "", [], "").startswith(HEADER)
    monkeypatch.setenv("ASK_CACHE_MAX_AGE_DAYS", "2")
    core2 = importlib.reload(core)
    assert core2._cache_lookup("q age", "", [], "") is None
    core2.ask_librarian("q age")
    assert fake_call_count() == n + 1
    print("entry older than ASK_CACHE_MAX_AGE_DAYS is a miss, younger is a hit")


def test_SLA24_old_format_and_corrupt_entries_are_misses(core):
    core.ask_librarian("q old")
    n = fake_call_count()
    (p,) = entries(core)
    p.write_text(json.dumps({"question": "q old", "fingerprint": {"alpha_api": "abc"},
                             "answer": "stale", "cached_at": "2026-01-01T00:00:00+00:00"}))
    assert core.ask_librarian("q old") == CITE_API
    assert fake_call_count() == n + 1
    (p,) = entries(core)
    p.write_text("{not json")
    assert core.ask_librarian("q old") == CITE_API
    assert fake_call_count() == n + 2
    print("old-format (no deps) and corrupted entries are misses, never crashes, and get rewritten")


def test_SLA24_no_citation_falls_back_to_scope_rule(core, mirror, monkeypatch):
    monkeypatch.setenv("FAKE_CLAUDE_REPLY", "No citations here.")
    for r in ("alpha_api", "alpha_worker", "beta_web"):   # the fixture ships no maps; add minimal ones
        (core.KNOW_DIR / r).mkdir(parents=True, exist_ok=True)
        (core.KNOW_DIR / r / f"{r}.md").write_text(f"# {r}\n")
    core.ask_librarian("q scope")
    n = fake_call_count()
    (p,) = entries(core)
    assert len(json.loads(p.read_text())["deps"]) == 3
    core.ask_librarian("q scope")
    assert fake_call_count() == n
    mirror.docs_only_commit("beta_web")
    core.ask_librarian("q scope")
    assert fake_call_count() == n + 1
    print("answer without citations depends on the whole mapped mirror: any repo moving is a miss")


def test_SLA24_explicit_repos_scope_when_no_citation(core, mirror, monkeypatch):
    monkeypatch.setenv("FAKE_CLAUDE_REPLY", "No citations here.")
    core.ask_librarian("q scoped", repos=["alpha_worker"])
    (p,) = entries(core)
    assert list(json.loads(p.read_text())["deps"]) == ["alpha_worker@HEAD"]
    print("explicit repos are the dependency set for an uncited answer")


def test_SLA24_no_cache_env_reads_and_writes_nothing(core, monkeypatch):
    core.ask_librarian("q nc")
    assert len(entries(core)) == 1
    monkeypatch.setenv("LIBRARIAN_NO_CACHE", "1")
    n = fake_call_count()
    core.ask_librarian("q nc")
    assert fake_call_count() == n + 1          # no read
    core.ask_librarian("q nc other")
    assert len(entries(core)) == 1             # no write
    print("LIBRARIAN_NO_CACHE=1: no lookup, no store")


def test_SLA24_hit_header_and_stored_answer_clean(core):
    core.ask_librarian("q hdr")
    (p,) = entries(core)
    e = json.loads(p.read_text())
    assert e["answer"] == CITE_API and not e["answer"].startswith("(cached")
    assert {"question", "project", "repos", "branch", "depth", "deps", "cached_at"} <= set(e)
    hit = core.ask_librarian("q hdr")
    today = datetime.fromisoformat(e["cached_at"]).date().isoformat()
    assert hit == f"{HEADER} {today})\n\n{CITE_API}"
    print("hit starts with '(cached answer; sources unchanged since <date>)', blank line, answer; stored answer has no header")


def test_SLA24_cacheable_false_writes_nothing(core):
    core._cache_store("q c", "", [], CITE_API, "", "standard", cacheable=False)
    assert entries(core) == []
    core._cache_store("q c", "", [], CITE_API, "", "standard", cacheable=True)
    assert len(entries(core)) == 1
    print("cacheable=False skips writing; True writes")
