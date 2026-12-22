#!/usr/bin/env python3
"""Contract matcher (SLA-12, owner Head B): joins producer and consumer facts across repos into
repo-to-repo graph edges (conventions in graph.py: src=repo:<consumer> dst=repo:<producer>).

    match(repo=None) -> list[dict]     edges with the I-6 columns plus `attrs`
CLI: matcher.py run [--repo X]         match + graph.add_edges; prints `matcher: N edges (type=count ...)`

Inputs: .knowledge/.facts/<repo>@<slug>.json of the DEFAULT branch of every repo. Additionally the
same non-default branch name is paired on both sides when both repos have facts for it and the name
is a watched environment alias (BRANCH_WATCH, e.g. both have `production`); those edges carry
branch=<name> so the graph's default-branch rollup ignores them. `repo` restricts the result to
edges touching that repo (either side) but still joins against all repos.

Joins (consumer -> producer; confidence exact 0.9 / suffix or generic-system 0.7 / name-only 0.5):
  calls_http  http_clients x routes: method-aware (ANY/empty matches any), `{}`-normalised path,
              a full-URL target contributes its path; equal path 0.9, segment-suffix match 0.7;
              generic paths (/health, ...), paths of < 2 segments and self matches are dropped.
  consumes    topics.subscribe x topics.publish: same name; same system 0.9, system `generic`/empty/
              `unknown` on either side 0.7.
  depends_on  packages.depends x packages.publishes (same ecosystem + normalised name) 0.9, via=package;
              images.deploys x images.builds (full name 0.9, basename 0.7) via=image;
              tables read x write/ddl (generic names excluded) 0.7 via=table;
              env var `<STEM>_URL|_HOST` whose stem equals another repo or service name 0.5 via=env.

An edge is the consumer's: `repo` = consumer, `evidence` = the CONSUMER evidence (repo/path:line,
resolved by citecheck), `sha` = the consumer's facts sha, origin `extracted`. graph.add_edges (CG-1) stores the
`attrs` json (via, producer repo, producer_evidence, producers) in edges.attrs. Edges are deduplicated by
(src,dst,type,evidence) keeping the highest confidence and sorted, so runs are deterministic.
The CLI replaces the previous matcher output (extracted repo-to-repo edges with branch not on a
branch: node) so that vanished contracts do not linger. Declared edges (D5) are never touched.
"""
import argparse
import json
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import conf  # noqa: E402
import graph  # noqa: E402
import vault  # noqa: E402

CONF_EXACT, CONF_SUFFIX, CONF_NAME = 0.9, 0.7, 0.5
MAX_PRODUCERS = 4   # a client path hitting more repos than this is a generic API prefix, not a contract

GENERIC_LAST = frozenset({"health", "healthz", "healthcheck", "ping", "metrics", "ready", "readyz",
                          "livez", "live", "status", "version", "favicon.ico", "robots.txt", "index",
                          "index.html", "docs", "openapi.json", "swagger", "login", "logout", "config", "me"})
PREFIX_SEGS = frozenset({"api", "rest", "v1", "v2", "v3", "v4", "internal", "public"})
GENERIC_TABLES = frozenset({"users", "user", "logs", "log", "migrations", "alembic_version", "sessions",
                            "session", "schema_migrations", "accounts", "roles", "permissions",
                            "settings", "config", "tokens", "events", "audit", "audit_log"})
GENERIC_TABLE_PREFIX = ("django_", "auth_", "pg_", "sqlite_", "information_schema")
GENERIC_TOPICS = frozenset({"test", "events", "event", "default", "message", "messages", "topic",
                            "queue", "task", "tasks", "data", "log", "logs"})
GENERIC_SYSTEMS = ("", "generic", "unknown")
BASE_IMAGES = frozenset({"nginx", "redis", "postgres", "mysql", "mariadb", "mongo", "node", "python",
                         "alpine", "ubuntu", "debian", "busybox", "traefik", "rabbitmq", "memcached",
                         "kafka", "zookeeper", "elasticsearch", "golang", "java", "openjdk", "scratch"})


# --- loading ------------------------------------------------------------------

def _facts_dir() -> Path:
    return conf.root() / ".knowledge" / ".facts"


def _watched_names() -> set:
    try:
        import branches
        spec = branches.parse_watch(conf.get("BRANCH_WATCH", branches.DEFAULT_WATCH))
    except (ImportError, AttributeError, ValueError, OSError) as e:
        print(f"matcher: BRANCH_WATCH unreadable ({e!r}); no canonical env pairing", file=sys.stderr)
        return set()
    return {a for _, aliases in spec for a in aliases}


