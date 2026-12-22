#!/usr/bin/env python3
"""Knowledge graph store (I-6): SQLite .knowledge/.graph/graph.db. Owner: Head B (SLA-09).

Schema:
  nodes(id TEXT PRIMARY KEY /* "<type>:<key>" */, type, name, repo, branch, attrs TEXT /* json */)
  edges(src, dst, type, repo, branch, evidence, sha, origin /* declared|extracted|llm */,
        confidence REAL, PRIMARY KEY(src,dst,type,evidence))
CLI: graph.py build [--repo X] | query <node> [--depth N] | export

Conventions (the matcher, SLA-12, conforms to these):
  * Node ids: repo:<repo>, branch:<repo>@<branch>, package:<ecosystem>/<name>, image:<name>,
    service:<repo>/<name>, endpoint:<METHOD> <normalised path> ("{id}", ":id", "<int:id>" -> "{}",
    no trailing slash), topic:<system>/<name> (system "unknown" when empty), table:<name>,
    env:<NAME>, mcp_server:<name>.
  * load_facts replaces every extracted edge/node owned by that repo@branch atomically.
  * Repo-level rollup (edges_for, render_edges_md): only edges whose src AND dst are repo: nodes
    count, with types depends_on, calls_http or consumes (edges_for) / any type (render_edges_md).
    The matcher emits src=repo:<consumer> dst=repo:<producer> with branch NULL/'' (or the default
    branch). Edges on other branches are excluded. `via` is `attrs.via` when stored, else the edge type; one entry per
    (other repo, via).
  * D5 precedence declared > extracted > llm when one (src,dst,type) exists with several origins:
    all rows are kept, readers report the highest origin; llm-only renders as "(inferred)".
  * Readers never create the db; without it they return empty results.
"""
import argparse
import hashlib
import json
import re
import sqlite3
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import conf  # noqa: E402

NODE_TYPES = ("repo", "project", "workspace", "branch", "package", "image", "service", "endpoint",
              "topic", "table", "env", "contract", "plan", "memory", "mcp_server")
EDGE_TYPES = ("includes", "member_of", "branch_of", "depends_on", "publishes_pkg", "builds_image",
              "deploys", "exposes", "calls_http", "publishes", "consumes", "reads_table",
              "writes_table", "uses_env", "provides_contract", "consumes_contract", "plans",
              "mentions")
ORIGINS = ("llm", "extracted", "declared")           # ascending precedence (D5)
ROLLUP_TYPES = ("depends_on", "calls_http", "consumes")

SCHEMA = """
CREATE TABLE IF NOT EXISTS nodes(id TEXT PRIMARY KEY, type TEXT NOT NULL, name TEXT, repo TEXT,
                                 branch TEXT, attrs TEXT);
CREATE TABLE IF NOT EXISTS edges(src TEXT NOT NULL, dst TEXT NOT NULL, type TEXT NOT NULL, repo TEXT,
                                 branch TEXT, evidence TEXT NOT NULL DEFAULT '', sha TEXT,
                                 origin TEXT NOT NULL, confidence REAL, attrs TEXT,
                                 PRIMARY KEY(src,dst,type,evidence));
CREATE INDEX IF NOT EXISTS edges_dst ON edges(dst);
CREATE INDEX IF NOT EXISTS edges_owner ON edges(repo, branch);
"""
EDGE_COLS = ("src", "dst", "type", "repo", "branch", "evidence", "sha", "origin", "confidence")


def db_path() -> Path:
    return conf.root() / ".knowledge" / ".graph" / "graph.db"


def open_db(path=None):
    """Create the dir + schema if needed and return a sqlite3 connection."""
    p = Path(path) if path else db_path()
    p.parent.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(str(p), timeout=30)
    db.executescript(SCHEMA)
    _migrate(db)
    return db


def _migrate(db):
    """CG-1: databases created before edges.attrs existed gain the column in place."""
    if "attrs" not in {r[1] for r in db.execute("PRAGMA table_info(edges)")}:
        with db:
            db.execute("ALTER TABLE edges ADD COLUMN attrs TEXT")


def _reader(db):
    """(connection, owned) for read-only use: never creates the db. (None, False) if absent."""
    if db is not None:
        return db, False
    if not db_path().is_file():
        return None, False
    return open_db(), True


def _done(db, owned):
    if owned and db is not None:
        db.close()


