"""Retrieval helpers for the free MCP tools (SLA-22) and ask_librarian (SLA-23, owner Head D).

    find_text(query, kind, repos, branch, limit)  -> str   ranked locate hints (utils/index.py)
    graph_text(node, depth, edge_types)           -> str   typed edges around a node (graph.db)
    impact_text(node, depth)                      -> str   reverse dependencies, grouped by repo
    branch_status_text(repo, text)                -> str   promotion ledger (utils/promotion.py)
    workspace_text(name)                          -> str   workspace notes
    context_pack(question, repos, project, branch) -> str
        The "Locate hints" block prepended to a question, capped at ASK_CONTEXT_MAX_CHARS.

Every text function is free (no Claude), never raises on bad input and degrades to a one-line
message when its data (index, graph, promotion ledger, notes) is missing. The graph is read
DIRECTLY and read-only from the I-6 SQLite schema, so it does not depend on graph.py's API shapes.
"""
import json
import os
import re
import sqlite3
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "utils"))
import conf  # noqa: E402

KINDS = ("any", "note", "symbol", "path")
MAX_DEPTH = 4
MAX_LINES = 200          # cap on rendered graph/impact lines
STATUS_REPO_CAP = 30     # repos listed by branch_status() with no argument
PENDING_CAP = 20         # pending commits listed per promotion pair

# Edges that say "the source depends on the destination". impact() walks these backwards.
DEPENDENCY_TYPES = ("depends_on", "calls_http", "consumes", "consumes_contract", "reads_table",
                    "writes_table", "uses_env", "deploys")
# Edges from a repo to the nodes it owns/provides. A repo's impact rolls up through them.
OWNERSHIP_TYPES = ("exposes", "publishes", "publishes_pkg", "provides_contract", "builds_image")

def _note(msg):
    """One-line audit note in librarian.log; never raises."""
    try:
        import librarian_core
        librarian_core._log("context_pack", "degraded", 0, msg)
    except Exception:  # noqa: BLE001 - logging must not break a degrade path
        pass


INDEX_HINT = "search index not built: run python3 utils/index.py build"
GRAPH_HINT = "graph not built yet: run python3 utils/graph.py build"
PROMO_HINT = "no promotion data (run python3 utils/promotion.py build)"


# --- argument helpers ----------------------------------------------------------

def _int(value, default, lo, hi, name):
    """-> (int clamped to lo..hi, None) or (None, error text). None/"" means default."""
    if value is None or value == "":
        value = default
    if isinstance(value, bool):
        return None, f"error: '{name}' must be an integer."
    try:
        n = int(value)
    except (TypeError, ValueError):
        return None, f"error: '{name}' must be an integer."
    return max(lo, min(hi, n)), None


def _str_list(value):
    """-> list[str] from None | str (comma separated) | list; None when the type is wrong."""
    if value is None or value == "":
        return []
    if isinstance(value, str):
        return [p.strip() for p in value.split(",") if p.strip()]
    if isinstance(value, (list, tuple)) and all(isinstance(v, str) for v in value):
        return [v.strip() for v in value if v.strip()]
    return None


def _flag(key):
    return conf.flag(key)


# --- find ------------------------------------------------------------------------

def find_text(query, kind="any", repos=None, branch=None, limit=20) -> str:
    """One line per hit: `[kind] cite — heading/snippet`. Notes are locate-only hints."""
    if not isinstance(query, str) or not query.strip():
        return "error: 'query' is required."
    kind = "any" if kind in (None, "") else kind
    if kind not in KINDS:
        return f"error: invalid kind {kind!r}; use one of: {', '.join(KINDS)}."
    limit, err = _int(limit, 20, 1, 100, "limit")
    if err:
        return err
    repo_list = _str_list(repos)
    if repo_list is None:
        return "error: 'repos' must be a list of repo names."
    if branch is not None and not isinstance(branch, str):
        return "error: 'branch' must be a string."
    if _flag("LIBRARIAN_NO_INDEX"):
        return "index disabled (LIBRARIAN_NO_INDEX is set)"
    import index
    if not index.is_built():
        return INDEX_HINT
    hits = index.search(query.strip(), kind=kind, repos=repo_list or None,
                        branch=branch or None, limit=limit)
    if not hits:
        return f"No matches for: {query.strip()}"
    lines = [f"{len(hits)} hit(s) for: {query.strip()}"]
    for h in hits:
        what = " ".join(str(h.get(k) or "").strip() for k in ("heading",) if h.get(k))
        snippet = " ".join(str(h.get("snippet") or "").split())
        if h["kind"] == "note":
            text = f"{what}: {snippet}" if what and snippet else (what or snippet)
            if "locate only" not in text:
                text += " (locate only)"
        else:
            text = " ".join(str(v) for v in (h.get("snippet") or h.get("heading") or "",) if v)
        lines.append(f"[{h['kind']}] {h['cite']} — {text}".rstrip(" —"))
    return "\n".join(lines)


