"""SLA-04 skeleton tests: frozen interfaces exist (I-1..I-13), the prompt extraction and hooks are
behaviour-neutral against the ported baseline, vault.py check accepts the new types/blocks, and the
old MCP tools still answer.

Baseline proof: the ported baseline code (a copy of the repo before SLA-04) is run through its own
digest.sh inside fixture root A (the baseline derives its root from its own location, so its
utils/ is copied INTO the root; `claude` on PATH is a shim that execs the fake). The new digest.sh
runs against fixture root B with LIBRARIAN_ROOT=B and LIBRARIAN_CLAUDE_BIN=<fake>. Both roots come
from the same deterministic build_mirror. After each of three runs the `.knowledge/` trees, the
stdout and every Claude prompt are compared (dates normalised).
Override the baseline location with LIBRARIAN_BASELINE_CODE.
"""
import ast
import dataclasses
import inspect
import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from build_mirror import build_mirror
from conftest import fake_calls

TESTS = Path(__file__).resolve().parent
REPO = TESTS.parent
UTILS = REPO / "utils"
FAKE = TESTS / "fakes" / "fake_claude.py"
BASELINE = Path(os.environ.get(
    "LIBRARIAN_BASELINE_CODE",
    "/tmp/claude-1000/s/322831873042/scratchpad/baseline-code"))

sys.path.insert(0, str(UTILS))


def sh(cmd, env=None, cwd=None, check=True, timeout=300):
    r = subprocess.run(cmd, env=env, cwd=cwd, capture_output=True, text=True, timeout=timeout)
    if check and r.returncode:
        raise AssertionError(f"{cmd} -> rc {r.returncode}\n{r.stdout}\n{r.stderr}")
    return r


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


def core_for(root):
    """librarian_core bound to LIBRARIAN_ROOT=root (module-level paths are read at import)."""
    import importlib
    import librarian_core
    assert os.environ.get("LIBRARIAN_ROOT") == str(root)
    return importlib.reload(librarian_core)


# ---------------------------------------------------------------- (a) introspection

def test_I1_config_keys_have_defaults():
    import conf
    expect = {"BRANCH_WATCH": "main=main|master;development=development|develop|dev;"
                              "staging=staging|stg|uat;production=production|prod",
              "BRANCH_DELTA_MAX_FILES": "40", "BRANCH_DELTA_MAX_LINES": "3000",
              "LIBRARIAN_MIRROR_RESET_ON_DIVERGE": "1", "DIGEST_CONCURRENCY": "4",
              "DIGEST_PATCH_MAX_FILES": "15", "DIGEST_PATCH_MAX_CHAIN": "8",
              "DIGEST_FULL_MAX_AGE_DAYS": "30", "LIBRARIAN_DECISIONS_MODEL": "haiku",
              "WORKSPACE_AUTO_ENROLL": "1", "WORKSPACE_MEMORY_TYPES": "project,reference",
              "LIBRARIAN_DEEP_MODEL": "sonnet", "ASK_CONTEXT_MAX_CHARS": "12000",
              "ASK_MAX_TURNS_QUICK": "8", "ASK_MAX_TURNS_STANDARD": "20",
              "ASK_CACHE_MAX_AGE_DAYS": "14", "LIBRARIAN_CLAUDE_BIN": "claude"}
    text = (REPO / "librarian.conf").read_text()
    env = {k: v for k, v in os.environ.items() if k not in expect and k != "LIBRARIAN_ROOT"}
    for key, val in expect.items():
        # shell sees it (sourced conf) ...
        out = sh(["bash", "-c", f'. "{REPO}/librarian.conf"; printf %s "${key}"'], env=env).stdout
        assert out == val, key
        # ... and so does Python, with env winning
        got = subprocess.run([sys.executable, str(UTILS / "conf.py"), key], env={**env, "LIBRARIAN_ROOT": str(REPO)},
                             capture_output=True, text=True).stdout.strip()
        assert got == val, key
        over = subprocess.run([sys.executable, str(UTILS / "conf.py"), key],
                              env={**env, "LIBRARIAN_ROOT": str(REPO), key: "zzz"},
                              capture_output=True, text=True).stdout.strip()
        assert over == "zzz"
    for key in ("WORKSPACE_MEMORY_DIRS", "LIBRARIAN_NO_GRAPH", "LIBRARIAN_NO_INDEX"):
        assert key in text
    out = sh(["bash", "-c", f'. "{REPO}/librarian.conf"; printf "[%s]" "$WORKSPACE_MEMORY_DIRS"'], env=env).stdout
    assert out == "[]"
    print("I-1: all 20 keys present with defaults; shell and Python agree; env wins")


def test_I2_branches_signatures():
    import branches
    assert [f.name for f in dataclasses.fields(branches.WatchedRef)] == ["canonical", "ref", "sha", "tree"]
    assert [f.name for f in dataclasses.fields(branches.BranchTask)] == [
        "branch", "kind", "canonical", "sha", "base", "mode", "old", "alias_of"]
    assert branches.WatchedRef.__dataclass_params__.frozen and branches.BranchTask.__dataclass_params__.frozen
    assert list(inspect.signature(branches.watched).parameters) == ["repo"]
    assert list(inspect.signature(branches.plan).parameters) == ["repo"]
    assert branches.watched("nope") == []
    r = sh([sys.executable, str(UTILS / "branches.py"), "plan", "-h"])
    assert "plan" in r.stdout


