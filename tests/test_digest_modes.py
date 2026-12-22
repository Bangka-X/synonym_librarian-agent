"""SLA-17 tests: digest.sh map step runs skip/stamp/patch/full from the planner, patches only the
affected sections, falls back to full on a bad patch, and the full prompt carries a facts pack.

The fake claude cannot do a surgical edit (it rewrites the whole file), so patch tests put a small
wrapper in front of it: for a map_patch prompt it edits the existing map per PATCH_BEHAVIOR, for every
other prompt it is the plain fake.
"""
import json
import os
import re
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest

from conftest import FAKE_CLAUDE, REPO_ROOT, fake_call_count, fake_calls

DIGEST = REPO_ROOT / "utils" / "digest.sh"
REPO = "alpha_api"
sys.path.insert(0, str(REPO_ROOT / "utils"))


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
    behavior = os.environ.get("PATCH_BEHAVIOR", "good")
    m = re.search(r"map of (\\S+) \\(indexed at", prompt)
    root = os.environ["LIBRARIAN_ROOT"]
    marker = os.path.join(root, ".patch-seen")
    if not (m and "must be PATCHED" in prompt):
        if os.environ.get("FULL_FAIL_AFTER_PATCH") and os.path.exists(marker) and "Write ONLY .knowledge/" in prompt:
            mp = re.search(r"Write ONLY (\\.knowledge/\\S+?\\.md)", prompt)
            if mp and "decision-log" not in prompt[:80]:     # a map rebuild dying half way: partial file, then failure
                open(os.path.join(root, mp.group(1)), "w").write("PARTIAL MAP\\n")
                fc.log_call(o, prompt, [], None, 3)
                sys.exit(3)
        sys.argv = [sys.argv[0]] + sys.argv[1:]
        fc.main()
        sys.exit(0)
    open(marker, "w").write("1")
    repo = m.group(1)
    mp = os.path.join(root, ".knowledge", repo, repo + ".md")
    text = open(mp).read()
    if behavior == "good":      # rewrite one mutable section only
        text = text.replace("## Gotchas\\n", "## Gotchas\\n\\n- patched gotcha (" + repo + "/README.md:1)\\n", 1)
    elif behavior == "bad_frontmatter":
        text = re.sub(r"^project: .*$", "project: hijacked", text, count=1, flags=re.M)
    elif behavior == "bad_section":   # Stack cites no changed file and is not a mutable section
        text = text.replace("## Stack\\n\\nPython.", "## Stack\\n\\nRust.", 1)
    elif behavior == "bad_citations":
        text = text.replace("## Gotchas\\n", "## Gotchas\\n\\n- " + " ".join(repo + "/nope%d.py:1" % i for i in range(30)) + "\\n", 1)
    open(mp, "w").write(text)
    pend = os.path.join(root, ".knowledge", repo, ".pending-entry.md")
    head = re.search(r"^(## \\d{{4}}-\\d{{2}}-\\d{{2}} .*)$", prompt, re.M)
    open(pend, "w").write((head.group(1) if head else "## entry") + "\\n- patched change (" + repo + "/README.md:1).\\n")
    usage = {{"input_tokens": 10, "output_tokens": 10, "cache_read_input_tokens": 0}}
    written = [".knowledge/%s/%s.md" % (repo, repo), ".knowledge/%s/.pending-entry.md" % repo]
    fc.emit(o, "patched", usage, 2, 0.0001, written)
    fc.log_call(o, prompt, written, usage, 0)
