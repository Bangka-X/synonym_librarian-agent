#!/usr/bin/env python3
"""Single entry point for every `claude -p` call (I-11).

    run(kind, prompt, *, model, allowed_tools, repo=None, branch=None,
        max_turns=None, stream=False, on_event=None, timeout=None) -> Result

Executes $LIBRARIAN_CLAUDE_BIN (default `claude`), applies the no-Opus policy
(opus -> sonnet) and `--effort low` for non-haiku models, unsets
ANTHROPIC_API_KEY (subscription auth), runs the child in its own process group
and SIGKILLs the whole group on timeout, and appends exactly one ledger line
(I-10). Usage numbers the CLI did not report are null, never guessed.

Shell form (exit code = claude's):
    python3 utils/claude_run.py --kind K --repo R --model M --tools T \
        [--branch B] [--max-turns N] [--timeout S] -- "<prompt>"

Env: LIBRARIAN_CLAUDE_BIN, LIBRARIAN_ROOT (I-13),
     LIBRARIAN_STREAM_TAP=<file> (stream mode only: append each raw event line;
     used by bench/run_bench.py to count tool calls).
Stdlib only.
"""
import argparse
import json
import os
import shlex
import signal
import subprocess
import sys
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import ledger  # noqa: E402

STDERR_TAIL = 1000


@dataclass
class Result:
    ok: bool
    text: str
    num_turns: int | None
    usage: dict = field(default_factory=dict)
    returncode: int | None = None
    stderr_tail: str = ""


def no_opus(model):
    """Policy: Opus is never selected."""
    return "sonnet" if "opus" in (model or "").lower() else model


def effort_args(model):
    return [] if "haiku" in model.lower() else ["--effort", "low"]


def build_cmd(prompt, model, allowed_tools, max_turns, stream):
    claude_bin = os.environ.get("LIBRARIAN_CLAUDE_BIN") or "claude"
    cmd = shlex.split(claude_bin) + ["-p", prompt, "--model", model,
                                     *effort_args(model),
                                     "--allowedTools", allowed_tools]
    if max_turns:
        cmd += ["--max-turns", str(max_turns)]
    cmd += (["--verbose", "--output-format", "stream-json"] if stream
            else ["--output-format", "json"])
    return cmd


def _usage_fields(usage, event):
    """Map the CLI's usage block to ledger fields; absent -> None."""
    usage = usage or {}
    return {"input_tokens": usage.get("input_tokens"),
            "output_tokens": usage.get("output_tokens"),
            "cache_read_tokens": usage.get("cache_read_input_tokens"),
            "cost_usd": (event or {}).get("total_cost_usd")}


