#!/usr/bin/env python3
"""
vault.py — deterministic helpers that keep .knowledge/ a clean Obsidian vault.

Everything that must be *consistent* (filenames, frontmatter, wikilinks, derived
link sections, the top-level index, branch-note lifecycle, the vault check) lives
here instead of in Claude prompts, so it never drifts and costs no Claude turn.
digest.sh / backfill.sh call it; mcp/librarian_core.py mirrors only the filename
conventions.

Layout (vault version 2):
  .knowledge/index.md                              top-level index
  .knowledge/connections.md                        cross-project edges ([[a]] → [[b]])
  .knowledge/<proj>/<proj>.overview.md             project overview
  .knowledge/<repo>/<repo>.md                      repo map (baseline = default branch)
  .knowledge/<repo>/<repo>.decisions.md            decision log
  .knowledge/<repo>/branches/<repo>@<slug>.md      env: full map; feature: delta
  .knowledge/<proj>/branches/<proj>@<slug>.md      cross-repo branch group (phase 4)

Usage: python3 utils/vault.py <command> [args]   (see `--help`)
"""

import argparse
import fnmatch
import hashlib
import os
import re
import shutil
import subprocess
import sys
import time
from datetime import date, datetime, timedelta
from pathlib import Path

ROOT = Path(os.environ.get("LIBRARIAN_ROOT") or Path(__file__).resolve().parent.parent)
K = ROOT / ".knowledge"
REPOS = ROOT / ".repositories"
VERSION = "2"
VERSION_FILE = K / ".vault-version"
TODAY = date.today().isoformat()


# --- config (librarian.conf, env wins) ----------------------------------------

def conf(key, default):
    val = os.environ.get(key)
    if val:
        return val
    f = ROOT / "librarian.conf"
    if f.exists():
        pat = re.compile(re.escape(key) + r':?=["\']?([^"\'}\s]+)')
        for line in f.read_text().splitlines():
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            m = pat.search(line)
            if m:
                return m.group(1)
    return default


def conf_int(key, default):
    try:
        return int(conf(key, str(default)))
    except ValueError:
        return default


# --- names and paths ----------------------------------------------------------

def project_of(name):
    return re.split(r"[_-]", name, maxsplit=1)[0]


def slug(branch):
    """Filename-safe, Obsidian-safe branch slug. '/' -> '__'; names with characters Obsidian
    forbids in links/filenames (# | ^ [ ] \\ : * ? " < > whitespace) or that already contain
    '__' get a sanitized form plus a short hash, so distinct branches never share a note.
    Keep in sync with librarian_core._slug."""
    base = branch.replace("/", "__")
    if re.search(r'[#|^\[\]\\:*?"<>\s]', branch) or "__" in branch:
        safe = re.sub(r'[#|^\[\]\\:*?"<>\s]', "_", base)
        return f"{safe}-{hashlib.sha1(branch.encode()).hexdigest()[:6]}"
    return base


def map_file(repo):
    return K / repo / f"{repo}.md"


def decisions_file(repo):
    return K / repo / f"{repo}.decisions.md"


def overview_file(proj):
    return K / proj / f"{proj}.overview.md"


def branch_dir(repo):
    return K / repo / "branches"


def branch_file(repo, branch):
    return branch_dir(repo) / f"{repo}@{slug(branch)}.md"


def knowledge_dirs():
    if not K.is_dir():
        return []
    return sorted(d for d in K.iterdir() if d.is_dir() and not d.name.startswith("."))


def repo_names():
    """Repos that have a map (new layout)."""
    return [d.name for d in knowledge_dirs() if map_file(d.name).is_file()]


def project_members():
    groups = {}
    for r in repo_names():
        groups.setdefault(project_of(r), []).append(r)
    return groups


def projects_with_overview():
    return {d.name for d in knowledge_dirs() if overview_file(d.name).is_file()}


def read(p):
    return Path(p).read_text(encoding="utf-8")


def write_if_changed(p, text):
    p = Path(p)
    if p.exists() and p.read_text(encoding="utf-8") == text:
        return False
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_name(f"{p.name}.{os.getpid()}.tmp")   # unique: parallel workers share index.md
    tmp.write_text(text, encoding="utf-8")
    os.replace(tmp, p)
    return True


# --- frontmatter --------------------------------------------------------------

FM_RE = re.compile(r"\A---[ \t]*\n(.*?)\n---[ \t]*(?:\n|\Z)", re.S)


def split_fm(text):
    """-> (ordered [(key, [lines])], body). Continuation lines stick to their key."""
    m = FM_RE.match(text)
    if not m:
        return [], text
    entries = []
    for line in m.group(1).split("\n"):
        km = re.match(r"^([A-Za-z_][\w-]*):(?:\s|$)", line)
        if km or not entries:
            entries.append((km.group(1) if km else "", [line]))
        else:
            entries[-1][1].append(line)
    return entries, text[m.end():]


def unquote(v):
    v = v.strip()
    if len(v) >= 2 and v[0] == v[-1] == '"':
        return re.sub(r'\\(.)', r'\1', v[1:-1])
    if len(v) >= 2 and v[0] == v[-1] == "'":
        return v[1:-1].replace("''", "'")
    return v


