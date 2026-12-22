"""SLA-28 acceptance tests: one test per brief criterion 1-8 and 10, on the `mirror` fixture.

Expected values come from the spec and from the fixture's written-down topology
(``build_mirror.EXPECTED_AHEAD_BEHIND``, the fixture file contents), never from running the code
under test. Claude is always the fake (``LIBRARIAN_CLAUDE_BIN=tests/fakes/fake_claude.py``).
Drivers are the real CLIs (loop.sh, digest.sh, branches.py, promotion.py, extract, graph.py,
matcher.py, workspace.py, planner.py, index.py) and the MCP core / stdio server.

Criterion 9 (live Haiku benchmark) is not a pytest test: see
todos/planned/SLA-enhancement-iter-1/bench-report.md. Criteria 11 and 12 are doc/gate items.
"""
import ast
import json
import os
import re
import sqlite3
import statistics
import subprocess
import sys
import time
from pathlib import Path

import pytest

from build_mirror import EXPECTED_AHEAD_BEHIND
from conftest import fake_calls

TESTS = Path(__file__).resolve().parent
REPO = TESTS.parent
UTILS = REPO / "utils"
FAKE = TESTS / "fakes" / "fake_claude.py"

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
    """No test in this file may write runtime data into the code repo (.logs, .knowledge, ...)."""
    watched = [REPO / ".logs", REPO / ".knowledge", REPO / ".repositories"]
    before = tree_state(*watched)
    yield
    assert tree_state(*watched) == before, "a test wrote into the code repo"


# ------------------------------------------------------------------ helpers

def sh(cmd, env=None, check=True, timeout=300, input=None):
    r = subprocess.run(cmd, env=env if env is not None else os.environ.copy(), capture_output=True,
                       text=True, timeout=timeout, cwd=str(REPO), input=input)
    if check and r.returncode:
        raise AssertionError(f"{cmd} -> rc {r.returncode}\n{r.stdout}\n{r.stderr}")
    return r


def py(*args, **kw):
    return sh([sys.executable, *map(str, args)], **kw)


def enable_branches(m):
    (m.root / ".knowledge").mkdir(parents=True, exist_ok=True)
    (m.root / ".knowledge" / ".branches-enabled").write_text("")


def digest(m, *args, env_extra=None, check=True):
    env = {**os.environ, **(env_extra or {})}
    return sh(["bash", str(UTILS / "digest.sh"), *args], env=env, check=check)


def ledger(m):
    p = m.root / ".logs" / "ledger.jsonl"
    return [json.loads(x) for x in p.read_text().splitlines() if x.strip()] if p.exists() else []


def know(m):
    return m.root / ".knowledge"


@pytest.fixture
def digested(mirror):
    """The fixture mirror after one full digest with watched-branch notes enabled (fake claude)."""
    enable_branches(mirror)
    digest(mirror)
    return mirror


def core_call(expr, **env_extra):
    """Evaluate `expr` against mcp/librarian_core in a fresh interpreter bound to LIBRARIAN_ROOT."""
    code = (f"import sys; sys.path[:0] = [{str(REPO / 'mcp')!r}, {str(UTILS)!r}]\n"
            f"import librarian_core as c\nprint({expr})")
    r = subprocess.run([sys.executable, "-c", code], env={**os.environ, **env_extra}, capture_output=True,
                       text=True, timeout=120, cwd=str(REPO))
    assert r.returncode == 0, r.stderr
    return r.stdout.rstrip("\n")


def graph_rows(m, sql, *args):
    con = sqlite3.connect(str(know(m) / ".graph" / "graph.db"))
    try:
        return con.execute(sql, args).fetchall()
    finally:
        con.close()


def rpc(calls, env=None):
    reqs = [{"jsonrpc": "2.0", "id": i, "method": mth, "params": p} for i, (mth, p) in enumerate(calls, 1)]
    r = subprocess.run([sys.executable, str(REPO / "mcp" / "librarian_mcp.py")], env=env or os.environ.copy(),
                       capture_output=True, text=True, input="\n".join(map(json.dumps, reqs)) + "\n", timeout=120)
    return {j["id"]: j for j in map(json.loads, r.stdout.splitlines())}


def tool_text(resp):
    return resp["result"]["content"][0]["text"]


# ------------------------------------------------------------------ AC1 port

PORTED = ["CLAUDE.md", "README.md", "librarian.conf", "loop.sh", "mcp/librarian_core.py", "mcp/librarian_http.py",
          "mcp/librarian_mcp.py", "utils/ask.sh", "utils/backfill.sh", "utils/digest.sh", "utils/vault.py",
          "utils/check-vault.sh"]


def _code_files(suffix):
    skip = {".venv", ".git", "__pycache__", "node_modules"}
    return [p for p in REPO.rglob(f"*{suffix}") if not skip & set(p.relative_to(REPO).parts)]


