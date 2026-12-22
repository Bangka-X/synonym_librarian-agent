#!/usr/bin/env python3
"""Search index (I-8): SQLite FTS5 at <root>/.knowledge/.index/search.db. Owner: Head D (SLA-20).

Tables (all FTS5, search is bm25 plus a small note-type boost):
  notes(path,type,repo,branch,heading,body)   one row per `##` section of every vault note
  symbols(name,kind,repo,branch,path,line)    trigram on `name`; from .knowledge/.facts/*.json
  paths(repo,branch,path)                     trigram on `path` (substring file search)
Plain tables: meta (per note / facts file signature + rowid span, drives incremental builds) and
repos (default branch per repo, from the map note). Columns other than the searched text are
UNINDEXED so a query never matches repo/branch labels.

    build(changed=None)   index notes and facts; `changed` (note paths) limits the work to those notes
    search(query, kind="any|note|symbol|path", repos=None, branch=None, limit=20) -> [hit]
    is_built() -> bool

Notes are "locate only": a note hit says where to read, the caller must open the note itself.
CLI: index.py build [path ...] | search <query> [--kind any|note|symbol|path] [--limit N]
Stdlib only (sqlite3 with FTS5).
"""
import argparse
import json
import os
import re
import sqlite3
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import conf  # noqa: E402

SKIP_DIRS = {"node_modules", "vendor", "dist", "build", ".venv", "__pycache__"}
# repo map > overview > branch > decisions > everything else
TYPE_BOOST = {"repo-map": 1.3, "project-overview": 1.2, "overview": 1.2, "decisions": 1.0}
BRANCH_BOOST = 1.1
DEFAULT_BOOST = 1.05  # tie-break toward the default branch's symbols and paths
FENCE = re.compile(r"^\s*(```|~~~)")
FM = re.compile(r"\A---\n(.*?)\n---[ \t]*\n?", re.S)

LAST_STATS: dict = {}  # work done by the last build(): notes / facts indexed and removed


def _root() -> Path:
    return conf.root()


def _db_path() -> Path:
    return _root() / ".knowledge" / ".index" / "search.db"


def _skipped(path: str) -> bool:
    parts = path.split("/")
    return any(p in SKIP_DIRS for p in parts) or ".min." in parts[-1]


# --- schema -------------------------------------------------------------------

SCHEMA = """
CREATE VIRTUAL TABLE IF NOT EXISTS notes USING fts5(
  path UNINDEXED, type UNINDEXED, repo UNINDEXED, branch UNINDEXED, heading, body);
CREATE VIRTUAL TABLE IF NOT EXISTS symbols USING fts5(
  name, kind UNINDEXED, repo UNINDEXED, branch UNINDEXED, path UNINDEXED, line UNINDEXED,
  tokenize='trigram');
CREATE VIRTUAL TABLE IF NOT EXISTS paths USING fts5(
  repo UNINDEXED, branch UNINDEXED, path, tokenize='trigram');
CREATE TABLE IF NOT EXISTS meta(tbl TEXT, key TEXT, sig TEXT, lo INTEGER, hi INTEGER,
  PRIMARY KEY(tbl, key));
CREATE TABLE IF NOT EXISTS repos(repo TEXT PRIMARY KEY, default_branch TEXT);
"""


def _connect_rw() -> sqlite3.Connection:
    p = _db_path()
    p.parent.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(p, timeout=30)
    db.execute("PRAGMA journal_mode=WAL")
    db.executescript(SCHEMA)
    return db


def _connect_ro() -> sqlite3.Connection | None:
    """Read-only handle; None if the db does not exist (search must never create it)."""
    p = _db_path()
    if not p.is_file() or p.stat().st_size == 0:
        return None
    try:
        return sqlite3.connect(f"file:{p}?mode=ro", uri=True, timeout=30)
    except sqlite3.Error:
        return None


# --- note parsing -------------------------------------------------------------

