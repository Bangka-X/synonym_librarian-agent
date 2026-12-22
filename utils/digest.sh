#!/usr/bin/env bash
#
# digest.sh — build/refresh the Claude-managed knowledge base in .knowledge/.
#
# .knowledge/ is an Obsidian vault: every note has a UNIQUE filename, links are
# [[wikilinks]], and frontmatter carries type/tags. utils/vault.py owns all of
# that deterministic structure; Claude only writes the prose.
#
# For every mirrored repo it maintains:
#
#   .knowledge/<repo>/<repo>.md            structural MAP — purpose, entry points, key
#                                          components, APIs/contracts, docs, gotchas.
#                                          Regenerated when the repo's HEAD changes.
#   .knowledge/<repo>/<repo>.decisions.md  reverse-chron DECISION LOG mined from git
#                                          history. Each sync PREPENDS one entry
#                                          distilled from the commits since the last digest.
#   .knowledge/<repo>/branches/<repo>@<slug>.md
#                                          per-BRANCH note: env branches (production,
#                                          staging, ...) get a full map, feature
#                                          branches a delta against the default branch.
#   .knowledge/<project>/<project>.overview.md
#                                          per-PROJECT OVERVIEW for a family of repos
#                                          sharing a name prefix (sierra_*, holocron-*).
#   .knowledge/connections.md              cross-PROJECT INTEGRATION GRAPH, edges written
#                                          as  [[repoA]] → [[repoB]] — mechanism.
#   .knowledge/index.md                    top-level index (mechanical, no Claude turn).
#
# The librarian reads these first (cheap, pre-distilled) before diving into the
# raw mirror, then confirms against source before answering.
#
# Incremental: a repo is re-digested only when its HEAD commit changed since the
# last digest (the sha is stamped in the map frontmatter), a branch only when its
# tip moved, so steady-state runs cost ~zero Claude turns. loop.sh calls this after
# each sync.
#
# Usage:
#   bash utils/digest.sh                       # refresh repos whose commit changed
#   bash utils/digest.sh --force               # re-digest every repo
#   bash utils/digest.sh sierra_crawler-tiktok # only this repo
#   bash utils/digest.sh --force <repo>        # force just one
#   bash utils/digest.sh --plan [<repo>]       # print the change plan (JSON), run NO Claude
#
# Build modes (env vars; used by the cold-start backfill, utils/backfill.sh):
#   DIGEST_MAPS_ONLY=1     bash utils/digest.sh --force <repo>   # just the repo map
#   DIGEST_AGG_ONLY=1      bash utils/digest.sh                  # just overviews+graph
#   DIGEST_BRANCHES_ONLY=1 bash utils/digest.sh <repo>           # just the branch notes
#
# Branch notes in the steady state run only after the first branch build finished
# (backfill.sh writes .knowledge/.branches-enabled). Disable them with
# LIBRARIAN_NO_BRANCHES=1.
#
# Uses the machine's logged-in Claude subscription (no API key, no --bare).

set -uo pipefail

# This script lives in utils/; the project root is one level up.
UTILS_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# I-13: LIBRARIAN_ROOT (data root: .repositories, .knowledge, .logs, librarian.conf) wins over the
# repo dir; the code (utils/*.py, prompts) always comes from this script's own repo.
ROOT_DIR="${LIBRARIAN_ROOT:-$(cd "$UTILS_DIR/.." && pwd)}"
REPOS_DIR="$ROOT_DIR/.repositories"
KNOW_DIR="$ROOT_DIR/.knowledge"
TMP_DIR="$KNOW_DIR/.branch-tmp"
DATE="$(date +%F)"
export LIBRARIAN_ROOT="$ROOT_DIR"
VAULT() { python3 "$UTILS_DIR/vault.py" "$@"; }
# Seams for the SLA modules (stubs return nothing until their items land; see SKELETON notes).
BRANCHES() { python3 "$UTILS_DIR/branches.py" "$@"; }
PY() { python3 "$UTILS_DIR/$1" "${@:2}"; }
RENDER() { python3 "$UTILS_DIR/render.py" "$@"; }   # prompt templates: utils/prompts/<name>.txt
# claude_call KIND REPO BRANCH TOOLS PROMPT: one `claude -p` through the ledgered wrapper (I-10/I-11).
# Same model/tools/flags as before: effort low for non-haiku and no-Opus are applied by claude_run.
# CALL_MODEL=<m> claude_call ... overrides the model for that one call (the decisions step); else $MODEL.
claude_call() {
  python3 "$UTILS_DIR/claude_run.py" --kind "$1" ${2:+--repo "$2"} ${3:+--branch "$3"} \
    --model "${CALL_MODEL:-$MODEL}" --tools "$4" -- "$5"
}

# Read-only git access. Branches are read through git (show/diff/grep/ls-tree),
# never checked out, so the mirror stays untouched.
MAP_TOOLS="Read,Grep,Glob,Bash(git log:*),Bash(git show:*),Bash(git diff:*),Write"
BRANCH_TOOLS="Read,Grep,Glob,Write"
PATCH_TOOLS="Read,Grep,Glob,Bash(git show:*),Write"