def fm_get(entries, key):
    for k, lines in entries:
        if k == key:
            v = lines[0].split(":", 1)[1].strip()
            if re.fullmatch(r"[>|][+-]?", v):          # block scalar: fold continuation lines
                return " ".join(l.strip() for l in lines[1:] if l.strip())
            return unquote(v)
    return None


def yq(v):
    """Quote a scalar for YAML when needed (summaries often contain ': ')."""
    v = str(v).strip()
    if v == "" or re.search(r":(\s|$)|\s#", v) or v[0] in "[]{}&*!|>'\"%@`#,?" or v.endswith(":"):
        return '"' + v.replace("\\", "\\\\").replace('"', '\\"') + '"'
    return v


def build_fm(entries, order, updates):
    """Apply updates {key: raw-yaml-value or None to drop}; emit in `order` first."""
    d = {k: lines for k, lines in entries if k}
    for k, v in updates.items():
        if v is None:
            d.pop(k, None)
        else:
            d[k] = [f"{k}: {v}"]
    keys = [k for k in order if k in d] + [k for k, _ in entries if k and k not in order]
    seen, out = set(), ["---"]
    for k in keys:
        if k in seen:
            continue
        seen.add(k)
        out.extend(d[k])
    out.append("---")
    return "\n".join(out) + "\n"


def tag_safe(s):
    return re.sub(r"[^\w/-]", "-", s)


def short_alias(repo):
    proj = project_of(repo)
    rest = repo[len(proj) + 1:] if len(repo) > len(proj) else ""
    return rest or None


# --- wikilinks, code masking --------------------------------------------------

WL = re.compile(r"\[\[([^\]\|#\n]+?)(?:#[^\]\|\n]*)?(?:\|[^\]\n]*)?\]\]")


def mask_code(text):
    """Blank out fenced and inline code so [[ ]] inside it is not treated as a link."""
    out, fence = [], False
    for line in text.split("\n"):
        if re.match(r"^\s*(```|~~~)", line):
            fence = not fence
            out.append("")
            continue
        out.append("" if fence else re.sub(r"`[^`\n]*`", "", line))
    return "\n".join(out)


# --- legacy -> wikilink body conversion --------------------------------------

LEGACY_LINK = re.compile(
    r"\[([^\]]*)\]\((?:\.\./|\./)?([^)/\s]+)/(index|decisions|overview)\.md\)")
LEGACY_TOP = re.compile(r"\[([^\]]*)\]\((connections|index)\.md\)")


def convert_legacy_links(text):
    def sub(m):
        label, name, kind = m.group(1), m.group(2), m.group(3)
        target = {"index": name, "decisions": f"{name}.decisions",
                  "overview": f"{name}.overview"}[kind]
        return f"[[{target}]]"
    text = LEGACY_LINK.sub(sub, text)
    return LEGACY_TOP.sub(lambda m: f"[[{m.group(2)}]]", text)


# --- generated blocks ---------------------------------------------------------

def strip_block(text, name):
    return re.sub(r"\n?<!-- vault:%s -->.*?<!-- /vault:%s -->\n?" % (name, name),
                  "\n", text, flags=re.S)


def branch_notes(repo):
    """[(branch, kind, status, path)] read from branch-note frontmatter."""
    out = []
    d = branch_dir(repo)
    if not d.is_dir():
        return out
    for f in sorted(d.glob(f"{repo}@*.md")):
        e, _ = split_fm(read(f))
        b = fm_get(e, "branch")
        if b:
            out.append((b, fm_get(e, "kind") or "feature", fm_get(e, "status") or "active", f))
    return out


def branches_line(repo):
    notes = [n for n in branch_notes(repo) if n[2] in ("active", "stale")]
    if not notes:
        return ""
    def link(b):
        return f"[[{repo}@{slug(b)}|{b.replace('|', '¦')}]]"
    env = [link(b) for b, k, s, _ in notes if k == "env"]
    feat = [link(b) for b, k, s, _ in notes if k == "feature"]
    parts = []
    base = default_branch(repo)
    if base:   # the default branch has no note (its map is this note) but is always listed
        parts.append(f"baseline: {base} (default)")
    if env:
        parts.append("env: " + ", ".join(env))
    if feat:
        parts.append("features: " + ", ".join(feat))
    return "Branches (baseline = default branch): " + " · ".join(parts)