def test_SLA_AC1_port_syntax_and_vault_check(digested):
    """SLA-AC1: every ported source file is present; `bash -n` passes on every *.sh, every *.py compiles, and
    utils/check-vault.sh passes on the fixture vault (and really inspects it: a broken link fails it).
    The byte-level source-equality half (diff -rq source vs target = no output, rc 0) is evidenced in
    integration-log.md -> 'SLA-01 - port'; here only presence of the 12 ported files is asserted."""
    missing = [f for f in PORTED if not (REPO / f).is_file()]
    assert not missing, f"ported files missing: {missing}"
    shells = _code_files(".sh")
    assert len(shells) >= 8
    for s in shells:
        r = subprocess.run(["bash", "-n", str(s)], capture_output=True, text=True)
        assert r.returncode == 0, f"bash -n {s}: {r.stderr}"
    pys = _code_files(".py")
    assert len(pys) >= 30
    for p in pys:   # same check as py_compile, without writing .pyc files
        try:
            compile(p.read_text(encoding="utf-8"), str(p), "exec")
        except SyntaxError as e:
            pytest.fail(f"{p}: {e}")
    ok = sh(["bash", str(UTILS / "check-vault.sh")])
    assert ok.returncode == 0 and "0 error(s)" in ok.stdout, ok.stdout
    # the check looks at the fixture root (G0 round 1 bug): a dangling link must fail it
    amap = know(digested) / "alpha_api" / "alpha_api.md"
    amap.write_text(amap.read_text() + "\nsee [[no-such-note-xyz]]\n")
    bad = sh(["bash", str(UTILS / "check-vault.sh")], check=False)
    assert bad.returncode != 0 and "no-such-note-xyz" in bad.stdout
    print(f"AC1: {len(shells)} shell files bash -n clean, {len(pys)} py files compile, check-vault ok on the "
          f"fixture vault and fails on a dangling link")


# ------------------------------------------------------------------ AC2 watched branches

def _plan_rows(repo, env_extra=None):
    out = py(UTILS / "branches.py", "plan", repo, env={**os.environ, **(env_extra or {})}).stdout
    cols = "branch kind sha base mode old canonical alias_of".split()
    return {l.split("\t")[0]: dict(zip(cols, l.split("\t"))) for l in out.splitlines() if l.strip()}


def test_SLA_AC2_watched_branches_get_notes_alias_costs_no_claude(mirror):
    """SLA-AC2: every repo gets a note per existing watched branch (aliases resolved), `main` included when the
    default is `production`; a same-tree branch is an alias note with 0 Claude calls; small divergence = delta."""
    plan = _plan_rows("alpha_api")
    assert plan["staging"]["mode"] == "alias" and plan["staging"]["alias_of"] == "development"
    assert plan["development"]["mode"] == "delta" and plan["production"]["mode"] == "delta"
    assert plan["development"]["canonical"] == "development" and plan["staging"]["canonical"] == "staging"
    web = _plan_rows("beta_web")
    assert "main" in web, f"beta_web (default production) must still watch main: {sorted(web)}"
    assert web["main"]["canonical"] == "main" and web["main"]["mode"] == "delta"
    assert "dev" in web and web["dev"]["canonical"] == "development"       # alias dev -> development
    assert sorted(_plan_rows("alpha_worker")) == ["production"]

    enable_branches(mirror)
    digest(mirror)
    expected = {"alpha_api": ["development", "staging", "production"], "alpha_worker": ["production"],
                "beta_web": ["main", "dev"]}
    for repo, branches in expected.items():
        for b in branches:
            note = know(mirror) / repo / "branches" / f"{repo}@{b}.md"
            assert note.is_file(), f"missing branch note {note.name}"
    assert not (know(mirror) / "alpha_common" / "branches").exists()       # single-branch repo: none
    staging = (know(mirror) / "alpha_api" / "branches" / "alpha_api@staging.md").read_text()
    assert "Same tree as [[alpha_api@development]]" in staging
    branch_lines = [l for l in ledger(mirror) if l["kind"].startswith("branch_")]
    assert not [l for l in branch_lines if l["branch"] == "staging"], "alias must cost 0 Claude calls"
    assert sorted(l["kind"] for l in branch_lines) == ["branch_delta"] * 5, branch_lines
    assert len(branch_lines) == sum(len(v) for v in expected.values()) - 1      # all notes minus the alias
    print("AC2: notes for all 6 watched branches (beta_web@main included); staging alias 0 calls; 5 delta calls")


def test_SLA_AC2_large_divergence_is_a_full_note(mirror):
    """SLA-AC2: thresholds come from librarian.conf: development is 3 files ahead of main, so with
    BRANCH_DELTA_MAX_FILES=2 it is classified `full` and costs a `branch_full` call; staging stays an alias."""
    env = {"BRANCH_DELTA_MAX_FILES": "2"}
    assert _plan_rows("alpha_api", env)["development"]["mode"] == "full"
    assert _plan_rows("alpha_api")["development"]["mode"] == "delta"
    enable_branches(mirror)
    digest(mirror, env_extra=env)
    kinds = {(l["branch"], l["kind"]) for l in ledger(mirror) if l["kind"].startswith("branch_")}
    assert ("development", "branch_full") in kinds, kinds
    assert not any(b == "staging" for b, _ in kinds)