def _frontmatter(text: str) -> tuple[dict, str]:
    m = FM.match(text)
    if not m:
        return {}, text
    fm = {}
    for line in m.group(1).split("\n"):
        k = re.match(r"^([A-Za-z_][\w-]*):\s*(.*)$", line)
        if k:
            fm[k.group(1)] = k.group(2).strip().strip("\"'")
    return fm, text[m.end():]


def _sections(body: str, summary: str) -> list[tuple[str, str]]:
    """Split on `## ` headings (outside code fences) -> [(heading, text)]; the part before the
    first `##` is keyed by the note title (with the frontmatter summary)."""
    out, head, buf, fenced = [], "", [], False
    if summary:
        buf.append(summary)
    for line in body.split("\n"):
        if FENCE.match(line):
            fenced = not fenced
        if not fenced and line.startswith("## "):
            out.append((head, "\n".join(buf)))
            head, buf = line[3:].strip(), []
            continue
        if not fenced and not head and line.startswith("# "):
            head = line[2:].strip()
            continue
        buf.append(line)
    out.append((head, "\n".join(buf)))
    return [(h, t.strip()) for h, t in out if t.strip() or h]


def _slug_branch(slug: str) -> str:
    return slug.replace("__", "/")


def _note_meta(rel: str, fm: dict, defaults: dict) -> tuple[str, str, str]:
    """-> (type, repo, branch) for the note at `rel` (relative to .knowledge)."""
    parts = rel.split("/")
    stem = parts[-1][:-3]
    repo = fm.get("repo") or (parts[0] if len(parts) > 1 else "")
    branch = fm.get("branch") or ""
    if "@" in stem:
        r, slug = stem.split("@", 1)
        repo = fm.get("repo") or r
        branch = branch or _slug_branch(slug)
    ntype = fm.get("type") or ("branch" if "@" in stem else stem)
    if not branch and ntype in ("repo-map", "decisions", "repo"):
        branch = defaults.get(repo, "")
    return ntype, repo, branch


# --- build --------------------------------------------------------------------

def _rel_note(root: Path, p: str) -> Path | None:
    """Resolve a caller-supplied note path (absolute, root-relative or vault-relative)."""
    pp = Path(p)
    cands = [pp] if pp.is_absolute() else [root / pp, root / ".knowledge" / pp]
    k = (root / ".knowledge").resolve()
    for c in cands:
        try:
            c.resolve().relative_to(k)
        except ValueError:
            continue
        if c.is_file() or not c.exists():
            return c
    return None


def _vault_notes(k: Path) -> dict[str, Path]:
    out = {}
    if k.is_dir():
        for p in k.rglob("*.md"):
            rel = p.relative_to(k).as_posix()
            if not any(s.startswith(".") for s in rel.split("/")):
                out[rel] = p
    return out


def _read_defaults(db, notes: dict[str, Path]) -> dict:
    """Refresh the repos table from the map notes' `default-branch:`; return {repo: branch}."""
    for rel, p in notes.items():
        parts = rel.split("/")
        if len(parts) == 2 and parts[1] == parts[0] + ".md":
            try:
                with open(p, encoding="utf-8") as f:
                    fm, _ = _frontmatter(f.read(2048))
            except OSError:
                continue
            if fm.get("default-branch"):
                db.execute("INSERT OR REPLACE INTO repos VALUES(?,?)",
                           (fm.get("repo") or parts[0], fm["default-branch"]))
    return dict(db.execute("SELECT repo, default_branch FROM repos"))


def _replace(db, tbl: str, key: str, sig: str, sql: str, rows: list) -> None:
    """Drop the rows previously indexed for (tbl,key) and insert `rows`; record the rowid span."""
    old = db.execute("SELECT lo, hi FROM meta WHERE tbl=? AND key=?", (tbl, key)).fetchone()
    if old and old[0] is not None:
        db.execute(f"DELETE FROM {tbl} WHERE rowid BETWEEN ? AND ?", old)
    lo = hi = None
    if rows:
        top = db.execute(f"SELECT coalesce(max(rowid),0) FROM {tbl}").fetchone()[0]
        db.executemany(sql, rows)
        lo, hi = top + 1, top + len(rows)
    db.execute("INSERT OR REPLACE INTO meta VALUES(?,?,?,?,?)", (tbl, key, sig, lo, hi))


