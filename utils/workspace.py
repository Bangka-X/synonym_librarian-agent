#!/usr/bin/env python3
"""Workspaces (SLA-13 detect/members/enroll, SLA-14 ingest; owner Head B).

    detect() -> list[{"name","signal","members":[url...]}]
    members(name) -> list[str]            mirror names (basename without .git)
    member_urls(name) -> list[str]        the member urls/refs as written
    graph_nodes(name) -> {"nodes":[...],"edges":[...]}   data for graph.add_edges (I-6)
    enroll(name=None) -> list[str]        appended member urls (WORKSPACE_AUTO_ENROLL)
    ingest(name=None) -> list[str]        written note paths (type `workspace`) - SLA-14
CLI: workspace.py detect | enroll [name] | ingest [name]

Detection reads the default branch of every mirror through `git ls-tree` / `git show` only (never
checkout or fetch). Signals, in priority order; the first that yields >= 2 DISTINCT member urls wins:
  1. .librarian-workspace.yaml   `members:` list of `org/repo` or git urls
  2. .gitmodules                 `url = ...` lines
  3. root-level shell files      `sync.sh` first, then other *.sh at the root: bash array entries or
                                 `git clone <url>` lines
  4. repos.txt / .repos.input    one url per line
Anti-false-positive heuristic: a script that clones several unrelated third-party repos must not
become a workspace, so the weak signals (any shell file other than sync.sh, repos.txt,
.repos.input) additionally require that at least one member's basename matches ANOTHER mirrored
repo. The strong signals (the yaml, .gitmodules, sync.sh) are accepted on the url count alone.
Stdlib only.
"""
import json
import os
import re
import subprocess
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import conf  # noqa: E402

YAML_FILE = ".librarian-workspace.yaml"
STRONG_SHELL = "sync.sh"
BLOCK_BEGIN = "# --- auto: workspace {} ---"
BLOCK_END = "# --- end auto: workspace {} ---"

_URL_RE = re.compile(r"""(?:(?:https?|ssh|git)://[^\s"'()<>,;\\]+|git@[\w.-]+:[^\s"'()<>,;\\]+)""")
_ORG_REPO_RE = re.compile(r"^[\w.-]+/[\w.-]+$")


# ---------------------------------------------------------------- mirror access (read only)

def _repos_dir() -> Path:
    return conf.root() / ".repositories"


def _git(repo, *args):
    return subprocess.run(["git", "-C", str(_repos_dir() / repo), *args],
                          capture_output=True, text=True)


def _mirrored() -> list:
    d = _repos_dir()
    if not d.is_dir():
        return []
    return sorted(p.name for p in d.iterdir() if p.is_dir() and (p / ".git").exists())


def _default_branch(repo) -> str:
    """Same resolution order as vault.default_branch, computed against the current root."""
    r = _git(repo, "symbolic-ref", "--short", "refs/remotes/origin/HEAD")
    if r.returncode == 0 and r.stdout.strip().startswith("origin/"):
        return r.stdout.strip()[len("origin/"):]
    r = _git(repo, "rev-parse", "--abbrev-ref", "HEAD")
    b = r.stdout.strip()
    if r.returncode == 0 and b and b != "HEAD" and \
            _git(repo, "rev-parse", "--verify", "-q", f"refs/remotes/origin/{b}").returncode == 0:
        return b
    for b in ("main", "master"):
        if _git(repo, "rev-parse", "--verify", "-q", f"refs/remotes/origin/{b}").returncode == 0:
            return b
    return ""


def _ref(repo):
    """(branch, ref, sha) of the default branch tip, or None for a repo without commits."""
    b = _default_branch(repo)
    if not b:
        return None
    ref = f"refs/remotes/origin/{b}"
    r = _git(repo, "rev-parse", "--verify", "-q", ref + "^{commit}")
    if r.returncode != 0:
        return None
    return b, ref, r.stdout.strip()


def _root_files(repo, ref) -> list:
    r = _git(repo, "ls-tree", "--name-only", "-z", ref)
    return [n for n in r.stdout.split("\0") if n] if r.returncode == 0 else []


def _show(repo, ref, path) -> str:
    r = _git(repo, "show", f"{ref}:{path}")
    return r.stdout if r.returncode == 0 else ""


# ---------------------------------------------------------------- url handling