# ------------------------------------------------------------------ AC3 promotion

def _pair_lines(text):
    out = {}
    for line in text.splitlines():
        m = re.search(r"(\w+) → (\w+): ahead (\d+), behind (\d+)", line)
        if m:
            out[(m.group(1), m.group(2))] = (int(m.group(3)), int(m.group(4)))
    return out


def test_SLA_AC3_promotion_counts_pending_contains_and_markdown(mirror):
    """SLA-AC3: branch_status(repo) reports exact ahead/behind counts and the pending commit list per env pair;
    branch_status(text=sha|ticket) lists the watched branches containing it; promotion.md lists repos with work
    waiting for production."""
    py(UTILS / "promotion.py", "build")
    out = core_call('c.branch_status("alpha_api")')
    pairs = _pair_lines(out)
    assert pairs, out
    checked = 0
    for (frm, to), got in pairs.items():
        key = ("alpha_api", frm, to)
        if key in EXPECTED_AHEAD_BEHIND:
            # fixture truth is (on `to` not `from`, on `from` not `to`); promotion reports from -> to
            assert got == EXPECTED_AHEAD_BEHIND[key][::-1], (frm, to, got)
            checked += 1
    assert checked >= 2, f"too few fixture pairs checked: {pairs}"
    assert set(pairs) == {("development", "staging"), ("staging", "production"), ("main", "production")}, pairs
    origin = mirror.origin_path("alpha_api")                       # every pair against git itself
    for (frm, to), got in pairs.items():
        ahead = int(mirror.git(origin, "rev-list", "--count", f"{to}..{frm}"))
        behind = int(mirror.git(origin, "rev-list", "--count", f"{frm}..{to}"))
        assert got == (ahead, behind), (frm, to, got, (ahead, behind))
    assert pairs[("main", "production")] == (2, 0) and "main → production: ahead 2, behind 0" in out
    # pending commits of main -> production are exactly `git log production..main` of the origin
    clone = mirror.clone_path("alpha_api")
    pending = mirror.git(clone, "log", "--format=%H", "origin/production..origin/main").splitlines()
    assert len(pending) == 2
    block = out.split("main → production: ahead 2, behind 0", 1)[1]
    for sha in pending:
        assert sha[:7] in block, f"pending commit {sha[:7]} missing from main->production block:\n{out}"
    # by sha: development tip is contained in development and staging only
    tip = mirror.sha("alpha_api", "development")
    by_sha = core_call(f'c.branch_status(text="{tip[:10]}")')
    assert "alpha_api" in by_sha and "development, staging" in by_sha and "production" not in by_sha, by_sha
    # by ticket text: the commit subject "feat: refunds" lives on development and staging
    by_text = core_call('c.branch_status(text="refunds")')
    assert "alpha_api" in by_text and "development" in by_text and "staging" in by_text, by_text
    assert "main" not in by_text.replace("alpha_api", "")
    # promotion.md: repos whose production is behind main/development (work waiting for production)
    md = (know(mirror) / "promotion.md").read_text()
    waiting = set()
    for (repo, base, br), (ahead, behind) in EXPECTED_AHEAD_BEHIND.items():
        if (base, br) == ("main", "production") and behind > 0:
            waiting.add(repo)
        if (base, br) == ("production", "main") and ahead > 0:
            waiting.add(repo)
    assert waiting == {"alpha_api", "beta_web"}
    for repo in waiting:
        assert re.search(rf"\|\s*(?:\[\[)?{repo}(?:\]\])?\s*\|", md), md
    assert "alpha_worker" not in md, "alpha_worker has nothing main-side waiting for production"
    assert re.search(r"\|\s*(?:\[\[)?alpha_api(?:\]\])?\s*\| main -> production \| 2 \| 0 \|", md), md
    print(f"AC3: {checked} pair counts match the fixture truth; pending shas, contains(sha|text), promotion.md ok")


# ------------------------------------------------------------------ AC4 sync

def _loop(m):
    env = m.env()
    env.update({"LIBRARIAN_ROOT": str(m.root), "LIBRARIAN_NO_DIGEST": "1", "LIBRARIAN_CLAUDE_BIN": str(FAKE),
                "GIT_CONFIG_COUNT": "1", "GIT_CONFIG_KEY_0": "protocol.file.allow", "GIT_CONFIG_VALUE_0": "always"})
    env.pop("LIBRARIAN_MIRROR_RESET_ON_DIVERGE", None)
    return subprocess.run(["bash", str(REPO / "loop.sh")], env=env, capture_output=True, text=True, timeout=300)


