"""SLA-23: context pack + depth tiers for ask_librarian (and utils/ask.sh --depth)."""
import importlib
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))
from conftest import fake_calls, fake_call_count  # noqa: E402
from test_tools import build_graph  # noqa: E402

REPO = Path(__file__).resolve().parent.parent
HEADING = "Locate hints (verify in source before citing; never cite these)"
CITE_API = "The orders API is described in alpha_api/README.md:1."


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


NOTES = {
    "alpha_api": ("Orders API.", "## Messaging\nPublishes orders.created on the bus.\n\n"
                  "## Config\nThe service reads ALPHA_DB_URL from its environment.\n\n"
                  "## Storage\nThe orders table lives in the migrations folder.\n"),
    "alpha_worker": ("Worker.", "## Role\nConsumes orders.created and calls the alpha_api over HTTP.\n"),
    "beta_web": ("Web UI.", "## Health\nThe health endpoint is polled by the load balancer.\n"),
}
BLOBS = {"alpha_api": ["app/orders.py", "migrations/001_orders.sql", ".env.example"],
         "alpha_worker": ["w.py"], "beta_web": ["src/api.js"]}


@pytest.fixture
def ready(mirror, monkeypatch):
    """Fixture mirror + notes + facts + index + hand-built graph.db; every feature switch cleared."""
    import index
    for k in ("LIBRARIAN_NO_GRAPH", "LIBRARIAN_NO_INDEX", "LIBRARIAN_NO_CACHE", "ASK_CONTEXT_MAX_CHARS",
              "LIBRARIAN_DEEP_MODEL", "ASK_MAX_TURNS_QUICK", "ASK_MAX_TURNS_STANDARD"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("FAKE_CLAUDE_REPLY", CITE_API)
    k = mirror.root / ".knowledge"
    (k / ".facts").mkdir(parents=True, exist_ok=True)
    for repo, (summary, body) in NOTES.items():
        (k / repo).mkdir(parents=True, exist_ok=True)
        (k / repo / f"{repo}.md").write_text(
            f"---\ntype: repo-map\nrepo: {repo}\ndefault-branch: main\nsummary: {summary}\n---\n# {repo}\n\n{body}")
        (k / ".facts" / f"{repo}@main.json").write_text(json.dumps({
            "repo": repo, "branch": "main", "sha": "s", "generated": "g",
            "blobs": {p: "b" * 40 for p in BLOBS[repo]},
            "symbols": [{"name": "create_order", "kind": "function", "path": "app/orders.py", "line": 12}]
            if repo == "alpha_api" else []}))
    index.build()
    build_graph(mirror.root)
    return mirror


def pack(question, **kw):
    import retrieval
    return retrieval.context_pack(question, **kw)


# --- (a) context pack ---------------------------------------------------------------

QUESTIONS = [("which service publishes orders.created", "alpha_api"),
             ("what does alpha_worker call", "alpha_api"),
             ("health endpoint of beta_web", "beta_web"),
             ("ALPHA_DB_URL env", "alpha_api"),
             ("orders table", "alpha_api")]


@pytest.mark.parametrize("question,expected", QUESTIONS)
def test_SLA23_pack_names_the_expected_repo(ready, question, expected):
    out = pack(question)
    print(f"proves: pack for {question!r} names {expected}, has the heading, fits the cap ->\n{out}")
    assert out.startswith(HEADING)
    assert expected in out
    assert len(out) <= 12000


@pytest.mark.parametrize("question,expected", QUESTIONS)
def test_SLA23_pack_never_exceeds_a_tiny_cap(ready, monkeypatch, question, expected):
    monkeypatch.setenv("ASK_CONTEXT_MAX_CHARS", "400")
    out = pack(question)
    print(f"proves: cap 400 respected for {question!r}: len={len(out)}")
    assert len(out) <= 400
    assert out == "" or out.startswith(HEADING)
    monkeypatch.setenv("ASK_CONTEXT_MAX_CHARS", "10")
    assert pack(question) == ""


def test_SLA23_pack_drops_lowest_priority_sections_first(ready):
    full = pack("what does alpha_worker call about orders")
    assert "Graph neighbours:" in full
    sizes = []
    for cap in range(len(full), 0, -40):
        os.environ["ASK_CONTEXT_MAX_CHARS"] = str(cap)
        try:
            out = pack("what does alpha_worker call about orders")
        finally:
            del os.environ["ASK_CONTEXT_MAX_CHARS"]
        assert len(out) <= cap
        sizes.append(out)
    # Paths and similar answers always go before graph neighbours
    for out in sizes:
        if "Paths:" in out or "Similar" in out:
            assert "Graph neighbours:" in out
        if "Graph neighbours:" in out:
            assert "Hits:" in out
    print("proves: shrinking the cap never keeps paths/similar without the higher-priority sections")


def test_SLA23_pack_empty_when_nothing_known(mirror, monkeypatch):
    for k in ("LIBRARIAN_NO_GRAPH", "LIBRARIAN_NO_INDEX"):
        monkeypatch.delenv(k, raising=False)
    assert pack("which service publishes orders.created") == ""
    print("proves: no index, no graph, no cache -> empty pack")


def test_SLA23_pack_graph_lines_format_and_switches(ready, monkeypatch):
    out = pack("what does alpha_worker call")
    print("proves: graph neighbours as `type: a → b (evidence, origin)` ->\n" + out)
    assert "calls_http: repo:alpha_worker → repo:alpha_api (alpha_worker/w.py:9, extracted)" in out
    monkeypatch.setenv("LIBRARIAN_NO_GRAPH", "1")
    assert "calls_http" not in pack("what does alpha_worker call")
    monkeypatch.setenv("LIBRARIAN_NO_INDEX", "1")
    assert pack("what does alpha_worker call") == ""
    monkeypatch.delenv("LIBRARIAN_NO_GRAPH")
    out = pack("what does alpha_worker call")
    assert "calls_http" in out and "[note]" not in out and "[path]" not in out


def test_SLA23_pack_honours_repo_scope(ready):
    out = pack("health endpoint orders", repos=["beta_web"])
    assert "beta_web" in out and "[note] alpha_api" not in out and "[path] alpha_api" not in out
    print("proves: repos scope limits the index hits ->\n" + out)


# --- (d) env word -> hint + promotion, never a scope ---------------------------------

def test_SLA23_env_word_adds_hint_and_promotion_not_scope(ready, monkeypatch):
    import promotion
    monkeypatch.setattr(promotion, "status", lambda repo: {"pairs": [
        {"from": "staging", "to": "production", "ahead": 3, "behind": 1, "pending": []}]})
    out = pack("what is pending on alpha_api for prod")
    print("proves: 'prod' -> branch hint + promotion line ->\n" + out)
    assert "hint: this may concern branch production" in out
    assert "promotion alpha_api: staging → production: ahead 3, behind 1" in out
    assert "hint: this may concern branch" not in pack("what is pending on alpha_api")
    assert "hint: this may concern branch" not in pack("what is a product page in alpha_api")  # word boundary
    core = core_for(ready.root)
    core.ask_librarian("what is pending on alpha_api for prod")
    prompt = Path(fake_calls()[-1]["prompt_file"]).read_text()
    assert "hint: this may concern branch production" in prompt
    assert "Limit your search" not in prompt and "NOT the default branch" not in prompt


# --- (b) fake claude receives the pack --------------------------------------------------

def test_SLA23_prompt_is_pack_then_question_within_cap(ready):
    core = core_for(ready.root)
    q = "which service publishes orders.created"
    core.ask_librarian(q, repos=["alpha_api"])
    prompt = Path(fake_calls()[-1]["prompt_file"]).read_text()
    print("proves: prompt = pack + preamble + question ->\n" + prompt)
    assert prompt.startswith(HEADING)
    assert prompt.endswith(q)
    assert prompt.index("Limit your search to these repositories: alpha_api.") < len(prompt) - len(q)
    assert prompt.index(HEADING) < prompt.index("Limit your search")
    assert len(prompt.split("\n\nLimit your search")[0]) <= 12000


# --- (e) both switches off: baseline prompt -----------------------------------------------

def test_SLA23_no_graph_no_index_prompt_is_the_baseline(ready, monkeypatch):
    monkeypatch.setenv("LIBRARIAN_NO_GRAPH", "1")
    monkeypatch.setenv("LIBRARIAN_NO_INDEX", "1")
    core = core_for(ready.root)
    q = "which service publishes orders.created"
    core.ask_librarian(q, repos=["alpha_api"])
    prompt = Path(fake_calls()[-1]["prompt_file"]).read_text()
    print("proves: both switches -> byte-identical baseline prompt:", repr(prompt))
    assert "Locate hints" not in prompt
    assert prompt == f"Limit your search to these repositories: alpha_api.\n\n{q}"
    core.ask_librarian("plain question")
    assert Path(fake_calls()[-1]["prompt_file"]).read_text() == "plain question"


# --- (f) similar cached answers ---------------------------------------------------------------

def test_SLA23_similar_cached_answer_is_labelled(ready):
    core = core_for(ready.root)
    core.ask_librarian("how does alpha_api publish orders created events")
    n = fake_call_count()
    out = pack("alpha_api publish orders created")
    print("proves: a similar cached question surfaces labelled ->\n" + out)
    assert "prior answer — verify before reuse" in out and "alpha_api/README.md:1" in out
    core.ask_librarian("alpha_api publish orders created")
    assert fake_call_count() == n + 1
    assert "prior answer — verify before reuse" in Path(fake_calls()[-1]["prompt_file"]).read_text()
    os.environ["LIBRARIAN_NO_CACHE"] = "1"
    try:
        assert "prior answer" not in pack("alpha_api publish orders created")
    finally:
        del os.environ["LIBRARIAN_NO_CACHE"]
    assert "prior answer" not in pack("something entirely unrelated to anything")


# --- (c) depth tiers ----------------------------------------------------------------------------

def _argv_value(call, flag):
    a = call["argv"]
    return a[a.index(flag) + 1] if flag in a else None


def test_SLA23_depth_maps_to_model_and_turn_cap(ready, monkeypatch):
    core = core_for(ready.root)
    for depth, model, turns in (("quick", "haiku", "8"), ("standard", "haiku", "20"), ("deep", "sonnet", None)):
        core.ask_librarian(f"question for {depth}", depth=depth)
        c = fake_calls()[-1]
        print(f"proves: depth={depth} -> model {_argv_value(c, '--model')}, max-turns {_argv_value(c, '--max-turns')}")
        assert _argv_value(c, "--model") == model
        assert _argv_value(c, "--max-turns") == turns
    monkeypatch.setenv("LIBRARIAN_DEEP_MODEL", "opus")
    monkeypatch.setenv("ASK_MAX_TURNS_QUICK", "3")
    core = core_for(ready.root)
    core.ask_librarian("opus deep", depth="deep")
    assert _argv_value(fake_calls()[-1], "--model") == "sonnet"
    core.ask_librarian("tiny quick", depth="quick")
    assert _argv_value(fake_calls()[-1], "--max-turns") == "3"


def test_SLA23_unknown_depth_is_an_error_without_a_call(ready):
    core = core_for(ready.root)
    for bad in ("fast", "DEEP", 3):
        out = core.ask_librarian("anything", depth=bad)
        assert out.startswith("error: invalid depth") and "quick, standard, deep" in out
    assert fake_call_count() == 0
    print("proves: invalid depth -> error listing valid values, zero claude calls")


def test_SLA23_no_depth_equals_standard(ready):
    core = core_for(ready.root)
    for d in (None, ""):
        core.ask_librarian("default depth question", depth=d)
    core.ask_librarian("default depth question 2")
    for c in fake_calls():
        assert _argv_value(c, "--max-turns") == "20" and _argv_value(c, "--model") == "haiku"
    core.ask_librarian("explicit standard", depth="standard")
    n = fake_call_count()
    core.ask_librarian("explicit standard")           # same key as depth=None
    assert fake_call_count() == n
    print("proves: None / '' / omitted == standard (flags and cache key)")


def test_SLA23_no_cache_env_is_honoured(ready, monkeypatch):
    monkeypatch.setenv("LIBRARIAN_NO_CACHE", "1")
    core = core_for(ready.root)
    core.ask_librarian("repeat me")
    core.ask_librarian("repeat me")
    assert fake_call_count() == 2


# --- (g) turn cap -------------------------------------------------------------------------------

def _capped_fake(tmp_path, log):
    script = tmp_path / "capped_claude.py"
    script.write_text(f'''#!{sys.executable}
import json, sys
with open({str(log)!r}, "a") as f:
    f.write(json.dumps(sys.argv[1:]) + "\\n")
ev = [{{"type": "system", "subtype": "init"}},
      {{"type": "assistant", "message": {{"content": [
          {{"type": "tool_use", "id": "t1", "name": "Read", "input": {{"file_path": "x"}}}}]}}}},
      {{"type": "assistant", "message": {{"content": [
          {{"type": "text", "text": "Partial: orders go through alpha_api/app/orders.py:1."}}]}}}},
      {{"type": "result", "subtype": "error_max_turns", "is_error": True, "num_turns": 9,
        "terminal_reason": "max_turns", "usage": {{"input_tokens": 2, "output_tokens": 7}}}}]
for e in ev:
    print(json.dumps(e))
sys.exit(1)
''')
    script.chmod(0o755)
    return script


def test_SLA23_turn_cap_returns_flagged_partial_and_is_not_cached(ready, monkeypatch, tmp_path):
    log = tmp_path / "capped.log"
    monkeypatch.setenv("LIBRARIAN_CLAUDE_BIN", str(_capped_fake(tmp_path, log)))
    monkeypatch.setenv("ASK_MAX_TURNS_QUICK", "8")
    core = core_for(ready.root)
    out = core.ask_librarian("capped question", depth="quick")
    print("proves: error_max_turns -> note line + partial text, not cached ->\n" + out)
    note = ("(note: the turn cap of 8 was hit; this answer is partial. "
            "Re-ask with depth=deep or standard for a full one.)")
    assert out.splitlines()[0] == note
    assert "Partial: orders go through alpha_api/app/orders.py:1." in out
    assert not out.startswith("error:")
    assert not list((ready.root / ".knowledge" / ".qa-cache").glob("*/*.json")) \
        if (ready.root / ".knowledge" / ".qa-cache").exists() else True
    core.ask_librarian("capped question", depth="quick")
    assert len(log.read_text().splitlines()) == 2          # second ask called the fake again
    rows = [json.loads(ln) for ln in (ready.root / ".logs" / "ledger.jsonl").read_text().splitlines()]
    assert rows and all(r["kind"] == "ask" and r["ok"] is False for r in rows)
    logline = (ready.root / ".logs" / "librarian.log").read_text()
    assert "\task_librarian\tmax-turns\t" in logline and "turns=9 tools=1" in logline


def test_SLA23_genuine_failure_stays_an_error(ready, monkeypatch):
    monkeypatch.setenv("FAKE_CLAUDE_EXIT", "3")
    core = core_for(ready.root)
    assert core.ask_librarian("will fail").startswith("error: librarian query failed.")


# --- (h) ledger ----------------------------------------------------------------------------------

def test_SLA23_ledger_records_num_turns_and_log_has_counts(ready):
    core = core_for(ready.root)
    core.ask_librarian("ledger question", depth="deep")
    rows = [json.loads(ln) for ln in (ready.root / ".logs" / "ledger.jsonl").read_text().splitlines()]
    ask = [r for r in rows if r["kind"] == "ask"]
    print("proves: ledger line kind=ask has num_turns:", ask[-1])
    assert ask[-1]["num_turns"] == 1 and ask[-1]["ok"] is True and ask[-1]["model"] == "sonnet"
    assert "turns=1 tools=0" in (ready.root / ".logs" / "librarian.log").read_text()


# --- (i) utils/ask.sh ----------------------------------------------------------------------------

def _ask_sh(root, *args, stdin=None, env_extra=None):
    env = dict(os.environ, LIBRARIAN_ROOT=str(root))
    env.pop("ANTHROPIC_API_KEY", None)
    env.update(env_extra or {})
    return subprocess.run(["bash", str(REPO / "utils" / "ask.sh"), *args], env=env, input=stdin,
                          capture_output=True, text=True, timeout=60)


def test_SLA23_ask_sh_syntax():
    assert subprocess.run(["bash", "-n", str(REPO / "utils" / "ask.sh")]).returncode == 0


def test_SLA23_ask_sh_depth_flags_and_ledger(mirror):
    assert os.environ["LIBRARIAN_CLAUDE_BIN"].endswith("fake_claude.py")
    for depth, model, turns in (("quick", "haiku", "8"), ("standard", "haiku", "20"), ("deep", "sonnet", None)):
        r = _ask_sh(mirror.root, "--depth", depth, "where", "is", "auth?")
        assert r.returncode == 0, r.stderr
        c = fake_calls()[-1]
        print(f"proves: ask.sh --depth {depth} -> {_argv_value(c, '--model')} / {_argv_value(c, '--max-turns')}")
        assert _argv_value(c, "--model") == model and _argv_value(c, "--max-turns") == turns
        assert _argv_value(c, "-p") == "where is auth?"
        assert "Read,Grep,Glob,Bash(git log:*)" in _argv_value(c, "--allowedTools")
    rows = [json.loads(ln) for ln in (mirror.root / ".logs" / "ledger.jsonl").read_text().splitlines()]
    assert [r["kind"] for r in rows] == ["ask"] * 3 and rows[0]["num_turns"] == 1
    r = _ask_sh(mirror.root, stdin="question from stdin")
    assert r.returncode == 0 and _argv_value(fake_calls()[-1], "-p") == "question from stdin"
    assert _argv_value(fake_calls()[-1], "--max-turns") == "20"


def test_SLA23_ask_sh_errors_and_exit_codes(mirror):
    n = fake_call_count()
    r = _ask_sh(mirror.root, "--depth", "bogus", "q")
    assert r.returncode == 1 and "invalid depth" in r.stderr
    r = _ask_sh(mirror.root, stdin="   ")
    assert r.returncode == 1 and "usage:" in r.stderr and "--depth" in r.stderr
    r = _ask_sh(mirror.root, "q", env_extra={"LIBRARIAN_CLAUDE_BIN": "no_such_claude_bin"})
    assert r.returncode == 1 and "not on PATH" in r.stderr
    r = _ask_sh(mirror.root, "q", env_extra={"FAKE_CLAUDE_EXIT": "3"})
    assert r.returncode == 3
    r = _ask_sh(mirror.root, "--depth=deep", "q", env_extra={"LIBRARIAN_DEEP_MODEL": "opus"})
    assert r.returncode == 0 and _argv_value(fake_calls()[-1], "--model") == "sonnet"
    assert fake_call_count() == n + 2
    print("proves: bad depth/empty/missing CLI -> exit 1; claude's exit code passes through; opus -> sonnet")


# --- fix round (bench run 1): pack quality, citation rule, symlink, turn cap ---------------------

def _facts(ready, repo, branch, symbols, blobs=("app/orders.py",)):
    k = ready.root / ".knowledge" / ".facts"
    (k / f"{repo}@{branch}.json").write_text(json.dumps({
        "repo": repo, "branch": branch, "sha": "s2", "generated": "g2",
        "blobs": {p: "b" * 40 for p in blobs}, "symbols": symbols}))


def test_SLA23_pack_finds_identifier_beyond_the_eighth_word(ready):
    import index
    _facts(ready, "alpha_api", "main", [{"name": "enqueue_label", "kind": "function", "path": "app/orders.py", "line": 9}])
    index.build()
    q = ("In the alpha api service of the orders domain, the tasks service module, is there "
         "a function called enqueue_label and which model does it use?")
    out = pack(q)
    print("proves: enqueue_label (word 20+) is searched first and makes the pack ->\n" + out)
    assert "enqueue_label" in out.split("Graph neighbours:")[0]
    import retrieval
    idents, _ = retrieval._pack_terms(q)
    assert idents[0] == "enqueue_label"
    assert retrieval._pack_terms('see "claim tasks" in app/domain/x.py and camelCaseName')[0][:3] == [
        "claim tasks", "app/domain/x.py", "x.py"]


def test_SLA23_pack_is_scoped_to_repos_and_project_members(ready):
    import index
    _facts(ready, "alpha_api", "main", [{"name": "shared_name", "kind": "function", "path": "app/orders.py", "line": 9}])
    _facts(ready, "beta_web", "main", [{"name": "shared_name", "kind": "function", "path": "src/api.js", "line": 1}],
           blobs=("src/api.js",))
    index.build()
    only = pack("where is shared_name", repos=["beta_web"])
    print("proves: repos=beta_web keeps alpha_api hits out ->\n" + only)
    hits = only.split("Graph neighbours:")[0]
    assert "beta_web" in hits and "alpha_api" not in hits
    proj = pack("where is shared_name", project="alpha")
    print("proves: project=alpha keeps beta_web hits out ->\n" + proj)
    assert "alpha_api" in proj.split("Graph neighbours:")[0] and "beta_web/src" not in proj.split("Graph neighbours:")[0]
    # callers name repos loosely (suffix of the mirror name): `web` style names resolve
    import retrieval
    assert retrieval._resolve_scope(["api"]) == ["alpha_api"]


def test_SLA23_pack_graph_noise_removed_and_branch_hits_collapsed(ready):
    import index, sqlite3
    db = sqlite3.connect(ready.root / ".knowledge" / ".graph" / "graph.db")
    db.execute("INSERT INTO edges VALUES('branch:alpha_api@dev','repo:alpha_api','branch_of','alpha_api',NULL,'e1','s','extracted',1.0)")
    for i in range(3):   # same repo pair, three evidences
        db.execute("INSERT INTO edges VALUES('repo:alpha_worker','repo:alpha_api','calls_http','alpha_worker',NULL,?,'s','extracted',1.0)", (f"alpha_worker/w.py:{20+i}",))
    db.commit(); db.close()
    _facts(ready, "alpha_api", "main", [{"name": "dup_sym", "kind": "function", "path": "app/orders.py", "line": 9}])
    _facts(ready, "alpha_api", "production", [{"name": "dup_sym", "kind": "function", "path": "app/orders.py", "line": 9}])
    index.build()
    out = pack("dup_sym and alpha_worker calls", repos=["alpha_api"])
    print("proves: no branch_of lines, one calls_http per pair, one dup_sym hit ->\n" + out)
    assert "branch_of" not in out
    assert out.count("calls_http: repo:alpha_worker → repo:alpha_api") == 1
    assert sum(1 for ln in out.splitlines() if ln.startswith("[symbol]") and "dup_sym" in ln) == 1
    assert "@production" not in out
    with_branch = pack("dup_sym", repos=["alpha_api"], branch="production")
    assert "alpha_api@production/app/orders.py:9" in with_branch


def test_SLA23_pack_carries_cited_source_lines_within_cap(ready, monkeypatch):
    import index
    _facts(ready, "alpha_api", "main", [{"name": "create_order", "kind": "function", "path": "app/orders.py", "line": 9}])
    index.build()
    out = pack("show create_order", repos=["alpha_api"])
    print("proves: top symbol hit carries <=5 source lines, labelled unverified ->\n" + out)
    assert "Source at top symbol hits:" in out
    assert "  9: def create_order(payload: dict):" in out and "  10:     publish(" in out
    assert "(unverified; open the file before citing it)" in out
    assert out.startswith(HEADING)
    src = out.split("Source at top symbol hits:")[1].split("\n", 1)[1]
    assert len([ln for ln in src.splitlines() if ln.startswith("  ") and ln.strip()[:1].isdigit()]) <= 5
    monkeypatch.setenv("ASK_CONTEXT_MAX_CHARS", "300")
    assert len(pack("show create_order", repos=["alpha_api"])) <= 300


def test_SLA23_prompt_has_citation_rule_and_baseline_has_none(ready, monkeypatch):
    core = core_for(ready.root)
    q = "which service publishes orders.created"
    core.ask_librarian(q, repos=["alpha_api"])
    prompt = Path(fake_calls()[-1]["prompt_file"]).read_text()
    print("proves: new path prompt carries the repo/path:line rule, question stays last")
    assert "Final-answer rule: cite every source location as `repo/path/to/file.ext:line`" in prompt
    assert prompt.endswith(q)
    monkeypatch.setenv("LIBRARIAN_NO_GRAPH", "1")
    monkeypatch.setenv("LIBRARIAN_NO_INDEX", "1")
    core = core_for(ready.root)
    core.ask_librarian(q + " again", repos=["alpha_api"])
    base = Path(fake_calls()[-1]["prompt_file"]).read_text()
    assert base == f"Limit your search to these repositories: alpha_api.\n\n{q} again"


def test_SLA23_bare_citation_rewritten_only_when_one_repo_and_it_resolves(ready):
    import retrieval
    ans = "See app/orders.py:9 and app/orders.py:999 and alpha_api/app/orders.py:9 and nowhere/x.py:1."
    fixed = retrieval.fix_citations(ans, ["alpha_api"])
    print("proves: ->", fixed)
    assert fixed == ("See alpha_api/app/orders.py:9 and app/orders.py:999 and alpha_api/app/orders.py:9 "
                     "and nowhere/x.py:1.")
    assert retrieval.fix_citations(ans, ["alpha_api", "beta_web"]) == ans      # two repos: untouched
    assert retrieval.fix_citations(ans, []) == ans
    cross = "Calls beta_web/src/api.js:1 and app/orders.py:9."
    assert retrieval.fix_citations(cross, ["alpha_api"]) == "Calls beta_web/src/api.js:1 and alpha_api/app/orders.py:9."
    branched = retrieval.fix_citations("see app/orders.py:9", ["alpha_api"], "production")
    assert branched in ("see app/orders.py:9", "see alpha_api@production/app/orders.py:9")


def test_SLA23_ask_applies_the_post_pass_and_caches_the_fixed_answer(ready, monkeypatch):
    monkeypatch.setenv("FAKE_CLAUDE_REPLY", "The route is at app/orders.py:9.")
    core = core_for(ready.root)
    out = core.ask_librarian("where is the create route", repos=["alpha_api"])
    print("proves: bare path:line in the answer became repo/path:line ->", out)
    assert out == "The route is at alpha_api/app/orders.py:9."


def test_SLA23_symlinked_repositories_real_path_is_named_in_the_prompt(ready, tmp_path):
    real = tmp_path / "real_repos"
    (ready.root / ".repositories").rename(real)
    (ready.root / ".repositories").symlink_to(real)
    import retrieval
    extra = retrieval.prompt_extras()
    print("proves: symlink noted ->", extra.splitlines()[-1])
    assert str(real.resolve()) in extra and "symlink" in extra
    (ready.root / ".repositories").unlink()
    real.rename(ready.root / ".repositories")
    assert "symlink" not in retrieval.prompt_extras()


def test_SLA23_max_turns_flag_reaches_claude_on_the_stream_path(ready):
    core = core_for(ready.root)
    core.ask_librarian("q one for the cap", repos=["alpha_api"])
    argv = fake_calls()[-1]["argv"]
    print("proves: argv carries --max-turns 20 and stream-json ->", argv[argv.index("--max-turns"):][:2])
    assert argv[argv.index("--max-turns") + 1] == "20" and "stream-json" in argv