''')


@pytest.fixture
def env(mirror, tmp_path, monkeypatch):
    wrapper = tmp_path / "claude_wrap.py"
    wrapper.write_text(WRAPPER.format(python=sys.executable, fakes=str(FAKE_CLAUDE.parent)))
    wrapper.chmod(0o755)
    e = {k: v for k, v in os.environ.items() if not k.startswith(("LIBRARIAN_", "FAKE_CLAUDE", "DIGEST_", "PATCH_"))}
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


def kfile(m, repo=REPO):
    return m.root / ".knowledge" / repo / f"{repo}.md"


def fm(m, repo=REPO):
    import vault
    entries, body = vault.split_fm(kfile(m, repo).read_text())
    return {k: vault.fm_get(entries, k) for k, _ in entries if k}, body


def sections(body):
    out, cur = {}, "pre"
    for line in body.split("\n"):
        if line.startswith("## "):
            cur = line
        out.setdefault(cur, []).append(line)
    return {k: "\n".join(v) for k, v in out.items()}


def ledger_kinds(m, with_decisions=False):
    """Ledger kinds in call order. The SLA-18 `decisions` calls are filtered out unless asked for, so the
    map-step assertions keep their SLA-17 meaning (which map_* calls ran)."""
    f = m.root / ".logs" / "ledger.jsonl"
    kinds = [json.loads(l)["kind"] for l in f.read_text().splitlines()] if f.exists() else []
    return kinds if with_decisions else [k for k in kinds if k != "decisions"]


def sync_head(m, repo=REPO):
    """What loop.sh does after a fetch: bring the mirror's checked-out HEAD to origin's default branch."""
    m.git(m.repositories / repo, "reset", "-q", "--hard", f"origin/{m.defaults[repo]}")


def code_change(m, tag="1"):
    """A 2-file change that is neither an entrypoint nor a manifest nor a new top-level dir."""
    sha = m.advance(REPO, "main", {"app/bus.py": f"def publish(t, p):\n    print(t, p, {tag})\n",
                                   "app/orders.py": f"# orders {tag}\nX = {tag}\n"}, msg=f"feat: change {tag}")
    sync_head(m)
    return sha


def map_full_prompts():
    """Prompts of the map_full calls, in order (decisions calls are interleaved since SLA-18)."""
    texts = [Path(c["prompt_file"]).read_text() for c in fake_calls()]
    return [x for x in texts if f"Write ONLY .knowledge/{REPO}/{REPO}.md" in x]


def full_build(m):
    out = digest(m, REPO)
    assert ledger_kinds(m) == ["map_full"], out
    return fm(m)


def test_SLA17_patch_two_file_change(env):
    """SLA-17: a 2-file change runs map_patch, untouched sections stay identical, patch_chain is 1."""
    f0, b0 = full_build(env)
    assert (f0["mode"], f0["patch_chain"]) == ("full", "0")
    new = code_change(env)
    out = digest(env, REPO)
    assert "patch   alpha_api" in out, out
    assert ledger_kinds(env) == ["map_full", "map_patch"]
    f1, b1 = fm(env)
    assert (f1["mode"], f1["patch_chain"], f1["indexed"]) == ("patch", "1", f0["indexed"])
    assert f1["commit"] == new[:7]
    s0, s1 = sections(b0), sections(b1)
    changed = {h for h in s0 if s0[h] != s1.get(h)}
    assert changed == {"## Gotchas"}, changed
    assert "patched gotcha" in s1["## Gotchas"]
    log = (env.root / ".knowledge" / REPO / f"{REPO}.decisions.md").read_text()
    assert "(updated from" in log         # the patch's decision entry comes from the batched decisions call (SLA-18)
    assert ledger_kinds(env, True) == ["map_full", "decisions", "map_patch", "decisions"]
    patch_call = next(c for c in fake_calls() if c["tools"] == "Read,Grep,Glob,Bash(git show:*),Write")
    assert "must be PATCHED" in Path(patch_call["prompt_file"]).read_text()
    assert patch_call["tools"] == "Read,Grep,Glob,Bash(git show:*),Write"
    print("patch ledger:", ledger_kinds(env), "changed sections:", sorted(changed))


@pytest.mark.parametrize("behavior", ["bad_frontmatter", "bad_section", "bad_citations"])
def test_SLA17_bad_patch_falls_back_to_full(env, behavior):
    """SLA-17: a patch that changes frontmatter, an untouched section or breaks citations -> full rebuild."""
    full_build(env)
    new = code_change(env)
    out = digest(env, REPO, PATCH_BEHAVIOR=behavior)
    assert "patch rejected" in out, out
    assert ledger_kinds(env) == ["map_full", "map_patch", "map_full"]
    f, body = fm(env)
    assert (f["mode"], f["patch_chain"], f["commit"]) == ("full", "0", new[:7])
    assert "Rust." not in body and "hijacked" not in str(f) and "nope" not in body
    print(f"{behavior}: ", out.strip().splitlines()[-3:])


def test_SLA17_patch_chain_increments_and_resets_on_full(env):
    """SLA-17: patch_chain counts consecutive patches and returns to 0 on a full build."""
    full_build(env)
    chain = []
    for i in (1, 2, 3):
        code_change(env, str(i))
        digest(env, REPO)
        chain.append(fm(env)[0]["patch_chain"])
    assert chain == ["1", "2", "3"]
    assert ledger_kinds(env) == ["map_full", "map_patch", "map_patch", "map_patch"]
    digest(env, "--force", REPO)
    f, _ = fm(env)
    assert (f["mode"], f["patch_chain"]) == ("full", "0")
    assert ledger_kinds(env)[-1] == "map_full"
    print("chain:", chain, "-> after --force:", f["patch_chain"])


def test_SLA17_max_chain_cap_forces_full(env):
    """SLA-17: DIGEST_PATCH_MAX_CHAIN reached -> the next change is a full build, not a patch."""
    full_build(env)
    code_change(env, "1")
    digest(env, REPO, DIGEST_PATCH_MAX_CHAIN="1")
    assert fm(env)[0]["patch_chain"] == "1"
    code_change(env, "2")
    out = digest(env, REPO, DIGEST_PATCH_MAX_CHAIN="1")
    assert ledger_kinds(env) == ["map_full", "map_patch", "map_full"], out
    f, _ = fm(env)
    assert (f["mode"], f["patch_chain"]) == ("full", "0")


def test_SLA17_docs_only_commit_is_stamped_without_claude(env):
    """SLA-17: a docs-only commit moves commit: with 0 Claude calls and citations still resolve."""
    import citecheck
    full_build(env)
    f0, b0 = fm(env)
    calls = fake_call_count()
    new = env.docs_only_commit(REPO)
    sync_head(env)
    out = digest(env, REPO)
    assert "stamp   alpha_api" in out, out
    # No map_* call; the only new call is the batched decisions call that writes the log entry (SLA-18).
    assert ledger_kinds(env) == ["map_full"]
    assert ledger_kinds(env, True) == ["map_full", "decisions", "decisions"]
    assert fake_call_count() == calls + 1
    f1, b1 = fm(env)
    assert f1["commit"] == new[:7] != f0["commit"]
    assert (f1["mode"], f1["patch_chain"], f1["indexed"]) == (f0["mode"], f0["patch_chain"], f0["indexed"])
    assert b1 == b0
    rep = citecheck.check(kfile(env).read_text(), str(env.root))
    assert rep["total"] >= 1 and rep["invalid"] == 0, rep
    last = Path(fake_calls()[-1]["prompt_file"]).read_text()      # the decisions prompt carries the docs-only note
    assert "docs/tests/assets only" in last
    assert "(updated from" in (env.root / ".knowledge" / REPO / f"{REPO}.decisions.md").read_text()
    # a second run is a plain skip
    assert "skip    alpha_api" in digest(env, REPO)
    print("stamp: map calls 0, new calls =", fake_call_count() - calls, "citations", rep["valid"], "/", rep["total"])


FACTS = {"repo": REPO, "branch": "main", "sha": "abc1234", "generated": "2026-01-01T00:00:00Z", "blobs": {},
         "tree": {"top_dirs": ["app", "migrations"], "file_count": 9, "languages": {"py": 5, "sql": 2}},
         "entrypoints": [{"path": "app/main.py", "why": "FastAPI app"}],
         "packages": {"publishes": [{"name": "alpha-api", "ecosystem": "pypi", "evidence": "x"}],
                      "depends": [{"name": "fastapi", "ecosystem": "pypi", "version": ">=0.1", "evidence": "x"}]},
         "images": {"builds": [], "deploys": []}, "services": [], "env": [{"name": "ALPHA_DB_URL", "evidence": "x"}],
         "routes": [{"method": "GET", "path": "/health", "evidence": f"{REPO}/app/main.py:6"}],
         "http_clients": [], "topics": {"publish": [{"name": "orders.created", "system": "bus",
                                                      "evidence": f"{REPO}/app/orders.py:9"}], "subscribe": []},
         "tables": [], "mcp_servers": [], "symbols": []}


def map_fn_runner(m, *argv, **extra):
    """Run MAPFM straight out of digest.sh (the full digest would let the extractor rewrite facts)."""
    src = DIGEST.read_text()
    start = src.index("MAPFM() {")
    body = src[start:src.index("\n}\n", start) + 3]
    script = f'UTILS_DIR="{DIGEST.parent}"\n{body}\nMAPFM "$@"\n'
    e = {**m.env_for_digest, **extra}
    return subprocess.run(["bash", "-c", script, "x", *argv], env=e, capture_output=True, text=True)


def write_facts(m, facts):
    d = m.root / ".knowledge" / ".facts"
    d.mkdir(parents=True, exist_ok=True)
    (d / f"{REPO}@main.json").write_text(json.dumps(facts))


def test_SLA17_facts_pack_rendered_capped_and_gated(env):
    """SLA-17: facts pack lists the I-5 facts, stays <= 8 KB, is empty without a file or with NO_GRAPH."""
    assert map_fn_runner(env, "facts", REPO).stdout == ""             # no facts file
    write_facts(env, FACTS)
    r = map_fn_runner(env, "facts", REPO, LIBRARIAN_NO_GRAPH="")
    pack = r.stdout
    for needle in ("FACTS PACK", "app, migrations", "py=5", "app/main.py", "GET /health", "orders.created",
                   "ALPHA_DB_URL", "alpha-api", "fastapi", "not a source"):
        assert needle in pack, (needle, pack)
    assert map_fn_runner(env, "facts", REPO, LIBRARIAN_NO_GRAPH="1").stdout == ""
    big = {**FACTS, "routes": [{"method": "GET", "path": f"/r{i}", "evidence": f"{REPO}/app/main.py:{i}"}
                               for i in range(2000)]}
    write_facts(env, big)
    pack = map_fn_runner(env, "facts", REPO, LIBRARIAN_NO_GRAPH="").stdout
    assert 0 < len(pack.encode()) <= 8192 and "(truncated)" in pack
    print("facts pack sizes ok; capped pack bytes:", len(pack.encode()))


def test_SLA17_facts_pack_in_full_prompt_and_absent_when_no_graph(env):
    """SLA-17: with the graph on, the full prompt carries the facts pack (<= 8 KB); with NO_GRAPH it does not."""
    env.env_for_digest.pop("LIBRARIAN_NO_GRAPH")
    digest(env, REPO)
    prompt = map_full_prompts()[0]
    assert "FACTS PACK" in prompt and "mode: full\npatch_chain: 0" in prompt
    start = prompt.index("FACTS PACK")
    pack = prompt[start:prompt.index("\n\nWrite ONLY .knowledge/", start)]   # the pack is the last block before the Write line
    assert len(pack.encode()) <= 8192
    assert "GET /health" in pack or "app/main.py" in pack
    # NO_GRAPH: no facts section at all
    digest(env, "--force", REPO, LIBRARIAN_NO_GRAPH="1")
    assert "FACTS PACK" not in map_full_prompts()[1]
    print("pack bytes in prompt:", len(pack.encode()))


def test_SLA17_failed_fallback_rebuild_restores_the_map(env):
    """SLA-17: when the full rebuild after a rejected patch dies half way, the original map is put back."""
    full_build(env)
    before = kfile(env).read_text()
    code_change(env)
    e = {**env.env_for_digest, "PATCH_BEHAVIOR": "bad_section", "FULL_FAIL_AFTER_PATCH": "1"}
    r = subprocess.run(["bash", str(DIGEST), REPO], env=e, cwd=str(env.root), capture_output=True, text=True, timeout=300)
    assert r.returncode == 1 and "patch rejected" in r.stdout and "FAIL  alpha_api" in r.stdout, r.stdout + r.stderr
    assert kfile(env).read_text() == before, "the half-written map must be replaced by the original"
    assert "PARTIAL" not in kfile(env).read_text()
    print("failed fallback: map restored,", r.stdout.strip().splitlines()[-3:])


def test_SLA17_planner_failure_is_logged_and_falls_back_to_full(env, tmp_path):
    """SLA-17: a planner failure is reported on stderr (not swallowed) and the repo is rebuilt in full."""
    full_build(env)
    code_change(env)
    poison = tmp_path / "poison"      # a sitecustomize that makes only planner.py die, with a message on stderr
    poison.mkdir()
    (poison / "sitecustomize.py").write_text(
        "import sys\nif any(a.endswith('planner.py') for a in sys.argv):\n"
        "    sys.stderr.write('planner exploded: boom\\n')\n    raise SystemExit(5)\n")
    e = {**env.env_for_digest, "PYTHONPATH": str(poison)}
    r = subprocess.run(["bash", str(DIGEST), REPO], env=e, cwd=str(env.root), capture_output=True, text=True, timeout=300)
    assert r.returncode == 0, r.stdout + r.stderr
    assert "planner failed for alpha_api" in r.stdout + r.stderr and "boom" in r.stdout + r.stderr, r.stdout + r.stderr
    assert ledger_kinds(env) == ["map_full", "map_full"]
    print("planner failure logged:", [l for l in (r.stdout + r.stderr).splitlines() if "planner failed" in l])