# --- graph.db access -------------------------------------------------------------

def _open_graph():
    """-> (read-only connection | None, message | None)."""
    if _flag("LIBRARIAN_NO_GRAPH"):
        return None, "graph disabled (LIBRARIAN_NO_GRAPH is set)"
    p = conf.root() / ".knowledge" / ".graph" / "graph.db"
    if not p.is_file() or p.stat().st_size == 0:
        return None, GRAPH_HINT
    try:
        db = sqlite3.connect(f"file:{p}?mode=ro", uri=True, timeout=30)
        db.execute("SELECT 1 FROM nodes LIMIT 1")
        db.execute("SELECT 1 FROM edges LIMIT 1")
    except sqlite3.Error:
        return None, GRAPH_HINT
    return db, None


def _resolve(db, node):
    """Resolve a node argument to an id. -> (id, None) or (None, message)."""
    node = node.strip()
    if db.execute("SELECT 1 FROM nodes WHERE id=?", (node,)).fetchone():
        return node, None
    if ":" not in node and db.execute("SELECT 1 FROM nodes WHERE id=?", (f"repo:{node}",)).fetchone():
        return f"repo:{node}", None
    rows = db.execute("SELECT id FROM nodes WHERE name=? OR id LIKE ? ESCAPE '\\' ORDER BY id LIMIT 20",
                      (node, "%:" + node.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
                       )).fetchall()
    ids = [r[0] for r in rows]
    if len(ids) == 1:
        return ids[0], None
    if ids:
        return None, f"ambiguous node {node!r}; use one of: " + ", ".join(ids)
    return None, f"node not found: {node}"


def _edge_line(r, arrow_from=None):
    src, dst, typ, evidence, origin = r
    tail = ", ".join(x for x in (evidence, origin) if x)
    line = f"{typ}: {src} → {dst}" + (f" ({tail})" if tail else "")
    return line + (" (inferred)" if origin == "llm" else "")


_EDGE_SQL = "SELECT src, dst, type, evidence, origin, repo FROM edges WHERE "


def graph_text(node, depth=1, edge_types=None) -> str:
    """BFS from `node` over edges in both directions, up to `depth` (1..4) hops, optionally
    restricted to `edge_types`. Lines: `type: a → b (evidence, origin)`; llm edges say (inferred)."""
    if not isinstance(node, str) or not node.strip():
        return "error: 'node' is required."
    depth, err = _int(depth, 1, 1, MAX_DEPTH, "depth")
    if err:
        return err
    types = _str_list(edge_types)
    if types is None:
        return "error: 'edge_types' must be a list of edge type names."
    db, msg = _open_graph()
    if db is None:
        return msg
    try:
        start, msg = _resolve(db, node)
        if start is None:
            return msg
        seen_nodes, seen_edges, lines = {start}, set(), []
        frontier = [start]
        for level in range(1, depth + 1):
            nxt = []
            for n in frontier:
                rows = db.execute(_EDGE_SQL + "src=? OR dst=? ORDER BY type, src, dst, evidence",
                                  (n, n)).fetchall()
                for r in rows:
                    if types and r[2] not in types:
                        continue
                    key = r[:4]
                    if key in seen_edges:
                        continue
                    seen_edges.add(key)
                    lines.append(_edge_line(r[:5]))
                    for other in (r[0], r[1]):
                        if other not in seen_nodes:
                            seen_nodes.add(other)
                            nxt.append(other)
            frontier = nxt
        if not lines:
            return f"No edges around {start}" + (f" for types: {', '.join(types)}" if types else "")
        more = len(lines) - MAX_LINES
        out = [f"graph around {start} (depth {depth}): {len(lines)} edge(s)"] + lines[:MAX_LINES]
        if more > 0:
            out.append(f"... {more} more edge(s) not shown")
        return "\n".join(out)
    except sqlite3.Error as e:
        return f"error: graph unreadable ({e}); {GRAPH_HINT}"
    finally:
        db.close()