def _norm(url: str) -> str:
    """Comparison key: no scheme/user, no .git, no trailing slash, lower case."""
    u = url.strip().rstrip("/")
    u = re.sub(r"^(?:https?|ssh|git)://", "", u, flags=re.I)
    u = re.sub(r"^[\w.-]+@", "", u)
    u = u.replace(":", "/", 1) if re.match(r"^[\w.-]+:(?!//)", u) else u
    u = re.sub(r"\.git$", "", u.rstrip("/"))
    return u.lower()


def _basename(url: str) -> str:
    u = url.strip().rstrip("/")
    u = re.sub(r"\.git$", "", u)
    return re.split(r"[/:]", u)[-1]


def _git_urls(text: str) -> list:
    """All git urls in text that have an org/repo path, in order."""
    out = []
    for m in _URL_RE.finditer(text):
        u = m.group(0).rstrip(".,")
        path = re.sub(r"^(?:(?:https?|ssh|git)://[^/]+/|git@[\w.-]+:)", "", u)
        if len([s for s in path.split("/") if s]) >= 2:
            out.append(u)
    return out


def _git_url(text: str):
    urls = _git_urls(text)
    return urls[0] if urls else None


# ---------------------------------------------------------------- signal parsers
# Each returns [(url_or_ref, line_number)] in file order.

def _parse_yaml(text):
    out, in_members = [], False
    for i, raw in enumerate(text.splitlines(), 1):
        line = raw.split(" #")[0].rstrip()
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        if re.match(r"^members\s*:\s*$", line):
            in_members = True
            continue
        if in_members:
            m = re.match(r"^\s*-\s*(.+?)\s*$", line)
            if not m:
                if not line.startswith((" ", "\t")):
                    in_members = False
                continue
            val = m.group(1).strip("\"'")
            if _git_url(val) or _ORG_REPO_RE.match(val):
                out.append((val, i))
    return out


def _parse_gitmodules(text):
    out = []
    for i, raw in enumerate(text.splitlines(), 1):
        m = re.match(r"^\s*url\s*=\s*(\S+)\s*$", raw)
        if m and _git_url(m.group(1)):
            out.append((m.group(1), i))
    return out


def _parse_shell(text):
    out, in_array = [], False
    for i, raw in enumerate(text.splitlines(), 1):
        line = raw.strip()
        if line.startswith("#"):
            continue
        if not in_array and re.match(r"^(?:declare\s+-a\s+|local\s+)?\w+\+?=\(", line):
            in_array = True
            line = line.split("(", 1)[1]
        if in_array:
            out.extend((u, i) for u in _git_urls(line.split(")")[0]))
            if ")" in line:
                in_array = False
        elif re.search(r"\bgit\s+clone\b", line):
            u = _git_url(line)
            if u:
                out.append((u, i))
    return out


def _parse_list(text):
    out = []
    for i, raw in enumerate(text.splitlines(), 1):
        line = raw.strip()
        if line and not line.startswith("#"):
            u = _git_url(line)
            if u:
                out.append((u, i))
    return out


def _distinct(entries):
    seen, out = set(), []
    for url, line in entries:
        k = _norm(url)
        if k not in seen:
            seen.add(k)
            out.append((url, line))
    return out


# ---------------------------------------------------------------- detect / members

def _scan(repo, mirrored):
    """Workspace record for one mirrored repo or None:
    {"name","signal","entries":[(url,line)],"branch","sha"}."""
    info = _ref(repo)
    if not info:
        return None
    branch, ref, sha = info
    files = set(_root_files(repo, ref))
    others = {n.lower() for n in mirrored if n != repo}

    cands = []   # (file, parser, strong)
    if YAML_FILE in files:
        cands.append((YAML_FILE, _parse_yaml, True))
    if ".gitmodules" in files:
        cands.append((".gitmodules", _parse_gitmodules, True))
    if STRONG_SHELL in files:
        cands.append((STRONG_SHELL, _parse_shell, True))
    for f in sorted(files):
        if f.endswith(".sh") and f != STRONG_SHELL:
            cands.append((f, _parse_shell, False))
    for f in ("repos.txt", ".repos.input"):
        if f in files:
            cands.append((f, _parse_list, False))

    for fname, parser, strong in cands:
        entries = _distinct(parser(_show(repo, ref, fname)))
        if len(entries) < 2:
            continue
        if not strong and not any(_basename(u).lower() in others for u, _ in entries):
            continue
        return {"name": repo, "signal": fname, "entries": entries, "branch": branch, "sha": sha}
    return None


def _scan_all():
    mirrored = _mirrored()
    return [w for w in (_scan(r, mirrored) for r in mirrored) if w]


