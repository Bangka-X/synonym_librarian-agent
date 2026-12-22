"""SLA-14: workspace ingestion (utils/workspace.py ingest, utils/prompts/workspace.txt)."""
import json
import os
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest

TESTS = Path(__file__).resolve().parent
REPO = TESTS.parent
UTILS = REPO / "utils"
sys.path.insert(0, str(UTILS))
sys.path.insert(0, str(TESTS))

import workspace  # noqa: E402
from conftest import fake_call_count  # noqa: E402

WS = "ws_workspace"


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


@pytest.fixture(autouse=True)
def clean_env(monkeypatch):
    for k in ("WORKSPACE_MEMORY_TYPES", "WORKSPACE_MEMORY_DIRS", "LIBRARIAN_NO_GRAPH"):
        monkeypatch.delenv(k, raising=False)


def note_text(mirror):
    return (mirror.root / ".knowledge" / WS / f"{WS}.workspace.md").read_text()


def db(mirror):
    return sqlite3.connect(str(mirror.root / ".knowledge" / ".graph" / "graph.db"))


def edges(mirror, typ):
    return sorted(db(mirror).execute(
        "SELECT src,dst,evidence,origin FROM edges WHERE type=?", (typ,)).fetchall())


def memory(name, typ, body):
    return f"---\nname: {name}\ndescription: d {name}\nmetadata:\n  type: {typ}\n---\n\n{body}\n"


def test_sla14_contracts_nodes_and_edges(mirror):
    written = workspace.ingest()
    print("written:", written)
    assert len(written) == 1 and written[0].endswith(f"{WS}/{WS}.workspace.md")
    rows = dict(db(mirror).execute("SELECT id,attrs FROM nodes WHERE type='contract'").fetchall())
    print(rows)
    assert sorted(rows) == [f"contract:{WS}/C1", f"contract:{WS}/C2"]
    c1 = json.loads(rows[f"contract:{WS}/C1"])
    assert c1["intent"] is True and c1["provider"] == "alpha_api"
    assert c1["consumers"] == ["alpha_worker", "beta_web"]
    assert (c1["kind"], c1["owner"], c1["surface"]) == ("http", "alpha team", "POST /v1/orders")
    ev = f"{WS}/todos/planned/contracts.md"
    assert [(s, d) for s, d, _, _ in edges(mirror, "provides_contract")] == [
        ("repo:alpha_api", f"contract:{WS}/C1"), ("repo:alpha_common", f"contract:{WS}/C2")]
    cons = edges(mirror, "consumes_contract")
    print(cons)
    assert [(s, d) for s, d, _, _ in cons] == [
        ("repo:alpha_api", f"contract:{WS}/C2"), ("repo:alpha_worker", f"contract:{WS}/C1"),
        ("repo:alpha_worker", f"contract:{WS}/C2"), ("repo:beta_web", f"contract:{WS}/C1")]
    assert all(e.startswith(ev + ":") and o == "declared" for _, _, e, o in cons)
    note = note_text(mirror)
    assert "| `C1` | alpha_api | alpha_worker, beta_web |" in note


def test_sla14_plan_intent_and_mentions(mirror):
    workspace.ingest()
    attrs = json.loads(db(mirror).execute(
        "SELECT attrs FROM nodes WHERE id=?", (f"plan:{WS}/X",)).fetchone()[0])
    print(attrs)
    assert attrs["intent"] is True and attrs["title"] == "X" and attrs["status"] == "planned"
    assert attrs["path"] == "todos/planned/X/brief.md"
    assert [(s, d) for s, d, _, _ in edges(mirror, "plans")] == [(f"workspace:{WS}", f"plan:{WS}/X")]
    assert [(s, d) for s, d, _, _ in edges(mirror, "mentions")] == [
        (f"plan:{WS}/X", "repo:alpha_api"), (f"plan:{WS}/X", "repo:alpha_worker")]
    inc = edges(mirror, "includes")
    assert len(inc) == 5
    note = note_text(mirror)
    assert "**X** (`X`, status: planned): Ship order refunds" in note


def test_sla14_memories_user_excluded(mirror):
    workspace.ingest()
    note = note_text(mirror)
    nodes = [r[0] for r in db(mirror).execute("SELECT id FROM nodes WHERE type='memory'")]
    print(nodes)
    assert nodes == [f"memory:{WS}/orders-project", f"memory:{WS}/runbook"]
    assert "Orders flow alpha_api" in note and "Runbook: docs/runbook.md" in note
    assert "user-prefs" not in note and "terse" not in note
    assert not any("user" in n for n in nodes)
    assert "terse" not in " ".join(str(r) for r in db(mirror).execute("SELECT * FROM nodes"))
    assert [(s, d) for s, d, _, _ in edges(mirror, "member_of")] == [
        (f"memory:{WS}/orders-project", f"workspace:{WS}"), (f"memory:{WS}/runbook", f"workspace:{WS}")]


def test_sla14_memory_types_config_narrows(mirror, monkeypatch):
    monkeypatch.setenv("WORKSPACE_MEMORY_TYPES", "project")
    workspace.ingest()
    note = note_text(mirror)
    assert "Orders flow" in note and "Runbook: docs" not in note
    # `user` stays out even when asked for
    monkeypatch.setenv("WORKSPACE_MEMORY_TYPES", "user,project")
    mirror.advance(WS, "main", {"x.txt": "1\n"})
    workspace.ingest()
    assert "terse" not in note_text(mirror)