def apply_blocks(repo, deps, used_by):
    """Idempotently (re)write the generated header (project uplink + Branches) and
    the trailing Connections section of a repo map. Returns True if the file changed."""
    p = map_file(repo)
    text = read(p)
    text = re.sub(r"(?m)^Part of project \*\*.*\n?", "", text)
    text = strip_block(text, "header")
    text = strip_block(text, "connections")
    text = convert_legacy_links(text)

    proj = project_of(repo)
    head = []
    if overview_file(proj).is_file():
        head.append(f"Part of project **{proj}** — [[{proj}.overview|{proj}]].")
    bl = branches_line(repo)
    if bl:
        head.append(bl)
    if head:
        block = "<!-- vault:header -->\n" + "\n".join(head) + "\n<!-- /vault:header -->"
        m = re.search(r"(?m)^# .*$", text)
        if m:
            text = text[:m.end()] + "\n\n" + block + "\n\n" + text[m.end():].lstrip("\n")
        else:
            e, body = split_fm(text)
            fm_end = len(text) - len(body)
            text = text[:fm_end] + block + "\n\n" + body.lstrip("\n")
    text = text.rstrip("\n") + "\n"
    if deps or used_by:
        lines = ["<!-- vault:connections -->", "## Connections", ""]
        if deps:
            lines.append("Depends on: " + ", ".join(f"[[{r}]]" for r in sorted(deps)))
        if used_by:
            lines.append("Used by: " + ", ".join(f"[[{r}]]" for r in sorted(used_by)))
        lines.append("<!-- /vault:connections -->")
        text += "\n" + "\n".join(lines) + "\n"
    text = re.sub(r"\n{3,}", "\n\n", text)
    return write_if_changed(p, text)


# --- default branch -----------------------------------------------------------

def git(repo, *args, check=False):
    r = subprocess.run(["git", "-C", str(REPOS / repo), *args],
                       capture_output=True, text=True)
    if check and r.returncode:
        raise RuntimeError(r.stderr.strip())
    return r


def default_branch(repo):
    """Default branch from origin/HEAD; else the mirror's checked-out branch."""
    r = git(repo, "symbolic-ref", "--short", "refs/remotes/origin/HEAD")
    if r.returncode == 0 and r.stdout.strip().startswith("origin/"):
        return r.stdout.strip()[len("origin/"):]
    r = git(repo, "rev-parse", "--abbrev-ref", "HEAD")
    b = r.stdout.strip()
    if r.returncode == 0 and b and b != "HEAD":
        if git(repo, "rev-parse", "--verify", "-q", f"refs/remotes/origin/{b}").returncode == 0:
            return b
    for b in ("main", "master"):
        if git(repo, "rev-parse", "--verify", "-q", f"refs/remotes/origin/{b}").returncode == 0:
            return b
    return ""


# --- map normalisation --------------------------------------------------------

MAP_ORDER = ["type", "repo", "project", "default-branch", "tags", "aliases",
             "commit", "indexed", "provisional", "summary"]


def normalize_map(repo):
    p = map_file(repo)
    text = read(p)
    entries, body = split_fm(text)
    proj = project_of(repo)
    tags = [f"type/repo-map", f"project/{tag_safe(proj)}"]
    if fm_get(entries, "provisional") == "true":
        tags.append("status/provisional")
    upd = {"type": "repo-map", "repo": repo, "project": proj,
           "tags": "[" + ", ".join(tags) + "]"}
    al = short_alias(repo)
    upd["aliases"] = ("[" + yq(al) + "]") if al else None
    db = default_branch(repo) if (REPOS / repo / ".git").exists() else ""
    if db:
        upd["default-branch"] = yq(db)
    s = fm_get(entries, "summary")
    if s is not None:
        upd["summary"] = yq(s)
    fm = build_fm(entries, MAP_ORDER, upd)
    new = fm + body
    changed = write_if_changed(p, new)
    return apply_blocks(repo, *edges_for(repo)) or changed


def decisions_header(repo):
    proj = project_of(repo)
    return ("---\ntype: decisions\nrepo: %s\nproject: %s\ntags: [type/decisions, project/%s]\n---\n"
            "# %s — decision log\n\nBaseline map: [[%s]]. Newest entries first.\n\n"
            "<!-- entries -->\n\n") % (repo, proj, tag_safe(proj), repo, repo)


ENTRIES_MARK = "<!-- entries -->"


def normalize_decisions(repo):
    p = decisions_file(repo)
    text = read(p)
    if ENTRIES_MARK in text:
        return False
    _, body = split_fm(text)
    return write_if_changed(p, decisions_header(repo) + body.lstrip("\n"))


def decisions_prepend(repo, pending):
    entry = read(pending).strip("\n")
    if not entry:
        return
    p = decisions_file(repo)
    if not p.exists():
        write_if_changed(p, decisions_header(repo) + entry + "\n")
        return
    normalize_decisions(repo)
    text = read(p)
    i = text.index(ENTRIES_MARK) + len(ENTRIES_MARK)
    write_if_changed(p, text[:i] + "\n\n" + entry + "\n" + text[i:])


OVERVIEW_ORDER = ["type", "project", "tags", "built", "provisional", "summary"]


def normalize_overview(proj):
    p = overview_file(proj)
    entries, body = split_fm(read(p))
    upd = {"type": "project-overview", "project": proj,
           "tags": f"[type/project-overview, project/{tag_safe(proj)}]"}
    s = fm_get(entries, "summary")
    if s is not None:
        upd["summary"] = yq(s)
    body = convert_legacy_links(body)
    return write_if_changed(p, build_fm(entries, OVERVIEW_ORDER, upd) + body)


CONN_ORDER = ["type", "tags", "edges", "built", "summary"]