def detect() -> list:
    return [{"name": w["name"], "signal": w["signal"], "members": [u for u, _ in w["entries"]]}
            for w in sorted(_scan_all(), key=lambda w: w["name"])]


def _find(name):
    return next((w for w in _scan_all() if w["name"] == name), None)


def member_urls(name: str) -> list:
    w = _find(name)
    return [u for u, _ in w["entries"]] if w else []


def members(name: str) -> list:
    out = []
    for u in member_urls(name):
        b = _basename(u)
        if b not in out:
            out.append(b)
    return out


def graph_nodes(name: str) -> dict:
    """{"nodes":[...],"edges":[...]}: the workspace node, one repo node per member
    (attrs.mirrored) and `includes` edges workspace:<repo> -> repo:<member> (I-6 columns,
    origin 'declared', evidence `<wsrepo>/<file>:<line>`). Pure data, no graph import."""
    w = _find(name)
    if not w:
        return {"nodes": [], "edges": []}
    mirrored = set(_mirrored())
    src = f"workspace:{name}"
    nodes = [{"id": src, "type": "workspace", "name": name, "repo": name, "branch": w["branch"],
              "attrs": json.dumps({"signal": w["signal"]}, sort_keys=True)}]
    edges, seen = [], set()
    for url, line in w["entries"]:
        m = _basename(url)
        if m in seen:
            continue
        seen.add(m)
        nodes.append({"id": f"repo:{m}", "type": "repo", "name": m, "repo": m, "branch": None,
                      "attrs": json.dumps({"mirrored": m in mirrored}, sort_keys=True)})
        edges.append({"src": src, "dst": f"repo:{m}", "type": "includes", "repo": name,
                      "branch": w["branch"], "evidence": f"{name}/{w['signal']}:{line}",
                      "sha": w["sha"], "origin": "declared", "confidence": 1.0})
    return {"nodes": nodes, "edges": edges}


def write_graph(name=None) -> int:
    """Write the includes edges through graph.add_edges. graph is imported lazily (it is
    rewritten independently); returns the number of edges written, 0 when graph is disabled."""
    if conf.flag("LIBRARIAN_NO_GRAPH"):
        return 0
    import graph
    if not hasattr(graph, "NODE_TYPES"):
        return 0
    n = 0
    graph.open_db()
    for w in detect():
        if name and w["name"] != name:
            continue
        edges = graph_nodes(w["name"])["edges"]
        graph.add_edges(edges)
        n += len(edges)
    return n


# ---------------------------------------------------------------- enroll

def _enroll_url(url: str, ws: str):
    """A cloneable url for a member: urls as written; yaml `org/repo` is resolved against the
    host of the workspace repo's own origin. None when that is impossible."""
    if _git_url(url):
        return url
    o = _git(ws, "remote", "get-url", "origin").stdout.strip()
    m = re.match(r"^(https?://[^/]+)/", o) or re.match(r"^(git@[\w.-]+):", o)
    if not m:
        return None
    return f"{m.group(1)}/{url}" if o.startswith("http") else f"{m.group(1)}:{url}"


def _atomic_write(path: Path, data: bytes):
    fd, tmp = tempfile.mkstemp(dir=str(path.parent), prefix=".repos.input.")
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
        if path.exists():
            os.chmod(tmp, path.stat().st_mode & 0o7777)
        os.replace(tmp, path)
    except BaseException:
        if os.path.exists(tmp):
            os.unlink(tmp)
        raise


def _add_to_block(lines, name, urls):
    """lines: file lines with their endings. Returns new lines; touches only the ws block."""
    begin, end = BLOCK_BEGIN.format(name), BLOCK_END.format(name)
    stripped = [ln.strip() for ln in lines]
    new = [u + "\n" for u in urls]
    if begin in stripped:
        b = stripped.index(begin)
        e = stripped.index(end, b + 1) if end in stripped[b + 1:] else None
        if e is None:
            if lines and not lines[-1].endswith("\n"):
                lines = lines[:-1] + [lines[-1] + "\n"]
            return lines + new + [end + "\n"]
        return lines[:e] + new + lines[e:]
    if lines and not lines[-1].endswith("\n"):
        lines = lines[:-1] + [lines[-1] + "\n"]
    return lines + [begin + "\n"] + new + [end + "\n"]