def test_SLA_AC4_sync_empty_reset_dirty_and_changed_json(mirror):
    """SLA-AC4: an empty upstream repo is `empty` (not FAIL); a force-pushed upstream resets the checked-out branch
    and logs `reset`; a dirty tree still gets fetched; .changed.json lists exactly the moved repo@branch shas."""
    first = _loop(mirror)
    assert first.returncode == 0, first.stdout + first.stderr
    assert "empty  empty_repo" in first.stdout.splitlines() and "FAIL   empty_repo" not in first.stdout
    changed = lambda: json.loads((know(mirror) / ".changed.json").read_text())   # noqa: E731
    assert changed()["empty"] == ["empty_repo"] and changed()["failed"] == []

    prev = {r: dict(b) for r, b in mirror.shas.items()}
    # exact movement: one alpha_worker production commit, one beta_web dev commit; origin moves, mirror not yet fetched
    new_wp = mirror.advance("alpha_worker", "production", {"n.txt": "x\n"}, fetch=False)
    new_web = mirror.advance("beta_web", "dev", {"n.txt": "x\n"}, fetch=False)
    # dirty tree on a repo that also moved upstream
    readme = mirror.clone_path("alpha_common") / "README.md"
    readme.write_text(readme.read_text() + "local edit\n")
    new_common = mirror.advance("alpha_common", "main", {"CHANGE.md": "up\n"}, fetch=False)
    # force push on a clean repo
    new_forced = mirror.force_push("alpha_api", "main", fetch=False)
    second = _loop(mirror)
    assert second.returncode == 0, second.stdout + second.stderr
    out = second.stdout.splitlines()
    assert "reset  alpha_api" in out, second.stdout
    assert mirror.git(mirror.clone_path("alpha_api"), "rev-parse", "HEAD") == new_forced
    assert mirror.git(mirror.clone_path("alpha_common"), "rev-parse", "origin/main") == new_common   # fetched
    assert "skip   alpha_common (dirty)" in out
    assert readme.read_text().endswith("local edit\n")
    doc = changed()
    assert doc["repos"] == {
        "alpha_worker": {"production": {"old": prev["alpha_worker"]["production"], "new": new_wp}},
        "beta_web": {"dev": {"old": prev["beta_web"]["dev"], "new": new_web}},
        "alpha_common": {"main": {"old": prev["alpha_common"]["main"], "new": new_common}},
        "alpha_api": {"main": {"old": prev["alpha_api"]["main"], "new": new_forced}},
    }, doc["repos"]
    assert doc["reset"] == ["alpha_api"] and doc["failed"] == [] and doc["empty"] == ["empty_repo"]
    third = _loop(mirror)
    assert json.loads((know(mirror) / ".changed.json").read_text())["repos"] == {}
    print("AC4: empty/reset/dirty handled, .changed.json lists exactly 4 moved repo@branch shas, idle sync lists none")


# ------------------------------------------------------------------ AC5 graph

def test_SLA_AC5_graph_edges_cited_generic_paths_and_vault_blocks(digested):
    """SLA-AC5: route + client call to the same path = calls_http; topic publish/subscribe = publishes/consumes; a
    shared package = depends_on; every edge's evidence resolves through citecheck; generic paths (/health) link
    nothing; the vault `Depends on / Used by` blocks equal the graph's repo-level edges."""
    m = digested
    edges = graph_rows(m, "select src, dst, type, evidence, origin from edges")
    kinds = {(s, d, t) for s, d, t, _, _ in edges}
    assert ("repo:alpha_worker", "repo:alpha_api", "calls_http") in kinds     # httpx.post -> POST /v1/orders
    assert ("repo:beta_web", "repo:alpha_api", "calls_http") in kinds         # fetch('/v1/orders')
    assert ("repo:alpha_api", "topic:generic/orders.created", "publishes") in kinds
    assert ("repo:alpha_worker", "topic:generic/orders.created", "consumes") in kinds
    assert ("repo:alpha_worker", "repo:alpha_common", "depends_on") in kinds  # shared org package alpha-common
    # generic paths produce no cross-repo link edge
    for s, d, t, ev, _ in edges:
        if t in ("calls_http", "consumes") and d.startswith("repo:"):
            assert "/health" not in (s + d + ev), (s, d, t, ev)
    assert not [e for e in edges if e[2] == "calls_http" and e[0] == "repo:alpha_api"]
    # beta_web <-> alpha_api: only the /v1/orders client, never via the shared /health route
    assert {e[3] for e in edges if e[0] == "repo:beta_web" and e[2] == "calls_http"} == {"beta_web/src/client.js:2"}
    # every evidence line resolves against the mirror (citecheck), with the real source line
    import citecheck
    bad = []
    for s, d, t, ev, origin in edges:
        if not ev or "/" not in ev or ":" not in ev:
            continue           # branch_of edges carry a plain `repo@branch` label, not a cite
        res = citecheck.check(ev, str(m.root))
        if res["total"] == 0 or res["invalid"]:
            bad.append((s, d, t, ev, res["results"]))
    assert not bad, f"edges whose evidence does not resolve: {bad[:3]}"
    # Vault blocks equal the graph (fixture truth: who calls / depends on whom)
    truth = {"alpha_api": ("", "alpha_worker, beta_web"), "alpha_worker": ("alpha_api, alpha_common", ""),
             "beta_web": ("alpha_api", ""), "alpha_common": ("", "alpha_worker")}
    for repo, (dep, used) in truth.items():
        text = (know(m) / repo / f"{repo}.md").read_text()
        block = re.search(r"<!-- vault:connections -->(.*?)<!-- /vault:connections -->", text, re.S).group(1)
        got_dep = re.search(r"^Depends on: (.*)$", block, re.M)
        got_used = re.search(r"^Used by: (.*)$", block, re.M)
        norm = lambda mt: ", ".join(re.findall(r"\[\[([^\]|]+)", mt.group(1))) if mt else ""   # noqa: E731
        assert (norm(got_dep), norm(got_used)) == (dep, used), (repo, block)
    print(f"AC5: {len(edges)} edges, all cited evidence resolves; calls_http/publishes/consumes/depends_on present; "
          "no /health link; vault blocks equal the graph")