def normalize_connections(mechanical=False):
    p = K / "connections.md"
    if not p.is_file():
        return False
    entries, body = split_fm(read(p))
    upd = {"type": "connections", "tags": "[type/connections]"}
    if mechanical:
        upd["edges"] = "mechanical"
    return write_if_changed(p, build_fm(entries, CONN_ORDER, upd) + convert_legacy_links(body))


# --- edges: [[a]] → [[b]] -----------------------------------------------------

ARROW = re.compile(r"\s*(<->|↔|→|->)\s*")
BOLD_EDGE = re.compile(r"^\s*(?:[-*]|\d+\.)\s+\*\*(.+?)\*\*")
BULLET = re.compile(r"^(\s*(?:[-*]|\d+\.)\s+)")


def edge_span(line):
    """The part of an edge bullet holding `src <arrow> dst` (before the description).
    Only list items count, so prose that merely contains an arrow is ignored."""
    m = BOLD_EDGE.match(line)
    if m and ARROW.search(m.group(1)):
        return m.group(1)
    b = BULLET.match(line)
    if not b:
        return None
    s = line[b.end():]
    a = ARROW.search(s)
    if not a:
        return None
    rest = s[a.end():]
    ends = [i for i in (rest.find(": "), rest.find(" — "), rest.find(" ("), rest.find("\t")) if i >= 0]
    return s[:a.end() + (min(ends) if ends else len(rest))]


def parse_edges(text, repos):
    edges = set()
    for line in mask_code(text).split("\n"):
        span = edge_span(line)
        if not span:
            continue
        parts = re.split(r"\s*(<->|↔|→|->)\s*", span)        # a, arrow, b, arrow, c ...
        for i in range(0, len(parts) - 2, 2):             # chains: a→b→c gives a→b and b→c
            srcs = [m.group(1) for m in WL.finditer(parts[i])]
            dsts = [m.group(1) for m in WL.finditer(parts[i + 2])]
            for s in srcs:
                for d in dsts:
                    if s in repos and d in repos and s != d:
                        edges.add((s, d))
                        if parts[i + 1] in ("<->", "↔"):
                            edges.add((d, s))
    return edges


_EDGE_CACHE = {}


def all_edges():
    key = tuple(sorted(repo_names()))
    if _EDGE_CACHE.get("key") == key:
        return _EDGE_CACHE["edges"]
    repos = set(key)
    edges = set()
    sources = [K / "connections.md"] + [overview_file(p) for p in projects_with_overview()]
    for f in sources:
        if f.is_file():
            edges |= parse_edges(read(f), repos)
    _EDGE_CACHE.update(key=key, edges=edges)
    return edges


GRAPH_DB = K / ".graph" / "graph.db"


def edges_for(repo):
    """(depends_on, used_by) repo sets. Fed by graph.edges_for (I-6) once the graph db exists
    (and LIBRARIAN_NO_GRAPH is unset); otherwise parsed from the [[a]] → [[b]] edge lines."""
    if GRAPH_DB.is_file() and conf("LIBRARIAN_NO_GRAPH", "") in ("", "0"):
        import graph   # lazy: utils/graph.py (I-6)
        r = graph.edges_for(repo)
        return ({x["repo"] for x in r.get("depends_on", [])},
                {x["repo"] for x in r.get("used_by", [])})
    e = all_edges()
    return ({d for s, d in e if s == repo}, {s for s, d in e if d == repo})


TOKEN = re.compile(r"[A-Za-z0-9][\w.\-]*(?:/[\w.\-\\*]+)*")


def linkify_span(span, repos, projs):
    span = span.replace("`", "")

    def sub(m):
        t = m.group(0)
        parts = t.split("/")
        last = parts[-1].replace("\\*", "*")
        if last in repos:
            return f"[[{last}]]"
        if last == "*" and len(parts) > 1 and parts[0] in projs:
            return f"[[{parts[0]}.overview|{parts[0]}]]"
        if t in projs:
            return f"[[{t}.overview|{t}]]"
        return t
    return TOKEN.sub(sub, span)


def linkify_edges(text, repos, projs, only_section=None):
    out, sect = [], ""
    fence = False
    for line in text.split("\n"):
        if re.match(r"^\s*(```|~~~)", line):
            fence = not fence
        h = re.match(r"^#{1,6}\s+(.*)", line)
        if h and not fence:
            sect = h.group(1)
        if (not fence and "[[" not in line and (only_section is None or only_section in sect)):
            span = edge_span(line)
            if span and line.count(span):
                line = line.replace(span, linkify_span(span, repos, projs), 1)
        out.append(line)
    return "\n".join(out)


def linkify_roster(text, repos, projs, members):
    def sub(m):
        name = m.group(2)
        if name in projs:
            return f"{m.group(1)}[[{name}.overview|{name}]]"
        if len(members.get(name, [])) == 1:
            return f"{m.group(1)}[[{members[name][0]}|{name}]]"
        return m.group(0)
    return re.sub(r"(?m)^(\s*-\s+)\*\*([\w.\-]+)\*\*(?=\s*[—-])", sub, text)