# --- helpers ------------------------------------------------------------------

_PARAM = re.compile(r"\{[^}/]*\}|<[^>/]*>|(?<=/):[A-Za-z_][\w]*")


def normalise_path(path: str) -> str:
    p = _PARAM.sub("{}", (path or "").strip().split("?", 1)[0])
    if not p.startswith("/"):
        p = "/" + p
    return p.rstrip("/") or "/"


def endpoint_key(method: str, path: str) -> str:
    return f"{(method or 'ANY').strip().upper()} {normalise_path(path)}"


def _check_type(kind, value, allowed):
    if value not in allowed:
        raise ValueError(f"unknown {kind} type: {value!r}")


def _node_type(node_id: str) -> str:
    t = node_id.split(":", 1)[0]
    _check_type("node", t, NODE_TYPES)
    return t


def _ensure_node(db, node_id, repo=None, branch=None, name=None):
    t = _node_type(node_id)
    key = node_id.split(":", 1)[1] if ":" in node_id else ""
    db.execute("INSERT OR IGNORE INTO nodes(id,type,name,repo,branch,attrs) VALUES (?,?,?,?,?,NULL)",
               (node_id, t, name or key, repo, branch))


def _rank(origin):
    return ORIGINS.index(origin) if origin in ORIGINS else -1


def _insert_edge(db, e):
    _check_type("edge", e["type"], EDGE_TYPES)
    _check_type("origin", e.get("origin", "extracted"), ORIGINS)
    _ensure_node(db, e["src"], e.get("repo"), e.get("branch"))
    _ensure_node(db, e["dst"], e.get("repo"), e.get("branch"))
    attrs = e.get("attrs")
    db.execute("INSERT OR REPLACE INTO edges(src,dst,type,repo,branch,evidence,sha,origin,confidence,attrs) "
               "VALUES (?,?,?,?,?,?,?,?,?,?)", (
        e["src"], e["dst"], e["type"], e.get("repo"), e.get("branch"), e.get("evidence") or "",
        e.get("sha"), e.get("origin", "extracted"),
        1.0 if e.get("confidence") is None else float(e["confidence"]),
        json.dumps(attrs, sort_keys=True, ensure_ascii=False) if attrs else None))


# --- writers ------------------------------------------------------------------

def _facts_graph(facts: dict):
    """Pure function: (nodes, edges) for one facts document. nodes = {id: name}."""
    repo, branch, sha = facts["repo"], facts.get("branch") or "", facts.get("sha")
    me = f"repo:{repo}"
    nodes = {me: repo, f"branch:{repo}@{branch}": f"{repo}@{branch}"}
    edges = []

    def edge(dst, typ, evidence, name=None, src=me):
        if dst not in nodes:
            nodes[dst] = name or dst.split(":", 1)[1]
        edges.append({"src": src, "dst": dst, "type": typ, "repo": repo, "branch": branch,
                      "evidence": evidence or "", "sha": sha, "origin": "extracted",
                      "confidence": 1.0})

    edge(me, "branch_of", f"{repo}@{branch}", src=f"branch:{repo}@{branch}")
    pk = facts.get("packages") or {}
    for p in pk.get("publishes") or []:
        edge(f"package:{p.get('ecosystem', '')}/{p['name']}", "publishes_pkg", p.get("evidence"))
    for p in pk.get("depends") or []:
        edge(f"package:{p.get('ecosystem', '')}/{p['name']}", "depends_on", p.get("evidence"))
    im = facts.get("images") or {}
    for i in im.get("builds") or []:
        edge(f"image:{i['name']}", "builds_image", i.get("evidence"))
    for i in im.get("deploys") or []:
        edge(f"image:{i['name']}", "deploys", i.get("evidence"))
    for s in facts.get("services") or []:
        edge(f"service:{repo}/{s['name']}", "exposes", s.get("evidence"))
    for r in facts.get("routes") or []:
        edge(f"endpoint:{endpoint_key(r.get('method'), r.get('path'))}", "exposes", r.get("evidence"))
    tp = facts.get("topics") or {}
    for kind, typ in (("publish", "publishes"), ("subscribe", "consumes")):
        for t in tp.get(kind) or []:
            edge(f"topic:{t.get('system') or 'unknown'}/{t['name']}", typ, t.get("evidence"))
    for t in facts.get("tables") or []:
        typ = "reads_table" if t.get("op") == "read" else "writes_table"   # ddl counts as a write
        edge(f"table:{t['name']}", typ, t.get("evidence"))
    for v in facts.get("env") or []:
        edge(f"env:{v['name']}", "uses_env", v.get("evidence"))
    for m in facts.get("mcp_servers") or []:
        edge(f"mcp_server:{m['name']}", "exposes", m.get("evidence"))
    return nodes, edges