def impact_text(node, depth=2) -> str:
    """Reverse dependencies of `node` up to `depth` hops (default 2, cap 4), grouped by repo.

    Edge direction: `A --calls_http--> B` means A depends on B, so impact(B) walks edges whose
    dst is B, following only dependency edge types (depends_on, calls_http, consumes,
    consumes_contract, reads_table, writes_table, uses_env, deploys); structural edges
    (exposes, publishes, builds_image, includes, ...) are ownership, not dependence.
    Repo roll-up: for a repo node X the targets are X plus every node X owns through
    exposes / publishes / publishes_pkg / provides_contract / builds_image (its endpoints,
    topics, packages, contracts, images), so a caller of X's endpoint or a consumer of X's
    topic counts as depending on X. The roll-up is applied again at every hop."""
    if not isinstance(node, str) or not node.strip():
        return "error: 'node' is required."
    depth, err = _int(depth, 2, 1, MAX_DEPTH, "depth")
    if err:
        return err
    db, msg = _open_graph()
    if db is None:
        return msg
    try:
        start, msg = _resolve(db, node)
        if start is None:
            return msg
        qm = lambda items: ",".join("?" * len(items))  # noqa: E731
        visited, frontier = {start}, [start]
        found = []   # (level, src, type, target, evidence, origin, repo)
        seen = set()
        for level in range(1, depth + 1):
            nxt = []
            for n in frontier:
                targets = {n}
                if n.startswith("repo:"):
                    targets |= {r[0] for r in db.execute(
                        f"SELECT dst FROM edges WHERE src=? AND type IN ({qm(OWNERSHIP_TYPES)})",
                        (n, *OWNERSHIP_TYPES))}
                tl = sorted(targets)
                rows = db.execute(
                    f"SELECT src, dst, type, evidence, origin, repo FROM edges WHERE dst IN ({qm(tl)}) "
                    f"AND type IN ({qm(DEPENDENCY_TYPES)}) ORDER BY src, type, dst, evidence",
                    (*tl, *DEPENDENCY_TYPES)).fetchall()
                for src, dst, typ, evidence, origin, erepo in rows:
                    if src in targets or src == start:
                        continue
                    key = (src, dst, typ, evidence)
                    if key in seen:
                        continue
                    seen.add(key)
                    found.append((level, src, typ, dst, evidence, origin, erepo))
                    if src not in visited:
                        visited.add(src)
                        nxt.append(src)
            frontier = nxt
        if not found:
            return f"Nothing depends on {start} (depth {depth})."
        repo_of = {}
        for _, src, *_rest, erepo in found:
            if src not in repo_of:
                row = db.execute("SELECT repo FROM nodes WHERE id=?", (src,)).fetchone()
                repo_of[src] = ((row[0] if row and row[0] else None)
                                or (src[5:] if src.startswith("repo:") else None) or erepo or "(unknown repo)")
        groups = {}
        for item in found:
            groups.setdefault(repo_of[item[1]], []).append(item)
        out = [f"impact of {start} (depth {depth}): {len(found)} dependency edge(s) in {len(groups)} repo(s)"]
        shown = 0
        for repo in sorted(groups):
            out.append(f"{repo}:")
            for level, src, typ, dst, evidence, origin, _ in sorted(groups[repo]):
                if shown >= MAX_LINES:
                    break
                shown += 1
                tail = ", ".join(x for x in (evidence, origin) if x)
                out.append(f"  hop {level} {typ}: {src} → {dst}" + (f" ({tail})" if tail else "")
                           + (" (inferred)" if origin == "llm" else ""))
        if shown < len(found):
            out.append(f"... {len(found) - shown} more edge(s) not shown")
        return "\n".join(out)
    except sqlite3.Error as e:
        return f"error: graph unreadable ({e}); {GRAPH_HINT}"
    finally:
        db.close()


# --- branch_status -----------------------------------------------------------------

def _mapped_repos(know):
    if not know.is_dir():
        return []
    return sorted(d.name for d in know.iterdir()
                  if d.is_dir() and not d.name.startswith(".")
                  and ((d / f"{d.name}.md").is_file() or (d / "index.md").is_file()))


def _render_status(st):
    """-> list of lines for one repo's promotion status (empty when there is nothing to say)."""
    lines = []
    for p in st.get("pairs") or []:
        lines.append(f"{p.get('from')} → {p.get('to')}: ahead {p.get('ahead', 0)}, behind {p.get('behind', 0)}")
        pending = p.get("pending") or []
        for c in pending[:PENDING_CAP]:
            lines.append(f"  {str(c.get('sha', ''))[:7]} {c.get('subject', '')} — "
                         f"{c.get('author', '')}, {c.get('date', '')}")
        if len(pending) > PENDING_CAP:
            lines.append(f"  ... {len(pending) - PENDING_CAP} more pending commit(s)")
    return lines