# MAPFM <cmd> ...: deterministic helpers for the repo-map step (no Claude). stdin/args per command:
#   get FILE KEY                  print a frontmatter value
#   set FILE KEY=VAL ...          replace/insert frontmatter keys (new keys go after `indexed:`)
#   plan CHANGED_OUT              stdin = planner JSON -> "action|old|new|branch", changed files to CHANGED_OUT
#   stale STALE_OUT               stdin = citefix JSON -> stale citation count, one line each to STALE_OUT
#   facts REPO                    I-5 facts pack (<= 8 KB) for the full-map prompt, empty if none
#   check REPO BASE NEW CHANGED STALE   patch post-check; reason on stderr, rc 1 = reject
MAPFM() {
  # the program goes in via -c so stdin stays free for the piped JSON commands
  PYTHONPATH="$UTILS_DIR${PYTHONPATH:+:$PYTHONPATH}" python3 -c "$(cat <<'PY'
import json, os, re, sys
import vault

cmd, a = sys.argv[1], sys.argv[2:]
FACTS_MAX = 8000
PATCH_MIN_RATIO = 0.9
MUTABLE = ("Key components", "APIs and contracts", "Gotchas")   # new facts land here; the rest must stay verbatim


def read(p):
    return open(p, encoding="utf-8", errors="replace").read()


def fm_set(path, pairs):
    text = read(path)
    m = vault.FM_RE.match(text)
    if not m:
        sys.exit("no frontmatter in " + path)
    lines = m.group(1).split("\n")
    anchor = next((i for i, l in enumerate(lines) if l.startswith("indexed:")),
                  next((i for i, l in enumerate(lines) if l.startswith("commit:")), len(lines) - 1))
    for k, v in pairs:
        idx = next((i for i, l in enumerate(lines) if l.startswith(k + ":")), None)
        if idx is None:
            lines.insert(anchor + 1, f"{k}: {v}")
            anchor += 1
        else:
            lines[idx] = f"{k}: {v}"
    open(path, "w", encoding="utf-8").write(text[:m.start(1)] + "\n".join(lines) + text[m.end(1):])


def sections(body):
    pre, secs, cur = [], {}, None
    for line in body.split("\n"):
        if line.startswith("## "):
            cur = line.strip()
            secs[cur] = [line]
        elif cur is None:
            pre.append(line)
        else:
            secs[cur].append(line)
    return "\n".join(pre).rstrip("\n"), {h: "\n".join(l).rstrip("\n") for h, l in secs.items()}


def facts_pack(repo):
    if os.environ.get("LIBRARIAN_NO_GRAPH"):
        return ""
    slug = vault.slug(vault.default_branch(repo) or "")
    f = vault.K / ".facts" / f"{repo}@{slug}.json"
    try:
        d = json.loads(read(f))
    except (OSError, ValueError):
        return ""
    t = d.get("tree") or {}
    langs = ", ".join(f"{k}={v}" for k, v in sorted((t.get("languages") or {}).items(), key=lambda kv: -kv[1]))
    topics = d.get("topics") or {}
    pk = d.get("packages") or {}
    rows = [
        ("top dirs", ", ".join(t.get("top_dirs") or [])),
        ("files / languages", f"{t.get('file_count', 0)} files; {langs}" if t else ""),
        ("entrypoints", [f"{e.get('path')} ({e.get('why', '')})" for e in d.get("entrypoints") or []]),
        ("routes", [f"{r.get('method', '')} {r.get('path', '')} @ {r.get('evidence', '')}" for r in d.get("routes") or []]),
        ("topics published", [f"{x.get('name')} @ {x.get('evidence', '')}" for x in topics.get("publish") or []]),
        ("topics consumed", [f"{x.get('name')} @ {x.get('evidence', '')}" for x in topics.get("subscribe") or []]),
        ("env", [x.get("name", "") for x in d.get("env") or []]),
        ("packages published", [f"{x.get('name')} ({x.get('ecosystem', '')})" for x in pk.get("publishes") or []]),
        ("packages depended on", [f"{x.get('name')} {x.get('version', '')}".strip() for x in pk.get("depends") or []]),
    ]
    out = []
    for label, val in rows:
        if isinstance(val, list):
            val = "; ".join(v for v in val if v)
        if val:
            out.append(f"- {label}: {val}")
    if not out:
        return ""
    head = ("FACTS PACK - machine-extracted from the code at {sha}, cheap and possibly incomplete. Use it ONLY to find "
            "files quickly. It is not a source: open each file yourself, verify every claim and cite real "
            "path:line locations.\n").format(sha=str(d.get("sha", ""))[:7])
    text = head + "\n".join(out)
    raw = text.encode("utf-8")
    if len(raw) > FACTS_MAX - 2:
        text = raw[:FACTS_MAX - 40].decode("utf-8", "ignore").rsplit("\n", 1)[0] + "\n- (truncated)"
    return text + "\n\n"


if cmd == "get":
    entries, _ = vault.split_fm(read(a[0]))
    print(vault.fm_get(entries, a[1]) or "")
elif cmd == "set":
    fm_set(a[0], [x.split("=", 1) for x in a[1:]])
elif cmd == "plan":
    try:
        rows = [r for r in json.load(sys.stdin) if r.get("target") == "map"]
    except ValueError:
        rows = []
    if rows:
        r = rows[0]
        open(a[0], "w").write("\n".join(r.get("changed_files") or []) + "\n")
        print("|".join(str(r.get(k) or "") for k in ("action", "old", "new", "branch")))
elif cmd == "stale":
    st = json.load(sys.stdin).get("stale") or []
    open(a[0], "w").write("".join(f"- {s['citation']} ({s['reason']})\n" for s in st))
    print(len(st))
elif cmd == "facts":
    sys.stdout.write(facts_pack(a[0]))
elif cmd == "check":
    repo, base, new, changed, stale = a
    def fail(why):
        print(why, file=sys.stderr)
        sys.exit(1)
    be, bb = vault.split_fm(read(base))
    ne, nb = vault.split_fm(read(new))
    bd, nd = ({k: "\n".join(l) for k, l in e if k} for e in (be, ne))
    for k in sorted(set(bd) | set(nd)):
        if k not in ("commit", "summary") and bd.get(k) != nd.get(k):
            fail(f"frontmatter key '{k}' changed")
    files = [l.strip() for l in read(changed).splitlines() if l.strip()]
    stale_txt = [l[2:].rsplit(" (", 1)[0] for l in read(stale).splitlines() if l.startswith("- ")]
    bpre, bsec = sections(bb)
    npre, nsec = sections(nb)
    if bpre != npre:
        fail("text before the first section changed")
    for h, t in bsec.items():
        if h not in nsec:
            fail(f"section removed: {h}")
        if h[3:].strip().startswith(MUTABLE) or any(f in t for f in files) or any(s in t for s in stale_txt):
            continue
        if nsec[h] != t:
            fail(f"untouched section changed: {h}")
    import citecheck
    ratio = citecheck.check(read(new))["ratio"]
    if ratio is not None and ratio < PATCH_MIN_RATIO:
        fail(f"citation ratio {ratio:.2f} < {PATCH_MIN_RATIO}")
PY
)" "$@"
}

