import json
import subprocess
import sys
import time

import pytest

from build_mirror import EXPECTED_AHEAD_BEHIND, REPOS, build_mirror
from conftest import FAKE_CLAUDE, fake_call_count, fake_calls


def git(path, *args):
    return subprocess.run(["git", *args], cwd=path, capture_output=True, text=True, check=True).stdout.strip()


def test_build_under_5s(tmp_path):
    t = time.monotonic()
    build_mirror(tmp_path / "r")
    assert time.monotonic() - t < 5


def test_layout(mirror):
    root = mirror.root
    for r in REPOS:
        assert (root / ".origins" / f"{r}.git").is_dir()
        assert (root / ".repositories" / r / ".git").exists()
    assert (root / ".knowledge").is_dir()
    assert (root / ".repos.input").read_text().split() == [str(root / ".origins" / f"{r}.git") for r in REPOS]


@pytest.mark.parametrize("key,expected", sorted(EXPECTED_AHEAD_BEHIND.items()))
def test_topology_ahead_behind(mirror, key, expected):
    repo, base, branch = key
    clone = mirror.clone_path(repo)  # mirror clone sees the same numbers via origin/*
    behind, ahead = git(clone, "rev-list", "--left-right", "--count", f"origin/{base}...origin/{branch}").split()
    assert (int(ahead), int(behind)) == expected
    assert mirror.ahead_behind[repo][(base, branch)] == expected


def test_branches_and_defaults(mirror):
    assert git(mirror.clone_path("beta_web"), "symbolic-ref", "--short", "HEAD") == "production"
    assert git(mirror.clone_path("alpha_api"), "symbolic-ref", "--short", "HEAD") == "main"
    for repo, branches in {"alpha_api": {"main", "development", "staging", "production"},
                           "alpha_worker": {"main", "production"}, "alpha_common": {"main"},
                           "beta_web": {"production", "main", "dev"}, "ws_workspace": {"main"}}.items():
        remote = {b.strip().removeprefix("origin/") for b in git(mirror.clone_path(repo), "branch", "-r").splitlines()
                  if "->" not in b}
        assert remote == branches, repo


def test_staging_same_tree_as_development(mirror):
    clone = mirror.clone_path("alpha_api")
    assert git(clone, "rev-parse", "origin/staging^{tree}") == git(clone, "rev-parse", "origin/development^{tree}")
    assert mirror.sha("alpha_api", "staging") != mirror.sha("alpha_api", "development")


def test_empty_repo(mirror):
    assert mirror.shas["empty_repo"] == {}
    assert git(mirror.root, f"--git-dir={mirror.origin_path('empty_repo')}", "for-each-ref") == ""  # explicit: user safe.bareRepository=explicit
    assert git(mirror.clone_path("empty_repo"), "for-each-ref") == ""


def test_workspace_content(mirror):
    ws = mirror.clone_path("ws_workspace")
    assert "https://github.com/acme/gamma_missing" in (ws / "sync.sh").read_text()
    assert (ws / "todos/planned/contracts.md").read_text().count("### Contract C") == 2
    types = {line.split(":")[1].strip() for f in (ws / "memory").glob("*_*.md")
             for line in f.read_text().splitlines() if line.strip().startswith("type:")}
    assert types == {"project", "user", "reference"}


def test_deterministic(tmp_path):
    a = build_mirror(tmp_path / "a")
    b = build_mirror(tmp_path / "b")
    assert a.shas == b.shas and a.shas["alpha_api"]
    assert build_mirror(tmp_path / "c", seed=1).shas != a.shas


def test_isolated_from_user_git_config(mirror):
    assert "gpgsign" not in git(mirror.clone_path("alpha_api"), "log", "-1", "--format=%an <%ae>")
    assert git(mirror.clone_path("alpha_api"), "log", "-1", "--format=%an <%ae>") == "Fixture Bot <fixture@example.invalid>"