def branch_status_text(repo=None, text=None) -> str:
    """`text` -> which watched branches contain that commit; `repo` -> promotion pairs and the
    pending commits; neither -> repos with pending promotion work (max 30)."""
    for name, val in (("repo", repo), ("text", text)):
        if val is not None and not isinstance(val, str):
            return f"error: '{name}' must be a string."
    repo = (repo or "").strip().strip("/")
    text = (text or "").strip()
    try:
        import promotion
        if text:
            res = promotion.contains(text)
            if not res:
                return (f"No watched branch contains a commit matching {text!r}. "
                        "If that is unexpected, run python3 utils/promotion.py build.")
            return "\n".join(f"{r.get('repo')} {str(r.get('sha', ''))[:12]}: "
                             f"{', '.join(r.get('branches') or [])}" for r in res)
        if repo:
            if "/" in repo or repo.startswith("."):
                return f"error: invalid repo name {repo!r}."
            st = promotion.status(repo) or {}
            lines = _render_status(st)
            if not lines:
                return PROMO_HINT if not st.get("watched") else f"{repo}: no promotion pairs to report."
            return "\n".join([f"promotion status for {repo}:"] + lines)
        out, scanned, have_data = [], 0, False
        for r in _mapped_repos(conf.root() / ".knowledge"):
            if scanned >= STATUS_REPO_CAP:
                break
            scanned += 1
            st = promotion.status(r) or {}
            have_data = have_data or bool(st.get("pairs") or st.get("watched"))
            lines = _render_status({"pairs": [p for p in st.get("pairs") or []
                                              if p.get("ahead") or p.get("behind") or p.get("pending")]})
            if lines:
                out += [f"{r}:"] + ["  " + ln for ln in lines]
        if out:
            return "\n".join(["repos with pending promotion work:"] + out)
        return "no pending promotion work." if have_data else PROMO_HINT
    except (ImportError, OSError, sqlite3.Error, ValueError, KeyError, TypeError) as e:
        return f"promotion not available: {e}"


# --- workspace ---------------------------------------------------------------------

_FM = re.compile(r"\A---\n(.*?)\n---", re.S)


def _fm(text):
    m = _FM.match(text)
    out = {}
    for line in (m.group(1).splitlines() if m else []):
        k, sep, v = line.partition(":")
        if sep:
            out[k.strip()] = v.strip().strip("\"'")
    return out


def _workspace_notes(know):
    notes = {}
    for p in sorted(know.glob("*/*.workspace.md")) if know.is_dir() else []:
        try:
            fm = _fm(p.read_text(encoding="utf-8", errors="replace"))
        except OSError:
            continue
        if fm.get("type") == "workspace":
            notes[p.name[:-len(".workspace.md")]] = (p, fm)
    return notes


def workspace_text(name=None) -> str:
    """No name: list workspace notes with their summary. With a name: that note's full text."""
    if name is not None and not isinstance(name, str):
        return "error: 'name' must be a string."
    notes = _workspace_notes(conf.root() / ".knowledge")
    if not name or not name.strip():
        if not notes:
            return "No workspace notes yet."
        return "\n".join([f"{len(notes)} workspace(s):"] +
                         [f"{n}: {fm.get('summary') or '(no summary)'}" for n, (_, fm) in notes.items()])
    name = name.strip().strip("/")
    if not name or "/" in name or name.startswith("."):
        return f"error: invalid workspace name {name!r}."
    if name not in notes:
        return (f"No workspace note named {name!r}. Available: " + ", ".join(notes)) if notes \
            else "No workspace notes yet."
    return notes[name][0].read_text(encoding="utf-8", errors="replace")


# --- ask_librarian ---------------------------------------------------------------------

PACK_HEADING = "Locate hints (verify in source before citing; never cite these)"
PACK_DEFAULT_CAP = 12000
PACK_NOTES, PACK_SYMBOLS, PACK_PATHS = 5, 10, 5
PACK_GRAPH_PER_NODE, PACK_GRAPH_LINES = 12, 40
PACK_SIMILAR, PACK_SIMILAR_CHARS, PACK_SIMILAR_SCAN = 2, 600, 500
PACK_SNIPPET = 160
PACK_PROMO_REPOS = 3
_STOPWORDS = frozenset(
    "a an and are as at be by can do does for from how i if in into is it its of on or "
    "that the their there this to was we what when where which who why will with you your "
    "about any all get has have should use used using".split())
_DEFAULT_WATCH = ("main=main|master;development=development|develop|dev;"
                  "staging=staging|stg|uat;production=production|prod")