def enroll(name=None) -> list:
    """Append missing workspace members to <root>/.repos.input inside the workspace's auto block.
    Missing = url not present as a line (normalised) and no mirrored repo with that basename."""
    if conf.get_int("WORKSPACE_AUTO_ENROLL", 1) == 0:
        return []
    path = conf.root() / ".repos.input"
    raw = path.read_bytes().decode("utf-8") if path.exists() else ""
    lines = raw.splitlines(keepends=True)
    mirrored = set(_mirrored())
    present = {_norm(ln) for ln in (x.strip() for x in lines) if ln and not ln.startswith("#")}
    added = []
    for w in sorted(_scan_all(), key=lambda w: w["name"]):
        if name and w["name"] != name:
            continue
        todo = []
        for url, _ in w["entries"]:
            full = _enroll_url(url, w["name"])
            if not full or _basename(full) in mirrored or _norm(full) in present:
                continue
            present.add(_norm(full))
            todo.append(full)
        if todo:
            lines = _add_to_block(lines, w["name"], todo)
            added += todo
    if added:
        _atomic_write(path, "".join(lines).encode("utf-8"))
    return added


# ---------------------------------------------------------------- ingest (SLA-14)
# Deterministic parsing of the workspace repo (default branch, git show / ls-tree only), a graph
# update and the note `.knowledge/<ws>/<ws>.workspace.md`. One Claude pass writes the prose
# section, only when the workspace sha changed (or the previous note has no prose).

PROSE_HEADING = "How this workspace fits together"
MEMORY_BODY_MAX = 1024
# Lines that look like secrets are dropped from everything that reaches the note or the graph.
_SECRET_RE = re.compile(
    r"api[_ -]?key|token|passw(?:or)?d|passwd|secret|bearer|private[_ -]?key|credential"
    r"|\bAKIA[0-9A-Z]{12,}|\bsk-[A-Za-z0-9_-]{8,}|\bghp_[A-Za-z0-9]{16,}"
    r"|[=:]\s*[\"']?[A-Za-z0-9+/_-]{32,}={0,2}[\"']?\s*$", re.I)
_MEMORY_RE = re.compile(r"^(?:memory|\.claude/(?:.*/)?memory)/.+\.md$")
_CONTRACT_RE = re.compile(r"^#{3,4}\s+Contract\s+([\w.-]+)\s*:\s*(.+?)\s*(?:→|->)\s*(.+?)\s*$")
_FIELD_RE = re.compile(r"^\s*(?:[-*]\s*)?\**(Kind|Owner|Surface)\**\s*:\**\s*(.*?)\s*$", re.I)
_STATUS_RE = re.compile(r"^\s*(?:[-*]\s*)?\**Status\**\s*:\**\s*(.+?)\s*$", re.I)
_OWNED_EDGE_TYPES = ("includes", "member_of", "plans", "mentions", "provides_contract",
                     "consumes_contract")


def _secret_free(text: str) -> str:
    return "\n".join(ln for ln in text.splitlines() if not _SECRET_RE.search(ln))


def _clean(text) -> str:
    """One line of untrusted text safe to embed in the note: no wikilinks, markers, pipes."""
    t = re.sub(r"\s+", " ", str(text or "")).strip()
    t = t.replace("[[", "[ [").replace("]]", "] ]").replace("<!--", "<! --").replace("|", "\\|")
    return t


def _slug(s: str) -> str:
    return re.sub(r"[^A-Za-z0-9._-]+", "-", s).strip("-").lower() or "x"


def _tree(repo, ref) -> list:
    r = _git(repo, "ls-tree", "-r", "--name-only", "-z", ref)
    return [n for n in r.stdout.split("\0") if n] if r.returncode == 0 else []


def _h1(text):
    for ln in text.splitlines():
        m = re.match(r"^#\s+(.+?)\s*#*\s*$", ln)
        if m:
            return m.group(1)
    return None


def _fm(text):
    """(frontmatter dict, body). Minimal: top-level scalars and one nested level (metadata:)."""
    m = re.match(r"\A---[ \t]*\n(.*?)\n---[ \t]*(?:\n|\Z)", text, re.S)
    if not m:
        return {}, text
    out, parent = {}, None
    for ln in m.group(1).splitlines():
        km = re.match(r"^(\s*)([\w-]+)\s*:\s*(.*?)\s*$", ln)
        if not km:
            continue
        indent, key, val = km.groups()
        val = val.strip("\"'")
        if not indent:
            parent = key if val == "" else None
            out[key] = val if val != "" else {}
        elif parent and isinstance(out.get(parent), dict):
            out[parent][key] = val
    return out, text[m.end():]