# AGGST <cmd> ...: deterministic helpers for the aggregation step (no Claude). State lives in
# .knowledge/.agg-state.json: per project {edge: graph.edge_set_hash(project), iface: {member: hash}} and
# {connections: {edge: global hash}}. The interface hash covers routes, topics, packages and env from the I-5 facts.
#   needs PROJ MEMBER...          reason on stdout when the overview must be rebuilt, empty when current
#   save PROJ MEMBER...           record the current hashes after a successful overview build
#   overview-fill PROJ MEMBER...  write "Repos and roles" and the edge lines of "End-to-end flow" from the graph
#   conn-needs                    reason on stdout when the global edge set changed since the last connections build
#   conn-save                     record the global edge-set hash
#   conn-fill DATE OLD PROJ=M1,M2 ...   render roster + edge lines of connections.md from the graph (flows prose kept)
AGGST() {
  PYTHONPATH="$UTILS_DIR${PYTHONPATH:+:$PYTHONPATH}" python3 -c "$(cat <<'PY'
import hashlib, json, os, re, sys
import graph
import vault

cmd, a = sys.argv[1], sys.argv[2:]
STATE = vault.K / ".agg-state.json"
EDGE_LINE = re.compile(r"^\s*[-*]\s+\[\[[^\]]+\]\]\s*(?:→|↔|->|<->)")


def read(p):
    return open(p, encoding="utf-8", errors="replace").read()


def load():
    try:
        return json.loads(read(STATE))
    except (OSError, ValueError):
        return {}


def store(d):
    tmp = str(STATE) + f".{os.getpid()}.tmp"
    open(tmp, "w", encoding="utf-8").write(json.dumps(d, indent=1, sort_keys=True) + "\n")
    os.replace(tmp, STATE)


def facts(repo):
    f = vault.K / ".facts" / f"{repo}@{vault.slug(vault.default_branch(repo) or '')}.json"
    try:
        return json.loads(read(f))
    except (OSError, ValueError):
        return None


def iface(repo):
    d = facts(repo)
    if not d:
        return ""
    t, pk = d.get("topics") or {}, d.get("packages") or {}
    doc = {"routes": sorted(f"{r.get('method', '')} {r.get('path', '')}" for r in d.get("routes") or []),
           "topics": sorted(f"{k}:{x.get('name', '')}" for k in ("publish", "subscribe") for x in t.get(k) or []),
           "packages": sorted(f"{k}:{x.get('name', '')}" for k in ("publishes", "depends") for x in pk.get(k) or []),
           "env": sorted(x.get("name", "") for x in d.get("env") or [])}
    return hashlib.sha256(json.dumps(doc, sort_keys=True).encode()).hexdigest()


EDGE_ENDS = re.compile(r"^- \[\[([^\]]+)\]\] → \[\[([^\]]+)\]\]")


def member_edges(members):
    """Rendered graph edge lines whose both ends are members (the project's internal edges). The project name
    is the repo-name prefix here, while graph.project_of() prefers workspace membership, so the members decide."""
    ms, out = set(members), []
    for line in graph.render_edges_md().splitlines():
        m = EDGE_ENDS.match(line)
        if m and m.group(1) in ms and m.group(2) in ms:
            out.append(line)
    return out


def current(proj, members):
    return {"edge": graph.edge_set_hash(proj),
            "members": hashlib.sha256("\n".join(member_edges(members)).encode()).hexdigest(),
            "iface": {m: iface(m) for m in members}}


def sections(text):
    """(preamble lines, [[heading, body lines]]) split on '## ' headings."""
    pre, secs = [], []
    for line in text.split("\n"):
        if line.startswith("## "):
            secs.append([line, []])
        elif secs:
            secs[-1][1].append(line)
        else:
            pre.append(line)
    return pre, secs


def join(pre, secs):
    out = list(pre)
    for h, body in secs:
        while body and not body[-1].strip():
            body.pop()
        out += [h, *body, ""]
    return "\n".join(out).rstrip("\n") + "\n"


def find(secs, prefix):
    return next((i for i, (h, _) in enumerate(secs) if h.lower().startswith(prefix)), None)


def map_summary(repo):
    try:
        entries, _ = vault.split_fm(read(vault.map_file(repo)))
        return (vault.fm_get(entries, "summary") or "").strip().strip('"')
    except OSError:
        return ""


def link_list(items):
    return ", ".join(f"[[{x}]]" for x in items)


def overview_fill(proj, members):
    p = vault.overview_file(proj)
    pre, secs = sections(read(p))
    roles = []
    for m in sorted(members):
        e = graph.edges_for(m)
        dep = sorted({x["repo"] for x in e.get("depends_on", []) if x.get("repo") and x["repo"] != m})
        used = sorted({x["repo"] for x in e.get("used_by", []) if x.get("repo") and x["repo"] != m})
        line = f"- [[{m}]] — {map_summary(m) or 'role not stated in its map'}"
        if dep:
            line += f"; depends on {link_list(dep)}"
        if used:
            line += f"; used by {link_list(used)}"
        roles.append(line)
    i = find(secs, "## repos and roles")
    if i is None:
        i = 1 if secs else 0
        secs.insert(i, ["## Repos and roles", []])
    secs[i][1] = ["", *roles]
    j = find(secs, "## end-to-end flow")
    if j is None:
        j = i + 1
        secs.insert(j, ["## End-to-end flow", []])
    narrative = [l for l in secs[j][1] if not EDGE_LINE.match(l)]
    while narrative and not narrative[0].strip():
        narrative.pop(0)
    edges = member_edges(members)
    secs[j][1] = ["", *edges, *([""] if edges and narrative else []), *narrative]
    new = join(pre, secs)
    if new != read(p):
        open(p, "w", encoding="utf-8").write(new)


def conn_fill(date, old, projects):
    p = vault.K / "connections.md"
    text = read(p) if p.is_file() else ""
    m = vault.FM_RE.match(text)
    fm_block = text[:m.end()] if m else ""
    body = text[m.end():] if m else text
    _, secs = sections(body)

    def flows(t):
        _, s = sections(t)
        i = find(s, "## end-to-end flows")
        return "\n".join(s[i][1]).strip() if i is not None else ""
    prose = flows(body) or (flows(read(old)) if old and os.path.isfile(old) else "")
    roster = []
    for spec in projects:
        proj, _, mem = spec.partition("=")
        members = [x for x in mem.split(",") if x]
        if vault.overview_file(proj).is_file():
            try:
                entries, _ = vault.split_fm(read(vault.overview_file(proj)))
                desc = (vault.fm_get(entries, "summary") or "").strip().strip('"')
            except OSError:
                desc = ""
            roster.append(f"- [[{proj}.overview|{proj}]] — {desc or 'project overview'}")
        elif members:
            roster.append(f"- [[{members[0]}|{proj}]] — {map_summary(members[0]) or 'single-repo project'}")
    edges = graph.render_edges_md().rstrip("\n")
    out = ["# Cross-project connections", "", f"_Last built: {date}_", "", "## Roster", "", *roster, "",
           "## Cross-project edges", "", edges or "No edges recorded in the code graph.", "",
           "## End-to-end flows", "", prose or "_No cross-project flows recorded yet._", ""]
    new = fm_block + "\n".join(out)
    strip = lambda t: re.sub(r"^_Last built: .*_$", "", t, flags=re.M)
    if not p.is_file() or strip(new) != strip(text):
        p.write_text(new, encoding="utf-8")


if cmd == "needs":
    proj, members = a[0], a[1:]
    old = (load().get("projects") or {}).get(proj)
    cur = current(proj, members)
    if not old:
        print("no aggregation state")
    elif old.get("edge") != cur["edge"] or old.get("members") != cur["members"]:
        print("edge set changed")
    else:
        oi = old.get("iface") or {}
        why = [m for m in members if oi.get(m) != cur["iface"][m]]
        if why:
            print("interface changed: " + " ".join(why))
elif cmd == "save":
    st = load()
    st.setdefault("projects", {})[a[0]] = current(a[0], a[1:])
    store(st)
elif cmd == "overview-fill":
    overview_fill(a[0], a[1:])
elif cmd == "conn-needs":
    old = (load().get("connections") or {}).get("edge")
    cur = graph.edge_set_hash()
    if old is None:
        print("no aggregation state")
    elif old != cur:
        print("edge set changed")
elif cmd == "conn-save":
    st = load()
    st["connections"] = {"edge": graph.edge_set_hash()}
    store(st)
elif cmd == "conn-fill":
    conn_fill(a[0], a[1], a[2:])
PY
)" "$@"
}

# Model used to synthesize the maps/overviews/graph. Loaded from librarian.conf
# at the repo root (an env var of the same name still wins); edit that file to
# change it. Defaults to Sonnet if the config is missing.
[ -f "$ROOT_DIR/librarian.conf" ] && . "$ROOT_DIR/librarian.conf"
export LIBRARIAN_CLAUDE_BIN="${LIBRARIAN_CLAUDE_BIN:-claude}"   # conf-only value must reach claude_run.py
MODEL="${LIBRARIAN_MODEL:-sonnet}"
# Policy: never Opus. Any opus value (alias or full id) is downgraded to sonnet,
# and sonnet runs at low effort (haiku takes no effort flag; claude_run.py applies both).
case "$MODEL" in *[Oo]pus*) MODEL=sonnet ;; esac
# Decision-log entries are written in their own cheap call (kind `decisions`), after the map step.
DEC_MODEL="${LIBRARIAN_DECISIONS_MODEL:-haiku}"
case "$DEC_MODEL" in *[Oo]pus*) DEC_MODEL=sonnet ;; esac
DEC_SMALL_MAX=10   # ranges of <= this many commits share one call ...
DEC_BATCH_MAX=8    # ... with up to this many repos

# Project code = the repo-name prefix before the first '_' or '-' delimiter.
# Repos in the org share a high-level project code (sierra_crawler-tiktok and
# sierra_sml-harvest-agent both belong to 'sierra'); the delimiter is not fixed,
# so we split on whichever of '_' or '-' comes first.
project_of() { printf '%s\n' "${1%%[_-]*}"; }

FORCE=0
PLAN=0
ONLY=""
for arg in "$@"; do
  case "$arg" in
    --force) FORCE=1 ;;
    --plan)  PLAN=1 ;;
    -*)      echo "unknown option: $arg" >&2; exit 2 ;;
    *)       ONLY="$arg" ;;
  esac
done

# Build modes — let the cold-start backfill split work across parallel workers:
#   DIGEST_MAPS_ONLY=1  only (re)build per-repo maps; skip the aggregation passes
#                       (project overviews, cross-project connections, top index).
#   DIGEST_AGG_ONLY=1   skip per-repo maps; only (re)build the aggregation passes
#                       from whatever maps exist — incrementally (missing or still
#                       -provisional overviews only), so it's cheap when complete.
#   DIGEST_BRANCHES_ONLY=1  skip maps and aggregation; only the branch pass.
# Unset (the steady-state default), it does maps + aggregation (+ branches, once enabled).
MAPS_ONLY="${DIGEST_MAPS_ONLY:-}"
AGG_ONLY="${DIGEST_AGG_ONLY:-}"
BRANCHES_ONLY="${DIGEST_BRANCHES_ONLY:-}"
modes=0
for _m in "$MAPS_ONLY" "$AGG_ONLY" "$BRANCHES_ONLY"; do [ -n "$_m" ] && modes=$((modes + 1)); done
if [ "$modes" -gt 1 ]; then
  echo "error: DIGEST_MAPS_ONLY, DIGEST_AGG_ONLY and DIGEST_BRANCHES_ONLY are mutually exclusive." >&2
  exit 2