def test_sla14_secrets_dropped_and_body_truncated(mirror):
    long_body = "\n".join(f"line {i} " + "x" * 40 for i in range(60))
    mirror.advance(WS, "main", {"memory/project_secrets.md": memory(
        "secrets-note", "project",
        "keep this line\npassword: hunter2xyz\nexport api_key=sk-abcdef1234567890\n"
        "hash = 0123456789abcdef0123456789abcdef0123\nkeep tail"),
        "memory/project_long.md": memory("long-note", "project", long_body)})
    workspace.ingest()
    note = note_text(mirror)
    assert "keep this line" in note and "keep tail" in note
    for bad in ("hunter2xyz", "sk-abcdef", "0123456789abcdef0123"):
        assert bad not in note
    seg = note.split("### long-note (project)")[1].split("\n### ")[0]
    body = "\n".join(ln for ln in seg.splitlines() if ln.startswith("> "))
    print("long body bytes:", len(body.encode()))
    assert "line 0 " in body and "line 59" not in body
    assert len(body.encode()) < 1024 + 2 * 60


def test_sla14_extra_memory_dirs_opt_in(mirror, monkeypatch):
    mirror.advance(WS, "main", {"notes/extra.md": memory("extra-note", "project", "extra body")})
    workspace.ingest()
    assert "extra-note" not in note_text(mirror)
    monkeypatch.setenv("WORKSPACE_MEMORY_DIRS", "notes")
    mirror.advance(WS, "main", {"y.txt": "1\n"})
    workspace.ingest()
    assert "extra-note" in note_text(mirror)


def test_sla14_agent_setup(mirror):
    mirror.advance(WS, "main", {
        ".claude/agents/builder.md": "---\nname: builder\n---\nx\n",
        "skills/deploy/SKILL.md": "---\nname: deploy-skill\n---\nx\n",
        ".claude/skills/lint/SKILL.md": "# lint\n"})
    workspace.ingest()
    note = note_text(mirror)
    assert "CLAUDE.md sections: Workspace" in note
    assert "Agents: builder" in note
    assert "Skills: deploy-skill, lint" in note


def test_sla14_note_passes_check_vault(mirror):
    workspace.ingest()
    assert note_text(mirror).startswith("---\ntype: workspace\n")
    r = subprocess.run(["bash", str(UTILS / "check-vault.sh")], capture_output=True, text=True,
                       env={**os.environ, "LIBRARIAN_ROOT": str(mirror.root)})
    print(r.stdout, r.stderr)
    assert r.returncode == 0 and "0 error(s)" in r.stdout


def test_sla14_claude_call_counts(mirror):
    workspace.ingest()
    assert fake_call_count() == 1
    first = note_text(mirror)
    assert "## How this workspace fits together" in first
    assert workspace.ingest() == []
    assert fake_call_count() == 1, "unchanged re-run must not call Claude"
    sha = mirror.advance(WS, "main", {"CLAUDE.md": "# Workspace\n\n## New section\n"})
    assert workspace.ingest()
    assert fake_call_count() == 2
    again = note_text(mirror)
    assert f"commit: {sha[:7]}" in again and "New section" in again
    assert "## How this workspace fits together" in again
    r = subprocess.run(["bash", str(UTILS / "check-vault.sh")], capture_output=True, text=True,
                       env={**os.environ, "LIBRARIAN_ROOT": str(mirror.root)})
    assert r.returncode == 0, r.stdout


def test_sla14_claude_failure_still_writes_note(mirror, monkeypatch):
    monkeypatch.setenv("FAKE_CLAUDE_EXIT", "1")
    written = workspace.ingest()
    assert len(written) == 1
    note = note_text(mirror)
    assert "How this workspace fits together" not in note and "## Contracts" in note
    monkeypatch.delenv("FAKE_CLAUDE_EXIT")
    workspace.ingest()          # prose missing -> retried
    assert "How this workspace fits together" in note_text(mirror)


def test_sla14_removed_contract_disappears_and_idempotent(mirror):
    workspace.ingest()
    before = sorted(db(mirror).execute("SELECT * FROM edges").fetchall())
    workspace.ingest()
    assert sorted(db(mirror).execute("SELECT * FROM edges").fetchall()) == before
    mirror.advance(WS, "main", {"todos/planned/contracts.md": (
        "# Contracts\n\n### Contract C1: alpha_api -> alpha_worker\n- Kind: http\n")})
    workspace.ingest()
    ids = [r[0] for r in db(mirror).execute("SELECT id FROM nodes WHERE type='contract'")]
    assert ids == [f"contract:{WS}/C1"]
    assert len(edges(mirror, "consumes_contract")) == 1
    assert len(edges(mirror, "includes")) == 5


def test_sla14_cli_no_workspace_silent(tmp_path, monkeypatch):
    monkeypatch.setenv("LIBRARIAN_ROOT", str(tmp_path))
    r = subprocess.run([sys.executable, str(UTILS / "workspace.py"), "ingest"],
                       capture_output=True, text=True, env={**os.environ})
    assert r.returncode == 0 and r.stdout == "" and r.stderr == ""