def _forget(db, tbl: str, key: str) -> None:
    _replace(db, tbl, key, "", "", [])
    db.execute("DELETE FROM meta WHERE tbl=? AND key=?", (tbl, key))


def _index_note(db, rel: str, p: Path, defaults: dict, stats: dict) -> None:
    st = p.stat()
    sig = f"{st.st_mtime_ns}:{st.st_size}"
    row = db.execute("SELECT sig FROM meta WHERE tbl='notes' AND key=?", (rel,)).fetchone()
    if row and row[0] == sig:
        return
    fm, body = _frontmatter(p.read_text(encoding="utf-8", errors="replace"))
    ntype, repo, branch = _note_meta(rel, fm, defaults)
    path = f".knowledge/{rel}"
    rows = [(path, ntype, repo, branch, h, t)
            for h, t in _sections(body, fm.get("summary", ""))]
    _replace(db, "notes", rel, sig, "INSERT INTO notes VALUES(?,?,?,?,?,?)", rows)
    stats["notes"] += 1


def _index_facts(db, rel: str, p: Path, stats: dict) -> None:
    st = p.stat()
    qsig = f"{st.st_mtime_ns}:{st.st_size}"
    row = db.execute("SELECT sig FROM meta WHERE tbl='facts' AND key=?", (rel,)).fetchone()
    if row and row[0].split("|", 1)[0] == qsig:
        return
    try:
        facts = json.loads(p.read_text(encoding="utf-8"))
        if not isinstance(facts, dict):
            raise ValueError("not an object")
    except (OSError, ValueError):
        return  # a half-written or foreign file must not break the build
    syms = facts.get("symbols") or []
    blobs = facts.get("blobs") or {}
    fsig = f"{facts.get('sha', '')}/{facts.get('generated', '')}/{len(syms)}/{len(blobs)}"
    if row and row[0].split("|", 1)[1] == fsig:
        db.execute("UPDATE meta SET sig=? WHERE tbl='facts' AND key=?", (f"{qsig}|{fsig}", rel))
        return
    stem = p.stem
    repo = facts.get("repo") or stem.split("@", 1)[0]
    branch = facts.get("branch") or (_slug_branch(stem.split("@", 1)[1]) if "@" in stem else "")
    srows = []
    for s in syms:
        if isinstance(s, dict) and s.get("name") and not _skipped(str(s.get("path", ""))):
            line = s.get("line")
            srows.append((str(s["name"]), str(s.get("kind", "")), repo, branch,
                          str(s.get("path", "")), line if isinstance(line, int) else 0))
    prows = [(repo, branch, path) for path in sorted(blobs) if not _skipped(path)]
    _replace(db, "symbols", rel, fsig, "INSERT INTO symbols VALUES(?,?,?,?,?,?)", srows)
    _replace(db, "paths", rel, fsig, "INSERT INTO paths VALUES(?,?,?)", prows)
    db.execute("INSERT OR REPLACE INTO meta VALUES('facts',?,?,NULL,NULL)", (rel, f"{qsig}|{fsig}"))
    stats["facts"] += 1