# --- top-level index ----------------------------------------------------------

def cell(s):
    return s.replace("|", "\\|").replace("\n", " ")


def build_index():
    groups = project_members()
    ovs = projects_with_overview()
    conn = (K / "connections.md").is_file()
    L = ["---", "type: index", "tags: [type/index]", f"built: {TODAY}", "---",
         "# Knowledge Base", "",
         "Curated, Claude-generated knowledge for the mirrored repos, grouped by",
         "project. Start at a project overview to orient across a family, open a",
         "per-repo map or decision log to drill in, then CONFIRM in .repositories/",
         "and cite the real source line. These are derived, not truth.", "",
         f"_Last built: {TODAY}_", ""]
    if conn:
        L += ["**Cross-project integration graph:** [[connections]]", ""]
    for proj in sorted(groups):
        L.append(f"## Project: [[{proj}.overview|{proj}]]" if proj in ovs else f"## Project: {proj}")
        L += ["", "| Repo | Summary | History | Branches |", "|---|---|---|---|"]
        for r in sorted(groups[proj]):
            e, _ = split_fm(read(map_file(r)))
            summ = fm_get(e, "summary") or "(no summary)"
            hist = f"[[{r}.decisions]]" if decisions_file(r).is_file() else "—"
            notes = [n for n in branch_notes(r) if n[2] in ("active", "stale")]
            env = sum(1 for n in notes if n[1] == "env")
            feat = len(notes) - env
            br = " · ".join(x for x in (f"{env} env" if env else "", f"{feat} feat" if feat else "") if x) or "—"
            L.append(f"| [[{r}]] | {cell(summ)} | {hist} | {br} |")
        L.append("")
    write_if_changed(K / "index.md", "\n".join(L) + "\n")


# --- sync: every derived link, block and index --------------------------------

def sync_all():
    _EDGE_CACHE.clear()
    changed = 0
    for r in repo_names():
        if apply_blocks(r, *edges_for(r)):
            changed += 1
    build_index()
    return changed


# --- migration (legacy layout -> version 2) -----------------------------------

def migrate():
    if not K.is_dir():
        print("no .knowledge/ — nothing to migrate")
        return
    renamed = 0
    for d in knowledge_dirs():
        for old, new in (("index.md", f"{d.name}.md"),
                         ("decisions.md", f"{d.name}.decisions.md"),
                         ("overview.md", f"{d.name}.overview.md")):
            src, dst = d / old, d / new
            if src.is_file() and not dst.exists():
                src.rename(dst)
                renamed += 1
            elif src.is_file() and dst.exists():
                print(f"  warn: both {src} and {dst} exist; leaving {src}")
    print(f"renamed {renamed} files")

    for r in repo_names():
        normalize_map(r)
        if decisions_file(r).is_file():
            normalize_decisions(r)
    for proj in projects_with_overview():
        normalize_overview(proj)

    repos, projs = set(repo_names()), projects_with_overview()
    conn = K / "connections.md"
    if conn.is_file() and "type: connections" not in read(conn):
        e, body = split_fm(read(conn))
        body = linkify_roster(body, repos, projs, project_members())
        body = linkify_edges(body, repos, projs)
        write_if_changed(conn, (build_fm(e, CONN_ORDER, {}) if e else "") + body)
        normalize_connections(mechanical=True)
    for proj in projs:
        f = overview_file(proj)
        write_if_changed(f, linkify_edges(read(f), repos, projs, only_section="flow"))

    sync_all()
    ensure_graph_config()
    VERSION_FILE.write_text(VERSION + "\n")
    print("migrated to vault version", VERSION)


GRAPH = """{
  "search": "-tag:#type/decisions -tag:#type/branch",
  "showTags": false,
  "showAttachments": false,
  "hideUnresolved": false,
  "showOrphans": false,
  "colorGroups": [
    {"query": "tag:#type/repo-map", "color": {"a": 1, "rgb": 5431378}},
    {"query": "tag:#type/project-overview", "color": {"a": 1, "rgb": 14701138}},
    {"query": "tag:#type/connections", "color": {"a": 1, "rgb": 14431557}},
    {"query": "tag:#type/index", "color": {"a": 1, "rgb": 9807270}}
  ]
}
"""


def ensure_graph_config():
    """Ship default graph settings only when the user has no .obsidian config."""
    ob = K / ".obsidian"
    if ob.exists():
        return
    ob.mkdir()
    (ob / "graph.json").write_text(GRAPH)


def ensure():
    """Guard for scripts that write the vault: 0 if .knowledge/ is (or can safely
    become) version 2; 3 if it still holds the legacy layout and needs `migrate`."""
    K.mkdir(parents=True, exist_ok=True)
    if VERSION_FILE.is_file():
        return 0
    legacy = [d for d in knowledge_dirs() if (d / "index.md").is_file()
              or (d / "overview.md").is_file()]
    if legacy:
        print("error: .knowledge/ uses the legacy layout (index.md/decisions.md/overview.md).\n"
              "Stop the sync loop and any backfill, then run:  python3 utils/vault.py migrate",
              file=sys.stderr)
        return 3
    VERSION_FILE.write_text(VERSION + "\n")
    return 0


