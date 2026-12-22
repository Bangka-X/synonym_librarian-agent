#!/usr/bin/env python3
"""Fake `claude` CLI for tests (stdlib only). No network, no model.

Parses the subset of flags the librarian uses (-p/--print, positional or stdin prompt,
--output-format text|json|stream-json, --max-turns, --model, --allowedTools/--allowed-tools,
--effort, --verbose; unknown flags are ignored), writes minimal valid vault content to the
file(s) the prompt asks for, and answers in the requested output format.

Env knobs:
  FAKE_CLAUDE_LOG    append one JSON line per call to this file (full prompt saved to
                     <log>.prompts/<n>.txt; the line carries prompt_file + prompt_head)
  FAKE_CLAUDE_SLEEP  seconds to sleep before answering (float)
  FAKE_CLAUDE_EXIT   exit code; nonzero => print an error on stderr, write nothing
  FAKE_CLAUDE_REPLY  text used as the answer ("result"); default is a short canned answer
Files are written relative to $LIBRARIAN_ROOT (else the cwd), like claude run from the root.
"""
import hashlib
import json
import os
import re
import sys
import time

FLAGS_WITH_VALUE = {"--output-format", "--max-turns", "--model", "--allowedTools", "--allowed-tools",
                    "--effort", "--append-system-prompt", "--system-prompt", "--permission-mode",
                    "--mcp-config", "--add-dir", "--session-id", "--resume", "--input-format",
                    "--disallowedTools", "--disallowed-tools", "--max-budget-usd", "--settings"}
SESSION_ID = "00000000-0000-4000-8000-000000000001"


def parse(argv):
    o = {"print": False, "format": "text", "max_turns": None, "model": None, "tools": None,
         "effort": None, "verbose": False, "prompt": None}
    pos = []
    i = 0
    while i < len(argv):
        a = argv[i]
        name, eq, val = a.partition("=")
        if a in ("-p", "--print"):
            o["print"] = True
            if i + 1 < len(argv) and not argv[i + 1].startswith("-"):  # `-p "prompt"`
                o["prompt"] = argv[i + 1]
                i += 1
        elif name in FLAGS_WITH_VALUE:
            if not eq:
                i += 1
                val = argv[i] if i < len(argv) else ""
            key = {"--output-format": "format", "--max-turns": "max_turns", "--model": "model",
                   "--allowedTools": "tools", "--allowed-tools": "tools", "--effort": "effort"}.get(name)
            if key:
                o[key] = val
        elif a == "--verbose":
            o["verbose"] = True
        elif a.startswith("-"):
            pass  # unknown flag: ignore
        else:
            pos.append(a)
        i += 1
    if o["prompt"] is None and pos:
        o["prompt"] = pos[0]
    if o["prompt"] is None:
        o["prompt"] = sys.stdin.read() if not sys.stdin.isatty() else ""
    return o


def target_files(prompt):
    """.knowledge/... paths named in 'Write ...' sentences; placeholders (<x>) are skipped."""
    out = []
    for m in re.finditer(r"\bWrite\b", prompt):
        window = prompt[m.end(): m.end() + 240].split("\n", 1)[0]
        for p in re.findall(r"(?:\.\./)?(?:\.knowledge|\.logs)/[^\s'\"),;:`]+", window):
            p = p.rstrip(".")
            if "<" in p or "*" in p or not re.search(r"\.\w+$", p):
                continue
            if p not in out:
                out.append(p)
    return out


def grab(pattern, text, default=""):
    m = re.search(pattern, text, re.M)
    return m.group(1).strip() if m else default


def citation(prompt, repo):
    m = re.search(r"\b([\w.-]+(?:@[\w./-]+)?/[\w./-]+\.\w+:\d+)", prompt)
    return m.group(1) if m else f"{repo or 'repo'}/README.md:1"