def _load_facts(facts: dict, db=None) -> None:
    """Implementation of load_facts with an optional connection."""
    own = db is None
    db = db or open_db()
    repo, branch = facts["repo"], facts.get("branch") or ""
    nodes, edges = _facts_graph(facts)
    try:
        with db:
            db.execute("DELETE FROM edges WHERE repo=? AND branch=? AND origin='extracted'",
                       (repo, branch))
            db.execute("DELETE FROM nodes WHERE repo=? AND branch=? AND type NOT IN ('repo','workspace',"
                       "'project','plan','contract','memory') AND id NOT IN (SELECT src FROM edges UNION SELECT dst FROM edges)",
                       (repo, branch))
            for nid, name in nodes.items():
                if nid == f"repo:{repo}":
                    _ensure_node(db, nid, repo, None, name)
                else:
                    _ensure_node(db, nid, repo, branch, name)
            for e in edges:
                _insert_edge(db, e)
    finally:
        if own:
            db.close()


def _add_edges(edges: list, db=None) -> None:
    """Upsert edges by primary key; unknown node/edge types or origins raise ValueError.
    Endpoints that are not nodes yet are created from the id prefix."""
    own = db is None
    db = db or open_db()
    try:
        with db:
            for e in edges:
                _insert_edge(db, e)
    finally:
        if own:
            db.close()


# --- readers ------------------------------------------------------------------

_DEFAULT_BRANCH = {}   # keyed by (root, repo): a different LIBRARIAN_ROOT never reuses an answer


def _default_branch(repo):
    key = (str(conf.root()), repo)
    if key not in _DEFAULT_BRANCH:
        try:
            import vault
            _DEFAULT_BRANCH[key] = vault.default_branch(repo)
        except (ImportError, OSError, RuntimeError, ValueError) as e:
            print(f"graph: default branch of {repo} unknown ({e!r}); not cached", file=sys.stderr)
            return ""
    return _DEFAULT_BRANCH[key]


def _on_default(branch, repo):
    return not branch or branch == _default_branch(repo)


def _repo_edges(db):
    """Repo-to-repo edges on the default branch, as dicts."""
    rows = db.execute("SELECT src,dst,type,branch,evidence,origin,attrs FROM edges "
                      "WHERE src LIKE 'repo:%' AND dst LIKE 'repo:%' AND src != dst "
                      "ORDER BY src,dst,type,evidence").fetchall()
    out = []
    for s, d, t, b, ev, o, at in rows:
        if _on_default(b, s[5:]):
            try:
                via = (json.loads(at) or {}).get("via") if at else None
            except ValueError:
                via = None
            out.append({"a": s[5:], "b": d[5:], "type": t, "evidence": ev, "origin": o,
                        "via": via or t})
    return out


def _best(rows, keyf):
    """Group rows by keyf; keep the highest-origin row (first by evidence on ties)."""
    best = {}
    for r in rows:
        k = keyf(r)
        if k not in best or _rank(r["origin"]) > _rank(best[k]["origin"]):
            best[k] = r
    return best


def _edges_for(repo: str, db=None) -> dict:
    """Repo-level rollup on the default branch:
    {"depends_on": [{"repo","via","evidence","origin"}], "used_by": [...]}."""
    out = {"depends_on": [], "used_by": []}
    db, owned = _reader(db)
    if db is None:
        return out
    try:
        rows = [r for r in _repo_edges(db) if r["type"] in ROLLUP_TYPES and repo in (r["a"], r["b"])]
    finally:
        _done(db, owned)
    for key, side, other in (("depends_on", "a", "b"), ("used_by", "b", "a")):
        sel = [r for r in rows if r[side] == repo]
        best = _best(sel, lambda r: (r[other], r["via"]))
        out[key] = [{"repo": o, "via": v, "evidence": r["evidence"], "origin": r["origin"]}
                    for (o, v), r in sorted(best.items())]
    return out


def _edge_dict(row):
    return dict(zip(("src", "dst", "type", "evidence", "origin", "confidence"), row))