def run(kind, prompt, *, model, allowed_tools, repo=None, branch=None,
        max_turns=None, stream=False, on_event=None, timeout=None):
    model = no_opus(model)
    cmd = build_cmd(prompt, model, allowed_tools, max_turns, stream)
    env = dict(os.environ)
    env.pop("ANTHROPIC_API_KEY", None)  # force subscription auth (no metered API)
    ts, t0 = ledger.now_iso(), time.monotonic()

    final, assistant_texts, raw_out = None, [], []
    stderr_tail = [""]
    timed_out = threading.Event()
    returncode = None
    tap = os.environ.get("LIBRARIAN_STREAM_TAP") if stream else None

    try:
        proc = subprocess.Popen(cmd, cwd=str(ledger.root()), env=env,
                                stdin=subprocess.DEVNULL,
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                text=True, bufsize=1, start_new_session=True)
    except OSError as exc:  # binary missing / not executable
        stderr_tail[0] = f"cannot execute {cmd[0]!r}: {exc}"
        proc = None

    if proc is not None:
        def kill_group():
            timed_out.set()
            try:
                os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
            except (ProcessLookupError, PermissionError):
                pass

        timer = threading.Timer(timeout, kill_group) if timeout else None
        if timer:
            timer.start()

        def drain_stderr():  # keep the pipe empty or --verbose can stall the child
            try:
                for line in proc.stderr:
                    stderr_tail[0] = (stderr_tail[0] + line)[-STDERR_TAIL:]
            except (ValueError, OSError):
                pass

        err_thread = threading.Thread(target=drain_stderr, daemon=True)
        err_thread.start()
        try:
            tap_fh = open(tap, "a", encoding="utf-8") if tap else None
            try:
                for line in proc.stdout:
                    if not stream:
                        raw_out.append(line)
                        continue
                    line = line.strip()
                    if not line:
                        continue
                    if tap_fh:
                        tap_fh.write(line + "\n")
                        tap_fh.flush()
                    try:
                        evt = json.loads(line)
                    except json.JSONDecodeError:
                        continue
                    if evt.get("type") == "result":
                        final = evt
                    elif evt.get("type") == "assistant":
                        for b in evt.get("message", {}).get("content", []):
                            if b.get("type") == "text" and b.get("text", "").strip():
                                assistant_texts.append(b["text"].strip())
                    if on_event:
                        on_event(evt)
            finally:
                if tap_fh:
                    tap_fh.close()
            proc.wait()
        finally:
            if timer:
                timer.cancel()
            if proc.poll() is None:  # reader died early: do not leak the group
                try:
                    os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
                except (ProcessLookupError, PermissionError):
                    pass
                proc.wait()
            err_thread.join(timeout=5)
        returncode = proc.returncode
        if not stream:
            try:
                final = json.loads("".join(raw_out))
            except json.JSONDecodeError:
                final = None
        if timed_out.is_set():
            stderr_tail[0] = (stderr_tail[0] + f"\n[claude_run: killed after {timeout}s timeout]")[-STDERR_TAIL:]

    final = final if isinstance(final, dict) else None
    if final is not None:
        text = final.get("result")
        text = text if isinstance(text, str) else ""
    else:
        text = ""
    if not text and stream:
        text = "\n\n".join(assistant_texts)
    if not text and not stream and final is None:
        text = "".join(raw_out)  # CLI ignored json mode: keep whatever it printed
    text = text.strip()

    ok = (proc is not None and returncode == 0 and not timed_out.is_set()
          and not (final or {}).get("is_error", False))
    usage = (final or {}).get("usage") or {}
    num_turns = (final or {}).get("num_turns")

    ledger.append({"ts": ts, "kind": kind, "repo": repo, "branch": branch,
                   "model": model,
                   "duration_s": round(time.monotonic() - t0, 2),
                   "num_turns": num_turns, "ok": ok,
                   **_usage_fields(usage, final)})
    return Result(ok=ok, text=text, num_turns=num_turns, usage=usage,
                  returncode=returncode, stderr_tail=stderr_tail[0])


def main(argv=None):
    ap = argparse.ArgumentParser(description="claude -p wrapper with ledger")
    ap.add_argument("--kind", required=True)
    ap.add_argument("--repo")
    ap.add_argument("--branch")
    ap.add_argument("--model", required=True)
    ap.add_argument("--tools", required=True, help="--allowedTools value")
    ap.add_argument("--max-turns", type=int)
    ap.add_argument("--timeout", type=float)
    ap.add_argument("prompt", nargs="+", help="after `--`")
    a = ap.parse_args(argv)
    res = run(a.kind, " ".join(a.prompt), model=a.model, allowed_tools=a.tools,
              repo=a.repo, branch=a.branch, max_turns=a.max_turns,
              timeout=a.timeout)
    if res.text:
        print(res.text)
    if res.stderr_tail and not res.ok:
        print(res.stderr_tail, file=sys.stderr)
    if res.returncode is None:
        return 127
    if res.returncode < 0:
        return 128 + signal.SIGKILL
    return res.returncode if res.returncode or res.ok else 1


if __name__ == "__main__":
    sys.exit(main())