def build(changed: list[str] | None = None) -> None:
    """(Re)index notes and facts; `changed` limits the work to those note (or facts) paths.
    Incremental: a note is re-read only if its mtime/size moved, a facts file only if its
    sha/generated/counts moved. Work done is left in LAST_STATS."""
    root = _root()
    k = root / ".knowledge"
    stats = {"notes": 0, "facts": 0, "removed": 0}
    db = _connect_rw()
    try:
        with db:
            notes = _vault_notes(k)
            defaults = _read_defaults(db, notes)
            facts_dir = k / ".facts"
            if changed is None:
                for rel, p in notes.items():
                    _index_note(db, rel, p, defaults, stats)
                facts = {f.name: f for f in sorted(facts_dir.glob("*.json"))} if facts_dir.is_dir() else {}
                for name, f in facts.items():
                    _index_facts(db, name, f, stats)
                for (tbl, key) in db.execute("SELECT tbl, key FROM meta").fetchall():
                    if (tbl == "notes" and key not in notes) or (tbl == "facts" and key not in facts):
                        _forget_all(db, tbl, key)
                        stats["removed"] += 1
            else:
                for c in changed:
                    p = _rel_note(root, c)
                    if p is None:
                        continue
                    rel = p.resolve().relative_to(k.resolve()).as_posix()
                    if rel.startswith(".facts/") and rel.endswith(".json"):
                        key = rel[len(".facts/"):]
                        if p.is_file():
                            _index_facts(db, key, p, stats)
                        else:
                            _forget_all(db, "facts", key)
                            stats["removed"] += 1
                    elif rel.endswith(".md") and not any(s.startswith(".") for s in rel.split("/")):
                        if p.is_file():
                            _index_note(db, rel, p, defaults, stats)
                        else:
                            _forget(db, "notes", rel)
                            stats["removed"] += 1
    finally:
        db.close()
    LAST_STATS.clear()
    LAST_STATS.update(stats)


def _forget_all(db, tbl: str, key: str) -> None:
    if tbl == "facts":
        _forget(db, "symbols", key)
        _forget(db, "paths", key)
        db.execute("DELETE FROM meta WHERE tbl='facts' AND key=?", (key,))
    else:
        _forget(db, tbl, key)


# --- search -------------------------------------------------------------------

def is_built() -> bool:
    """True if the db exists and holds at least one indexed note or facts file."""
    db = _connect_ro()
    if db is None:
        return False
    try:
        return db.execute("SELECT 1 FROM meta LIMIT 1").fetchone() is not None
    except sqlite3.Error:
        return False
    finally:
        db.close()


def _q_words(query: str) -> str:
    """FTS query for the unicode61 notes table: every word quoted, last one a prefix."""
    words = re.findall(r"\w+", str(query))
    if not words:
        return ""
    return " ".join('"%s"' % w for w in words[:-1]) + (" " if len(words) > 1 else "") + '"%s"*' % words[-1]


def _q_trigram(query: str) -> str:
    """FTS query for trigram tables: whitespace pieces of >= 3 chars, quoted (so `"`, `*`, `(`
    can never be syntax); shorter pieces cannot match a trigram and are dropped."""
    pieces = [p for p in str(query).split() if len(p) >= 3]
    return " ".join('"%s"' % p.replace('"', '""') for p in pieces)


def _cite(repo: str, branch: str, path: str, line: int, default: str | None) -> str:
    at = f"@{branch}" if branch and branch != default and not (default is None and branch in ("main", "master")) else ""
    return f"{repo}{at}/{path}" + (f":{line}" if line else "")


def search(query, kind="any", repos=None, branch=None, limit=20) -> list[dict]:
    """-> [{"kind","repo","branch","path","line","heading","snippet","score","cite"}] best first.
    A missing db gives []; user text never raises (tokens are quoted before reaching FTS5)."""
    db = _connect_ro()
    if db is None:
        return []
    try:
        limit = max(1, int(limit))
        repos = [repos] if isinstance(repos, str) else list(repos or [])
        defaults = dict(db.execute("SELECT repo, default_branch FROM repos"))
        hits: list[dict] = []
        want = {"any": ("note", "symbol", "path"), "note": ("note",), "symbol": ("symbol",),
                "path": ("path",)}.get(kind, ())
        if "note" in want:
            hits += _search_notes(db, query, repos, branch, limit)
        if "symbol" in want:
            hits += _search_symbols(db, query, repos, branch, limit, defaults)
        if "path" in want:
            hits += _search_paths(db, query, repos, branch, limit, defaults)
    except sqlite3.Error:
        return []
    finally:
        db.close()
    hits.sort(key=lambda h: -h["score"])
    return hits[:limit]