def _plan_summary(text):
    title = _h1(text)
    status, goal, seen_title, para = None, [], False, []
    for ln in text.splitlines():
        if not seen_title:
            seen_title = bool(re.match(r"^#\s+", ln))
            continue
        sm = _STATUS_RE.match(ln)
        if sm and status is None:
            status = sm.group(1)
            continue
        if ln.startswith("#"):
            if para:
                break
            continue
        if ln.strip():
            para.append(ln.strip())
        elif para:
            break
    goal = " ".join(para)
    return title, status, goal


def _parse_plans(ws, ref, files, member_names):
    cands = {}      # (state, slug) -> [md paths]
    for p in sorted(files):
        parts = p.split("/")
        if not p.endswith(".md"):
            continue
        if p.startswith("todos/planned/") and len(parts) == 4 and parts[3] == "brief.md":
            cands.setdefault(("planned", parts[2]), []).append(p)
        elif p.startswith("todos/done/") and len(parts) >= 3:
            slug = parts[2][:-3] if len(parts) == 3 else parts[2]
            cands.setdefault(("done", slug), []).append(p)
    plans = []
    for (state, slug), paths in cands.items():
        p = next((x for x in paths if x.endswith("/brief.md")), paths[0])
        text = _show(ws, ref, p)
        title, status, goal = _plan_summary(_secret_free(text))
        mentions = {}
        for i, ln in enumerate(text.splitlines(), 1):
            for m in member_names:
                if m not in mentions and re.search(r"(?<![\w-])%s(?![\w-])" % re.escape(m), ln):
                    mentions[m] = i
        plans.append({"slug": slug, "state": state, "path": p, "title": title or slug,
                      "status": "done" if state == "done" else (status or "planned"),
                      "goal": goal, "mentions": mentions})
    return sorted(plans, key=lambda x: (x["state"] != "planned", x["slug"]))


def _parse_contracts(ws, ref, files):
    out, seen = [], set()
    for p in sorted(files):
        if not (p.startswith("todos/") and p.rsplit("/", 1)[-1].lower() == "contracts.md"):
            continue
        cur = None
        for i, ln in enumerate(_show(ws, ref, p).splitlines(), 1):
            m = _CONTRACT_RE.match(ln)
            if m:
                cid = m.group(1)
                cur = None
                if cid in seen:
                    continue
                seen.add(cid)
                cons = [c.strip(" `*") for c in re.split(r"[,;]", m.group(3)) if c.strip(" `*")]
                cur = {"id": cid, "provider": m.group(2).strip(" `*"), "consumers": cons,
                       "kind": "", "owner": "", "surface": "", "path": p, "line": i}
                out.append(cur)
            elif ln.startswith("#"):
                cur = None
            elif cur:
                f = _FIELD_RE.match(ln)
                if f and not cur[f.group(1).lower()]:
                    cur[f.group(1).lower()] = _secret_free(f.group(2))
    return sorted(out, key=lambda c: c["id"])


def _parse_setup(ws, ref, files):
    headings = []
    if "CLAUDE.md" in files:
        for ln in _show(ws, ref, "CLAUDE.md").splitlines():
            m = re.match(r"^(#{1,2})\s+(.+?)\s*#*\s*$", ln)
            if m:
                headings.append(m.group(2))
    agents, skills = [], []
    for p in files:
        m = re.match(r"^\.claude/agents/([^/]+)\.md$", p)
        if m:
            fm, _ = _fm(_show(ws, ref, p))
            agents.append(fm.get("name") if isinstance(fm.get("name"), str) and fm.get("name")
                          else m.group(1))
        m = re.match(r"^(?:\.claude/)?skills/([^/]+)/SKILL\.md$", p)
        if m:
            fm, _ = _fm(_show(ws, ref, p))
            skills.append(fm.get("name") if isinstance(fm.get("name"), str) and fm.get("name")
                          else m.group(1))
    return {"headings": headings, "agents": sorted(set(agents)), "skills": sorted(set(skills))}


def _truncate(text: str, limit: int) -> str:
    b = text.encode("utf-8")
    return text if len(b) <= limit else b[:limit].decode("utf-8", "ignore").rstrip() + " ..."


def _memory_dirs() -> list:
    out = []
    for d in (conf.get("WORKSPACE_MEMORY_DIRS", "") or "").split(","):
        d = d.strip().strip("/")
        if d and ".." not in d.split("/"):
            out.append(d + "/")
    return out