def _question_words(question):
    """Significant lowercase words of the question (stop words and 1-char words dropped), in order."""
    seen, out = set(), []
    for w in re.findall(r"\w+", str(question).lower()):
        if len(w) > 1 and w not in _STOPWORDS and w not in seen:
            seen.add(w)
            out.append(w)
    return out


def _pack_hit_line(h):
    heading = str(h.get("heading") or "").strip()
    snippet = " ".join(str(h.get("snippet") or "").split())
    text = f"{heading}: {snippet}" if heading and snippet and h["kind"] == "note" else (snippet or heading)
    if len(text) > PACK_SNIPPET:
        text = text[:PACK_SNIPPET - 1] + "…"
    return f"[{h['kind']}] {h['cite']} — {text}".rstrip(" —")


_TOKEN = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_./\-]*[A-Za-z0-9_]|[A-Za-z0-9_]")
_QUOTED = re.compile(r"\"([^\"]{2,80})\"|`([^`]{2,80})`|'([^']{2,80})'")
PACK_IDENT_TERMS, PACK_WORD_TERMS = 12, 8
PACK_SOURCE_HITS, PACK_SOURCE_LINES = 4, 5


def _is_identifier(tok):
    """Identifier-ish: has `_`, `/`, `.`, `-` inside, or camelCase / digits mixed with letters."""
    t = tok.strip(".-/")
    if len(t) < 3:
        return False
    return bool(re.search(r"[_/.\-]", t) or re.search(r"[a-z][A-Z]", t))


def _pack_terms(question, skip=()):
    """-> (identifier terms, plain words). Identifiers first: quoted terms, paths, tokens with
    `_ / . -` or camelCase. Names in `skip` (repo/project names; the scope covers them) are left out."""
    skip = {x.lower() for x in skip}
    idents, seen = [], set()

    def add(t):
        t = t.strip().strip(".,;:?!()[]")
        if t and t.lower() not in seen and t.lower() not in skip and len(t) >= 3:
            seen.add(t.lower())
            idents.append(t)
    for m in _QUOTED.finditer(str(question)):
        add(next(g for g in m.groups() if g))
    for tok in _TOKEN.findall(str(question)):
        if _is_identifier(tok):
            add(tok)
            if "/" in tok:                       # a path also matches by its file name
                add(tok.rsplit("/", 1)[-1])
    words = [w for w in _question_words(question) if w not in seen and w not in skip]
    return idents[:PACK_IDENT_TERMS], words[:PACK_WORD_TERMS]


def _project_members(project):
    """Member repos of `project` (graph.project_of over mapped repos); [] when unknown."""
    if not project:
        return []
    try:
        import graph as _g
        root = conf.root()
        names = set()
        for d in (root / ".repositories", root / ".knowledge"):
            if d.is_dir():
                names.update(p.name for p in d.iterdir() if p.is_dir() and not p.name.startswith("."))
        return sorted(n for n in names if _g.project_of(n) == project)
    except Exception as e:  # noqa: BLE001
        _note(f"project members unavailable: {type(e).__name__}: {e}")
        return []


def _resolve_scope(repos):
    """Scoped names -> mirror repo names: exact, else repos whose name ends with `_<name>` or `-<name>`
    (callers say `vantage-point-backend` for `sierra_vantage-point-backend`); unknown names are kept."""
    if not repos:
        return []
    root = conf.root()
    names = set()
    for d in (root / ".repositories", root / ".knowledge"):
        if d.is_dir():
            names.update(p.name for p in d.iterdir() if p.is_dir() and not p.name.startswith("."))
    out = []
    for r in repos:
        hit = [r] if r in names else sorted(n for n in names if n.lower().endswith(("_" + r.lower(), "-" + r.lower())))
        if not hit:
            _note(f"scope name {r!r} matches no mirror repo; kept as given")
        for n in hit or [r]:
            if n not in out:
                out.append(n)
    return out


def _collapse_branches(hits, branch):
    """One hit per (kind, repo, path, name/heading, line) unless a branch is asked: the default-branch
    variant (cite without `@branch`) wins over the per-branch copies."""
    if branch:
        return hits
    best = {}
    for h in hits:
        key = (h["kind"], h.get("repo"), h.get("path"), h.get("line"), h.get("heading") or "", h.get("snippet") or "")
        cur = best.get(key)
        if cur is None or ("@" in cur["cite"].split("/", 1)[0] and "@" not in h["cite"].split("/", 1)[0]):
            best[key] = h
    kept = set(id(h) for h in best.values())
    return [h for h in hits if id(h) in kept]