def test_advance_force_push_docs_only(mirror):
    old = mirror.sha("alpha_api", "main")
    new = mirror.docs_only_commit("alpha_api")
    clone = mirror.clone_path("alpha_api")
    assert git(clone, "rev-parse", "origin/main") == new != old
    assert git(clone, "diff", "--name-only", old, new) == "docs/CHANGELOG.md"

    stale = mirror.advance("alpha_api", "development", {"x.py": "x = 1\n"}, fetch=False)
    assert git(clone, "rev-parse", "origin/development") != stale  # mirror left stale on purpose
    git(clone, "fetch", "origin")
    assert git(clone, "rev-parse", "origin/development") == stale

    tip = mirror.sha("alpha_api", "production")
    rewritten = mirror.force_push("alpha_api", "production")
    assert rewritten != tip
    assert subprocess.run(["git", "merge-base", "--is-ancestor", tip, "origin/production"], cwd=clone).returncode != 0


def test_fake_claude_writes_requested_file_and_logs(mirror):
    root = mirror.root
    prompt = ("TASK. Write .knowledge/alpha_api/alpha_api.md. It MUST begin with this exact YAML frontmatter:\n"
              "---\nrepo: alpha_api\nproject: alpha\ncommit: abc1234\nindexed: 2023-11-14\nsummary: x\n---\n"
              "Cite alpha_api/app/main.py:5 .\n\n"
              "TASK 2 — write .knowledge/alpha_api/.pending-entry.md ...\n\n"
              "Write ONLY these two files (.knowledge/alpha_api/alpha_api.md and .knowledge/alpha_api/.pending-entry.md).")
    assert fake_call_count() == 0
    r = subprocess.run([str(FAKE_CLAUDE), "-p", prompt, "--model", "haiku", "--max-turns", "7",
                        "--output-format", "json", "--allowedTools", "Read,Write", "--verbose", "--bogus"],
                       capture_output=True, text=True, cwd=root)
    assert r.returncode == 0, r.stderr
    out = json.loads(r.stdout)
    assert out["num_turns"] == 3 and out["usage"]["output_tokens"] > 0 and "cache_read_input_tokens" in out["usage"]
    note = (root / ".knowledge/alpha_api/alpha_api.md").read_text()
    assert note.startswith("---\nrepo: alpha_api\nproject: alpha\ncommit: abc1234\n")
    assert "alpha_api/app/main.py:5" in note
    assert (root / ".knowledge/alpha_api/.pending-entry.md").exists()
    (call,) = fake_calls()
    assert call["model"] == "haiku" and call["max_turns"] == "7"
    assert call["written"] == [".knowledge/alpha_api/alpha_api.md", ".knowledge/alpha_api/.pending-entry.md"]
    assert call["prompt_len"] == len(prompt) and open(call["prompt_file"]).read() == prompt
    # the written note passes the vault check
    chk = subprocess.run([sys.executable, str(FAKE_CLAUDE.parents[2] / "utils/vault.py"), "check"],
                         capture_output=True, text=True, env={**__import__("os").environ})
    assert chk.returncode == 0, chk.stdout + chk.stderr


def test_fake_claude_stream_json_stdin_and_knobs(mirror, monkeypatch):
    run = lambda *a, **k: subprocess.run([str(FAKE_CLAUDE), *a], capture_output=True, text=True,
                                         cwd=mirror.root, **k)
    r = run("-p", "--output-format", "stream-json", "--verbose", input="Write ONLY .knowledge/x/x.md")
    events = [json.loads(line) for line in r.stdout.splitlines()]
    assert events[0]["type"] == "system" and events[0]["subtype"] == "init"
    assert any(b.get("type") == "tool_use" for e in events if e["type"] == "assistant" for b in e["message"]["content"])
    assert events[-1]["type"] == "result" and events[-1]["usage"]["input_tokens"] > 0
    assert (mirror.root / ".knowledge/x/x.md").exists()

    monkeypatch.setenv("FAKE_CLAUDE_REPLY", "the answer")
    assert run("-p", "q?").stdout.strip() == "the answer"
    monkeypatch.setenv("FAKE_CLAUDE_EXIT", "3")
    r = run("-p", "q?")
    assert r.returncode == 3
    assert fake_call_count() == 3


def test_beta_web_fetch_on_default_branch(mirror):
    clone = mirror.clone_path("beta_web")
    for br in ("production", "main", "dev"):
        assert "fetch('/v1/orders'" in git(clone, "show", f"origin/{br}:src/client.js")
        assert "app.get('/health'" in git(clone, "show", f"origin/{br}:server.js")
