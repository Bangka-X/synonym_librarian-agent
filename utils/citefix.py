#!/usr/bin/env python3
"""Citation re-anchoring (SLA-16).

    reanchor(note_text, repo, old, new) -> (new_text, stale)

Shifts every `repo[@branch]/path:line[-end]` citation whose repo is `repo` across the
git range old..new in $ROOT/.repositories/<repo>. Read-only: only `git diff`,
`git rev-parse` and `git cat-file` run, never checkout or write.

Per cited file (diff with --find-renames -U0):
  - not in the diff and present at old: unchanged.
  - line before a hunk: unchanged; after a hunk: shifted by the cumulative (new - old) count.
  - line inside a deleted/edited old range (b > 0, a <= line <= a+b-1): stale "edited".
  - renamed (R): path rewritten, then the line is shifted by the renamed file's hunks.
  - deleted: stale "deleted". Absent at old (and not renamed from there): stale "missing".
Stale citations are kept exactly as written; `stale` lists them with the citation as written.

CLI: citefix.py reanchor --repo R --old A --new B [--write] FILE
     prints {"text": ..., "stale": [...]} as JSON; exits 2 on an unresolvable range.
"""
import argparse
import json
import re
import subprocess
import sys
from dataclasses import dataclass, field
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import citecheck  # noqa: E402  (citation regex, shared with citecheck)
import ledger  # noqa: E402  (root resolution, I-13)