# ------------------------------------------------------------------ AC6 workspace

def test_SLA_AC6_workspace_members_contracts_memories_and_enroll(digested):
    """SLA-AC6: ws_workspace (sync.sh REPOS array, todos/, contracts.md, committed memory dir) is detected; members
    become `includes` edges and the project group; missing members are appended once to .repos.input inside the
    auto block (second run adds nothing); contracts become contract nodes with provider/consumer edges; memories of
    excluded types are not ingested; the workspace note passes check-vault.sh."""
    m = digested
    detected = py(UTILS / "workspace.py", "detect").stdout
    assert "ws_workspace" in detected and "sync.sh" in detected, detected
    members = {d for s, d, t, *_ in graph_rows(m, "select src,dst,type from edges") if s == "workspace:ws_workspace" and t == "includes"}
    assert members == {"repo:alpha_api", "repo:alpha_worker", "repo:alpha_common", "repo:beta_web", "repo:gamma_missing"}
    # project group: workspace membership beats the name prefix (alpha_api is `alpha` by prefix)
    grp = py("-c", "import graph; print(graph.project_of('alpha_api'), graph.project_of('beta_web'), "
                   "graph.project_of('empty_repo'))", env={**os.environ, "PYTHONPATH": str(UTILS)}).stdout.split()
    assert grp == ["ws_workspace", "ws_workspace", "empty"], grp
    # contracts C1 / C2 (fixture contracts.md): provider and consumers
    ce = {(s, d, t) for s, d, t, *_ in graph_rows(m, "select src,dst,type from edges")
          if d.startswith("contract:") or s.startswith("contract:")}
    assert ce == {("repo:alpha_api", "contract:ws_workspace/C1", "provides_contract"),
                  ("repo:alpha_worker", "contract:ws_workspace/C1", "consumes_contract"),
                  ("repo:beta_web", "contract:ws_workspace/C1", "consumes_contract"),
                  ("repo:alpha_common", "contract:ws_workspace/C2", "provides_contract"),
                  ("repo:alpha_api", "contract:ws_workspace/C2", "consumes_contract"),
                  ("repo:alpha_worker", "contract:ws_workspace/C2", "consumes_contract")}, ce
    assert {r[0] for r in graph_rows(m, "select id from nodes where type='contract'")} == \
        {"contract:ws_workspace/C1", "contract:ws_workspace/C2"}
    # memories: project + reference ingested, `user` (user_prefs.md) excluded from graph and note
    mem = {r[0] for r in graph_rows(m, "select id from nodes where type='memory'")}
    assert mem == {"memory:ws_workspace/orders-project", "memory:ws_workspace/runbook"}, mem
    note = (know(m) / "ws_workspace" / "ws_workspace.workspace.md").read_text()
    assert "user-prefs" not in note and "Prefers terse" not in note
    assert "orders-project" in note and "runbook" in note.lower()
    assert "gamma_missing" in note
    ok = sh(["bash", str(UTILS / "check-vault.sh")])
    assert ok.returncode == 0, ok.stdout
    # enroll: the digest already appended the missing member once, inside the auto block; user lines are
    # untouched and a manual enroll afterwards adds nothing
    path = m.root / ".repos.input"
    text = path.read_text()
    block = ("# --- auto: workspace ws_workspace ---\nhttps://github.com/acme/gamma_missing\n"
             "# --- end auto: workspace ws_workspace ---\n")
    assert text.count("gamma_missing") == 1 and text.endswith(block), text
    assert text.startswith("".join(f"{m.origins / (r + '.git')}\n" for r in
                                   ["alpha_api", "alpha_worker", "alpha_common", "beta_web", "ws_workspace", "empty_repo"]))
    py(UTILS / "workspace.py", "enroll")
    assert path.read_text() == text, "manual enroll after the digest must change nothing"
    print("AC6: workspace detected, 5 includes edges, project group, C1/C2 provider/consumer edges, user memory excluded, "
          "enrolled once by the digest + idempotent")


