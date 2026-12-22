#!/usr/bin/env python3
"""Shared Python reader for librarian.conf (I-1). Env wins over the file; an empty env var
counts as unset (same as the shell `: "${KEY:=value}"` form).

    import conf
    conf.get("BRANCH_WATCH", "main=main|master")   # str
    conf.get_int("DIGEST_CONCURRENCY", 4)           # int, default on a bad value
    conf.flag("LIBRARIAN_NO_GRAPH")                 # True when set to a non-empty value other than 0

CLI: python3 utils/conf.py KEY [DEFAULT]   (prints the resolved value)
The root is LIBRARIAN_ROOT or the repo dir (I-13). Stdlib only.
"""
import os
import re
import sys
from pathlib import Path


def root():
    env = os.environ.get("LIBRARIAN_ROOT")
    return Path(env) if env else Path(__file__).resolve().parent.parent


def _file_value(key):
    f = root() / "librarian.conf"
    if not f.is_file():
        return None
    k = re.escape(key)
    # `: "${KEY:=value}"` (value may contain quotes-free punctuation such as | ; =) or `KEY=value`
    pats = [re.compile(r'^:\s*"\$\{%s:?=(.*)\}"\s*$' % k), re.compile(r"^%s=(.*)$" % k)]
    for line in f.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        for p in pats:
            m = p.match(line)
            if m:
                return m.group(1).strip().strip("\"'")
    return None


def get(key, default=None):
    val = os.environ.get(key)
    if val:
        return val
    val = _file_value(key)
    return val if val else default


def get_int(key, default):
    try:
        return int(get(key, str(default)))
    except (TypeError, ValueError):
        return default


def flag(key):
    return (get(key, "") or "") not in ("", "0")


if __name__ == "__main__":
    if len(sys.argv) < 2:
        print(__doc__, file=sys.stderr)
        sys.exit(2)
    v = get(sys.argv[1], sys.argv[2] if len(sys.argv) > 2 else "")
    print(v)