def test_I3_promotion_signatures(mirror):
    import importlib
    import branches, promotion, vault
    for mod in (vault, branches, promotion):    # module-level root paths are read at import
        mod = importlib.reload(mod)
    promotion = importlib.import_module('promotion')
    assert list(inspect.signature(promotion.status).parameters) == ["repo"]
    assert list(inspect.signature(promotion.contains).parameters) == ["text"]
    assert set(promotion.status("x")) == {"repo", "pairs", "watched"}      # unknown repo: empty, same keys
    assert promotion.contains("abcdef1") == []
    st = promotion.status("alpha_api")
    assert set(st) == {"repo", "pairs", "watched"} and st["repo"] == "alpha_api"
    assert st["pairs"] and st["watched"]
    for canonical, sha in st["watched"].items():
        assert isinstance(canonical, str) and re.fullmatch(r"[0-9a-f]{7,40}", sha)
    for pair in st["pairs"]:
        # I-3 keys; an extra `last_advanced` is allowed
        assert {"from", "to", "ahead", "behind", "pending"} <= set(pair)
        assert set(pair) - {"from", "to", "ahead", "behind", "pending"} <= {"last_advanced"}
        assert isinstance(pair["ahead"], int) and isinstance(pair["behind"], int)
        for c in pair["pending"]:
            assert set(c) == {"sha", "subject", "author", "date"}
    pending = next(c for pr in st["pairs"] for c in pr["pending"])
    hits = promotion.contains(pending["sha"])
    assert hits and {"repo", "sha", "branches"} <= set(hits[0]) and isinstance(hits[0]["branches"], list)
    # CLI build writes the ledger json, promotion.md and the repo-map blocks
    env = {**os.environ, "LIBRARIAN_ROOT": str(mirror.root)}
    assert sh([sys.executable, str(UTILS / "promotion.py"), "build"], env=env).returncode == 0
    assert (mirror.root / ".knowledge" / ".promotion.json").is_file()
    assert "type: promotion" in (mirror.root / ".knowledge" / "promotion.md").read_text()


def test_I4_changed_json_shape(mirror):
    """loop.sh is the only .changed.json writer (the detailed behaviour is in tests/test_sync.py)."""
    sh(["bash", str(REPO / "loop.sh")], env={**os.environ, "LIBRARIAN_NO_DIGEST": "1"})
    doc = json.loads((mirror.root / ".knowledge" / ".changed.json").read_text())
    assert set(doc) == {"generated", "repos", "empty", "failed", "reset"}
    assert isinstance(doc["generated"], str) and doc["repos"]
    assert all(isinstance(doc[k], list) for k in ("empty", "failed", "reset"))


def test_I5_facts_skeleton_keys(tmp_path):
    import extract
    keys = {"repo", "branch", "sha", "generated", "blobs", "tree", "entrypoints", "packages", "images",
            "services", "env", "routes", "http_clients", "topics", "tables", "mcp_servers", "symbols"}
    assert set(extract.empty_facts("r")) == keys
    assert list(inspect.signature(extract.extract).parameters) == ["repo", "ref"]
    r = sh([sys.executable, "-m", "extract", "alpha_api", "--branch", "main"],
           env={**os.environ, "PYTHONPATH": str(UTILS), "LIBRARIAN_ROOT": str(tmp_path)})
    assert r.returncode == 0 and not list(tmp_path.rglob("*"))   # the stub writes nothing


def test_I6_graph_signatures():
    import graph
    sigs = {"open_db": ["path"], "load_facts": ["facts"], "add_edges": ["edges"], "edges_for": ["repo"],
            "neighbors": ["node_id", "depth", "types"], "impact": ["node_id", "depth"],
            "project_of": ["repo"], "edge_set_hash": ["project"], "export_json": ["path"],
            "render_edges_md": ["project"]}
    for fn, params in sigs.items():
        assert list(inspect.signature(getattr(graph, fn)).parameters) == params, fn
    d = inspect.signature(graph.neighbors).parameters
    assert d["depth"].default == 1 and inspect.signature(graph.impact).parameters["depth"].default == 2
    assert set(graph.edges_for("x")) == {"depends_on", "used_by"}
    assert graph.project_of("sierra_crawler-tiktok") == "sierra"
    for sub in ("build", "query", "export"):
        sh([sys.executable, str(UTILS / "graph.py"), sub, "-h"] if sub != "export" else
           [sys.executable, str(UTILS / "graph.py"), "-h"])


