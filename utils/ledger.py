#!/usr/bin/env python3
"""Claude call ledger (I-10): one JSON line per call in $ROOT/.logs/ledger.jsonl.

Library: append(record), read(since=None), summarize(records), count(...).
CLI:     ledger.py summary [--since ISO]
         ledger.py count [--kind K] [--since ISO]
Stdlib only. Missing usage fields are stored as null, never guessed.
"""
import argparse
import json
import os
import sys
from datetime import datetime, timezone
from pathlib import Path

FIELDS = ("ts", "kind", "repo", "branch", "model", "duration_s", "num_turns",
          "input_tokens", "output_tokens", "cache_read_tokens", "cost_usd", "ok")
KINDS = ("map_full", "map_patch", "decisions", "branch_full", "branch_delta",
         "branch_feature", "overview", "connections", "workspace", "ask")


def root():
    """I-13: LIBRARIAN_ROOT, else the repo dir (parent of utils/). Read per call."""
    env = os.environ.get("LIBRARIAN_ROOT")
    return Path(env) if env else Path(__file__).resolve().parent.parent


def ledger_path(root_dir=None):
    return Path(root_dir or root()) / ".logs" / "ledger.jsonl"


def now_iso():
    return datetime.now().astimezone().isoformat(timespec="seconds")


def append(record, root_dir=None):
    """Write one ledger line containing exactly the I-10 fields (absent -> null)."""
    row = {f: record.get(f) for f in FIELDS}
    if row["ts"] is None:
        row["ts"] = now_iso()
    path = ledger_path(root_dir)
    path.parent.mkdir(parents=True, exist_ok=True)
    data = (json.dumps(row, ensure_ascii=False) + "\n").encode()
    # One O_APPEND write per line: atomic enough for concurrent digest workers.
    fd = os.open(path, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o644)
    try:
        os.write(fd, data)
    finally:
        os.close(fd)
    return row


def _parse_ts(value):
    dt = datetime.fromisoformat(value)
    return dt if dt.tzinfo else dt.astimezone()  # naive input = local time


def read(since=None, root_dir=None, kind=None):
    """All ledger records (optionally at/after `since` ISO string or datetime)."""
    path = ledger_path(root_dir)
    if not path.exists():
        return []
    cutoff = _parse_ts(since) if isinstance(since, str) else since
    out = []
    for line in path.read_text(encoding="utf-8").splitlines():
        try:
            rec = json.loads(line)
        except json.JSONDecodeError:
            continue  # tolerate a torn line
        if kind and rec.get("kind") != kind:
            continue
        if cutoff is not None:
            try:
                if _parse_ts(rec["ts"]) < cutoff:
                    continue
            except (KeyError, TypeError, ValueError):
                continue
        out.append(rec)
    return out


def _sum(records, key):
    vals = [r[key] for r in records if isinstance(r.get(key), (int, float))]
    return sum(vals) if vals else 0


def summarize(records):
    """{kind: {calls, ok, turns, input_tokens, output_tokens, cache_read_tokens,
    cost_usd, duration_s}} plus a 'total' row."""
    by = {}
    for r in records:
        by.setdefault(r.get("kind") or "?", []).append(r)
    by_all = dict(by)
    by_all["total"] = list(records)
    out = {}
    for k, rs in by_all.items():
        out[k] = {"calls": len(rs), "ok": sum(1 for r in rs if r.get("ok")),
                  "turns": _sum(rs, "num_turns"),
                  "input_tokens": _sum(rs, "input_tokens"),
                  "output_tokens": _sum(rs, "output_tokens"),
                  "cache_read_tokens": _sum(rs, "cache_read_tokens"),
                  "cost_usd": round(_sum(rs, "cost_usd"), 6),
                  "duration_s": round(_sum(rs, "duration_s"), 1)}
    return out


def count(kind=None, since=None, root_dir=None):
    return len(read(since=since, root_dir=root_dir, kind=kind))


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("summary")
    s.add_argument("--since")
    c = sub.add_parser("count")
    c.add_argument("--kind")
    c.add_argument("--since")
    a = ap.parse_args(argv)
    if a.cmd == "count":
        print(count(kind=a.kind, since=a.since))
        return 0
    summ = summarize(read(since=a.since))
    cols = ("calls", "ok", "turns", "input_tokens", "output_tokens",
            "cache_read_tokens", "cost_usd")
    print(f"{'kind':<16}" + "".join(f"{c:>18}" for c in cols))
    for k in [k for k in summ if k != "total"] + ["total"]:
        print(f"{k:<16}" + "".join(f"{summ[k][c]:>18}" for c in cols))
    return 0


if __name__ == "__main__":
    sys.exit(main())