def _default(repo: str, branches_present) -> str:
    try:
        d = vault.default_branch(repo)
    except (OSError, RuntimeError, ValueError) as e:
        print(f"matcher: default branch of {repo} unknown ({e!r}); guessing", file=sys.stderr)
        d = ""
    if d:
        return d
    for guess in ("main", "master"):
        if guess in branches_present:
            return guess
    return sorted(branches_present)[0] if len(branches_present) == 1 else ""


def _load_all() -> dict:
    """{repo: {branch: facts}} for every readable facts file."""
    out = {}
    d = _facts_dir()
    for f in sorted(d.glob("*.json")) if d.is_dir() else []:
        try:
            facts = json.loads(f.read_text())
            out.setdefault(facts["repo"], {})[facts.get("branch") or ""] = facts
        except (OSError, ValueError, KeyError, TypeError) as e:
            print(f"matcher: skip {f.name}: {e}", file=sys.stderr)
    return out


def _worlds(all_facts: dict) -> list:
    """[(branch_label, {repo: facts})]: the default-branch world ('' label) plus one world per watched
    non-default branch name that at least two repos have facts for."""
    default_world, defaults = {}, {}
    for repo, by_branch in all_facts.items():
        d = _default(repo, set(by_branch))
        defaults[repo] = d
        if d in by_branch:
            default_world[repo] = by_branch[d]
    worlds = [("", default_world)]
    watched = _watched_names()
    names = sorted({b for repo, bb in all_facts.items() for b in bb
                    if b and b != defaults[repo] and b in watched})
    for b in names:
        w = {r: bb[b] for r, bb in all_facts.items() if b in bb and b != defaults[r]}
        if len(w) >= 2:
            worlds.append((b, w))
    return worlds


# --- normalisation ------------------------------------------------------------

def _segments(path: str) -> list:
    return [s for s in graph.normalise_path(path).split("/") if s]


def _client_path(target: str):
    t = (target or "").strip()
    if "://" in t:
        t = re.sub(r"^[a-z][\w+.-]*://[^/]*", "", t) or "/"
    elif not t.startswith("/"):
        return None
    return t


def _generic_path(segs: list) -> bool:
    if not segs or segs[-1].lower() in GENERIC_LAST or re.search(r"\.[a-z0-9]{1,5}$", segs[-1].lower()):
        return True   # also static assets (/src/main.tsx, /logo.png)
    return all(s.lower() in PREFIX_SEGS or s == "{}" for s in segs)


def _path_match(c: list, r: list):
    """None, CONF_EXACT or CONF_SUFFIX for client segments c vs route segments r. A `{}` segment only
    pairs with another `{}` (a wildcard against a literal made unrelated short routes such as
    `/catalogue/{}` match any `/x/{}/y`), and a match needs >= 2 equal literal segments, or an exact
    same-length match with >= 1 literal and only `{}` pairs."""
    if len(c) == len(r):
        short, tail = c, r
    else:
        short, long_ = (c, r) if len(c) < len(r) else (r, c)
        tail = long_[len(long_) - len(short):]
    if any(x != y for x, y in zip(short, tail)):
        return None
    literals = sum(1 for x in short if x != "{}")
    if len(c) == len(r):
        return CONF_EXACT if literals >= 1 else None
    return CONF_SUFFIX if literals >= 2 else None


def _method_ok(a, b):
    a, b = (a or "ANY").upper(), (b or "ANY").upper()
    return a == "ANY" or b == "ANY" or a == b


def _pkg(name):
    return re.sub(r"[-_.]+", "-", (name or "").strip().lower())


def _image(name):
    n = (name or "").strip().lower()
    n = n.split("@", 1)[0]
    if ":" in n.rsplit("/", 1)[-1]:
        n = n.rsplit(":", 1)[0]
    return n


def _table(name):
    return (name or "").strip().strip('`"[]').rsplit(".", 1)[-1].strip('`"[]').lower()


def _generic_table(t):
    return len(t) < 3 or t in GENERIC_TABLES or t.startswith(GENERIC_TABLE_PREFIX)


def _flat(name):
    return re.sub(r"[^a-z0-9]", "", (name or "").lower())


# --- joins --------------------------------------------------------------------