# --- check ---------------------------------------------------------------------

def all_md():
    out = []
    if not K.is_dir():
        return out
    for dirpath, dirnames, files in os.walk(K):
        dirnames[:] = sorted(d for d in dirnames if not d.startswith("."))
        out += [Path(dirpath) / f for f in files if f.endswith(".md")]
    return out


# Note types and generated blocks the vault knows (I-12). `workspace` and `promotion` notes and
# the `promotion` / `graph` blocks are written by later items; check must accept them now.
KNOWN_TYPES = {"repo-map", "decisions", "project-overview", "connections", "index", "branch",
               "workspace", "promotion"}
KNOWN_BLOCKS = ("header", "connections", "divergence", "promotion", "graph")


def check_note_shape(f, text):
    """Warnings/errors for the frontmatter type and the generated blocks of one note."""
    warns, errors = [], []
    e, _ = split_fm(text)
    t = fm_get(e, "type")
    if t and t not in KNOWN_TYPES:
        warns.append(f"{f.relative_to(K)}: unknown note type '{t}'")
    for b in KNOWN_BLOCKS:
        opens = len(re.findall(r"<!-- vault:%s -->" % b, text))
        closes = len(re.findall(r"<!-- /vault:%s -->" % b, text))
        if opens != closes:
            errors.append(f"{f.relative_to(K)}: unbalanced <!-- vault:{b} --> block")
    return warns, errors


def check():
    files = all_md()
    errors, warns = [], []
    for f in files:
        w, e = check_note_shape(f, read(f))
        warns += w
        errors += e
    by_base = {}
    for f in files:
        by_base.setdefault(f.stem, []).append(f)
    for b, fs in sorted(by_base.items()):
        if len(fs) > 1:
            errors.append(f"duplicate basename '{b}': " + ", ".join(str(x.relative_to(K)) for x in fs))
    lower = {}
    for b in by_base:
        lower.setdefault(b.lower(), []).append(b)
    for lb, names in sorted(lower.items()):
        if len(names) > 1:
            warns.append("names differ only by case (ambiguous in Obsidian): " + ", ".join(sorted(names)))
    for f in files:
        text = mask_code(read(f))
        for m in WL.finditer(text):
            t = m.group(1).strip()
            base = t.split("/")[-1]
            if base.endswith(".md"):
                base = base[:-3]
            if base in by_base:
                continue
            if base.lower() in lower:
                warns.append(f"{f.relative_to(K)}: [[{t}]] matches only case-insensitively")
                continue
            errors.append(f"{f.relative_to(K)}: unresolved link [[{t}]]")
    for w in warns:
        print("warn:", w)
    for e in errors:
        print("ERROR:", e)
    print(f"vault check: {len(files)} notes, {len(errors)} error(s), {len(warns)} warning(s)")
    return 1 if errors else 0


# --- branches -----------------------------------------------------------------

def env_pattern_match(name):
    pats = [p for p in conf("BRANCH_ENV_PATTERN",
                            "production|staging|development|dev|release*").split("|") if p]
    return any(fnmatch.fnmatchcase(name, p) for p in pats)


SKIP_PATTERNS = ("dependabot/*", "renovate/*")


def remote_branches(repo):
    """{name: (sha_short, commit_unix)} for origin/*, minus origin/HEAD."""
    r = git(repo, "for-each-ref", "--format=%(refname:short)%09%(objectname:short=7)%09%(committerdate:unix)",
            "refs/remotes/origin")
    out = {}
    for line in r.stdout.splitlines():
        ref, sha, ts = line.split("\t")
        if not ref.startswith("origin/") or ref == "origin/HEAD":
            continue
        out[ref[len("origin/"):]] = (sha, int(ts or 0))
    return out


def is_ancestor(repo, a, b):
    return git(repo, "merge-base", "--is-ancestor", a, b).returncode == 0


def ahead_behind(repo, base, branch):
    r = git(repo, "rev-list", "--left-right", "--count", f"origin/{base}...origin/{branch}")
    try:
        behind, ahead = r.stdout.split()
        return int(ahead), int(behind)
    except ValueError:
        return 0, 0


def merge_base(repo, base, branch):
    return git(repo, "merge-base", f"origin/{base}", f"origin/{branch}").stdout.strip()[:7]


def branches_plan(repo):
    """Rows `(branch, kind, sha, base, mode, old, canonical, alias_of)` for branches whose note
    must be (re)generated. Delegates to utils/branches.py (I-2); the first 6 columns are the
    historical ones (mode: full | update | identical, plus alias | delta from SLA-06)."""
    import branches   # lazy: branches.py imports this module
    return [t.row() for t in branches.plan(repo)]


BRANCH_ORDER = ["type", "repo", "project", "branch", "kind", "status", "status-since", "base",
                "base-branch", "commit", "merge-base", "ahead", "behind", "indexed", "tags", "summary"]