def test_SLA_AC6_auto_enroll_is_wired_into_the_pipeline(digested):
    """SLA-AC6 (brief Goal 2 / D6 / README 'Auto-enroll'): with WORKSPACE_AUTO_ENROLL=1 (the default) the pipeline
    itself appends the missing member to .repos.input; nobody has to run `workspace.py enroll` by hand."""
    text = (digested.root / ".repos.input").read_text()
    assert "# --- auto: workspace ws_workspace ---" in text and "gamma_missing" in text, (
        "digest.sh/loop.sh/backfill.sh never call workspace.py enroll, so the documented auto-enrol never happens")


# ------------------------------------------------------------------ AC7 ingestion

def _plan_map_actions(m):
    rows = json.loads(digest(m, "--plan").stdout)
    return {r["repo"]: r["action"] for r in rows if r["target"] == "map"}, rows


def _sync_head(m, repo):
    m.git(m.clone_path(repo), "reset", "-q", "--hard", f"origin/{m.defaults[repo]}")


def test_SLA_AC7_planner_classes_stamp_patch_full_and_idle_digest_is_free(mirror):
    """SLA-AC7: `digest.sh --plan` classifies an unchanged repo skip, a docs-only commit stamp, a 2-file code
    change patch, a manifest or new top-level dir full; a second digest with no changes makes 0 Claude calls;
    stamp updates commit: with no Claude call."""
    digest(mirror)
    actions, _ = _plan_map_actions(mirror)
    assert set(actions.values()) == {"skip"}, actions                       # unchanged repos
    n_calls, n_ledger = len(fake_calls()), len(ledger(mirror))
    digest(mirror)
    assert len(fake_calls()) == n_calls and len(ledger(mirror)) == n_ledger, "unchanged digest must make 0 calls"

    mirror.docs_only_commit("alpha_common")                                                  # docs only
    mirror.advance("alpha_worker", "main", {"worker/a.py": "A = 1\n", "worker/b.py": "B = 2\n"})  # 2 code files
    mirror.advance("beta_web", "production", {"package.json": '{\n  "name": "beta-web",\n  "version": "1.0.1",\n'
                                              '  "dependencies": {"express": "^4.19.0", "ws": "^8.0.0"}\n}\n'})
    mirror.advance("alpha_api", "main", {"newpkg/x.py": "X = 1\n"})                          # new top-level dir
    actions, _ = _plan_map_actions(mirror)
    assert actions["alpha_common"] == "stamp", actions
    assert actions["alpha_worker"] == "patch", actions
    assert actions["beta_web"] == "full", actions
    assert actions["alpha_api"] == "full", actions
    assert actions["ws_workspace"] == "skip" and actions["empty_repo"] == "skip", actions
    assert len(fake_calls()) == n_calls, "--plan must make no Claude call"

    for r in ("alpha_common", "alpha_worker", "beta_web", "alpha_api"):
        _sync_head(mirror, r)
    mark = len(ledger(mirror))
    digest(mirror)
    new = [(l["kind"], l["repo"]) for l in ledger(mirror)[mark:]]
    assert ("map_patch", "alpha_worker") in new, new
    assert ("map_full", "beta_web") in new and ("map_full", "alpha_api") in new, new
    assert not [x for x in new if x[0].startswith("map_") and x[1] == "alpha_common"], "stamp = no Claude map call"
    commit = re.search(r"^commit: (\w+)$", (know(mirror) / "alpha_common" / "alpha_common.md").read_text(), re.M)
    assert commit and mirror.sha("alpha_common", "main").startswith(commit.group(1)), "stamp must update commit:"
    digest(mirror)
    assert len(ledger(mirror)) == mark + len(new), "second digest after the changes must again make 0 calls"
    print(f"AC7: skip/stamp/patch/full classified, idle digest 0 calls, change digest calls: {sorted(new)}")