fi

# --plan: print the planner's rows and stop. No Claude, no writes (I-7).
if [ "$PLAN" -eq 1 ]; then
  exec python3 "$UTILS_DIR/planner.py" plan --json ${ONLY:+--repo "$ONLY"}
fi

CLAUDE_BIN="${LIBRARIAN_CLAUDE_BIN:-claude}"
if ! command -v "${CLAUDE_BIN%% *}" >/dev/null 2>&1; then
  echo "error: the '${CLAUDE_BIN%% *}' CLI is not on PATH." >&2
  exit 1
fi

# Force subscription auth (an API key would switch to metered billing).
unset ANTHROPIC_API_KEY
cd "$ROOT_DIR"
mkdir -p "$KNOW_DIR"
# Refuse to write into a legacy-layout vault (would mix old and new filenames).
VAULT ensure || exit $?

digested=0 skipped=0 failed=0
failed_names=()
digested_names=()

is_repo_map() { [ -f "$KNOW_DIR/$1/$1.md" ]; }

# --- Job pool (SLA-19) ----------------------------------------------------------
# Per-repo map work and per-repo branch work run through a pool of DIGEST_CONCURRENCY workers. A worker is
# a shell function run in a subshell: its output is buffered in a file and printed in item order once the
# batch is done, and its results (counters, queued decisions) travel through files under RES_DIR, never
# through shared variables.
CONC="${DIGEST_CONCURRENCY:-4}"
[[ "$CONC" =~ ^[0-9]+$ ]] && [ "$CONC" -ge 1 ] || CONC=4
RES_DIR="$(mktemp -d "${TMPDIR:-/tmp}/digest-run.XXXXXX")" || exit 1
trap 'rm -rf "${RES_DIR:?}"' EXIT
mkdir -p "$RES_DIR/map" "$RES_DIR/br"
POOL_N=0

# pool_run FUNC ITEM...: FUNC ITEM in at most $CONC background jobs; outputs are printed in item order.
pool_run() {
  local fn="$1" pd i=0 j item; shift
  [ "$#" -gt 0 ] || return 0
  pd="$RES_DIR/pool.$POOL_N"; POOL_N=$((POOL_N + 1)); mkdir -p "$pd"
  for item in "$@"; do
    i=$((i + 1))
    ( "$fn" "$item" ) >"$pd/$i.out" 2>&1 &
    while [ "$(jobs -rp | wc -l)" -ge "$CONC" ]; do wait -n 2>/dev/null || true; done
  done
  wait
  for ((j = 1; j <= i; j++)); do cat "$pd/$j.out"; done
}

# --- Decision entries (SLA-18) --------------------------------------------------
# The map calls no longer write a decision entry. Each digested/stamped repo is queued with its range
# (files under RES_DIR/dec, written by the map worker); decisions_pass then writes the entries in
# batched `decisions` calls after the map pool.
# The request is kept in a per-repo marker under .knowledge/.decisions-pending until a decisions call succeeds, so
# an entry is never lost when the call fails after the map was already stamped current (retried on the next run).
PEND_DIR="$KNOW_DIR/.decisions-pending"
DEC_QUEUE=(); declare -A DEC_BLOCK=() DEC_HEAD=() DEC_N=()
# queue_decision NAME REPO_PATH INCREMENTAL(0|1) [EXTRA]: a merge-only (no non-merge commit) range gets no entry.
# Reads old_sha, commits, decision_block and entry_head from the calling map_one.
queue_decision() {
  local n
  if [ "$3" -eq 1 ]; then
    n="$(git -C "$2" rev-list --no-merges --count "${old_sha}..HEAD" 2>/dev/null)" || n=0
  else
    n=$((DEC_SMALL_MAX + 1))   # first-time seed: always its own call
    [ -n "$commits" ] || n=0
  fi
  if [ "${n:-0}" -le 0 ]; then
    # Nothing to summarize (empty or merge-only history): still seed the log, or repo_current never holds.
    if [ ! -f "$KNOW_DIR/$1/$1.decisions.md" ]; then
      printf '%s\n- No non-merge commits to summarize in this range.\n' "$entry_head" > "$work/pending.md"
      VAULT decisions-prepend "$1" "$work/pending.md"
    fi
    return 0
  fi
  local block="$decision_block${4:+
$4}"
  mkdir -p "$PEND_DIR"
  if [ -s "$PEND_DIR/$1.n" ]; then   # an earlier range is still unwritten: keep it and extend
    block="$(cat "$PEND_DIR/$1.block")

$block"
    n=$((n + $(cat "$PEND_DIR/$1.n")))
  fi
  printf '%s' "$block" > "$PEND_DIR/$1.block"
  printf '%s' "$entry_head" > "$PEND_DIR/$1.head"
  printf '%s' "$n" > "$PEND_DIR/$1.n"
}

# decisions_call NAME...: ONE `decisions` call that writes .knowledge/<name>/.pending-entry.md for each name,
# then prepends what was written. A failed call or a missing pending file just means no entry.
decisions_call() {
  local n parts="" pf prompt repo_arg="" ok=0 got
  mkdir -p "$TMP_DIR"; pf="$TMP_DIR/decisions-repos.$$.txt"
  for n in "$@"; do
    rm -f "$KNOW_DIR/$n/.pending-entry.md"
    parts+="$(RENDER decisions NAME="$n" DECISION_BLOCK="${DEC_BLOCK[$n]}" ENTRY_HEAD="${DEC_HEAD[$n]}")"$'\n\n'
  done
  printf '%s' "$parts" > "$pf"
  [ "$#" -eq 1 ] && repo_arg="$1"
  if prompt="$(RENDER decisions_batch REPOS=@"$pf")"; then
    if CALL_MODEL="$DEC_MODEL" claude_call decisions "$repo_arg" "" "$MAP_TOOLS" "$prompt" >/dev/null 2>&1; then
      ok=1
    else
      echo "  (decisions call failed for: $*; will retry next run)"
    fi
  else
    echo "  (decisions prompt render failed for: $*)"
  fi
  rm -f "$pf"
  for n in "$@"; do
    got=0
    [ -s "$KNOW_DIR/$n/.pending-entry.md" ] && { VAULT decisions-prepend "$n" "$KNOW_DIR/$n/.pending-entry.md"; got=1; }
    rm -f "$KNOW_DIR/$n/.pending-entry.md"
    # consume the marker only on success (a silent success writes no entry, as before)
    { [ "$ok" -eq 1 ] || [ "$got" -eq 1 ]; } && rm -f "${PEND_DIR:?}/$n".n "${PEND_DIR:?}/$n".head "${PEND_DIR:?}/$n".block
  done
  return 0
}