def divergence_block(repo, branch, kind, base, ahead, behind, mb):
    line = (f"Branch `{branch}` of [[{repo}]] ({kind}); {ahead} ahead / {behind} behind `{base}`"
            + (f", merge-base `{mb}`." if mb else "."))
    return f"<!-- vault:divergence -->\n{line}\n<!-- /vault:divergence -->"


def alias_body(repo, alias_of):
    """Deterministic body of an `alias` note (same tree as another tracked branch); no Claude, no
    dates. `alias_of` is a branch name without origin/."""
    base = default_branch(repo)
    if alias_of == base:
        target, where = f"[[{repo}]]", f"(default branch `{alias_of}`)"
    else:
        target, where = f"[[{repo}@{slug(alias_of)}]]", f"(branch `{alias_of}`)"
    return (f"## Status\nSame tree as {target} {where}; nothing differs in content.\n\n"
            "This branch is an alias: content, config and code are identical; see the linked map.")


def branch_write(repo, branch, kind, body_text, summary=None, status="active", commit=None):
    proj = project_of(repo)
    base = default_branch(repo)
    sha = commit or remote_branches(repo).get(branch, ("", 0))[0]
    ahead, behind = ahead_behind(repo, base, branch) if sha else (0, 0)
    mb = merge_base(repo, base, branch) if sha else ""
    if summary is None:
        m = re.match(r"\s*SUMMARY:\s*(.+)", body_text)
        if m:
            summary = m.group(1).strip()
            body_text = body_text[m.end():].lstrip("\n")
    summary = summary or f"{kind} branch {branch} of {repo}"
    tags = [f"type/branch", f"project/{tag_safe(proj)}", f"branch/{kind}", f"status/{status}"]
    upd = {"type": "branch", "repo": repo, "project": proj, "branch": yq(branch), "kind": kind,
           "status": status, "base": f'"[[{repo}]]"', "base-branch": yq(base), "commit": sha,
           "merge-base": mb, "ahead": ahead, "behind": behind, "indexed": TODAY,
           "tags": "[" + ", ".join(tags) + "]", "summary": yq(summary)}
    fm = build_fm([], BRANCH_ORDER, upd)
    head = [f"# {repo}@{branch}", "", divergence_block(repo, branch, kind, base, ahead, behind, mb), ""]
    if overview_file(proj).is_file():
        head += [f"Project: [[{proj}.overview|{proj}]].", ""]
    write_if_changed(branch_file(repo, branch), fm + "\n".join(head) + "\n" + body_text.strip("\n") + "\n")


def branches_sweep(repo):
    """Lifecycle + deterministic metadata refresh for existing branch notes; prune
    merged/deleted notes past the retention window."""
    base = default_branch(repo)
    if not base:
        return
    retention = conf_int("BRANCH_RETENTION_DAYS", 30)
    max_age = conf_int("BRANCH_MAX_AGE_DAYS", 60) * 86400
    bs = remote_branches(repo)
    now = time.time()
    for b, kind, status, f in branch_notes(repo):
        text = read(f)
        e, body = split_fm(text)
        since = fm_get(e, "status-since") or fm_get(e, "indexed") or TODAY
        if b not in bs:
            new = "deleted"
        else:
            sha, ts = bs[b]
            if kind == "feature" and is_ancestor(repo, f"origin/{b}", f"origin/{base}"):
                new = "merged"
            elif kind == "feature" and now - ts > max_age:
                new = "stale"
            else:
                new = "active"
        if new != status:
            since = TODAY
        if new in ("merged", "deleted"):
            try:
                age = (date.today() - date.fromisoformat(since)).days
            except ValueError:
                age = 0
            if age >= retention:
                f.unlink()
                continue
        upd = {"status": new, "status-since": since if new != "active" else None}
        tags = [t for t in re.findall(r"[\w/-]+", (fm_get(e, "tags") or "")) if not t.startswith("status/")]
        upd["tags"] = "[" + ", ".join(tags + [f"status/{new}"]) + "]"
        if b in bs:
            ahead, behind = ahead_behind(repo, base, b)
            upd.update({"ahead": ahead, "behind": behind, "merge-base": merge_base(repo, base, b),
                        "base-branch": yq(base)})
        if b in bs:
            block = divergence_block(repo, b, kind, base, upd["ahead"], upd["behind"], upd["merge-base"])
            body = re.sub(r"<!-- vault:divergence -->.*?<!-- /vault:divergence -->", lambda _: block,
                          body, flags=re.S)
        new_text = build_fm(e, BRANCH_ORDER, upd) + body
        if new in ("merged", "deleted") and status not in ("merged", "deleted"):
            new_text = trim_merged(new_text)
        write_if_changed(f, new_text)


def trim_merged(text):
    """Keep frontmatter, title and the first paragraph; drop the long body."""
    e, body = split_fm(text)
    lines = body.split("\n")
    keep, seen_h2 = [], False
    for ln in lines:
        if ln.startswith("## "):
            seen_h2 = True
        if not seen_h2:
            keep.append(ln)
    keep.append("_Merged or deleted; detail trimmed. Branch map retained until the retention window ends._")
    return build_fm(e, BRANCH_ORDER, {}) + "\n".join(keep).rstrip("\n") + "\n"