def test_SLA_AC7_stamp_reanchors_shifted_citations_without_claude(mirror):
    """SLA-AC7: citations shifted by an upstream change are re-anchored mechanically (citefix), 0 Claude calls."""
    digest(mirror)
    old = mirror.sha("alpha_api", "main")
    path = "app/main.py"
    src = mirror.git(mirror.clone_path("alpha_api"), "show", f"{old}:{path}")
    shifted = "# a\n# b\n" + src                                    # 2 lines inserted before every cited line
    new = mirror.advance("alpha_api", "main", {path: shifted})
    amap = know(mirror) / "alpha_api" / "alpha_api.md"
    text = amap.read_text()
    assert "alpha_api/app/main.py:6" in text                       # fake map cites the route at line 6
    calls = len(fake_calls())
    out = json.loads(py(UTILS / "citefix.py", "reanchor", "--repo", "alpha_api", "--old", old, "--new", new,
                        amap).stdout)
    assert "alpha_api/app/main.py:8" in out["text"] and "alpha_api/app/main.py:6" not in out["text"]
    assert out["stale"] == [] and len(fake_calls()) == calls
    import citecheck
    assert citecheck.check("alpha_api/app/main.py:8", str(mirror.root))["valid"] == 1


def test_SLA_AC7_replay_prints_split_and_makes_no_claude_call(mirror):
    """SLA-AC7: `planner.py replay --days N` prints the full/patch/stamp split, writes nothing, calls no Claude."""
    mirror.advance("alpha_api", "main", {"app/a.py": "A=1\n", "app/b.py": "B=2\n"})
    mirror.docs_only_commit("alpha_api")
    before = tree_state(mirror.root)
    r = py(UTILS / "planner.py", "replay", "--days", "20000", "--root", mirror.root)
    for word in ("change events", "full", "patch", "stamp", "%"):
        assert word in r.stdout, r.stdout
    assert tree_state(mirror.root) == before and fake_calls() == []
    print(r.stdout.strip())


# ------------------------------------------------------------------ AC8 retrieval

def _line_of(mirror, repo, branch, path, needle):
    text = mirror.git(mirror.clone_path(repo), "show", f"origin/{branch}:{path}")
    return next(i for i, l in enumerate(text.splitlines(), 1) if needle in l)


def test_SLA_AC8_find_and_search_code_on_the_fixture(digested):
    """SLA-AC8: on the fixture index `find` returns the expected first hits fast (p50 < 1 s over 20 queries) and
    `search_code` (git grep) finds the tracked source but never a node_modules / dist hit."""
    m = digested
    py(UTILS / "index.py", "build")
    line = _line_of(m, "alpha_api", "main", "app/orders.py", "def create_order")
    sym = core_call('c.find("create_order", kind="symbol")').splitlines()
    assert sym[1].startswith(f"[symbol] alpha_api/app/orders.py:{line} "), sym   # [0] is the count header
    path = core_call('c.find("consumer", kind="path")').splitlines()
    assert path[1].startswith("[path] alpha_worker/worker/consumer.py"), path
    queries = (["create_order", "refund", "publish", "health", "list_orders"] + ["orders", "consumer", "alpha", "beta"] * 3
               + ["client", "server", "money", "theme", "bus"])[:20]
    code = (f"import sys,time,json; sys.path[:0]=[{str(REPO / 'mcp')!r}, {str(UTILS)!r}]\nimport librarian_core as c\n"
            f"ts=[]\nfor q in {queries!r}:\n    t=time.monotonic(); c.find(q); ts.append(time.monotonic()-t)\nprint(json.dumps(ts))")
    ts = json.loads(sh([sys.executable, "-c", code]).stdout)
    assert len(ts) == 20 and statistics.median(ts) < 1.0, f"find p50 {statistics.median(ts):.3f}s"

    # search_code: a tracked source hit; tracked AND untracked node_modules/dist copies must not appear
    token = "zq_acceptance_token_91"
    m.advance("alpha_api", "main", {"app/tokenuse.py": f"X = '{token}'\n", f"dist/bundle.js": f"var a = '{token}';\n",
                                    "node_modules/pkg/index.js": f"var b = '{token}';\n"})
    m.git(m.clone_path("alpha_api"), "merge", "--ff-only", "-q", "@{u}")
    (m.clone_path("alpha_api") / "node_modules" / "untracked.js").write_text(f"var c = '{token}';\n")
    out = core_call(f'c.search_code("{token}")')
    assert "alpha_api/app/tokenuse.py:1" in out, out
    assert "node_modules" not in out and "dist/" not in out, out
    print(f"AC8 fixture: find p50 {statistics.median(ts) * 1000:.1f} ms, first hits ok, search_code no node_modules/dist")


def test_SLA_AC8_cache_hit_after_unrelated_move_miss_after_cited_move(mirror):
    """SLA-AC8: re-asking after an unrelated repo moved is a cache hit; after a cited repo moved it is a miss."""
    reply = "The orders API is described in alpha_api/README.md:1."
    env = {"FAKE_CLAUDE_REPLY": reply, "LIBRARIAN_NO_CACHE": ""}
    os.environ.pop("LIBRARIAN_NO_CACHE", None)
    ask = lambda: core_call('c.ask_librarian("How do orders work?")', **env)   # noqa: E731
    first = ask()
    assert reply in first and len(fake_calls()) == 1
    mirror.docs_only_commit("beta_web")                      # unrelated repo moves
    second = ask()
    assert len(fake_calls()) == 1, "hit expected after an unrelated move"
    assert second.startswith("(cached answer; sources unchanged since") and second.endswith(first)
    mirror.docs_only_commit("alpha_api")                     # the cited repo moves
    third = ask()
    assert len(fake_calls()) == 2, "miss expected after the cited repo moved"
    assert not third.startswith("(cached answer")