def _filters(repos, branch, cols=("repo", "branch")) -> tuple[str, list]:
    sql, args = "", []
    if repos:
        sql += f" AND {cols[0]} IN ({','.join('?' * len(repos))})"
        args += repos
    if branch:
        sql += f" AND {cols[1]} = ?"
        args.append(branch)
    return sql, args


def _search_notes(db, query, repos, branch, limit) -> list[dict]:
    q = _q_words(query)
    if not q:
        return []
    f, args = _filters(repos, branch)
    rows = db.execute(
        "SELECT path, type, repo, branch, heading, bm25(notes, 4.0, 1.0), "
        "snippet(notes, 5, '[', ']', '...', 14) FROM notes "
        f"WHERE notes MATCH ?{f} ORDER BY 6 LIMIT ?", [q, *args, limit * 4]).fetchall()
    out = []
    for path, ntype, repo, br, heading, bm, snip in rows:
        boost = TYPE_BOOST.get(ntype, BRANCH_BOOST if "branch" in ntype else 1.0)
        out.append({"kind": "note", "repo": repo, "branch": br, "path": path, "line": 0,
                    "heading": heading, "snippet": "(locate only, open the note) " + snip.replace("\n", " "),
                    "score": round(-bm * boost, 4), "cite": path})
    return out


def _search_symbols(db, query, repos, branch, limit, defaults) -> list[dict]:
    q = _q_trigram(query)
    if not q:
        return []
    f, args = _filters(repos, branch)
    rows = db.execute(
        "SELECT name, kind, repo, branch, path, line, bm25(symbols) FROM symbols "
        f"WHERE symbols MATCH ?{f} ORDER BY 7 LIMIT ?", [q, *args, limit * 5]).fetchall()
    needle = str(query).strip().lower()
    out = []
    for name, kind, repo, br, path, line, bm in rows:
        score = -bm
        low = name.lower()
        score *= 3.0 if low == needle else 1.5 if low.startswith(needle) else 1.0
        if br == defaults.get(repo):
            score *= DEFAULT_BOOST
        out.append({"kind": "symbol", "repo": repo, "branch": br, "path": path, "line": line,
                    "heading": "", "snippet": f"{kind} {name}", "score": round(score, 4),
                    "cite": _cite(repo, br, path, line, defaults.get(repo))})
    return out


def _search_paths(db, query, repos, branch, limit, defaults) -> list[dict]:
    q = _q_trigram(query)
    if not q:
        return []
    f, args = _filters(repos, branch)
    rows = db.execute(
        "SELECT repo, branch, path, bm25(paths) FROM paths "
        f"WHERE paths MATCH ?{f} ORDER BY 4 LIMIT ?", [q, *args, limit * 5]).fetchall()
    needle = str(query).strip().lower()
    out = []
    for repo, br, path, bm in rows:
        score = -bm
        low = path.lower()
        score *= 2.0 if low.rsplit("/", 1)[-1] == needle else 1.5 if needle in low.rsplit("/", 1)[-1] else 1.0
        if br == defaults.get(repo):
            score *= DEFAULT_BOOST
        out.append({"kind": "path", "repo": repo, "branch": br, "path": path, "line": 0,
                    "heading": "", "snippet": path, "score": round(score, 4),
                    "cite": _cite(repo, br, path, 0, defaults.get(repo))})
    return out


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("build"); p.add_argument("changed", nargs="*")
    p = sub.add_parser("search"); p.add_argument("query")
    p.add_argument("--kind", default="any", choices=["any", "note", "symbol", "path"])
    p.add_argument("--limit", type=int, default=20)
    a = ap.parse_args(argv)
    if a.cmd == "build":
        build(a.changed or None)
        print(json.dumps(LAST_STATS), file=sys.stderr)
    else:
        print(json.dumps(search(a.query, a.kind, limit=a.limit), indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