def _neighbors(node_id: str, depth: int = 1, types=None, db=None) -> list:
    """Edges reachable from node_id in either direction up to `depth` hops (BFS)."""
    db, owned = _reader(db)
    if db is None:
        return []
    try:
        seen_nodes, frontier, seen_edges, out = {node_id}, [node_id], set(), []
        for _ in range(max(depth, 0)):
            nxt = []
            for n in sorted(frontier):
                q = ("SELECT src,dst,type,evidence,origin,confidence FROM edges "
                     "WHERE (src=? OR dst=?)")
                args = [n, n]
                if types:
                    q += " AND type IN (%s)" % ",".join("?" * len(types))
                    args += list(types)
                for row in db.execute(q + " ORDER BY src,dst,type,evidence", args):
                    k = row[:4]
                    if k not in seen_edges:
                        seen_edges.add(k)
                        out.append(_edge_dict(row))
                    for m in (row[0], row[1]):
                        if m not in seen_nodes:
                            seen_nodes.add(m)
                            nxt.append(m)
            frontier = nxt
        return out
    finally:
        _done(db, owned)


def _impact(node_id: str, depth: int = 2, db=None) -> list:
    """Who is affected if node_id changes: traversal backwards over edges (dst -> src)."""
    db, owned = _reader(db)
    if db is None:
        return []
    try:
        seen, frontier, out = {node_id}, [node_id], []
        for d in range(1, max(depth, 0) + 1):
            found = {}
            for n in sorted(frontier):
                for src, typ in db.execute("SELECT src,type FROM edges WHERE dst=? ORDER BY src,type", (n,)):
                    if src not in seen and src not in found:
                        found[src] = typ
            seen.update(found)
            out += [{"node": n, "depth": d, "via": found[n]} for n in sorted(found)]
            frontier = list(found)
        return out
    finally:
        _done(db, owned)


def _override():
    f = conf.root() / ".knowledge" / "projects.override"
    out = {}
    if f.is_file():
        for line in f.read_text().splitlines():
            line = line.split("#", 1)[0].strip()
            if "=" in line:
                k, v = line.split("=", 1)
                if k.strip() and v.strip():
                    out[k.strip()] = v.strip()
    return out


def _project_of(repo: str, db=None) -> str:
    """Workspace membership > .knowledge/projects.override > name prefix."""
    db, owned = _reader(db)
    if db is not None:
        try:
            row = db.execute("SELECT n.name FROM edges e JOIN nodes n ON n.id=e.src WHERE e.type='includes' "
                             "AND e.src LIKE 'workspace:%' AND e.dst=? ORDER BY e.src LIMIT 1",
                             (f"repo:{repo}",)).fetchone()
        finally:
            _done(db, owned)
        if row and row[0]:
            return row[0]
    return _override().get(repo) or re.split(r"[_-]", repo, maxsplit=1)[0]


def _in_project(db, project, src, dst, erepo, cache):
    repos = {n[5:] for n in (src, dst) if n.startswith("repo:")}
    if erepo:
        repos.add(erepo)
    for r in repos:
        if r not in cache:
            cache[r] = _project_of(r, db)
        if cache[r] == project:
            return True
    return False


def _edge_set_hash(project=None, db=None) -> str:
    """sha256 of the sorted `src|dst|type|evidence|origin` lines; the empty graph hashes b""."""
    db, owned = _reader(db)
    if db is None:
        return hashlib.sha256(b"").hexdigest()
    try:
        rows = db.execute("SELECT src,dst,type,evidence,origin,repo FROM edges").fetchall()
        cache = {}
        lines = sorted(f"{s}|{d}|{t}|{ev}|{o}" for s, d, t, ev, o, r in rows
                       if not project or _in_project(db, project, s, d, r, cache))
    finally:
        _done(db, owned)
    return hashlib.sha256("\n".join(lines).encode()).hexdigest() if lines else hashlib.sha256(b"").hexdigest()


def _export_json(path, db=None) -> None:
    db, owned = _reader(db)
    nodes, edges = [], []
    if db is not None:
        try:
            for r in db.execute("SELECT id,type,name,repo,branch,attrs FROM nodes ORDER BY id"):
                nodes.append(dict(zip(("id", "type", "name", "repo", "branch", "attrs"), r)))
            for r in db.execute("SELECT %s FROM edges ORDER BY src,dst,type,evidence" % ",".join(EDGE_COLS)):
                edges.append(dict(zip(EDGE_COLS, r)))
        finally:
            _done(db, owned)
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps({"nodes": nodes, "edges": edges}, indent=1, sort_keys=True) + "\n")