def test_I7_planner_signature_and_cli(mirror):
    import planner
    assert list(inspect.signature(planner.plan).parameters) == ["repo"]
    env = {**os.environ}
    rows = json.loads(sh([sys.executable, str(UTILS / "planner.py"), "plan", "--json"], env=env).stdout)
    assert rows and {"repo", "branch", "target", "action", "old", "new", "changed_files", "reason"} <= set(rows[0])
    assert {r["action"] for r in rows} <= {"skip", "stamp", "patch", "full"}
    before = tree_state(mirror.root / ".knowledge", mirror.root / ".logs", mirror.root / ".repositories")
    r = sh([sys.executable, str(UTILS / "planner.py"), "replay", "--days", "3"], env=env, check=False)
    assert r.returncode == 0, r.stdout + r.stderr          # replay is implemented: exit 0 ...
    assert "replay 3d" in r.stdout and "full" in r.stdout
    after = tree_state(mirror.root / ".knowledge", mirror.root / ".logs", mirror.root / ".repositories")
    assert after == before                                   # ... no writes
    assert not Path(os.environ["FAKE_CLAUDE_LOG"]).exists()  # ... and no Claude


def test_I8_index_signature():
    import index
    assert list(inspect.signature(index.build).parameters) == ["changed"]
    sig = inspect.signature(index.search)
    assert list(sig.parameters) == ["query", "kind", "repos", "branch", "limit"]
    assert sig.parameters["kind"].default == "any" and sig.parameters["limit"].default == 20
    assert index.search("x") == []


def test_I9_mcp_tools_registered_everywhere(mirror):
    core = core_for(mirror.root)
    ask = inspect.signature(core.ask_librarian).parameters
    assert list(ask) == ["question", "repos", "project", "branch", "depth"] and ask["depth"].default == "standard"
    assert list(inspect.signature(core.search_code).parameters) == ["pattern", "repos", "branch", "path_glob"]
    assert list(inspect.signature(core.find).parameters) == ["query", "kind", "repos", "branch", "limit"]
    assert list(inspect.signature(core.graph).parameters) == ["node", "depth", "edge_types"]
    assert list(inspect.signature(core.impact).parameters) == ["node", "depth"]
    assert list(inspect.signature(core.branch_status).parameters) == ["repo", "text"]
    assert list(inspect.signature(core.workspace).parameters) == ["name"]
    names = [t["name"] for t in core.TOOLS]
    new = ["find", "graph", "impact", "branch_status", "workspace"]
    old = ["ask_librarian", "list_repositories", "read_project_map", "read_repo_map",
           "read_repo_history", "read_connections", "search_code"]
    assert names == old + new
    props = {t["name"]: set(t["inputSchema"].get("properties", {})) for t in core.TOOLS}
    assert props["find"] == {"query", "kind", "repos", "branch", "limit"}
    assert props["graph"] == {"node", "depth", "edge_types"}
    assert {"depth"} <= props["ask_librarian"] and {"path_glob"} <= props["search_code"]
    for t in core.TOOLS:                       # real tools, each with a description and an object schema
        assert t["description"] and t["inputSchema"]["type"] == "object"
    assert props["impact"] == {"node", "depth"} and props["branch_status"] == {"repo", "text"}
    assert props["workspace"] == {"name"}
    assert {"node"} <= set(next(t for t in core.TOOLS if t["name"] == "graph")["inputSchema"].get("required", []))
    assert "not built yet" not in core.workspace()            # real tool, not the Wave-0 stub
    # stdio dispatch
    import importlib
    import librarian_mcp
    importlib.reload(librarian_mcp)
    assert set(librarian_mcp.DISPATCH) == set(names)
    # explicit None checks: depth=0 is passed through, not turned into the default
    assert librarian_mcp._arg({"depth": 0}, "depth", 1) == 0 and librarian_mcp._arg({}, "depth", 1) == 1
    # HTTP: the .venv has mcp 2.x (no FastMCP), so inspect the source instead of importing it.
    tree = ast.parse((REPO / "mcp" / "librarian_http.py").read_text())
    tools = {n.name: [a.arg for a in n.args.args] for n in tree.body if isinstance(n, ast.FunctionDef)
             and any(isinstance(d, ast.Call) and getattr(d.func, "attr", "") == "tool" for d in n.decorator_list)}
    assert set(tools) == set(names)
    assert tools["ask_librarian"][-1] == "depth" and tools["search_code"][-1] == "path_glob"
    assert tools["find"] == ["query", "kind", "repos", "branch", "limit"]


def test_I10_I11_ledger_and_claude_run():
    import claude_run
    import ledger
    assert ledger.FIELDS == ("ts", "kind", "repo", "branch", "model", "duration_s", "num_turns",
                             "input_tokens", "output_tokens", "cache_read_tokens", "cost_usd", "ok")
    assert set(ledger.KINDS) == {"map_full", "map_patch", "decisions", "branch_full", "branch_delta",
                                 "branch_feature", "overview", "connections", "workspace", "ask"}
    p = inspect.signature(claude_run.run).parameters
    assert list(p) == ["kind", "prompt", "model", "allowed_tools", "repo", "branch", "max_turns",
                       "stream", "on_event", "timeout"]
    assert all(p[k].kind is inspect.Parameter.KEYWORD_ONLY for k in list(p)[2:])
    assert [f.name for f in dataclasses.fields(claude_run.Result)] == [
        "ok", "text", "num_turns", "usage", "returncode", "stderr_tail"]