decisions_pass() {
  local n i small=() big=()
  [ "${#DEC_QUEUE[@]}" -gt 0 ] || return 0
  for n in "${DEC_QUEUE[@]}"; do
    if [ "${DEC_N[$n]}" -le "$DEC_SMALL_MAX" ]; then small+=("$n"); else big+=("$n"); fi
  done
  for ((i = 0; i < ${#small[@]}; i += DEC_BATCH_MAX)); do decisions_call "${small[@]:i:DEC_BATCH_MAX}"; done
  for n in "${big[@]+"${big[@]}"}"; do decisions_call "$n"; done
  rmdir "$TMP_DIR" 2>/dev/null || true
}

# repo_current NAME: true when the map is current AND a decision log already exists. (A repo mapped before
# the decision log existed has no log yet, so it re-runs once to seed.) --force is never current.
repo_current() {
  local name="$1" sha kfile="$KNOW_DIR/$1/$1.md"
  [ "$FORCE" -eq 0 ] && [ -f "$kfile" ] && [ -f "$KNOW_DIR/$name/$name.decisions.md" ] || return 1
  sha="$(git -C "$REPOS_DIR/$name" rev-parse --short HEAD 2>/dev/null)" || sha="unknown"
  grep -q "^commit: $sha$" "$kfile"
}

# --- Change set -----------------------------------------------------------------
# Only the changed set does work: a repo whose map is current costs one rev-parse and nothing else.
all_repos=() map_todo=()
for repo_path in "$REPOS_DIR"/*/; do
  [ -d "${repo_path}.git" ] || continue
  name="$(basename "$repo_path")"
  [ -n "$ONLY" ] && [ "$name" != "$ONLY" ] && continue
  all_repos+=("$name")
  if [ -z "$AGG_ONLY" ] && [ -z "$BRANCHES_ONLY" ]; then
    if repo_current "$name"; then
      echo "skip    $name (up to date @ $(git -C "$repo_path" rev-parse --short HEAD 2>/dev/null || echo unknown))"
      skipped=$((skipped + 1))
    else
      map_todo+=("$name")
    fi
  fi
done

# --- HOOK H1: extract facts -> graph -> matcher (no Claude), changed set only -----
# Guarded by LIBRARIAN_NO_GRAPH. Owner of the real calls: Head B (modules), Head C (this call site).
# branch_facts_todo REPO: watched branches (other than the default) whose facts are missing or stamped with a
# different sha than the branch tip now, one name per line. Skipped when branch notes are disabled.
branch_facts_todo() {
  [ -z "${LIBRARIAN_NO_BRANCHES:-}" ] || return 0
  PYTHONPATH="$UTILS_DIR${PYTHONPATH:+:$PYTHONPATH}" python3 -c '
import json, sys
import branches, extract, vault
repo = sys.argv[1]
default = vault.default_branch(repo) or ""
for w in branches.watched(repo):
    b = w.ref.split("/", 1)[1]
    if b == default:
        continue
    try:
        sha = json.load(open(extract.facts_path(repo, b))).get("sha")
    except (OSError, ValueError):
        sha = None
    if sha != w.sha:
        print(b)
' "$1" 2>/dev/null
}
declare -A EXT_DEFAULT=()
# extract_one REPO: facts for the default branch (changed repos only) and for each watched branch that moved.
extract_one() {
  local b
  if [ -n "${EXT_DEFAULT[$1]:-}" ]; then
    PYTHONPATH="$UTILS_DIR${PYTHONPATH:+:$PYTHONPATH}" python3 -m extract "$1" || echo "  (extract $1 failed)"
  fi
  while IFS= read -r b; do
    [ -n "$b" ] || continue
    PYTHONPATH="$UTILS_DIR${PYTHONPATH:+:$PYTHONPATH}" python3 -m extract "$1" --branch "$b" || echo "  (extract $1@$b failed)"
  done < <(branch_facts_todo "$1")
}
if [ -z "${LIBRARIAN_NO_GRAPH:-}" ] && [ -z "$AGG_ONLY" ] && [ -z "$BRANCHES_ONLY" ]; then
  ext=()
  if [ -f "$KNOW_DIR/.graph/graph.db" ]; then
    for name in "${map_todo[@]+"${map_todo[@]}"}"; do EXT_DEFAULT[$name]=1; done
    # a watched branch can move without the default branch moving
    for name in "${all_repos[@]+"${all_repos[@]}"}"; do
      if [ -n "${EXT_DEFAULT[$name]:-}" ] || [ -n "$(branch_facts_todo "$name")" ]; then ext+=("$name"); fi
    done
  else
    for name in "${all_repos[@]+"${all_repos[@]}"}"; do EXT_DEFAULT[$name]=1; done   # no graph yet: bootstrap from every repo
    ext=("${all_repos[@]+"${all_repos[@]}"}")
  fi
  if [ "${#ext[@]}" -gt 0 ]; then
    pool_run extract_one "${ext[@]}"
    for name in "${ext[@]}"; do PY graph.py build --repo "$name" || echo "  (graph build $name failed)"; done
    PY matcher.py run ${ONLY:+--repo "$ONLY"} || echo "  (matcher failed)"
  fi
fi

# --- Per-repo maps ---------------------------------------------------------------
# map_one NAME: plan -> stamp | patch | full for one repo. Runs in a pool worker; writes its outcome to
# RES_DIR/map/NAME.status (digested | skipped | failed) and any decision-log request to RES_DIR/dec.
map_one() {
  local name="$1" repo_path="$REPOS_DIR/$1" proj sha kfile kdir
  local old_sha="" commits="" diffstat="" decision_block="" entry_head="" incremental=0
  local action chain=0 work plan_row plan_json stale_n rean patched why PROMPT
  mstat() { printf '%s\n' "$1" > "$RES_DIR/map/$name.status"; }
  proj="$(project_of "$name")"

  sha="$(git -C "$repo_path" rev-parse --short HEAD 2>/dev/null)" || sha="unknown"
  kdir="$KNOW_DIR/$name"
  kfile="$kdir/$name.md"

  mkdir -p "$kdir"

  # Previously indexed sha (if any) drives the decision-log delta.
  [ -f "$kfile" ] && old_sha="$(sed -n 's/^commit: //p' "$kfile" | head -n1)"

  if [ -n "$old_sha" ] && [ "$old_sha" != "$sha" ] \
       && git -C "$repo_path" cat-file -e "${old_sha}^{commit}" 2>/dev/null; then
    # Incremental update: log the commits/diff since the last digest.
    commits="$(git -C "$repo_path" log --no-merges --date=short \
                 --pretty='- %h %s (%an, %ad)' "${old_sha}..HEAD" 2>/dev/null | head -n 80)"
    diffstat="$(git -C "$repo_path" diff --stat "${old_sha}" HEAD 2>/dev/null | tail -n 50)"
    decision_block="These commits landed since the previously indexed commit ${old_sha} (range ${old_sha}..${sha}):
${commits}

Files changed (git diff --stat):
${diffstat}

You may run git show/git diff on specific hashes to understand a change before writing."
    entry_head="## ${DATE} — ${sha} (updated from ${old_sha})"
    incremental=1
  else
    # First-time seed: distil the repo's history into an initial entry.
    commits="$(git -C "$repo_path" log --no-merges --date=short \
                 --pretty='- %h %s (%ad)' 2>/dev/null | head -n 50)"
    decision_block="This is the FIRST time this repo is indexed. Summarize its history as initial context — the major milestones and turning points, NOT every commit. Recent/representative commits (newest first):
${commits}"
    entry_head="## ${DATE} — ${sha} (initial history)"
    incremental=0
  fi

  # Change plan (I-7): skip | stamp | patch | full. --force and a missing/unreadable plan mean full.
  action=full
  work="$TMP_DIR/map-$name"
  rm -rf "${work:?}"; mkdir -p "$work"
  if [ "$FORCE" -eq 0 ] && [ "$incremental" -eq 1 ] && [ -f "$kfile" ]; then
    plan_json="$(PY planner.py plan --repo "$name" --json 2>"$work/plan.err")" || {
      echo "  (planner failed for $name: $(head -c 300 "$work/plan.err" | tr '\n' ' '); full rebuild)" >&2
      plan_json=""
    }
    plan_row="$(printf '%s' "$plan_json" | MAPFM plan "$work/changed.txt")"
    IFS='|' read -r action _ _ _ <<<"$plan_row"
    case "$action" in skip|stamp|patch|full) ;; *) action=full ;; esac
    chain="$(MAPFM get "$kfile" patch_chain 2>/dev/null)"
    [[ "$chain" =~ ^[0-9]+$ ]] || chain=0
  fi

  if [ "$action" = skip ]; then
    echo "skip    $name (up to date @ $sha)"
    mstat skipped; rm -rf "${work:?}"
    return 0
  fi

  if [ "$action" = stamp ] || [ "$action" = patch ]; then
    cp "$kfile" "$work/orig.md"
    # Shift every citation across old..HEAD first; stale ones (edited/deleted code) need a patch.
    if rean="$(PY citefix.py reanchor --repo "$name" --old "$old_sha" --new HEAD --write "$kfile" 2>/dev/null)"; then
      stale_n="$(printf '%s' "$rean" | MAPFM stale "$work/stale.txt")"
    else
      cp "$work/orig.md" "$kfile"; action=full; stale_n=0
      echo "  (citation re-anchor failed for $name; full rebuild)"
    fi
    [ "$action" = stamp ] && [ "${stale_n:-0}" -gt 0 ] && action=patch
  fi

  if [ "$action" = stamp ]; then
    echo "stamp   $name @ $sha (non-code change since $old_sha) ..."
    # No Claude: move the commit stamp (indexed/mode/patch_chain stay) and its decision entry comes from the batched decisions call.
    MAPFM set "$kfile" commit="$sha"
    queue_decision "$name" "$repo_path" "$incremental" "These commits changed docs/tests/assets only (no code); the map itself was not regenerated."
    VAULT normalize map "$name"
    echo "  ok    $name"
    mstat digested; rm -rf "${work:?}"
    return 0
  fi

  if [ "$action" = patch ]; then
    echo "patch   $name @ $sha (from $old_sha) ..."
    [ -s "$work/stale.txt" ] || echo "(none)" > "$work/stale.txt"
    cp "$kfile" "$work/base.md"        # the re-anchored map: the post-check compares against it
    git -C "$repo_path" diff --no-color "$old_sha" HEAD -- . ':!*.lock' ':!package-lock.json' ':!yarn.lock' \
        ':!pnpm-lock.yaml' ':!poetry.lock' ':!*.min.js' ':!*.map' 2>/dev/null | head -c 40000 > "$work/diff.txt"
    [ -s "$work/diff.txt" ] || echo "(no textual diff)" > "$work/diff.txt"
    patched=0 why=""
    if PROMPT="$(RENDER map_patch NAME="$name" SHA="$sha" OLD_SHA="$old_sha" MAP=@"$work/base.md" \
                CHANGED=@"$work/changed.txt" STALE=@"$work/stale.txt" DIFF=@"$work/diff.txt")"; then
      if ! claude_call map_patch "$name" "" "$PATCH_TOOLS" "$PROMPT" >/dev/null 2>&1; then why="claude call failed"
      elif [ ! -f "$kfile" ]; then why="no map written"
      else
        why="$(MAPFM check "$name" "$work/base.md" "$kfile" "$work/changed.txt" "$work/stale.txt" 2>&1 >/dev/null)" && patched=1
      fi
    else
      why="prompt render failed"
    fi
    if [ "$patched" -eq 1 ]; then
      MAPFM set "$kfile" commit="$sha" mode=patch patch_chain="$((chain + 1))"
      queue_decision "$name" "$repo_path" "$incremental"
      VAULT normalize map "$name"
      echo "  ok    $name"
      mstat digested; rm -rf "${work:?}"
      return 0
    fi
    echo "  patch rejected for $name ($why); full rebuild"
    cp "$work/orig.md" "$kfile"        # keep the old map if the rebuild fails too
    action=full
  fi

  echo "digest  $name @ $sha ..."
  # Whatever map exists now is the last good one (the original after a rejected patch): a failed rebuild restores it.
  [ -f "$work/orig.md" ] || { [ -f "$kfile" ] && cp "$kfile" "$work/orig.md"; }
  MAPFM facts "$name" > "$work/facts.txt" 2>/dev/null || : > "$work/facts.txt"
  if ! PROMPT="$(RENDER map_full NAME="$name" PROJ="$proj" SHA="$sha" DATE="$DATE" FACTS=@"$work/facts.txt")"; then
    rm -rf "${work:?}"
    echo "  FAIL  $name (prompt render failed)"
    mstat failed
    return 0
  fi

  if claude_call map_full "$name" "" "$MAP_TOOLS" "$PROMPT" >/dev/null 2>&1 && [ -f "$kfile" ]; then
    queue_decision "$name" "$repo_path" "$incremental"
    # A full build restarts the patch chain and dates the last full build (patch/stamp never touch these).
    MAPFM set "$kfile" mode=full patch_chain=0 indexed="$DATE"
    # Deterministic structure: frontmatter schema, uplink, Branches, Connections.
    VAULT normalize map "$name"
    echo "  ok    $name"
    mstat digested
  else
    # never leave a half-written map behind: put the last good one back, or drop the partial file
    if [ -f "$work/orig.md" ]; then cp "$work/orig.md" "$kfile"; else rm -f "${kfile:?}"; fi
    echo "  FAIL  $name (no map written)"
    mstat failed
  fi
  rm -rf "${work:?}"
}

if [ -z "$AGG_ONLY" ] && [ -z "$BRANCHES_ONLY" ]; then
  pool_run map_one "${map_todo[@]+"${map_todo[@]}"}"
  # Fold the worker results back in repo order.
  for name in "${map_todo[@]+"${map_todo[@]}"}"; do
    st="$(cat "$RES_DIR/map/$name.status" 2>/dev/null || echo failed)"
    case "$st" in
      digested) digested=$((digested + 1)); digested_names+=("$name") ;;
      skipped)  skipped=$((skipped + 1)) ;;
      *)        failed=$((failed + 1)); failed_names+=("$name") ;;
    esac
  done
  # Everything pending, this run's and any left by a failed earlier call, in repo order.
  for f in "$PEND_DIR"/*.n; do
    [ -s "$f" ] || continue
    name="$(basename "$f" .n)"
    DEC_QUEUE+=("$name"); DEC_N[$name]="$(cat "$f")"
    DEC_HEAD[$name]="$(cat "$PEND_DIR/$name.head")"; DEC_BLOCK[$name]="$(cat "$PEND_DIR/$name.block")"
  done
  decisions_pass   # decision entries for everything digested/stamped above (batched, cheap model)
  rmdir "$TMP_DIR" 2>/dev/null || true
fi  # end per-repo maps

# maps-only mode: stop here, leaving the aggregation passes to a later call.
if [ -n "$MAPS_ONLY" ]; then
  echo "----"
  echo "(maps-only) digested: $digested  skipped: $skipped  failed: $failed"
  if [ "$failed" -gt 0 ]; then echo "failed: ${failed_names[*]}"; exit 1; fi
  exit 0
fi

# --- Branch pass ---------------------------------------------------------------
# Env branches (production, staging, ...) get a full map; feature branches a delta
# against the repo's default branch. Read through git only — a branch's tree is
# exported to a scratch dir (git archive), never checked out in the mirror.
# $1=repo $2=branch $3=kind $4=sha $5=base $6=mode(alias|delta|full|update|identical) $7=old sha
# $8=canonical env name (may be empty) $9=alias_of branch (alias mode). Rows come from `branches.py plan`.
branch_one() {
  local name="$1" br="$2" kind="$3" sha="$4" base="$5" mode="$6" old="$7" canonical="${8:-}" alias_of="${9:-}"
  local rp="$REPOS_DIR/$name" sl="${2//\//__}"
  local id="${name}@${sl}"
  local body="$TMP_DIR/$id.body.md" tree="$TMP_DIR/$id.tree" diff="$TMP_DIR/$id.diff"
  local oldnote="$KNOW_DIR/$name/branches/$id.md"

  if [ "$mode" = "identical" ]; then
    VAULT branch-write "$name" "$br" "$kind" --summary "Identical to default branch ${base} at ${sha}" --commit "$sha" \
      --body-text "## Status
This branch points at the same commit as the default branch \`${base}\` (\`${sha}\`); see [[${name}]] for its map." \
      && return 0 || return 1
  fi

  if [ "$mode" = "alias" ]; then   # same tree as another tracked branch: deterministic note, no Claude
    VAULT branch-write "$name" "$br" "$kind" --alias-of "$alias_of" --commit "$sha" && return 0 || return 1
  fi

  mkdir -p "$TMP_DIR"
  local mb ab commits stat
  mb="$(git -C "$rp" merge-base "origin/$base" "origin/$br" 2>/dev/null | cut -c1-7)"
  ab="$(git -C "$rp" rev-list --left-right --count "origin/$base...origin/$br" 2>/dev/null)"
  commits="$(git -C "$rp" log --no-merges --date=short --pretty='- %h %s (%an, %ad)' \
               "origin/$base..origin/$br" 2>/dev/null | head -n 80)"
  stat="$(git -C "$rp" diff --stat "origin/$base...origin/$br" 2>/dev/null | tail -n 60)"
  git -C "$rp" diff --no-color "origin/$base...origin/$br" -- . ':!*.lock' ':!package-lock.json' \
      ':!*.min.js' ':!*.map' 2>/dev/null | head -c 60000 > "$diff"

  local update_ctx=""
  if [ "$mode" = "update" ] && [ -f "$oldnote" ]; then
    local newc
    newc="$(git -C "$rp" log --no-merges --date=short --pretty='- %h %s (%an, %ad)' \
              "${old}..origin/$br" 2>/dev/null | head -n 40)"
    update_ctx="
A previous note exists at .knowledge/${name}/branches/${id}.md (written at ${old}). The branch has since advanced to ${sha}; new commits:
${newc}
Revise that note rather than starting over (keep still-true statements, fix the rest)."
  fi

  # Prompt templates live in utils/prompts/. One stable variable set serves every branch template
  # (extras are ignored by render.py), so a template owner never has to touch this function.
  local P tmpl bkind promo="" treerel=""
  if [ "$kind" = "env" ]; then
    rm -rf "$tree"; mkdir -p "$tree"
    git -C "$rp" archive "origin/$br" 2>/dev/null | tar -x -C "$tree" 2>/dev/null
    find "$tree" -type f -size +512k -delete 2>/dev/null
    treerel="${tree#$ROOT_DIR/}"
    if [ "$mode" = "delta" ]; then
      tmpl=branch_env_delta; bkind=branch_delta
      promo="$(PY promotion.py brief "$name" "$br")"
    else
      tmpl=branch_env_full; bkind=branch_full
    fi
  else
    tmpl=branch_feature; bkind=branch_feature
  fi
  P="$(RENDER "$tmpl" BR="$br" NAME="$name" KIND="$kind" SHA="$sha" OLD="$old" CANONICAL="$canonical" \
         ALIAS_OF="$alias_of" TREE="$treerel" BASE="$base" AB="${ab:-unknown}" MB="${mb:-unknown}" \
         COMMITS="${commits:-(none)}" STAT="${stat:-(none)}" DIFF="${diff#$ROOT_DIR/}" \
         UPDATE_CTX="$update_ctx" BODY="${body#$ROOT_DIR/}" PROMOTION="$promo")" || return 1

  rm -f "$body"
  local ok=1
  if claude_call "$bkind" "$name" "$br" "$BRANCH_TOOLS" "$P" >/dev/null 2>&1 \
       && [ -s "$body" ]; then
    VAULT branch-write "$name" "$br" "$kind" --body-file "$body" --commit "$sha" && ok=0
  fi
  rm -rf "$tree" "$diff" "$body"
  return $ok
}

# branch_pass NAME: one pool job per repo. Result counts go to RES_DIR/br/NAME.
branch_pass() {  # $1=repo
  local name="$1" row br kind sha base mode old canonical alias_of n=0 bad=0
  VAULT branches-sweep "$name"
  # Rows: `branch kind sha base mode old canonical alias_of` (I-2). Fields are prefixed with `_` so
  # that empty fields survive `read` (tab is an IFS whitespace char and would collapse them).
  while IFS=$'\t' read -r br kind sha base mode old canonical alias_of; do
    br="${br#_}"; kind="${kind#_}"; sha="${sha#_}"; base="${base#_}"; mode="${mode#_}"
    old="${old#_}"; canonical="${canonical#_}"; alias_of="${alias_of#_}"
    [ -z "$br" ] && continue
    echo "branch  $name@$br ($kind, $mode) ..."
    if branch_one "$name" "$br" "$kind" "$sha" "$base" "$mode" "$old" "$canonical" "$alias_of"; then
      n=$((n + 1))
    else
      echo "  FAIL  $name@$br"; bad=$((bad + 1))
    fi
  done < <(BRANCHES plan "$name" | awk -F'\t' 'BEGIN{OFS="\t"} {for(i=1;i<=NF;i++) $i="_" $i; print}')
  VAULT branches-sync "$name"
  [ "$n$bad" != "00" ] && echo "  branches $name: $n written, $bad failed"
  printf '%s %s\n' "$n" "$bad" > "$RES_DIR/br/$name"
  return 0
}

# Branch notes in the steady state run only after the first branch build finished (.branches-enabled).
branches_done=0 branches_failed=0
if [ -z "$MAPS_ONLY" ] && [ -z "$AGG_ONLY" ] && [ -z "${LIBRARIAN_NO_BRANCHES:-}" ] \
     && { [ -n "$BRANCHES_ONLY" ] || [ -f "$KNOW_DIR/.branches-enabled" ]; }; then
  br_repos=()
  for name in "${all_repos[@]+"${all_repos[@]}"}"; do is_repo_map "$name" && br_repos+=("$name"); done
  pool_run branch_pass "${br_repos[@]+"${br_repos[@]}"}"
  for name in "${br_repos[@]+"${br_repos[@]}"}"; do
    read -r _n _bad < "$RES_DIR/br/$name" 2>/dev/null || { _n=0; _bad=0; }
    branches_done=$((branches_done + _n)); branches_failed=$((branches_failed + _bad))
  done
  rmdir "$TMP_DIR" 2>/dev/null || true   # per-branch scratch is removed by branch_one; workers share this dir
fi

if [ -n "$BRANCHES_ONLY" ]; then
  echo "----"
  echo "(branches-only) written: $branches_done  failed: $branches_failed"
  [ "$branches_failed" -gt 0 ] && exit 1
  exit 0
fi

# --- HOOKS H2/H3: workspace ingest, promotion build (no Claude except the workspace prose pass) ---
# H2 needs the graph (workspace nodes), so it honours LIBRARIAN_NO_GRAPH; H3 is independent.
# Auto-enroll (WORKSPACE_AUTO_ENROLL, default 1; checked inside workspace.py) appends missing members to .repos.input.
[ -z "${LIBRARIAN_NO_GRAPH:-}" ] && { PY workspace.py enroll || echo "  (workspace enroll failed)"; }
[ -z "${LIBRARIAN_NO_GRAPH:-}" ] && { PY workspace.py ingest || echo "  (workspace ingest failed)"; }
PY promotion.py build || echo "  (promotion build failed)"

# --- Group mapped repos by project code -------------------------------------
# The repo-name prefix (before the first '_' or '-') is the high-level project a
# family of repos belongs to. We synthesize one overview per multi-repo project
# (the unit a question is usually scoped to) and a cross-PROJECT graph on top.
declare -A PROJ_MEMBERS=()
for d in "$KNOW_DIR"/*/; do
  rname="$(basename "$d")"
  is_repo_map "$rname" || continue
  PROJ_MEMBERS["$(project_of "$rname")"]+="$rname "
done
projects_total=${#PROJ_MEMBERS[@]}
proj_names=()
if [ "$projects_total" -gt 0 ]; then
  while IFS= read -r p; do proj_names+=("$p"); done < <(printf '%s\n' "${!PROJ_MEMBERS[@]}" | sort)
fi

was_digested() {  # true if repo $1 was (re)digested this run
  local q="$1" d
  [ "${#digested_names[@]}" -eq 0 ] && return 1
  for d in "${digested_names[@]}"; do [ "$d" = "$q" ] && return 0; done
  return 1
}

GRAPH_ON=0; [ -z "${LIBRARIAN_NO_GRAPH:-}" ] && GRAPH_ON=1

# --- Per-project overview (one synthesis per multi-repo family) --------------
# With the graph: rebuilt only when the project's edge-set hash or a member's interface hash (routes, topics,
# packages, env) differs from .knowledge/.agg-state.json, or it is missing/provisional/forced. Claude writes
# Purpose, the flow narrative and Gotchas; "Repos and roles" and the flow's edge lines come from the graph.
# Without the graph: rebuilt when a member was digested (or missing/provisional/forced). Single-repo projects
# need no overview; that repo's own map serves.
for proj in "${proj_names[@]+"${proj_names[@]}"}"; do
  members=(${PROJ_MEMBERS[$proj]})
  [ "${#members[@]}" -ge 2 ] || continue
  overview="$KNOW_DIR/$proj/$proj.overview.md"
  dirty=0 why=""
  [ "$FORCE" -eq 1 ] && { dirty=1; why="forced"; }
  [ -f "$overview" ] || { dirty=1; why="missing"; }
  # A provisional overview (a cold-start stub) must be rebuilt into the real one.
  [ -f "$overview" ] && grep -q '^provisional: true$' "$overview" && { dirty=1; why="provisional"; }
  if [ "$dirty" -eq 0 ]; then
    if [ "$GRAPH_ON" -eq 1 ]; then
      why="$(AGGST needs "$proj" "${members[@]}" 2>/dev/null)"
      [ -n "$why" ] && dirty=1
    else
      for m in "${members[@]}"; do was_digested "$m" && { dirty=1; why="member digested"; }; done
    fi
  fi
  if [ "$dirty" -eq 0 ]; then
    echo "skip    project $proj (overview current)"
    continue
  fi
  echo "project  $proj — synthesizing overview from ${#members[@]} member maps ($why) ..."
  mkdir -p "$KNOW_DIR/$proj"
  member_maps="$(for m in "${members[@]}"; do printf '%s (.knowledge/%s/%s.md), ' "$m" "$m" "$m"; done)"
  if ! OPROMPT="$(RENDER overview PROJ="$proj" DATE="$DATE" MEMBER_MAPS="$member_maps")"; then
    echo "  FAIL  $proj/$proj.overview.md (prompt render failed)"
    continue
  fi
  if claude_call overview "" "" "Read,Grep,Glob,Write" "$OPROMPT" >/dev/null 2>&1 \
       && [ -f "$overview" ]; then
    VAULT normalize overview "$proj"
    if [ "$GRAPH_ON" -eq 1 ]; then
      AGGST overview-fill "$proj" "${members[@]}" || echo "  (overview graph fill failed for $proj)"
      AGGST save "$proj" "${members[@]}" || echo "  (aggregation state save failed for $proj)"
    fi
    echo "  ok    $proj/$proj.overview.md"
  else
    echo "  FAIL  $proj/$proj.overview.md"
  fi
done

# --- Cross-PROJECT connections ----------------------------------------------
# With the graph: the roster and edge lines are rendered from the graph (no Claude, always current); one
# Claude call refreshes only the "End-to-end flows" prose, and only when the global edge-set hash changed.
# Without the graph: the original single Claude synthesis, when something changed.
conn="$KNOW_DIR/connections.md"
conn_specs=()
for p in "${proj_names[@]+"${proj_names[@]}"}"; do conn_specs+=("$p=${PROJ_MEMBERS[$p]// /,}"); done
if [ "$projects_total" -ge 2 ] && [ "$GRAPH_ON" -eq 1 ]; then
  cwhy=""
  [ "$FORCE" -eq 1 ] && cwhy="forced"
  [ -f "$conn" ] || cwhy="missing"
  # A connections.md migrated mechanically from the legacy layout (edges: mechanical) gets one Claude pass.
  [ -f "$conn" ] && grep -q '^edges: mechanical$' "$conn" && cwhy="mechanical edges"
  [ -z "$cwhy" ] && cwhy="$(AGGST conn-needs 2>/dev/null)"
  if [ -n "$cwhy" ]; then
    echo "connect  refreshing cross-project flows across $projects_total projects ($cwhy) ..."
    old_conn="$RES_DIR/connections.old.md"; rm -f "$old_conn"; [ -f "$conn" ] && cp "$conn" "$old_conn"
    project_list="$(for p in "${proj_names[@]}"; do printf '%s [%s], ' "$p" "${PROJ_MEMBERS[$p]}"; done)
NOTE (overrides the section list above): the Roster and Cross-project edges sections are generated from the code graph; write ONLY the '# Cross-project connections' heading and the '## End-to-end flows' section."
    # A failed render must never send an empty prompt: it counts as a failed connections build.
    if CPROMPT="$(RENDER connections DATE="$DATE" PROJECT_LIST="$project_list")" \
         && claude_call connections "" "" "Read,Grep,Glob,Write" "$CPROMPT" >/dev/null 2>&1 \
         && [ -f "$conn" ]; then
      AGGST conn-fill "$DATE" "$old_conn" "${conn_specs[@]}" && AGGST conn-save
      VAULT normalize connections
      echo "  ok    connections.md"
    else
      if [ -f "$old_conn" ] && [ ! -f "$conn" ]; then cp "$old_conn" "$conn"; fi
      echo "  FAIL  connections.md"
    fi
  fi
  # Roster + edge lines straight from the graph on every run (rewritten only when they changed).
  if [ -f "$conn" ]; then
    AGGST conn-fill "$DATE" "" "${conn_specs[@]}" || echo "  (connections graph render failed)"
    VAULT normalize connections
  fi
elif [ "$projects_total" -ge 2 ]; then
  # Also rebuild when a map is newer than the graph — covers agg-only runs where no
  # overview changed but deep maps did move. (The sync step below touches connections.md.)
  maps_newer="" agg_changed=0
  [ -f "$conn" ] && maps_newer="$(find "$KNOW_DIR" -mindepth 2 -maxdepth 2 -name '*.md' \
      ! -name '*.decisions.md' ! -name '*.overview.md' -newer "$conn" -print -quit 2>/dev/null)"
  [ -f "$conn" ] && grep -q '^edges: mechanical$' "$conn" && agg_changed=1
  for proj in "${proj_names[@]}"; do
    [ -f "$KNOW_DIR/$proj/$proj.overview.md" ] && [ "$KNOW_DIR/$proj/$proj.overview.md" -nt "$conn" ] && agg_changed=1
  done
  if [ "$digested" -gt 0 ] || [ ! -f "$conn" ] || [ "$FORCE" -eq 1 ] || [ "$agg_changed" -eq 1 ] || [ -n "$maps_newer" ]; then
    echo "connect  synthesizing cross-project graph across $projects_total projects ..."
    # Read the already-distilled project OVERVIEWS, not the raw per-repo maps (O(projects), not O(repos)).
    project_list="$(for p in "${proj_names[@]}"; do printf '%s [%s], ' "$p" "${PROJ_MEMBERS[$p]}"; done)"
    if CPROMPT="$(RENDER connections DATE="$DATE" PROJECT_LIST="$project_list")" \
         && claude_call connections "" "" "Read,Grep,Glob,Write" "$CPROMPT" >/dev/null 2>&1 \
         && [ -f "$conn" ]; then
      VAULT normalize connections
      echo "  ok    connections.md"
    else
      echo "  FAIL  connections.md"
    fi
  fi
fi

# --- Derived links, top-level index, vault check ------------------------------
# Mechanical (no Claude turn): project uplinks, Branches lines, per-repo
# Connections sections (derived from the [[a]] → [[b]] edges), and index.md.
VAULT sync
[ -f "$conn" ] && touch "$conn"      # so the sync's own map edits don't look like new work
# --- HOOK H4: search index (no Claude). Guarded by LIBRARIAN_NO_INDEX. ---
[ -z "${LIBRARIAN_NO_INDEX:-}" ] && { PY index.py build || echo "  (index build failed)"; }
VAULT check || echo "  (vault check found problems — see above)"

echo "----"
echo "digested: $digested  skipped: $skipped  failed: $failed"
[ "$((branches_done + branches_failed))" -gt 0 ] && echo "branches: $branches_done written, $branches_failed failed"
echo "index: $KNOW_DIR/index.md"
if [ "$failed" -gt 0 ]; then
  echo "failed: ${failed_names[*]}"
  exit 1
fi