class _Acc:
    def __init__(self, branch):
        self.branch, self.edges, self.pairs = branch, {}, {}

    def add(self, consumer, producer, typ, conf_, via, c_ev, p_ev, collapse=False):
        """collapse: keep one edge per (consumer, producer, type, via) - the smallest consumer evidence."""
        if consumer["repo"] == producer["repo"] or not c_ev:
            return
        if collapse:
            self.pairs.setdefault((consumer["repo"], producer["repo"], typ, via), []).append(
                (c_ev, p_ev, consumer, producer, conf_))
            return
        key = (f"repo:{consumer['repo']}", f"repo:{producer['repo']}", typ, c_ev)
        cur = self.edges.get(key)
        p_ev = p_ev or ""
        producers = set(cur["attrs"]["producers"]) if cur else set()
        producers.add(p_ev)
        if cur and (-cur["confidence"], cur["attrs"]["producer_evidence"]) <= (-conf_, p_ev):
            cur["attrs"]["producers"] = sorted(producers)
            return
        self.edges[key] = {
            "src": key[0], "dst": key[1], "type": typ, "repo": consumer["repo"], "branch": self.branch,
            "evidence": c_ev, "sha": consumer.get("sha"), "origin": "extracted", "confidence": conf_,
            "attrs": {"via": via, "producer": producer["repo"], "producer_evidence": p_ev,
                      "producers": sorted(producers)}}

    def flush(self):
        for (_, _, typ, via), rows in sorted(self.pairs.items()):
            c_ev, p_ev, c, p, cf = sorted(rows, key=lambda r: (r[0], r[1] or ""))[0]
            self.add(c, p, typ, cf, via, c_ev, p_ev)
            self.edges[(f"repo:{c['repo']}", f"repo:{p['repo']}", typ, c_ev)]["attrs"]["count"] = len(rows)
        self.pairs = {}


def _join_http(world, acc):
    routes = []
    for p in world.values():
        for r in p.get("routes") or []:
            segs = _segments(r.get("path") or "")
            if not r.get("generic") and not _generic_path(segs) and len(segs) >= 1:
                routes.append((p, r, segs))
    for c in world.values():
        for cl in c.get("http_clients") or []:
            path = _client_path(cl.get("target"))
            if path is None or cl.get("generic"):
                continue
            segs = _segments(path)
            if len(segs) < 2 or _generic_path(segs):
                continue
            hits = []
            for p, r, rsegs in routes:
                if p["repo"] == c["repo"] or not _method_ok(cl.get("method"), r.get("method")):
                    continue
                m = _path_match(segs, rsegs)
                if m and min(len(segs), len(rsegs)) >= 2:
                    hits.append((p, r, m))
            if len({h[0]["repo"] for h in hits}) > MAX_PRODUCERS:
                continue
            for p, r, m in hits:
                acc.add(c, p, "calls_http", m, "http", cl.get("evidence"), r.get("evidence"))


def _join_topics(world, acc):
    pubs = {}
    for p in world.values():
        for t in (p.get("topics") or {}).get("publish") or []:
            n = (t.get("name") or "").strip()
            if n and n.lower() not in GENERIC_TOPICS:
                pubs.setdefault(n, []).append((p, t))
    for c in world.values():
        for t in (c.get("topics") or {}).get("subscribe") or []:
            for p, pt in pubs.get((t.get("name") or "").strip(), []):
                s1, s2 = (t.get("system") or "").lower(), (pt.get("system") or "").lower()
                if s1 == s2 and s1 not in GENERIC_SYSTEMS:
                    conf_ = CONF_EXACT
                elif s1 in GENERIC_SYSTEMS or s2 in GENERIC_SYSTEMS:
                    conf_ = CONF_SUFFIX
                else:
                    continue
                acc.add(c, p, "consumes", conf_, "topic", t.get("evidence"), pt.get("evidence"))


def _join_packages(world, acc):
    pubs = {}
    for p in world.values():
        for e in (p.get("packages") or {}).get("publishes") or []:
            pubs.setdefault(((e.get("ecosystem") or "").lower(), _pkg(e.get("name"))), []).append((p, e))
    for c in world.values():
        for e in (c.get("packages") or {}).get("depends") or []:
            for p, pe in pubs.get(((e.get("ecosystem") or "").lower(), _pkg(e.get("name"))), []):
                acc.add(c, p, "depends_on", CONF_EXACT, "package", e.get("evidence"), pe.get("evidence"))