def branches_sync(repo):
    changed = apply_blocks(repo, *edges_for(repo))
    build_index()
    return changed


# --- CLI ----------------------------------------------------------------------

# --- promotion block (SLA-07) ---------------------------------------------------

def promotion_block(repo, status):
    """`<!-- vault:promotion -->` block text for a promotion status dict; "" without env pairs."""
    pairs = status.get("pairs") or []
    if not pairs:
        return ""
    lines = ["<!-- vault:promotion -->", "## Promotion", ""]
    for p in pairs:
        lines.append(f"- {p['from']} -> {p['to']}: {p['ahead']} ahead, {p['behind']} behind")
        for c in (p.get("pending") or [])[:5]:
            lines.append(f"  - {c['sha']} {c['subject'].replace(chr(10), ' ')}")
    lines.append("<!-- /vault:promotion -->")
    return "\n".join(lines)


def apply_promotion_block(repo, block_text):
    """Idempotently put `block_text` (or nothing: remove it) into the repo map, before the
    connections block when present, else at the end. Returns True if the map changed."""
    p = map_file(repo)
    if not p.is_file():
        return False
    text = read(p)
    if not block_text and "<!-- vault:promotion -->" not in text:
        return False
    text = strip_block(text, "promotion")
    i = text.find("<!-- vault:connections -->")
    if block_text and i >= 0:
        text = text[:i].rstrip("\n") + "\n\n" + block_text + "\n\n" + text[i:]
    elif block_text:
        text = text.rstrip("\n") + "\n\n" + block_text + "\n"
    text = re.sub(r"\n{3,}", "\n\n", text).rstrip("\n") + "\n"
    return write_if_changed(p, text)


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("migrate", help="rename legacy files and rewrite links/frontmatter (idempotent)")
    sub.add_parser("check", help="fail on duplicate basenames or unresolved [[links]]")
    sub.add_parser("sync", help="rewrite derived blocks (uplink, Branches, Connections) and the index")
    sub.add_parser("index", help="rebuild .knowledge/index.md")
    sub.add_parser("ensure", help="exit 3 if .knowledge/ is a legacy layout (needs migrate)")
    sub.add_parser("version", help="print the vault layout version of .knowledge/")
    p = sub.add_parser("normalize", help="normalize frontmatter of a repo map/overview/connections")
    p.add_argument("what", choices=["map", "overview", "connections", "decisions"])
    p.add_argument("name", nargs="?")
    p = sub.add_parser("decisions-prepend", help="prepend a pending entry to a repo's decision log")
    p.add_argument("repo"); p.add_argument("pending")
    p = sub.add_parser("default-branch"); p.add_argument("repo")
    p = sub.add_parser("branches-plan", help="TSV of branches needing (re)generation")
    p.add_argument("repo")
    p = sub.add_parser("branches-sweep", help="lifecycle + metadata refresh + pruning")
    p.add_argument("repo")
    p = sub.add_parser("branches-sync", help="refresh the repo map's Branches line + index")
    p.add_argument("repo")
    p = sub.add_parser("branch-write", help="assemble a branch note from a body file")
    p.add_argument("repo"); p.add_argument("branch"); p.add_argument("kind", choices=["env", "feature"])
    p.add_argument("--body-file"); p.add_argument("--body-text"); p.add_argument("--summary")
    p.add_argument("--commit", help="tip sha the body was analysed at (default: current tip)")
    p.add_argument("--alias-of", help="branch this one has the same tree as (alias mode; body is generated)")
    a = ap.parse_args()

    if a.cmd == "migrate":
        migrate()
    elif a.cmd == "check":
        sys.exit(check())
    elif a.cmd == "sync":
        print(f"sync: {sync_all()} map(s) updated")
    elif a.cmd == "index":
        build_index()
    elif a.cmd == "ensure":
        sys.exit(ensure())
    elif a.cmd == "version":
        print(VERSION_FILE.read_text().strip() if VERSION_FILE.is_file() else "1")
    elif a.cmd == "normalize":
        if a.what == "map":
            normalize_map(a.name)
        elif a.what == "overview":
            normalize_overview(a.name)
        elif a.what == "decisions":
            normalize_decisions(a.name)
        else:
            normalize_connections()
    elif a.cmd == "decisions-prepend":
        decisions_prepend(a.repo, a.pending)
    elif a.cmd == "default-branch":
        print(default_branch(a.repo))
    elif a.cmd == "branches-plan":
        for row in branches_plan(a.repo):
            print("\t".join(row))
    elif a.cmd == "branches-sweep":
        branches_sweep(a.repo)
    elif a.cmd == "branches-sync":
        branches_sync(a.repo)
    elif a.cmd == "branch-write":
        body = read(a.body_file) if a.body_file else (a.body_text or "")
        if a.alias_of:
            body = alias_body(a.repo, a.alias_of)
            a.summary = a.summary or f"Same tree as {a.alias_of}"
        branch_write(a.repo, a.branch, a.kind, body, a.summary, commit=a.commit)


if __name__ == "__main__":
    main()
