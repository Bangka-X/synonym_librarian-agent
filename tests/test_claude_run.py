import json
import os
import signal
import stat
import sys
import time
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "utils"))
import claude_run  # noqa: E402
import ledger  # noqa: E402

FAKE = '''#!/usr/bin/env python3
import json, os, subprocess, sys, time
argv = sys.argv[1:]
mode = os.environ.get("T_MODE", "echo")
if mode == "sleep":
    child = subprocess.Popen(["sleep", "300"])
    open(os.environ["T_PIDFILE"], "w").write(str(child.pid))
    time.sleep(300)
if mode == "fail":
    sys.stderr.write("boom\\n"); sys.exit(3)
usage = {"input_tokens": 7, "output_tokens": 5, "cache_read_input_tokens": 11}
res = {"type": "result", "subtype": "success", "is_error": False, "num_turns": 2,
       "result": json.dumps({"argv": argv, "api_key": os.environ.get("ANTHROPIC_API_KEY")}),
       "usage": usage, "total_cost_usd": 0.01}
if mode == "nousage":
    res.pop("usage"); res.pop("total_cost_usd"); res.pop("num_turns")
if "stream-json" in argv:
    print(json.dumps({"type": "system", "subtype": "init"}))
    print(json.dumps({"type": "assistant", "message": {"content": [{"type": "tool_use", "name": "Read"}]}}))
print(json.dumps(res))
'''


@pytest.fixture
def env(tmp_path, monkeypatch):
    fake = tmp_path / "fake_claude.py"
    fake.write_text(FAKE)
    fake.chmod(fake.stat().st_mode | stat.S_IXUSR)
    monkeypatch.setenv("LIBRARIAN_ROOT", str(tmp_path))
    monkeypatch.setenv("LIBRARIAN_CLAUDE_BIN", str(fake))
    monkeypatch.setenv("ANTHROPIC_API_KEY", "secret")
    monkeypatch.setenv("T_PIDFILE", str(tmp_path / "pid"))
    monkeypatch.delenv("T_MODE", raising=False)
    return tmp_path


def lines(root):
    return [json.loads(l) for l in (root / ".logs" / "ledger.jsonl").read_text().splitlines()]


def test_ledger_line_has_every_field_and_env_is_clean(env):
    r = claude_run.run("map_full", "hi", model="sonnet", allowed_tools="Read,Grep",
                       repo="demo", branch="dev", max_turns=3)
    assert r.ok and r.returncode == 0 and r.num_turns == 2
    out = json.loads(r.text)
    assert out["api_key"] is None  # ANTHROPIC_API_KEY unset for the child
    assert out["argv"][:4] == ["-p", "hi", "--model", "sonnet"]
    assert ["--effort", "low"] == out["argv"][4:6]
    assert ["--max-turns", "3"] == out["argv"][out["argv"].index("--max-turns"):][:2]
    (row,) = lines(env)
    assert list(row) == list(ledger.FIELDS)
    assert row["kind"] == "map_full" and row["repo"] == "demo" and row["branch"] == "dev"
    assert (row["input_tokens"], row["output_tokens"], row["cache_read_tokens"]) == (7, 5, 11)
    assert row["cost_usd"] == 0.01 and row["num_turns"] == 2 and row["ok"] is True
    assert row["duration_s"] >= 0 and row["ts"]


def test_missing_usage_is_null(env, monkeypatch):
    monkeypatch.setenv("T_MODE", "nousage")
    claude_run.run("ask", "q", model="haiku", allowed_tools="Read")
    (row,) = lines(env)
    for k in ("num_turns", "input_tokens", "output_tokens", "cache_read_tokens", "cost_usd"):
        assert row[k] is None


def test_opus_is_downgraded_and_haiku_has_no_effort(env):
    r = claude_run.run("ask", "q", model="claude-OPUS-4", allowed_tools="Read")
    argv = json.loads(r.text)["argv"]
    assert argv[argv.index("--model") + 1] == "sonnet" and "--effort" in argv
    assert lines(env)[-1]["model"] == "sonnet"
    r = claude_run.run("ask", "q", model="haiku", allowed_tools="Read")
    assert "--effort" not in json.loads(r.text)["argv"]


def test_nonzero_exit_is_not_ok(env, monkeypatch):
    monkeypatch.setenv("T_MODE", "fail")
    r = claude_run.run("ask", "q", model="haiku", allowed_tools="Read")
    assert not r.ok and r.returncode == 3 and "boom" in r.stderr_tail
    assert lines(env)[-1]["ok"] is False


def test_timeout_kills_process_group(env, monkeypatch):
    monkeypatch.setenv("T_MODE", "sleep")
    t0 = time.monotonic()
    r = claude_run.run("ask", "q", model="haiku", allowed_tools="Read", timeout=1.5)
    assert time.monotonic() - t0 < 20
    assert not r.ok and r.returncode == -signal.SIGKILL
    assert lines(env)[-1]["ok"] is False
    pid = int((env / "pid").read_text())
    for _ in range(50):  # grandchild must be gone (killed with the group)
        try:
            os.kill(pid, 0)
            stat_txt = Path(f"/proc/{pid}/stat").read_text().split()[2]
            if stat_txt == "Z":
                break
        except (ProcessLookupError, FileNotFoundError):
            break
        time.sleep(0.1)
    else:
        pytest.fail("grandchild survived the timeout")


def test_stream_calls_on_event_and_uses_result_event(env):
    events = []
    r = claude_run.run("ask", "q", model="haiku", allowed_tools="Read",
                       stream=True, on_event=events.append)
    assert [e["type"] for e in events] == ["system", "assistant", "result"]
    assert r.ok and json.loads(r.text)["argv"].count("stream-json") == 1
    assert "--verbose" in json.loads(r.text)["argv"] and r.num_turns == 2
    assert lines(env)[-1]["input_tokens"] == 7


def test_missing_binary_is_failure_with_ledger_line(env, monkeypatch):
    monkeypatch.setenv("LIBRARIAN_CLAUDE_BIN", str(env / "nope"))
    r = claude_run.run("ask", "q", model="haiku", allowed_tools="Read")
    assert not r.ok and r.returncode is None and len(lines(env)) == 1


def test_shell_form_prints_text_and_exit_code(env, monkeypatch, capsys):
    rc = claude_run.main(["--kind", "ask", "--model", "haiku", "--tools", "Read", "--", "hello world"])
    assert rc == 0 and "hello world" in capsys.readouterr().out
    monkeypatch.setenv("T_MODE", "fail")
    assert claude_run.main(["--kind", "ask", "--model", "haiku", "--tools", "Read", "--", "x"]) == 3


def test_ledger_summary_and_count(env, capsys):
    claude_run.run("ask", "q", model="haiku", allowed_tools="Read")
    claude_run.run("map_full", "q", model="haiku", allowed_tools="Read")
    assert ledger.count(kind="ask") == 1 and ledger.count() == 2
    assert ledger.read(since="2999-01-01T00:00:00+00:00") == []
    assert ledger.main(["summary"]) == 0
    assert "map_full" in capsys.readouterr().out