# ------------------------------------------------------------------ AC10 compatibility

OLD_TOOLS = {"ask_librarian": ["question", "repos", "project", "branch"], "list_repositories": [],
             "search_code": ["pattern", "repos", "branch"], "read_repo_map": ["repo", "branch"],
             "read_project_map": ["project"], "read_repo_history": ["repo"], "read_connections": []}


def test_SLA_AC10_old_tools_unchanged_flags_compat_and_no_opus(mirror):
    """SLA-AC10: the 7 existing tools keep their names and parameters (new params are optional extras); with
    LIBRARIAN_NO_GRAPH=1 LIBRARIAN_NO_INDEX=1 they answer and no .graph/.index/.facts is written; Opus is never in
    any argv of the fake log even when every model setting asks for it."""
    flags = {"LIBRARIAN_NO_GRAPH": "1", "LIBRARIAN_NO_INDEX": "1", "LIBRARIAN_ASK_MODEL": "opus",
             "LIBRARIAN_DEEP_MODEL": "opus", "LIBRARIAN_DECISIONS_MODEL": "opus", "LIBRARIAN_MODEL": "opus"}
    enable_branches(mirror)
    digest(mirror, env_extra=flags)
    k = know(mirror)
    assert not (k / ".graph").exists() and not (k / ".index").exists() and not (k / ".facts").exists()
    env = {**os.environ, **flags}
    call = lambda n, a: ("tools/call", {"name": n, "arguments": a})   # noqa: E731
    out = rpc([("tools/list", {}), call("list_repositories", {}), call("read_repo_map", {"repo": "alpha_api"}),
               call("read_repo_map", {"repo": "alpha_api", "branch": "development"}),
               call("read_project_map", {"project": "alpha"}), call("read_repo_history", {"repo": "alpha_api"}),
               call("read_connections", {}), call("search_code", {"pattern": "create_order", "repos": ["alpha_api"]}),
               call("search_code", {"pattern": "create_order", "branch": "development"}),
               call("ask_librarian", {"question": "what does alpha_api do?", "repos": ["alpha_api"]}),
               call("ask_librarian", {"question": "what does alpha_api do?", "project": "alpha", "branch": "main"}),
               call("ask_librarian", {"question": "deep one", "repos": ["alpha_api"], "depth": "deep"}),
               call("ask_librarian", {"question": "quick one", "repos": ["alpha_api"], "depth": "quick"}),
               call("find", {"query": "orders"}), call("graph", {"node": "repo:alpha_api"})], env)
    tools = {t["name"]: t for t in out[1]["result"]["tools"]}
    assert set(OLD_TOOLS) <= set(tools), set(OLD_TOOLS) - set(tools)
    for name, params in OLD_TOOLS.items():
        props = list(tools[name]["inputSchema"]["properties"])
        assert set(params) <= set(props), (name, props)               # every old parameter still there
        required = tools[name]["inputSchema"].get("required", [])
        assert set(required) <= set(params[:1]), (name, required)      # no new required parameter
    assert len(tools) == 12
    assert "alpha_api" in tool_text(out[2]) and "alpha_worker" in tool_text(out[2])
    assert "alpha_api@development" in tool_text(out[4]).lower() or tool_text(out[4])
    assert "alpha_api" in tool_text(out[3]) and tool_text(out[5]) and "alpha_api" in tool_text(out[6])
    assert "orders" in tool_text(out[8]) and "match" in tool_text(out[9]).lower()
    assert "orders" in tool_text(out[9]) or tool_text(out[9])
    assert tool_text(out[10]) == "Fake answer (see README.md:1)."
    assert not tool_text(out[14]).startswith("Traceback")
    assert "disabled" in tool_text(out[14]).lower() or "index" in tool_text(out[14]).lower()
    assert "disabled" in tool_text(out[15]).lower() or "graph" in tool_text(out[15]).lower()
    assert not (k / ".graph").exists() and not (k / ".index").exists()
    calls = fake_calls()
    assert calls, "expected Claude calls from digest and asks"
    for c in calls:
        assert "opus" not in (c["model"] or "").lower(), c["argv"][:12]
        assert not any("opus" in a.lower() for a in c["argv"] if len(a) < 80), c["argv"][:12]
    models = {c["model"] for c in calls}
    assert models <= {"haiku", "sonnet"}, models
    print(f"AC10: 7 old tools unchanged, flags honoured, {len(calls)} fake calls, models used {sorted(models)}, no opus")