def _parse_memories(ws, ref, files):
    wanted = {t.strip().lower() for t in
              (conf.get("WORKSPACE_MEMORY_TYPES", "project,reference") or "").split(",") if t.strip()}
    wanted.discard("user")                      # never ingested, whatever the config says
    extra = _memory_dirs()
    out, slugs = [], set()
    for p in sorted(files):
        if p.rsplit("/", 1)[-1] == "MEMORY.md" or not p.endswith(".md"):
            continue
        if not (_MEMORY_RE.match(p) or any(p.startswith(d) for d in extra)):
            continue
        fm, body = _fm(_show(ws, ref, p))
        meta = fm.get("metadata") if isinstance(fm.get("metadata"), dict) else {}
        typ = (meta.get("type") or (fm.get("type") if isinstance(fm.get("type"), str) else "")
               or "").strip().lower()
        if typ not in wanted:
            continue
        stem = p.rsplit("/", 1)[-1][:-3]
        name = fm.get("name") if isinstance(fm.get("name"), str) and fm.get("name") else stem
        slug = base = _slug(name)
        n = 2
        while slug in slugs:
            slug, n = f"{base}-{n}", n + 1
        slugs.add(slug)
        desc = fm.get("description") if isinstance(fm.get("description"), str) else ""
        out.append({"slug": slug, "name": _secret_free(name), "type": typ,
                    "description": _secret_free(desc),
                    "body": _truncate(_secret_free(body).strip(), MEMORY_BODY_MAX), "path": p})
    return sorted(out, key=lambda m: m["slug"])


# --- graph

def _node(nid, name, repo, branch, attrs):
    return {"id": nid, "type": nid.split(":", 1)[0], "name": name, "repo": repo, "branch": branch,
            "attrs": json.dumps(attrs, sort_keys=True)}


def _edge(src, dst, typ, ws, branch, evidence, sha):
    return {"src": src, "dst": dst, "type": typ, "repo": ws, "branch": branch,
            "evidence": evidence, "sha": sha, "origin": "declared", "confidence": 1.0}


def _build_graph(ws, w, member_set, plans, contracts, memories):
    branch, sha = w["branch"], w["sha"]
    wsid = f"workspace:{ws}"
    nodes, edges = [], []
    for p in plans:
        pid = f"plan:{ws}/{p['slug']}"
        nodes.append(_node(pid, p["title"], ws, branch, {
            "intent": True, "status": p["status"], "title": p["title"], "path": p["path"]}))
        edges.append(_edge(wsid, pid, "plans", ws, branch, f"{ws}/{p['path']}:1", sha))
        for m, line in sorted(p["mentions"].items()):
            edges.append(_edge(pid, f"repo:{m}", "mentions", ws, branch,
                               f"{ws}/{p['path']}:{line}", sha))
    for c in contracts:
        cid = f"contract:{ws}/{c['id']}"
        nodes.append(_node(cid, c["id"], ws, branch, {
            "intent": True, "kind": c["kind"], "owner": c["owner"], "surface": c["surface"],
            "provider": c["provider"], "consumers": c["consumers"]}))
        ev = f"{ws}/{c['path']}:{c['line']}"
        if c["provider"] in member_set:
            edges.append(_edge(f"repo:{c['provider']}", cid, "provides_contract", ws, branch, ev, sha))
        for cons in c["consumers"]:
            if cons in member_set:
                edges.append(_edge(f"repo:{cons}", cid, "consumes_contract", ws, branch, ev, sha))
    for m in memories:
        mid = f"memory:{ws}/{m['slug']}"
        nodes.append(_node(mid, m["name"], ws, branch, {
            "type": m["type"], "description": m["description"], "path": m["path"]}))
        edges.append(_edge(mid, wsid, "member_of", ws, branch, f"{ws}/{m['path']}:1", sha))
    return nodes, edges


def _write_graph(ws, plans, contracts, memories, w, member_set):
    """Replace everything the workspace owns in the graph (declared edges with repo=ws and the
    plan/contract/memory nodes under `<ws>/`), then write the fresh set. Idempotent."""
    import graph
    base = graph_nodes(ws)
    nodes, edges = _build_graph(ws, w, member_set, plans, contracts, memories)
    db = graph.open_db()
    try:
        with db:
            qs = ",".join("?" * len(_OWNED_EDGE_TYPES))
            db.execute(f"DELETE FROM edges WHERE repo=? AND origin='declared' AND type IN ({qs})",
                       (ws, *_OWNED_EDGE_TYPES))
            for t in ("plan", "contract", "memory"):
                prefix = f"{t}:{ws}/"
                db.execute("DELETE FROM nodes WHERE substr(id,1,?)=?", (len(prefix), prefix))
            for n in base["nodes"] + nodes:
                verb = "OR IGNORE" if n["type"] == "repo" else "OR REPLACE"
                db.execute(f"INSERT {verb} INTO nodes(id,type,name,repo,branch,attrs) "
                           "VALUES (?,?,?,?,?,?)",
                           (n["id"], n["type"], n["name"], n["repo"], n["branch"], n["attrs"]))
    finally:
        db.close()
    graph.add_edges(base["edges"] + edges)