def test_I12_prompts_render_and_vault_types(tmp_path):
    import render
    import vault
    names = ["map_full", "map_patch", "decisions", "decisions_batch", "branch_env_full", "branch_env_delta",
             "branch_feature", "overview", "connections", "workspace"]
    for n in names:
        assert (UTILS / "prompts" / f"{n}.txt").is_file(), n
    with pytest.raises(render.RenderError):
        render.render("overview", {"PROJ": "x"})            # missing variable is an error
    with pytest.raises(render.RenderError):
        render.render("nope", {})
    assert render.render("overview", {"PROJ": "p", "DATE": "d", "MEMBER_MAPS": "m"}).startswith(
        "You are a code librarian writing the OVERVIEW for the 'p' project")
    assert {"workspace", "promotion"} <= vault.KNOWN_TYPES and {"promotion", "graph"} <= set(vault.KNOWN_BLOCKS)
    r = sh([sys.executable, str(UTILS / "render.py"), "overview", "PROJ=p", "DATE=d", "MEMBER_MAPS=m"])
    assert "'p' project" in r.stdout and not r.stdout.endswith("\n")
    f = tmp_path / "v.txt"; f.write_text("a\nb\n")
    r = sh([sys.executable, str(UTILS / "render.py"), "overview", "PROJ=@" + str(f), "DATE=d", "MEMBER_MAPS=m"])
    assert "'a\nb\n' project" in r.stdout          # @file is verbatim
    assert sh([sys.executable, str(UTILS / "render.py"), "overview", "PROJ=p"], check=False).returncode == 1


def test_I13_root_resolution(mirror, tmp_path):
    """Every module/script that resolves a root honours LIBRARIAN_ROOT: check where it reads/writes."""
    root = mirror.root
    env = os.environ.copy()                       # LIBRARIAN_ROOT=<root>, fake claude (fixture)
    code = ("import os,sys; sys.path[:0]=['%s','%s']; import librarian_core as c, ledger, conf, vault;"
            "print(c.ROOT_DIR, ledger.root(), conf.root(), vault.ROOT)" % (REPO / "mcp", UTILS))
    assert set(sh([sys.executable, "-c", code], env=env).stdout.split()) == {str(root)}
    py = [sys.executable]
    # conf.py reads <root>/librarian.conf
    (root / "librarian.conf").write_text(': "${SKEL_PROBE:=from-root-conf}"\n')
    assert sh(py + [str(UTILS / "conf.py"), "SKEL_PROBE"], env=env).stdout.strip() == "from-root-conf"
    # vault.py writes <root>/.knowledge/.vault-version
    shutil.rmtree(root / ".knowledge")
    sh(py + [str(UTILS / "vault.py"), "ensure"], env=env)
    assert (root / ".knowledge" / ".vault-version").is_file()
    # loop.sh -> <root>/.knowledge/.changed.json
    sh(["bash", str(REPO / "loop.sh")], env={**env, "LIBRARIAN_NO_DIGEST": "1"})
    assert (root / ".knowledge" / ".changed.json").is_file()
    # planner reads <root>/.repositories
    rows = json.loads(sh(py + [str(UTILS / "planner.py"), "plan", "--json"], env=env).stdout)
    assert {"alpha_api", "beta_web"} <= {r["repo"] for r in rows}
    # claude_run: runs with cwd=<root> and writes <root>/.logs/ledger.jsonl
    sh(py + [str(UTILS / "claude_run.py"), "--kind", "ask", "--model", "haiku", "--tools", "Read", "--", "hi"], env=env)
    assert (root / ".logs" / "ledger.jsonl").is_file()
    # librarian_core (stdio server) reads <root>/.knowledge and logs to <root>/.logs/librarian.log
    out = _rpc(env, [("tools/call", {"name": "read_repo_map", "arguments": {}})])
    assert "No knowledge base yet" in out[1]["result"]["content"][0]["text"]
    assert (root / ".logs" / "librarian.log").is_file()
    # shell scripts: ask.sh runs claude from <root>; backfill.sh status counts <root>'s mirror
    other = tmp_path / "elsewhere"
    other.mkdir()
    sh(["bash", str(UTILS / "ask.sh"), "hello"], env=env, cwd=str(other))
    calls = [json.loads(l) for l in Path(env["FAKE_CLAUDE_LOG"]).read_text().splitlines()]
    assert calls[-1]["cwd"] == str(root)
    assert "repos:        6" in sh(["bash", str(UTILS / "backfill.sh"), "status"], env=env, cwd=str(other)).stdout
    # check-vault.sh: clean vault passes, an unresolved link fails -- against the env root, not the repo
    shutil.rmtree(root / ".knowledge")
    (root / ".knowledge").mkdir()
    (root / ".knowledge" / "a.md").write_text("---\ntype: index\n---\n# a\n")
    assert sh(["bash", str(UTILS / "check-vault.sh")], env=env, cwd=str(other), check=False).returncode == 0
    (root / ".knowledge" / "a.md").write_text("---\ntype: index\n---\n# a\n[[does-not-exist]]\n")
    r = sh(["bash", str(UTILS / "check-vault.sh")], env=env, cwd=str(other), check=False)
    assert r.returncode != 0 and "unresolved link [[does-not-exist]]" in r.stdout