def _source_lines(hit):
    """Up to PACK_SOURCE_LINES source lines at a symbol hit, via `git show` on the mirror. [] on any failure."""
    import subprocess
    repo, path, line = hit.get("repo"), hit.get("path"), int(hit.get("line") or 0)
    if not (repo and path and line > 0):
        return []
    ref = f"origin/{hit['branch']}" if hit.get("branch") and "@" in hit["cite"].split("/", 1)[0] else "HEAD"
    try:
        out = subprocess.run(["git", "-C", str(conf.root() / ".repositories" / repo), "show", f"{ref}:{path}"],
                             capture_output=True, text=True, errors="replace", timeout=5)
    except (OSError, subprocess.SubprocessError):
        return []
    if out.returncode != 0:
        return []
    src = out.stdout.splitlines()[line - 1:line - 1 + PACK_SOURCE_LINES]
    return [f"  {line + i}: {ln.rstrip()[:PACK_SNIPPET]}" for i, ln in enumerate(src)]


def _pack_search(question, repos, branch, project="", skip=()):
    """-> (note/symbol lines, path lines, source lines, repos of the best hits).
    One index query per term: identifiers/quoted terms/paths first (weight 3), then plain words;
    the index ANDs words within one query, which rarely matches a whole question. Hits are scoped
    to `repos`, else to the project's member repos."""
    idents, words = _pack_terms(question, skip)
    if not (idents or words) or _flag("LIBRARIAN_NO_INDEX"):
        return [], [], [], []
    import index
    if not index.is_built():
        return [], [], [], []
    scope = _resolve_scope(list(repos or [])) or _project_members(project)
    merged = {}
    for weight, terms in ((3, idents), (1, words)):
        for w in terms:
            for h in index.search(w, kind="any", repos=scope or None, branch=branch or None, limit=20):
                if scope and h.get("repo") not in scope:
                    continue
                cur = merged.setdefault((h["kind"], h["cite"]), [0, 0.0, h])
                cur[0] += weight
                cur[1] = max(cur[1], h.get("score") or 0.0)
    ranked = sorted(merged.values(), key=lambda v: (-v[0], -v[1], v[2]["cite"]))
    by_ident = {id(v[2]): v[0] >= 3 for v in ranked}      # matched an identifier/quoted/path term
    by_kind = {"note": [], "symbol": [], "path": []}
    for _, _, h in ranked:
        bucket = by_kind.get(h["kind"])
        if bucket is not None:
            bucket.append(h)
    notes = _collapse_branches(by_kind["note"], branch)[:PACK_NOTES]
    symbols = _collapse_branches(by_kind["symbol"], branch)[:PACK_SYMBOLS]
    paths = _collapse_branches(by_kind["path"], branch)[:PACK_PATHS]
    hit_repos = []
    for h in notes + symbols + paths:
        if h.get("repo") and h["repo"] not in hit_repos:
            hit_repos.append(h["repo"])
    source = []
    for h in [x for x in symbols if by_ident.get(id(x))][:PACK_SOURCE_HITS]:
        lines = _source_lines(h)
        if lines:
            source.append(f"{h['cite']} (unverified; open the file before citing it)")
            source += lines
    return ([_pack_hit_line(h) for h in notes + symbols], [_pack_hit_line(h) for h in paths],
            source, hit_repos)


def _known_names(db):
    """-> {lowercase name: node id candidates} for repos and projects (graph nodes, mirror and vault dirs)."""
    names = {}
    root = conf.root()
    for d in (root / ".repositories", root / ".knowledge"):
        if d.is_dir():
            for p in d.iterdir():
                if p.is_dir() and not p.name.startswith("."):
                    names.setdefault(p.name.lower(), p.name)
    if db is not None:
        try:
            for nid, typ, name in db.execute("SELECT id, type, name FROM nodes WHERE type IN ('repo','project')"):
                names[(name or nid.split(":", 1)[-1]).lower()] = (name or nid.split(":", 1)[-1])
        except sqlite3.Error:
            pass
    return names


def _named(question, extra, names):
    """Names from the scope (`extra`) plus known names appearing as whole tokens in the question."""
    out = []
    for n in extra:
        if n and n not in out:
            out.append(n)
    low = str(question).lower()
    for key, real in sorted(names.items()):
        if real not in out and re.search(r"(?<!\w)" + re.escape(key) + r"(?!\w)", low):
            out.append(real)
    return out