def content_for(path, prompt):
    base = os.path.basename(path)
    stem = base[:-3] if base.endswith(".md") else base
    parts = path.split("/")
    repo = grab(r"^repo: (\S+)", prompt) or (parts[1] if len(parts) > 2 and parts[0] == ".knowledge" else stem)
    proj = grab(r"^project: (\S+)", prompt, repo.split("_")[0])
    sha = grab(r"^commit: (\S+)", prompt, "0000000")
    date = grab(r"^indexed: (\S+)", prompt, "2023-11-14")
    cite = citation(prompt, repo)
    if base == ".pending-entry.md":
        head = grab(r"^(## \d{4}-\d{2}-\d{2} .*)$", prompt, f"## {date} — {sha}")
        return f"{head}\n- Fake change summary ({cite}).\n"
    if base == "connections.md":
        return ("---\ntype: connections\ntags: [type/connections]\nsummary: fake connections\n---\n\n"
                f"# Connections\n\n## Roster\n\n## Cross-project edges\n\nNone ({cite}).\n")
    if base.endswith(".overview.md"):
        return (f"---\ntype: project-overview\nproject: {stem[:-9]}\nsummary: fake overview\n---\n\n"
                f"# {stem[:-9]} overview\n\n## Repos and roles\n\n## End-to-end flow\n\nNo edges ({cite}).\n")
    if "@" in stem or "/branches/" in path:  # branch note: first line must be SUMMARY:
        return ("SUMMARY: Fake branch summary.\n\n## What this branch is\n\nFake.\n\n"
                f"## Differences from base\n\n- Differs ({cite}).\n\n## Entry points and key components\n\n"
                "## APIs and contracts\n\n## Gotchas\n")
    return (f"---\nrepo: {repo}\nproject: {proj}\ncommit: {sha}\nindexed: {date}\n"
            f"summary: Fake map of {repo}\n---\n\n# {repo}\n\n## Purpose\n\nFake purpose ({cite}).\n\n"
            f"## Stack\n\nPython.\n\n## Entry points\n\n- {cite}\n\n## Key components\n\n- thing ({cite})\n\n"
            "## APIs and contracts\n\nNone.\n\n## Where docs live\n\nREADME.md\n\n## Gotchas\n\nNone.\n")


def log_call(o, prompt, written, usage, rc):
    path = os.environ.get("FAKE_CLAUDE_LOG")
    if not path:
        return
    try:
        with open(path) as f:
            n = sum(1 for _ in f) + 1
    except FileNotFoundError:
        n = 1
    pdir = path + ".prompts"
    os.makedirs(pdir, exist_ok=True)
    pfile = os.path.join(pdir, f"{n}.txt")
    with open(pfile, "w") as f:
        f.write(prompt)
    rec = {"n": n, "argv": sys.argv[1:], "model": o["model"], "max_turns": o["max_turns"],
           "effort": o["effort"], "tools": o["tools"], "output_format": o["format"],
           "prompt_len": len(prompt), "prompt_sha": hashlib.sha256(prompt.encode()).hexdigest(),
           "prompt_head": prompt[:500], "prompt_file": pfile, "written": written,
           "usage": usage, "exit": rc, "cwd": os.getcwd()}
    with open(path, "a") as f:
        f.write(json.dumps(rec) + "\n")


def emit(o, result, usage, turns, cost, written):
    fmt = o["format"]
    if fmt == "json":
        print(json.dumps({"type": "result", "subtype": "success", "is_error": False, "duration_ms": 1,
                          "duration_api_ms": 1, "num_turns": turns, "result": result,
                          "session_id": SESSION_ID, "total_cost_usd": cost, "usage": usage}))
    elif fmt == "stream-json":
        ev = [{"type": "system", "subtype": "init", "session_id": SESSION_ID, "model": o["model"] or "fake",
               "tools": (o["tools"] or "").split(",") if o["tools"] else []}]
        for i, p in enumerate(written):
            ev.append({"type": "assistant", "message": {"role": "assistant", "content": [
                {"type": "tool_use", "id": f"toolu_{i}", "name": "Write", "input": {"file_path": p}}]}})
            ev.append({"type": "user", "message": {"role": "user", "content": [
                {"type": "tool_result", "tool_use_id": f"toolu_{i}", "content": "ok"}]}})
        ev.append({"type": "assistant", "message": {"role": "assistant",
                                                    "content": [{"type": "text", "text": result}]}})
        ev.append({"type": "result", "subtype": "success", "is_error": False, "duration_ms": 1,
                   "num_turns": turns, "result": result, "session_id": SESSION_ID,
                   "total_cost_usd": cost, "usage": usage})
        for e in ev:
            print(json.dumps(e))
    else:
        print(result)


def main():
    o = parse(sys.argv[1:])
    prompt = o["prompt"] or ""
    delay = float(os.environ.get("FAKE_CLAUDE_SLEEP") or 0)
    if delay:
        time.sleep(delay)
    rc = int(os.environ.get("FAKE_CLAUDE_EXIT") or 0)
    if rc:
        log_call(o, prompt, [], None, rc)
        print("fake claude: forced failure", file=sys.stderr)
        sys.exit(rc)
    root = os.environ.get("LIBRARIAN_ROOT") or os.getcwd()
    written = []
    for rel in target_files(prompt):
        dest = os.path.join(root, rel)
        os.makedirs(os.path.dirname(dest), exist_ok=True)
        with open(dest, "w") as f:
            f.write(content_for(rel, prompt))
        written.append(rel)
    turns = 1 + len(written)
    usage = {"input_tokens": max(1, len(prompt) // 4), "output_tokens": 50 * max(1, len(written)),
             "cache_read_input_tokens": 0}
    result = os.environ.get("FAKE_CLAUDE_REPLY") or (
        "Wrote " + ", ".join(written) + "." if written else "Fake answer (see README.md:1).")
    emit(o, result, usage, turns, 0.0001 * turns, written)
    log_call(o, prompt, written, usage, 0)


if __name__ == "__main__":
    main()