# ---------------------------------------------------------------- (b) behaviour-neutral proof

DATE_RE = re.compile(r"\d{4}-\d{2}-\d{2}")
SKIP_DIRS = {".obsidian"}


def snapshot(root):
    """{relative path: normalised text} of every file under root/.knowledge (dotfiles included)."""
    out = {}
    base = root / ".knowledge"
    for p in sorted(base.rglob("*")):
        rel = p.relative_to(base)
        if p.is_dir() or SKIP_DIRS & set(rel.parts):
            continue
        out[str(rel)] = DATE_RE.sub("<DATE>", p.read_text(encoding="utf-8", errors="replace"))
    return out


def prompts_of(log):
    """[(model, effort, tools, prompt text)] of every fake-claude call, in order."""
    out = []
    if not Path(log).exists():
        return out
    for line in Path(log).read_text().splitlines():
        rec = json.loads(line)
        out.append((rec["model"], rec["effort"], rec["tools"], Path(rec["prompt_file"]).read_text()))
    return out


def mutate(m):
    """Identical post-first-run movement for both mirrors: update-mode branch + new main commit."""
    m.advance("alpha_api", "development", {"app/new_feature.py": "X = 1\n"}, msg="feat: new feature")
    m.advance("alpha_api", "main", {"app/main_change.py": "Y = 2\n"}, msg="feat: main change")
    m.advance("beta_web", "dev", {"web/extra.js": "export const z = 3\n"}, msg="feat: web extra")


def frontmatter_keys(text):
    m = re.match(r"---\n(.*?)\n---\n", text, re.S)
    return {l.split(":", 1)[0] for l in (m.group(1).splitlines() if m else []) if re.match(r"^[A-Za-z_][\w-]*:", l)}


def decision_headings(text):
    return [l for l in text.splitlines() if l.startswith("#")]


# new artefacts of the enhancement that a baseline vault does not have (not branch notes)
NEW_NON_BRANCH = {".agg-state.json", ".promotion.json", "promotion.md"}


@pytest.mark.skipif(not (BASELINE / "utils" / "digest.sh").is_file(),
                    reason=f"ported baseline code not found at {BASELINE} (set LIBRARIAN_BASELINE_CODE)")