def _pack_graph(db, named):
    lines, seen = [], set()
    try:
        for name in named:
            for nid in (f"repo:{name}", f"project:{name}"):
                if not db.execute("SELECT 1 FROM nodes WHERE id=?", (nid,)).fetchone():
                    continue
                rows = db.execute(_EDGE_SQL + "(src=? OR dst=?) AND type<>'branch_of' ORDER BY type, src, dst, evidence "
                                  "LIMIT ?", (nid, nid, PACK_GRAPH_PER_NODE * 4)).fetchall()
                for r in rows:
                    key = (r[0], r[1], r[2])             # one line per (src, dst, type)
                    if r[2] == "branch_of" or key in seen:
                        continue
                    seen.add(key)
                    lines.append(_edge_line(r[:5]))
    except sqlite3.Error:
        return []
    return lines[:PACK_GRAPH_LINES]


def _env_words():
    """-> {alias or canonical (lowercase): canonical} from BRANCH_WATCH."""
    out = {}
    for part in conf.get("BRANCH_WATCH", _DEFAULT_WATCH).split(";"):
        canonical, eq, rest = part.strip().partition("=")
        canonical = canonical.strip()
        if not eq or not canonical:
            continue
        for a in [canonical] + [x.strip() for x in rest.split("|")]:
            if a:
                out.setdefault(a.lower(), canonical)
    return out


def _pack_promotion(question, branch, repos):
    """-> (hint lines, promotion lines). The branch hint is advice only: it never narrows scope."""
    low = str(question).lower()
    found = []
    for alias, canonical in _env_words().items():
        if re.search(r"(?<!\w)" + re.escape(alias) + r"(?!\w)", low) and canonical not in found:
            found.append(canonical)
    if not found:
        return [], []
    hints = [] if branch else [f"hint: this may concern branch {c}" for c in found]
    lines = []
    try:
        import promotion
        for repo in repos[:PACK_PROMO_REPOS]:
            for p in (promotion.status(repo) or {}).get("pairs") or []:
                lines.append(f"promotion {repo}: {p.get('from')} → {p.get('to')}: "
                             f"ahead {p.get('ahead', 0)}, behind {p.get('behind', 0)}")
    except Exception as e:  # noqa: BLE001 - degrade, but leave a trace
        _note(f"promotion part skipped: {type(e).__name__}: {e}")
    return hints, lines


def _pack_similar(question):
    """Up to PACK_SIMILAR cached answers whose question overlaps this one, trimmed and labelled."""
    if os.environ.get("LIBRARIAN_NO_CACHE") == "1":
        return []
    mine = set(_question_words(question))
    cache = conf.root() / ".knowledge" / ".qa-cache"
    if len(mine) < 2 or not cache.is_dir():
        return []
    max_age = conf.get_int("ASK_CACHE_MAX_AGE_DAYS", 14) * 86400
    cands = []
    for i, p in enumerate(sorted(cache.glob("*/*.json"))):
        if i >= PACK_SIMILAR_SCAN:
            break
        try:
            e = json.loads(p.read_text(encoding="utf-8"))
            q, answer = e.get("question"), e.get("answer")
            if not isinstance(q, str) or not isinstance(answer, str) or not answer.strip():
                continue
            if time.time() - p.stat().st_mtime > max_age:
                continue
        except (OSError, ValueError):
            continue
        theirs = set(_question_words(q))
        common = mine & theirs
        score = len(common) / len(mine | theirs) if theirs else 0.0
        if len(common) >= 2 and score >= 0.4:
            cands.append((-score, str(p), q, answer))
    out = []
    for _, _, q, answer in sorted(cands)[:PACK_SIMILAR]:
        a = " ".join(answer.split())
        if len(a) > PACK_SIMILAR_CHARS:
            a = a[:PACK_SIMILAR_CHARS - 1] + "…"
        out.append(f"prior answer — verify before reuse (asked: {q[:120]}): {a}")
    return out


def _pack_assemble(sections, cap):
    """sections: [(title, lines)] in priority order, lowest priority last. Whole sections are
    kept while they fit; the first that does not fit keeps the lines that do, and everything
    after it is dropped. -> "" when not even the heading plus one line fits."""
    out = [PACK_HEADING]
    used = len(PACK_HEADING)
    for title, lines in sections:
        if not lines:
            continue
        block = [title + ":"]
        cost = len(title) + 2
        kept = 0
        for ln in lines:
            if used + cost + len(ln) + 1 > cap:
                break
            block.append(ln)
            cost += len(ln) + 1
            kept += 1
        if kept:
            out += block
            used += cost
        if kept < len(lines):
            break
    return "\n".join(out) if len(out) > 1 else ""