# --- note

def _note_path(ws) -> Path:
    return conf.root() / ".knowledge" / ws / f"{ws}.workspace.md"


def _has_map(repo) -> bool:
    return (conf.root() / ".knowledge" / repo / f"{repo}.md").is_file()


def _bullets(items, empty="None found."):
    return [f"- {i}" for i in items] if items else [empty]


def _members_block(member_list):
    lines = []
    for m in member_list:
        mirrored = m in _mirrored()
        link = f"[[{m}]]" if _has_map(m) else f"`{m}`"
        lines.append(f"- {link}" + ("" if mirrored else " (not mirrored)"))
    return lines


def _plans_lines(plans):
    out = []
    for state, title in (("planned", "Planned"), ("done", "Done")):
        sel = [p for p in plans if p["state"] == state]
        out += [f"### {title}", ""]
        if not sel:
            out += ["None found.", ""]
            continue
        for p in sel:
            line = f"- **{_clean(p['title'])}** (`{p['slug']}`"
            if state == "planned":
                line += f", status: {_clean(p['status'])}"
            line += ")"
            if p["goal"]:
                line += f": {_clean(_truncate(p['goal'], 240))}"
            out.append(line)
        out.append("")
    return out[:-1]


def _contracts_lines(contracts):
    if not contracts:
        return ["None found."]
    out = ["| Contract | Provider | Consumers | Kind | Owner | Surface |",
           "|---|---|---|---|---|---|"]
    for c in contracts:
        out.append("| " + " | ".join([
            f"`{_clean(c['id'])}`", _clean(c["provider"]), _clean(", ".join(c["consumers"])),
            _clean(c["kind"]), _clean(c["owner"]), _clean(c["surface"])]) + " |")
    return out


def _setup_lines(s):
    out = ["Intent as declared in the workspace repository, not verified behaviour.", ""]
    out += [f"- CLAUDE.md sections: {_clean(', '.join(s['headings'])) or 'none'}",
            f"- Agents: {_clean(', '.join(s['agents'])) or 'none'}",
            f"- Skills: {_clean(', '.join(s['skills'])) or 'none'}"]
    return out


def _memories_lines(memories):
    if not memories:
        return ["None found."]
    out = []
    for m in memories:
        out.append(f"### {_clean(m['name'])} ({m['type']})")
        out.append("")
        if m["description"]:
            out += [_clean(m["description"]), ""]
        if m["body"]:
            out += [("> " + ln).rstrip() for ln in _clean_block(m["body"]).splitlines()]
            out.append("")
    return out[:-1] if out and out[-1] == "" else out


def _clean_block(text: str) -> str:
    return "\n".join(ln.replace("[[", "[ [").replace("]]", "] ]").replace("<!--", "<! --")
                     for ln in text.splitlines())


def _prior(note: Path):
    """(commit, prose) from the existing note; (None, None) without one."""
    if not note.is_file():
        return None, None
    text = note.read_text(encoding="utf-8")
    cm = re.search(r"^commit:\s*(\S+)\s*$", text, re.M)
    pm = re.search(r"^## %s\n\n(.*?)(?=^## |\Z)" % re.escape(PROSE_HEADING), text, re.M | re.S)
    return (cm.group(1) if cm else None), (pm.group(1).strip() if pm else None)