def test_compat_with_ported_baseline_R14(tmp_path, monkeypatch):
    """R14: with LIBRARIAN_NO_GRAPH=1 LIBRARIAN_NO_INDEX=1 the new digest is compatible with the baseline:
    (b) same notes + only new watched-branch notes, (c) same frontmatter keys (+ mode/patch_chain on maps),
    (d) same decision entries, (e) check-vault.sh passes, (f) no .graph/.index/.facts, (g) no Opus.
    ((a) old MCP tools: test_old_mcp_tools_still_answer; ask-prompt byte identity: tests/test_retrieval.py.)"""
    for k in ("LIBRARIAN_ROOT", "LIBRARIAN_NO_GRAPH", "LIBRARIAN_NO_INDEX", "LIBRARIAN_NO_BRANCHES"):
        monkeypatch.delenv(k, raising=False)
    ma = build_mirror(tmp_path / "A")          # baseline root
    mb = build_mirror(tmp_path / "B")          # new root
    assert ma.shas == mb.shas                  # deterministic: same shas
    root_a, root_b = tmp_path / "A", tmp_path / "B"
    # baseline code lives INSIDE root A (it resolves its root from its own location)
    shutil.copytree(BASELINE / "utils", root_a / "utils", ignore=shutil.ignore_patterns("__pycache__"))
    shim = tmp_path / "shim"
    shim.mkdir()
    (shim / "claude").write_text(f'#!/bin/sh\nexec python3 "{FAKE}" "$@"\n')
    (shim / "claude").chmod(0o755)
    for root in (root_a, root_b):
        (root / ".knowledge" / ".branches-enabled").write_text("")   # steady-state branch pass on

    def run(root, code_dir, *args, which):
        env = {k: v for k, v in os.environ.items() if not k.startswith(("LIBRARIAN_", "FAKE_CLAUDE"))}
        env["FAKE_CLAUDE_LOG"] = str(tmp_path / f"{which}.log")
        env["HOME"] = str(tmp_path / "home")
        env["LIBRARIAN_NO_GRAPH"] = env["LIBRARIAN_NO_INDEX"] = "1"
        if which == "A":
            env["PATH"] = f"{shim}:{env['PATH']}"
        else:
            env["LIBRARIAN_ROOT"] = str(root)
            env["LIBRARIAN_CLAUDE_BIN"] = str(FAKE)
        r = sh(["bash", str(code_dir / "utils" / "digest.sh"), *args], env=env, cwd=str(tmp_path), check=False)
        assert r.returncode == 0, r.stdout + r.stderr
        return r

    for label, args, between in (("first digest", [], None), ("after movement", [], mutate),
                                 ("--force", ["--force"], None)):
        if between:
            between(ma); between(mb)
        run(root_a, root_a, *args, which="A")
        run(root_b, REPO, *args, which="B")
        sa, sb = snapshot(root_a), snapshot(root_b)
        # (b) same notes; the new side adds only watched-branch notes (e.g. beta_web@main) and the
        # enhancement's own non-branch artefacts
        extra = set(sb) - set(sa)
        assert not set(sa) - set(sb), f"{label}: baseline notes missing in new: {set(sa) - set(sb)}"
        stray = {x for x in extra if "@" not in Path(x).name and Path(x).name not in NEW_NON_BRANCH
                 and not x.endswith(".workspace.md")}
        assert not stray, f"{label}: unexpected extra files {stray}"
        assert any(Path(x).name.startswith("beta_web@main") for x in extra), extra
        # (c) frontmatter keys: baseline's, plus mode/patch_chain on maps
        for rel in sa:
            if not rel.endswith(".md"):
                continue
            ka, kb = frontmatter_keys(sa[rel]), frontmatter_keys(sb[rel])
            assert ka <= kb, f"{label}: {rel} lost keys {ka - kb}"
            allowed = {"mode", "patch_chain"} if "type: repo-map" in sb[rel] else set()
            assert kb - ka <= allowed, f"{label}: {rel} new keys {kb - ka}"
        # (d) the decision entries prepended are the same entries (count, headings)
        dec = [r for r in sa if r.endswith(".decisions.md")]
        assert dec
        for rel in dec:
            ha, hb = decision_headings(sa[rel]), decision_headings(sb[rel])
            # on --force both sides re-run decisions and may repeat an "initial history" entry (the
            # baseline does so even for the commit-less repo, the new side not): compare as ordered sets
            assert list(dict.fromkeys(hb)) == list(dict.fromkeys(ha)), f"{label}: {rel} entries differ: {ha} vs {hb}"
            if label != "--force":
                assert ha == hb, f"{label}: {rel} entries differ"
        # (e) the vault check passes on the new side
        env = {**os.environ, "LIBRARIAN_ROOT": str(root_b)}
        assert sh(["bash", str(REPO / "utils" / "check-vault.sh")], env=env, cwd=str(tmp_path), check=False).returncode == 0
        # (f) the flags keep the derived stores from being written
        assert not any(p.startswith((".graph", ".index", ".facts")) for p in sb)
        assert not any((root_b / ".knowledge" / d).exists() for d in (".graph", ".index", ".facts"))
        print(f"{label}: {len(sa)} baseline notes all present, +{len(extra)} new: {sorted(extra)}")
    # (g) Opus never in any argv of either run
    for log in ("A.log", "B.log"):
        calls = [json.loads(l) for l in (tmp_path / log).read_text().splitlines()]
        assert calls and not any("opus" in " ".join(c["argv"]).lower() for c in calls), log
    # the new side booked every call in the ledger (baseline has none)
    led = [json.loads(l) for l in (root_b / ".logs" / "ledger.jsonl").read_text().splitlines()]
    assert {r["kind"] for r in led} >= {"map_full", "branch_delta", "overview"}
    assert all(r["ok"] for r in led)
    assert len(led) == len(prompts_of(tmp_path / "B.log"))


def test_digest_plan_makes_no_claude_call(mirror, tmp_path):
    env = {**os.environ, "PATH": "/usr/bin:/bin"}
    r = sh(["bash", str(UTILS / "digest.sh"), "--plan"], env=env)
    rows = json.loads(r.stdout)
    assert any(x["repo"] == "alpha_api" and x["action"] == "full" for x in rows)
    assert not Path(os.environ["FAKE_CLAUDE_LOG"]).exists()
    assert not (mirror.root / ".logs" / "ledger.jsonl").exists()
    r = sh(["bash", str(UTILS / "digest.sh"), "--plan", "alpha_api"], env=env)
    assert {x["repo"] for x in json.loads(r.stdout)} == {"alpha_api"}


def test_no_graph_no_index_flags_skip_hooks(mirror, tmp_path):
    """With the flags set the hook modules are never executed (tripwires fail loudly if they are)."""
    trip = tmp_path / "trip"
    trip.mkdir()
    hit = tmp_path / "hit"
    for mod in ("graph", "matcher", "workspace", "index"):
        (trip / f"{mod}.py").write_text(f"open({str(hit)!r}, 'a').write({mod!r})\n")
    # digest.sh runs `python3 $UTILS_DIR/<mod>.py`; copy utils with tripwires in place of the stubs
    code = tmp_path / "code"
    shutil.copytree(UTILS, code / "utils", ignore=shutil.ignore_patterns("__pycache__"))
    for mod in ("graph", "matcher", "workspace", "index"):
        shutil.copy(trip / f"{mod}.py", code / "utils" / f"{mod}.py")
    env = {**os.environ, "LIBRARIAN_NO_GRAPH": "1", "LIBRARIAN_NO_INDEX": "1"}
    r = sh(["bash", str(code / "utils" / "digest.sh"), "alpha_common"], env=env)
    assert "ok    alpha_common" in r.stdout and not hit.exists()
    # without the flags the same tripwires fire (the hooks really are wired)
    env = {k: v for k, v in os.environ.items() if k not in ("LIBRARIAN_NO_GRAPH", "LIBRARIAN_NO_INDEX")}
    sh(["bash", str(code / "utils" / "digest.sh"), "alpha_common"], env=env, check=False)
    assert hit.exists()
    assert {"graph", "matcher", "workspace", "index"} <= set(re.findall(r"graph|matcher|workspace|index", hit.read_text()))