def _join_images(world, acc):
    full, base = {}, {}
    for p in world.values():
        for e in (p.get("images") or {}).get("builds") or []:
            n = _image(e.get("name"))
            if n:
                full.setdefault(n, []).append((p, e))
                base.setdefault(n.rsplit("/", 1)[-1], []).append((p, e))
    for c in world.values():
        for e in (c.get("images") or {}).get("deploys") or []:
            n = _image(e.get("name"))
            if not n:
                continue
            b = n.rsplit("/", 1)[-1]
            if b in BASE_IMAGES:
                continue
            hits = [(x, CONF_EXACT) for x in full.get(n, [])]
            if not hits:
                hits = [(x, CONF_SUFFIX) for x in base.get(b, [])]
            for (p, pe), cf in hits:
                acc.add(c, p, "depends_on", cf, "image", e.get("evidence"), pe.get("evidence"))


def _join_tables(world, acc):
    writers = {}
    for p in world.values():
        for e in p.get("tables") or []:
            t = _table(e.get("name"))
            if e.get("op") in ("write", "ddl") and not _generic_table(t):
                writers.setdefault(t, []).append((p, e))
    for c in world.values():
        for e in c.get("tables") or []:
            t = _table(e.get("name"))
            if e.get("op") != "read" or _generic_table(t):
                continue
            w = writers.get(t, [])
            if len({p["repo"] for p, _ in w}) > MAX_PRODUCERS:
                continue   # a table name every service has is not a contract
            for p, pe in w:
                acc.add(c, p, "depends_on", CONF_SUFFIX, "table", e.get("evidence"), pe.get("evidence"),
                        collapse=True)


def _join_env(world, acc):
    names = {}   # flat name -> {repo: (facts, evidence of the service entry or '')}
    for p in world.values():
        names.setdefault(_flat(p["repo"]), {})[p["repo"]] = (p, "")
        for s in p.get("services") or []:
            names.setdefault(_flat(s.get("name")), {})[p["repo"]] = (p, s.get("evidence") or "")
    for c in world.values():
        for e in c.get("env") or []:
            m = re.match(r"^(.+?)_(?:URL|HOST)$", e.get("name") or "")
            stem = _flat(m.group(1)) if m else ""
            owners = names.get(stem, {}) if len(stem) >= 4 and stem not in BASE_IMAGES else {}
            if len(owners) == 1:   # `postgres`/`api` service names shared by many compose files are no contract
                p, ev = next(iter(owners.values()))
                acc.add(c, p, "depends_on", CONF_NAME, "env", e.get("evidence"), ev)


# --- public -------------------------------------------------------------------

def match(repo=None) -> list:
    """Edges (graph.add_edges columns + `attrs`) joining producers and consumers across repos."""
    out = {}
    for label, world in _worlds(_load_all()):
        acc = _Acc(label)
        for join in (_join_http, _join_topics, _join_packages, _join_images, _join_tables, _join_env):
            join(world, acc)
        acc.flush()
        for k, e in acc.edges.items():
            if repo and repo not in (e["repo"], e["dst"][5:]):
                continue
            out.setdefault(k + (label,), e)
    return [out[k] for k in sorted(out)]


def _store(edges, repo):
    """Replace the previous matcher output in the graph (extracted repo->repo edges on branch ''
    or an environment branch, no branch: nodes involved) and add the new edges."""
    db = graph.open_db()
    try:
        q = ("DELETE FROM edges WHERE origin='extracted' AND src LIKE 'repo:%' AND dst LIKE 'repo:%' "
             "AND type IN ('depends_on','calls_http','consumes')")
        with db:   # one transaction: a failed insert keeps the previous edges
            if repo:
                db.execute(q + " AND (src=? OR dst=?)", (f"repo:{repo}", f"repo:{repo}"))
            else:
                db.execute(q)
            for e in edges:
                graph._insert_edge(db, e)
    finally:
        db.close()


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("run"); p.add_argument("--repo")
    a = ap.parse_args(argv)
    edges = match(a.repo)
    counts = {}
    for e in edges:
        counts[e["type"]] = counts.get(e["type"], 0) + 1
    summary = " ".join(f"{t}={n}" for t, n in sorted(counts.items()))
    if not conf.flag("LIBRARIAN_NO_GRAPH") and (edges or graph.db_path().is_file()):   # an empty result still clears stale edges
        _store(edges, a.repo)
    print(f"matcher: {len(edges)} edges ({summary})")
    return 0


if __name__ == "__main__":
    sys.exit(main())
