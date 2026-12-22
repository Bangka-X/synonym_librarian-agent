#!/usr/bin/env python3
"""Check `repo/path:line` citations against the mirror in $ROOT/.repositories.

Forms: `repo/path:12`, `repo/path:12-20`, `repo@branch/path:12`.
Each is resolved through git (HEAD, or origin/<branch>): the path must exist
and the line (and range end) must be <= the file's line count. `.knowledge/`
paths are ignored. Reusable: `parse(text) -> list[Citation]`, `check(...)`.

CLI: citecheck.py [FILE|-] [--text T] [--root DIR] [--min 0.95] [--json]
Exit 1 when the valid ratio is below --min. Stdlib only.
"""
import argparse
import json
import os
import re
import subprocess
import sys
from dataclasses import dataclass, asdict
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import ledger  # noqa: E402  (root resolution, I-13)

# repo[@branch]/path/with.ext:line[-line]. The path's last segment must carry an
# extension so prose like "ratio 3/4:5" or "host:8080" is not mistaken for a cite.
_CITE = re.compile(
    r"(?<![\w@./:\-])"
    r"(?P<repo>[A-Za-z0-9][\w.\-]*)"
    r"(?:@(?P<branch>[\w.\-]+))?"
    r"/(?P<path>(?:[\w.\-@+]+/)*[\w.\-@+]*\.[A-Za-z0-9_]+)"
    r":(?P<line>\d+)(?:-(?P<end>\d+))?(?!\d)")


@dataclass(frozen=True)
class Citation:
    repo: str
    path: str
    line: int
    end: int | None = None
    branch: str | None = None

    @property
    def text(self):
        b = f"@{self.branch}" if self.branch else ""
        r = f"-{self.end}" if self.end else ""
        return f"{self.repo}{b}/{self.path}:{self.line}{r}"


def parse(text):
    """Citations in `text`, in order, de-duplicated. `.knowledge/` is skipped."""
    seen, out = set(), []
    for m in _CITE.finditer(text or ""):
        repo, path = m["repo"], m["path"]
        if repo.startswith(".") or ".knowledge" in path.split("/"):
            continue
        c = Citation(repo, path, int(m["line"]),
                     int(m["end"]) if m["end"] else None, m["branch"])
        if c not in seen:
            seen.add(c)
            out.append(c)
    return out


class Checker:
    """Resolves citations against a mirror; caches file line counts."""

    def __init__(self, root_dir=None):
        self.repos = Path(root_dir or ledger.root()) / ".repositories"
        self._lines = {}

    def _line_count(self, repo, ref, path):
        key = (repo, ref, path)
        if key not in self._lines:
            n = None
            try:
                p = subprocess.run(
                    ["git", "-C", str(self.repos / repo), "cat-file", "blob", f"{ref}:{path}"],
                    capture_output=True, timeout=30)
                if p.returncode == 0:
                    n = p.stdout.count(b"\n") + (0 if p.stdout.endswith(b"\n") or not p.stdout else 1)
            except (OSError, subprocess.SubprocessError):
                pass
            self._lines[key] = n
        return self._lines[key]

    def resolve(self, c):
        """(valid, reason). A branch name may contain '/', so on a miss we also
        try moving leading path segments into the branch (repo@feat/x/f.py:3)."""
        if not (self.repos / c.repo).is_dir():
            return False, "unknown repo"
        if c.branch is None:
            candidates = [("HEAD", c.path)]
        else:
            segs = c.path.split("/")
            candidates = [(f"origin/{'/'.join([c.branch] + segs[:i])}", "/".join(segs[i:]))
                          for i in range(len(segs))]
        n = None
        for ref, path in candidates:
            n = self._line_count(c.repo, ref, path)
            if n is not None:
                break
        if n is None:
            return False, "path not found" if c.branch is None else "path or branch not found"
        top = max(c.line, c.end or 0)
        if c.line < 1 or (c.end and c.end < c.line):
            return False, "bad line range"
        if top > n:
            return False, f"line {top} beyond end of file ({n} lines)"
        return True, "ok"


def check(text, root_dir=None):
    """{'valid','invalid','total','ratio','results':[{citation,valid,reason}]}.
    ratio is None when the text has no citations."""
    ck = Checker(root_dir)
    results = []
    for c in parse(text):
        ok, why = ck.resolve(c)
        results.append({"citation": c.text, "valid": ok, "reason": why})
    valid = sum(r["valid"] for r in results)
    total = len(results)
    return {"valid": valid, "invalid": total - valid, "total": total,
            "ratio": (valid / total) if total else None, "results": results}


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("file", nargs="?", help="file to scan, or - for stdin")
    ap.add_argument("--text")
    ap.add_argument("--root")
    ap.add_argument("--min", type=float, dest="min_ratio")
    ap.add_argument("--json", action="store_true")
    a = ap.parse_args(argv)
    if a.text is not None:
        text = a.text
    elif a.file and a.file != "-":
        text = Path(a.file).read_text(encoding="utf-8", errors="replace")
    else:
        text = sys.stdin.read()
    rep = check(text, a.root)
    if a.json:
        print(json.dumps(rep, indent=2))
    else:
        for r in rep["results"]:
            print(f"{'ok  ' if r['valid'] else 'FAIL'} {r['citation']}"
                  + ("" if r["valid"] else f"  ({r['reason']})"))
        ratio = "n/a" if rep["ratio"] is None else f"{rep['ratio']:.3f}"
        print(f"valid={rep['valid']} invalid={rep['invalid']} ratio={ratio}")
    if a.min_ratio is not None and rep["ratio"] is not None and rep["ratio"] < a.min_ratio:
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