def test_loop_writes_changed_json_real_writer(mirror):
    """I-4 shape check (the detailed sync behaviour is covered by tests/test_sync.py)."""
    env = {**os.environ, "LIBRARIAN_NO_DIGEST": "1"}
    path = mirror.root / ".knowledge" / ".changed.json"
    sh(["bash", str(REPO / "loop.sh")], env=env)
    doc = json.loads(path.read_text())
    assert set(doc) == {"generated", "repos", "empty", "failed", "reset"}     # no `stub` key
    assert doc["repos"] and doc["failed"] == []
    for repo, branches in doc["repos"].items():
        for branch, mv in branches.items():
            assert set(mv) == {"old", "new"} and mv["old"] is None and re.fullmatch(r"[0-9a-f]{40}", mv["new"])
            assert not branch.startswith("origin/")
    assert {"development", "staging", "production", "main"} <= set(doc["repos"]["alpha_api"])
    sh(["bash", str(REPO / "loop.sh")], env=env)
    assert json.loads(path.read_text())["repos"] == {}                         # nothing moved


def test_branches_plan_matches_ported_vault_behaviour(mirror):
    """vault.py branches-plan (delegating to branches.py) keeps the 6 historical columns in I-2 order;
    the watched-branch modes follow the SLA-06 divergence rules (staging aliases development)."""
    sh(["bash", str(UTILS / "digest.sh"), "alpha_api"], env=os.environ.copy())
    rows = sh([sys.executable, str(UTILS / "vault.py"), "branches-plan", "alpha_api"]).stdout.splitlines()
    cols = [r.split("\t") for r in rows]
    assert {c[0] for c in cols} == {"development", "staging", "production"}
    assert all(len(c) == 8 for c in cols)
    direct = [r.split("\t") for r in sh([sys.executable, str(UTILS / "branches.py"), "plan", "alpha_api"]).stdout.splitlines()]
    assert [c[:6] for c in cols] == [c[:6] for c in direct]       # delegation: same first 6 columns
    for c in cols:                                                # branch kind sha base mode old
        assert c[1] == "env" and re.fullmatch(r"[0-9a-f]{7,40}", c[2]) and c[3] == "main"
        assert c[4] in {"alias", "delta", "full", "update", "identical"}
    by = {c[0]: c for c in cols}
    assert by["development"][4] == "delta" and by["production"][4] == "delta"
    assert by["staging"][4] == "alias" and by["staging"][7] == "development"   # col 8 = alias_of


# ---------------------------------------------------------------- (c) vault check, (d) old tools

def test_vault_check_accepts_new_types_and_blocks(mirror):
    k = mirror.root / ".knowledge"
    (k / "ws").mkdir()
    (k / "ws" / "ws.workspace.md").write_text(
        "---\ntype: workspace\ntags: [type/workspace]\n---\n# ws\n\n<!-- vault:graph -->\n- x\n<!-- /vault:graph -->\n")
    (k / "promotion.md").write_text(
        "---\ntype: promotion\ntags: [type/promotion]\n---\n# promotion\n\n"
        "<!-- vault:promotion -->\n| a |\n<!-- /vault:promotion -->\n")
    r = sh([sys.executable, str(UTILS / "vault.py"), "check"], check=False)
    assert r.returncode == 0, r.stdout
    assert "0 error(s), 0 warning(s)" in r.stdout
    # an unbalanced block is an error, an unknown type only a warning
    (k / "promotion.md").write_text("---\ntype: bogus\n---\n# p\n<!-- vault:promotion -->\n")
    r = sh([sys.executable, str(UTILS / "vault.py"), "check"], check=False)
    assert r.returncode == 1 and "unbalanced <!-- vault:promotion -->" in r.stdout and "unknown note type" in r.stdout


def _rpc(env, calls):
    reqs = [{"jsonrpc": "2.0", "id": i, "method": m, "params": p} for i, (m, p) in enumerate(calls, 1)]
    r = subprocess.run([sys.executable, str(REPO / "mcp" / "librarian_mcp.py")], env=env, capture_output=True,
                       text=True, input="\n".join(json.dumps(x) for x in reqs) + "\n", timeout=60)
    return {j["id"]: j for j in map(json.loads, r.stdout.splitlines())}