def _prose(ws, member_list, plans, contracts, setup):
    """One Claude pass; None on any failure (the note is then written without prose)."""
    import claude_run
    import render
    try:
        prompt = render.render("workspace", {
            "NAME": ws,
            "MEMBERS": "\n".join(f"- {m}" for m in member_list) or "none",
            "PLANS": "\n".join(f"- [{p['state']}] {_clean(p['title'])}: "
                               f"{_clean(_truncate(p['goal'], 240))}" for p in plans) or "none",
            "CONTRACTS": "\n".join(
                f"- {_clean(c['id'])}: {_clean(c['provider'])} -> {_clean(', '.join(c['consumers']))}"
                f" ({_clean(c['kind'])}; {_clean(c['surface'])})" for c in contracts) or "none",
            "SETUP": f"agents: {', '.join(setup['agents']) or 'none'}; "
                     f"skills: {', '.join(setup['skills']) or 'none'}",
        })
        res = claude_run.run("workspace", prompt,
                             model=conf.get("LIBRARIAN_DECISIONS_MODEL", "haiku"),
                             allowed_tools="", repo=ws, max_turns=1)
    except Exception as exc:  # never crash an ingest because the prose pass failed
        print(f"workspace {ws}: prose pass failed: {exc}", file=sys.stderr)
        return None
    if not res.ok or not (res.text or "").strip():
        print(f"workspace {ws}: prose pass failed (rc={res.returncode})", file=sys.stderr)
        return None
    lines = [ln for ln in res.text.strip().splitlines()
             if not ln.startswith("#") and ln.strip() != "---"]
    text = _clean_block("\n".join(lines)).strip()
    text = re.sub(r"<!--.*?-->", "", text, flags=re.S).strip()
    return text or None


def _render_note(ws, short, member_list, plans, contracts, setup, memories, prose):
    L = ["---", "type: workspace", f"repo: {ws}", f"project: {ws}",
         f"tags: [type/workspace, project/{_slug(ws)}]", f"commit: {short}", "---", "",
         f"# {ws} workspace", "",
         "Members, plans, contracts, agent setup and memories parsed from the workspace "
         "repository. Plans and contracts are intent, not implementation.", "",
         "## Members", ""] + _members_block(member_list) + \
        ["", "## Plans", ""] + _plans_lines(plans) + \
        ["", "## Contracts", ""] + _contracts_lines(contracts) + \
        ["", "## Agent setup", ""] + _setup_lines(setup) + \
        ["", "## Memories", ""] + _memories_lines(memories)
    if prose:
        L += ["", f"## {PROSE_HEADING}", "", prose]
    return "\n".join(L).rstrip() + "\n"


def _write_if_changed(path: Path, text: str) -> bool:
    if path.is_file() and path.read_text(encoding="utf-8") == text:
        return False
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=str(path.parent), prefix=".workspace.")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(text)
        os.chmod(tmp, 0o644)
        os.replace(tmp, path)
    except BaseException:
        if os.path.exists(tmp):
            os.unlink(tmp)
        raise
    return True


def _ingest_one(w) -> list:
    ws = w["name"]
    ref = w["ref"]
    files = set(_tree(ws, ref))
    member_list = []
    for u, _ in w["entries"]:
        b = _basename(u)
        if b not in member_list:
            member_list.append(b)
    plans = _parse_plans(ws, ref, files, member_list)
    contracts = _parse_contracts(ws, ref, files)
    setup = _parse_setup(ws, ref, files)
    memories = _parse_memories(ws, ref, files)

    if not conf.flag("LIBRARIAN_NO_GRAPH"):
        import graph
        if hasattr(graph, "NODE_TYPES"):
            _write_graph(ws, plans, contracts, memories, w, set(member_list))

    note = _note_path(ws)
    short = w["sha"][:7]
    old_commit, old_prose = _prior(note)
    if old_commit == short and old_prose:
        prose = old_prose
    else:
        prose = _prose(ws, member_list, plans, contracts, setup)
    text = _render_note(ws, short, member_list, plans, contracts, setup, memories, prose)
    return [str(note)] if _write_if_changed(note, text) else []


def ingest(name=None) -> list:
    """Ingest every detected workspace (or just `name`); returns the note paths written."""
    written = []
    for w in sorted(_scan_all(), key=lambda w: w["name"]):
        if name and w["name"] != name:
            continue
        info = _ref(w["name"])
        w = dict(w, ref=info[1])
        written += _ingest_one(w)
    return written


# ---------------------------------------------------------------- CLI

def main(argv=None):
    a = list(sys.argv[1:] if argv is None else argv)
    if not a or a[0] not in ("detect", "enroll", "ingest"):
        print(__doc__, file=sys.stderr)
        return 2
    if a[0] == "detect":
        for w in detect():
            print(f"{w['name']}\t{w['signal']}\t{len(w['members'])} members")
    elif a[0] == "enroll":
        for u in enroll(*a[1:2]):
            print(u)
    else:
        ingest(*a[1:2])
    return 0


if __name__ == "__main__":
    sys.exit(main())