def context_pack(question, repos=None, project=None, branch=None) -> str:
    """The "Locate hints" block prepended to a question, capped at ASK_CONTEXT_MAX_CHARS
    (default 12000). Sections, highest priority first: index hits, branch hint and promotion,
    graph neighbours, path hits, similar cached answers. Parts with no data are omitted;
    nothing at all -> "". LIBRARIAN_NO_GRAPH and LIBRARIAN_NO_INDEX switch off their parts, and
    with both set there is no pack. Never raises."""
    try:
        if not isinstance(question, str) or not question.strip():
            return ""
        if _flag("LIBRARIAN_NO_GRAPH") and _flag("LIBRARIAN_NO_INDEX"):
            return ""
        cap = conf.get_int("ASK_CONTEXT_MAX_CHARS", PACK_DEFAULT_CAP)
        repo_list = _str_list(repos) or []
        branch = branch if isinstance(branch, str) else ""
        project = project if isinstance(project, str) else ""
        db, _ = _open_graph()
        try:
            names = _known_names(db)
            hit_lines, path_lines, source_lines, hit_repos = _pack_search(
                question, repo_list, branch.strip(), project.strip(), skip=names.keys())
            named = _named(question, repo_list + ([project.strip()] if project.strip() else []), names)
            graph_lines = _pack_graph(db, named) if db is not None else []
        finally:
            if db is not None:
                db.close()
        hints, promo = _pack_promotion(question, branch.strip(),
                                       [n for n in named if n in _mapped_repos(conf.root() / ".knowledge")
                                        or (conf.root() / ".repositories" / n).is_dir()] or hit_repos)
        return _pack_assemble([("Hits", hit_lines), ("Source at top symbol hits", source_lines),
                               ("Branch", hints + promo),
                               ("Graph neighbours", graph_lines), ("Paths", path_lines),
                               ("Similar cached answers", _pack_similar(question))], cap)
    except Exception as e:  # noqa: BLE001 - a hint failure must never break an ask
        _note(f"context_pack failed: {type(e).__name__}: {e}")
        return ""


# --- ask_librarian prompt extras (new path only; R21, R22) --------------------------------------

CITE_RULE = ("Final-answer rule: cite every source location as `repo/path/to/file.ext:line` "
             "(`repo@branch/path/to/file.ext:line` for a non-default branch), the repo name first. "
             "Never write a bare `path:line` or \"line N of <file>\". Example: "
             "`sierra-vp-harvest-agent/app/domain/tasks/services.py:299`. Cite only lines you opened yourself; "
             "the locate hints are not sources.")


def prompt_extras():
    """Text added before the question on the new path: the citation rule and, when `.repositories`
    is a symlink (I-13), its real path (Glob does not traverse the link, R21). "" with
    LIBRARIAN_NO_GRAPH=1 and LIBRARIAN_NO_INDEX=1 (the baseline prompt stays byte-identical)."""
    if _flag("LIBRARIAN_NO_GRAPH") and _flag("LIBRARIAN_NO_INDEX"):
        return ""
    out = [CITE_RULE]
    repos = conf.root() / ".repositories"
    if repos.is_symlink():
        out.append(f"Note: .repositories is a symlink; the mirror's real path is {repos.resolve()} "
                   f"- use that absolute path with Glob and Grep.")
    return "\n\n".join(out)


_BARE_CITE = re.compile(r"(?<![\w@./:\-])(?P<path>(?:[\w.\-+@]+/)*[\w\-+@]+(?:\.[\w\-+]+)+):(?P<line>\d+)(?:-(?P<end>\d+))?(?!\d)")


def fix_citations(answer, repos, branch=""):
    """Rewrite a bare `path:line` to `repo/path:line` when exactly one repo is in scope AND the
    rewritten citation resolves via citecheck; anything else is left as is (R22)."""
    repos = [r for r in (repos or []) if isinstance(r, str) and r.strip()]
    if len(set(repos)) != 1 or not answer:
        return answer
    repo = repos[0].strip()
    try:
        import citecheck
        ck = citecheck.Checker(conf.root())
    except Exception as e:  # noqa: BLE001
        _note(f"citation fix skipped: {type(e).__name__}: {e}")
        return answer
    tag = f"{repo}@{branch}" if branch else repo
    rdir = conf.root() / ".repositories"
    mirror = {p.name for p in rdir.iterdir() if p.is_dir()} if rdir.is_dir() else set()

    def sub(m):
        path = m["path"]
        if path.startswith(repo + "/") or path.startswith(repo + "@") or path.split("/", 1)[0] in mirror:
            return m.group(0)
        cand = f"{tag}/{path}:{m['line']}" + (f"-{m['end']}" if m["end"] else "")
        for c in citecheck.parse(cand):
            if ck.resolve(c)[0]:
                return cand
        return m.group(0)
    return _BARE_CITE.sub(sub, answer)