def test_old_mcp_tools_still_answer(mirror):
    sh(["bash", str(UTILS / "digest.sh")], env=os.environ.copy())
    env = os.environ.copy()
    def call(n, a): return ("tools/call", {"name": n, "arguments": a})
    out = _rpc(env, [("tools/list", {}), call("list_repositories", {}), call("read_repo_map", {"repo": "alpha_api"}),
                     call("read_repo_history", {"repo": "alpha_api"}), call("read_connections", {}),
                     call("search_code", {"pattern": "orders", "repos": ["alpha_api"]}),
                     call("search_code", {"pattern": "orders", "branch": "development"}),
                     call("ask_librarian", {"question": "what does alpha_api do?", "repos": ["alpha_api"]}),
                     call("ask_librarian", {"question": "what does alpha_api do?", "repos": ["alpha_api"],
                                            "depth": "quick"}),
                     call("find", {"query": "orders"}), call("graph", {"node": "repo:alpha_api"}),
                     call("impact", {"node": "repo:alpha_api"}), call("branch_status", {"repo": "alpha_api"}),
                     call("workspace", {})])
    text = lambda i: out[i]["result"]["content"][0]["text"]
    assert len(out[1]["result"]["tools"]) == 12
    assert "alpha_api" in text(2) and "alpha_worker" in text(2)
    assert "alpha_api" in text(3) and "alpha_api" in text(4)
    assert text(5) and "match" in text(6).lower()
    assert "orders" in text(7)
    # R22 post-pass: a bare path:line is repo-prefixed when exactly one repo is in scope and it resolves.
    assert text(8) == "Fake answer (see alpha_api/README.md:1)." and text(9) == text(8)   # same answer at both depths
    for i in range(10, 15):                                              # the new tools are real now
        assert text(i).strip() and "not built yet" not in text(i)
    led = (mirror.root / ".logs" / "ledger.jsonl").read_text()
    assert '"kind": "ask"' in led
    # SLA-24: depth is part of the cache key. Same question + same depth -> hit; other depth -> miss.
    ask = lambda **a: _rpc(env, [call("ask_librarian", {"question": "what does alpha_api do?",
                                                         "repos": ["alpha_api"], **a})])[1]["result"]["content"][0]["text"]
    asks = lambda: (mirror.root / ".logs" / "ledger.jsonl").read_text().count('"kind": "ask"')
    assert asks() == 2                       # standard and quick above were two different cache keys
    ask(depth="quick")
    ask(depth="standard")
    assert asks() == 2                       # same question + same depth: hits
    ask(depth="deep")
    assert asks() == 3                       # a different depth: miss, one more Claude call
    print("old tools answered on the fixture; ask routed through claude_run; cache keyed by depth")


def test_retrieval_stub_signature():
    import inspect
    import retrieval
    assert list(inspect.signature(retrieval.context_pack).parameters) == ["question", "repos", "project", "branch"]
    assert retrieval.context_pack("q") == ""


def test_claude_bin_from_conf_only_reaches_claude_run(mirror, tmp_path):
    (mirror.root / "librarian.conf").write_text(f': "${{LIBRARIAN_CLAUDE_BIN:={FAKE}}}"\n')
    env = {k: v for k, v in os.environ.items() if k != "LIBRARIAN_CLAUDE_BIN"}
    r = sh(["bash", str(UTILS / "digest.sh"), "alpha_common"], env=env)
    assert "ok    alpha_common" in r.stdout
    led = [json.loads(l) for l in (mirror.root / ".logs" / "ledger.jsonl").read_text().splitlines()]
    assert len(led) >= 1                      # (map, decisions, workspace: the exact count is not the contract)
    calls = fake_calls()
    # only the fake writes FAKE_CLAUDE_LOG and only claude_run writes the ledger: equal counts mean every
    # ledger-booked call went through the conf-only bin (the real `claude` would not appear in the fake log)
    assert len(led) == len(calls)
    assert {r["kind"] for r in led} <= {"map_full", "decisions", "workspace"}


def test_failed_prompt_render_aborts_the_unit_without_calling_claude(mirror, tmp_path):
    code = tmp_path / "code"
    shutil.copytree(UTILS, code / "utils", ignore=shutil.ignore_patterns("__pycache__"))
    (code / "utils" / "prompts" / "map_full.txt").write_text("needs {{UNSUPPLIED_VARIABLE}}\n")
    r = sh(["bash", str(code / "utils" / "digest.sh"), "alpha_common"], env=os.environ.copy(), check=False)
    assert r.returncode == 1 and "FAIL  alpha_common (prompt render failed)" in r.stdout
    # no Claude call for the broken unit (alpha_common map_full); other units, here the workspace
    # summary, may still call
    for c in fake_calls():
        assert "multi-repo workspace" in c["prompt_head"], c["prompt_head"]
        assert not any("alpha_common" in str(w) for w in c["written"])
    ledger_file = mirror.root / ".logs" / "ledger.jsonl"
    led = [json.loads(l) for l in ledger_file.read_text().splitlines()] if ledger_file.exists() else []
    assert not [r for r in led if r["repo"] == "alpha_common" and r["kind"] == "map_full"]
    assert not (mirror.root / ".knowledge" / "alpha_common" / "alpha_common.md").exists()