_HUNK = re.compile(r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@")


class RangeError(RuntimeError):
    """The repo, or the old/new refs, cannot be resolved. Never swallowed."""


@dataclass
class _FileChange:
    status: str = "M"  # M, R, D, A
    old_path: str | None = None
    new_path: str | None = None
    hunks: list = field(default_factory=list)  # (a, b, c, d) with -U0


def _git(repo_dir: Path, *args: str) -> str:
    try:
        p = subprocess.run(["git", "-C", str(repo_dir), "-c", "core.quotepath=false", *args],
                           capture_output=True, text=True, timeout=120)
    except (OSError, subprocess.SubprocessError) as exc:
        raise RangeError(f"git {' '.join(args)} failed: {exc}") from exc
    if p.returncode != 0:
        raise RangeError(f"git {' '.join(args)} failed: {p.stderr.strip()}")
    return p.stdout


def _repo_dir(repo: str) -> Path:
    d = Path(ledger.root()) / ".repositories" / repo
    if not d.is_dir():
        raise RangeError(f"repo not in mirror: {d}")
    return d


def _parse_diff(diff: str) -> dict[str, _FileChange]:
    """Map old path -> change for every file that exists at old and changed.

    Header lines (---/+++) are only read before a file's first hunk: a removed line whose
    text starts with '-- ' shows up as '--- ' inside a hunk.
    """
    by_old: dict[str, _FileChange] = {}
    cur: _FileChange | None = None
    in_hunks = False
    for line in diff.splitlines():
        if line.startswith("diff --git "):
            cur, in_hunks = _FileChange(), False
            continue
        if cur is None:
            continue
        m = _HUNK.match(line)
        if m:
            in_hunks = True
            b = int(m.group(2)) if m.group(2) is not None else 1
            d = int(m.group(4)) if m.group(4) is not None else 1
            cur.hunks.append((int(m.group(1)), b, int(m.group(3)), d))
            continue
        if in_hunks:
            continue
        if line.startswith("rename from "):
            cur.status, cur.old_path = "R", line[len("rename from "):]
        elif line.startswith("rename to "):
            cur.new_path = line[len("rename to "):]
        elif line.startswith("deleted file mode"):
            cur.status = "D"
        elif line.startswith("new file mode"):
            cur.status = "A"
        elif line.startswith("--- a/"):
            cur.old_path = cur.old_path or line[len("--- a/"):]
        elif line.startswith("+++ b/"):
            cur.new_path = cur.new_path or line[len("+++ b/"):]
        else:
            continue
        if cur.old_path:
            by_old[cur.old_path] = cur
    return by_old


def _map_line(hunks, line: int):
    """New line number, or None when the line lies in an edited/deleted old range."""
    offset = 0
    for a, b, _c, d in hunks:
        if b:
            end = a + b - 1
            if a <= line <= end:
                return None
        else:
            end = a  # pure insertion after old line a
        if line > end:
            offset += d - b
    return line + offset


def _resolve(repo_dir: Path, old: str, new: str) -> dict[str, _FileChange]:
    for ref in (old, new):
        try:
            _git(repo_dir, "rev-parse", "--verify", "--quiet", f"{ref}^{{commit}}")
        except RangeError as exc:
            raise RangeError(f"unresolvable ref {ref!r} in {repo_dir}") from exc
    return _parse_diff(_git(repo_dir, "diff", "--find-renames", "-U0", "--no-color", old, new))


def _exists_at(repo_dir: Path, ref: str, path: str) -> bool:
    try:
        _git(repo_dir, "cat-file", "-e", f"{ref}:{path}")
        return True
    except RangeError:
        return False


def _stale(citation: str, c: re.Match, reason: str) -> dict:
    return {"citation": citation, "repo": c["repo"], "path": c["path"],
            "line": int(c["line"]), "reason": reason}


def _rewrite(match, path: str, start: int, end: int | None) -> str:
    branch = f"@{match['branch']}" if match["branch"] else ""
    tail = f"-{end}" if end is not None else ""
    return f"{match['repo']}{branch}/{path}:{start}{tail}"


def reanchor(note_text: str, repo: str, old: str, new: str):
    """Return (new_text, stale) for citations to `repo` across old..new.

    Raises RangeError when the repo or either ref cannot be resolved.
    """
    repo_dir = _repo_dir(repo)
    changes = _resolve(repo_dir, old, new)
    stale: list[dict] = []
    seen_stale: set[str] = set()

    def flag(text: str, entry: dict) -> None:
        if text not in seen_stale:
            seen_stale.add(text)
            stale.append(entry)

    def repl(m) -> str:
        if m["repo"] != repo or m["repo"].startswith(".") or ".knowledge" in m["path"].split("/"):
            return m.group(0)
        written = m.group(0)
        path, start = m["path"], int(m["line"])
        end = int(m["end"]) if m["end"] else None
        change = changes.get(path)
        if change is None:
            if _exists_at(repo_dir, old, path):
                return written
            flag(written, _stale(written, m, "missing"))
            return written
        if change.status == "D":
            flag(written, _stale(written, m, "deleted"))
            return written
        new_start = _map_line(change.hunks, start)
        new_end = _map_line(change.hunks, end) if end is not None else None
        if new_start is None or (end is not None and new_end is None):
            flag(written, _stale(written, m, "edited"))
            return written
        new_path = change.new_path or path
        if new_path == path and new_start == start and new_end == end:
            return written
        return _rewrite(m, new_path, new_start, new_end)

    text = citecheck._CITE.sub(repl, note_text or "")
    return text, stale


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    r = sub.add_parser("reanchor", help="re-anchor citations across old..new")
    r.add_argument("--repo", required=True)
    r.add_argument("--old", required=True)
    r.add_argument("--new", required=True)
    r.add_argument("--write", action="store_true", help="rewrite FILE in place")
    r.add_argument("file")
    a = ap.parse_args(argv)

    path = Path(a.file)
    try:
        original = path.read_text(encoding="utf-8")
        text, stale = reanchor(original, a.repo, a.old, a.new)
    except (RangeError, OSError) as exc:
        print(f"citefix: {exc}", file=sys.stderr)
        return 2
    if a.write and text != original:
        path.write_text(text, encoding="utf-8")
    print(json.dumps({"text": text, "stale": stale}, indent=2, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