def _render_edges_md(project=None, db=None) -> str:
    """Sorted lines `- [[a]] → [[b]] — <type> (<evidence>)` for repo-to-repo edges; one line per
    (a,b,type) with the highest origin (D5); llm-only edges get the suffix " (inferred)"."""
    db, owned = _reader(db)
    if db is None:
        return ""
    try:
        rows = _repo_edges(db)
        cache = {}
        if project:
            rows = [r for r in rows if _in_project(db, project, f"repo:{r['a']}", f"repo:{r['b']}", None, cache)]
    finally:
        _done(db, owned)
    lines = []
    for (a, b, t), r in sorted(_best(rows, lambda r: (r["a"], r["b"], r["type"])).items()):
        line = f"- [[{a}]] → [[{b}]] — {t} ({r['evidence']})"
        lines.append(line + (" (inferred)" if r["origin"] == "llm" else ""))
    return "\n".join(lines) + ("\n" if lines else "")


# --- public API (frozen signatures, I-6; the _x variants take an optional connection) ----------

def load_facts(facts: dict) -> None:
    """Load an I-5 facts document; atomically replaces that repo@branch's extracted rows."""
    _load_facts(facts)


def add_edges(edges: list) -> None:
    """Upsert edges by primary key (unknown types raise ValueError; missing nodes are created)."""
    _add_edges(edges)


def edges_for(repo: str) -> dict:
    """Repo-level rollup on the default branch:
    {"depends_on": [{"repo","via","evidence","origin"}], "used_by": [...]}."""
    return _edges_for(repo)


def neighbors(node_id: str, depth: int = 1, types=None) -> list:
    """Edges reachable from node_id in either direction up to `depth` hops (BFS)."""
    return _neighbors(node_id, depth, types)


def impact(node_id: str, depth: int = 2) -> list:
    """Who is affected if node_id changes: [{"node","depth","via"}] following edges backwards."""
    return _impact(node_id, depth)


def project_of(repo: str) -> str:
    """Workspace membership > .knowledge/projects.override > name prefix."""
    return _project_of(repo)


def edge_set_hash(project=None) -> str:
    """sha256 of the sorted edge lines (optionally one project's); the empty graph hashes b""."""
    return _edge_set_hash(project)


def export_json(path) -> None:
    _export_json(path)


def render_edges_md(project=None) -> str:
    """Sorted `- [[a]] → [[b]] — <type> (<evidence>)` lines, D5 precedence, "(inferred)" for llm."""
    return _render_edges_md(project)


# --- CLI ----------------------------------------------------------------------

def _counts(db):
    return (db.execute("SELECT COUNT(*) FROM nodes").fetchone()[0],
            db.execute("SELECT COUNT(*) FROM edges").fetchone()[0])


def _build(repo=None) -> int:
    if conf.flag("LIBRARIAN_NO_GRAPH"):
        print("graph: LIBRARIAN_NO_GRAPH is set, skipping build")
        return 0
    db = open_db()
    try:
        d = conf.root() / ".knowledge" / ".facts"
        for f in sorted(d.glob("*.json")) if d.is_dir() else []:
            try:
                facts = json.loads(f.read_text())
            except (OSError, ValueError) as e:
                print(f"graph: skip {f.name}: {e}", file=sys.stderr)
                continue
            if repo and facts.get("repo") != repo:
                continue
            _load_facts(facts, db)
        n, m = _counts(db)
    finally:
        db.close()
    print(f"graph: {n} nodes, {m} edges")
    return 0


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("build"); p.add_argument("--repo")
    p = sub.add_parser("query"); p.add_argument("node"); p.add_argument("--depth", type=int, default=1)
    sub.add_parser("export")
    a = ap.parse_args(argv)
    if a.cmd == "build":
        return _build(a.repo)
    if a.cmd == "query":
        for r in neighbors(a.node, a.depth):
            print(f"{r['src']} -[{r['type']}]-> {r['dst']} ({r['evidence']}) [{r['origin']}]")
        return 0
    out = conf.root() / ".knowledge" / ".graph" / "graph.json"
    export_json(out)
    print(f"graph: wrote {out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
