#!/usr/bin/env python3
"""
librarian_core.py — shared tool logic for the librarian, transport-agnostic.

Imported by both transports:
  - librarian_mcp.py   (stdio, zero-dependency, for local use)
  - librarian_http.py  (Streamable HTTP + bearer token, for VM deployment)

Every call is appended to librarian.log (one line: time, tool, status, duration,
detail) so you can `tail -f librarian.log` to watch all traffic — the same
observability whether the server runs locally or on a VM.
"""

import os
import re
import json
import shlex
import shutil
import hashlib
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from pathlib import Path

# Shared utils (claude_run, ledger): code always lives next to this file's repo, whatever
# LIBRARIAN_ROOT points at.
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "utils"))
import claude_run  # noqa: E402
import citecheck  # noqa: E402


def _find_root(start):
    """Locate the project root (where CLAUDE.md / .repositories live), so this
    works whether the server file sits at the root or in a subdir like utils/."""
    d = start
    for _ in range(6):
        if (d / "CLAUDE.md").exists() or (d / ".repositories").is_dir():
            return d
        if d.parent == d:
            break
        d = d.parent
    return start


# I-13: LIBRARIAN_ROOT (data root) wins; else the repo dir.
ROOT_DIR = (Path(os.environ["LIBRARIAN_ROOT"]) if os.environ.get("LIBRARIAN_ROOT")
            else _find_root(Path(__file__).resolve().parent))
REPOS_DIR = ROOT_DIR / ".repositories"
KNOW_DIR = ROOT_DIR / ".knowledge"            # curated maps, built by utils/digest.sh
CACHE_DIR = KNOW_DIR / ".qa-cache"            # ask_librarian answer cache (dot-dir: not a
                                               # vault note, never mistaken for a repo)
LOG_DIR = ROOT_DIR / ".logs"
LOG_FILE = LOG_DIR / "librarian.log"          # concise one-line-per-call audit
FEED_FILE = LOG_DIR / "librarian-feed.log"    # live trace of Claude's steps (tail -f in tmux)

def _config(key, default):
    """Resolve a librarian setting, shared with the shell scripts via the repo's
    librarian.conf. Order: an env var of the same name wins, else the value in
    librarian.conf (shell `: "${KEY:=value}"` or `KEY=value`, comments skipped),
    else `default`. So one edit in librarian.conf applies to shell and Python alike.
    """
    val = os.environ.get(key)
    if val:
        return val
    conf = ROOT_DIR / "librarian.conf"
    if conf.exists():
        pat = re.compile(re.escape(key) + r':?=["\']?([^"\'}\s]+)')
        for line in conf.read_text().splitlines():
            line = line.strip()
            if not line or line.startswith("#"):    # skip blanks and comments
                continue
            m = pat.search(line)
            if m:
                return m.group(1)
    return default


def _config_int(key, default):
    """_config() coerced to int, falling back to the default on a bad value."""
    try:
        return int(_config(key, str(default)))
    except ValueError:
        return default


MODEL = _config("LIBRARIAN_MODEL", "sonnet")        # backfill/digest: passed to `claude --model`
ASK_MODEL = _config("LIBRARIAN_ASK_MODEL", "haiku")  # ask_librarian only: on another agent's critical path, so default fast
# Policy: never Opus. Any opus value is downgraded to sonnet; non-haiku models run
# at low effort.
def _no_opus(model):
    return "sonnet" if "opus" in model.lower() else model


def _effort_args(model):
    return [] if "haiku" in model.lower() else ["--effort", "low"]


MODEL = _no_opus(MODEL)
ASK_MODEL = _no_opus(ASK_MODEL)
# Read-only git. The `git -C <path> <sub> *` forms let the sub-agent read any branch
# of a mirrored repo (`git -C .repositories/<repo> show origin/<branch>:<path>`)
# without a checkout; mutating subcommands (checkout, config, ...) stay unmatched.
# Deliberately NOT allowed: grep (`-O` runs a pager command) and diff (`-c diff.external`);
# the `*` cannot exclude options, so show/log still accept --output and -c — an accepted
# residual risk of letting the sub-agent read untrusted repo content (see README).
ALLOWED_TOOLS = ("Read,Grep,Glob,Bash(git log:*),Bash(git show:*),Bash(git blame:*),"
                 "Bash(git ls-tree:*),Bash(git -C * show *),Bash(git -C * log *),"
                 "Bash(git -C * ls-tree *),Bash(git -C * blame *)")
ASK_TIMEOUT = _config_int("LIBRARIAN_ASK_TIMEOUT", 600)   # seconds for a librarian query
SEARCH_CAP = _config_int("LIBRARIAN_SEARCH_CAP", 50)      # max grep matches returned
LINE_CAP = _config_int("LIBRARIAN_LINE_CAP", 300)         # max chars per match line
CLAUDE_BIN = _config("LIBRARIAN_CLAUDE_BIN", "claude")    # the claude executable (tests: the fake)
os.environ.setdefault("LIBRARIAN_CLAUDE_BIN", CLAUDE_BIN)   # claude_run reads the env only
MAX_LOG_BYTES = 10 * 1024 * 1024   # cap each log file at 10 MB, keep one rollover


def _rotate_if_big(path):
    """Roll a log over to <name>.1 once it hits the size cap, so the active
    file never exceeds MAX_LOG_BYTES. Best-effort; tolerant of concurrent writers."""
    try:
        if path.exists() and path.stat().st_size >= MAX_LOG_BYTES:
            path.replace(path.with_name(path.name + ".1"))
    except Exception:
        pass


def _log(tool, status, dur, detail=""):
    """Append one observability line. Best-effort — never breaks a call."""
    try:
        LOG_DIR.mkdir(parents=True, exist_ok=True)
        _rotate_if_big(LOG_FILE)
        ts = datetime.now().astimezone().isoformat(timespec="seconds")
        with open(LOG_FILE, "a", encoding="utf-8") as f:
            f.write(f"{ts}\t{tool}\t{status}\t{dur:.1f}s\t{detail}\n")
    except Exception:
        pass


def _now():
    return datetime.now().timestamp()


# --- live feed: render Claude's streamed steps for the tmux watcher ----------

def _feed(line):
    """Append a line to the live feed (watched via `tail -f` in tmux)."""
    try:
        LOG_DIR.mkdir(parents=True, exist_ok=True)
        _rotate_if_big(FEED_FILE)
        with open(FEED_FILE, "a", encoding="utf-8") as f:
            f.write(line + "\n")
    except Exception:
        pass


def _brief(inp, limit=160):
    """One-line summary of a tool_use input."""
    if isinstance(inp, dict):
        parts = []
        for k, v in inp.items():
            vs = str(v).replace("\n", " ")
            if len(vs) > 60:
                vs = vs[:60] + "…"
            parts.append(f"{k}={vs}")
        s = ", ".join(parts)
    else:
        s = str(inp)
    return s[:limit] + ("…" if len(s) > limit else "")


def _preview(content, limit=120):
    """Short preview of a tool_result's content."""
    if isinstance(content, list):
        s = " ".join(b.get("text", "") for b in content
                     if isinstance(b, dict) and b.get("type") == "text")
    else:
        s = str(content)
    s = s.replace("\n", " ").strip()
    return (s[:limit] + "…") if len(s) > limit else s


def _render_event(evt):
    """Turn one stream-json event into a readable feed line (or None to skip)."""
    t = evt.get("type")
    if t == "assistant":
        out = []
        for block in evt.get("message", {}).get("content", []):
            bt = block.get("type")
            if bt == "text":
                txt = block.get("text", "").strip()
                if txt:
                    out.append("  " + txt)
            elif bt == "tool_use":
                out.append(f"  → {block.get('name')}({_brief(block.get('input', {}))})")
        return "\n".join(out) if out else None
    if t == "user":
        for block in evt.get("message", {}).get("content", []):
            if block.get("type") == "tool_result":
                return f"    ✓ {_preview(block.get('content', ''))}"
    return None


# --- knowledge base helpers --------------------------------------------------

def _vault_file(directory, new_name, legacy_name):
    """Vault notes have unique filenames (<repo>/<repo>.md ...). A not-yet-migrated
    .knowledge/ still has index.md/decisions.md/overview.md; fall back to those so a
    server restarted before `python3 utils/vault.py migrate` keeps working."""
    p = directory / new_name
    if p.is_file():
        return p
    legacy = directory / legacy_name
    return legacy if legacy.is_file() else p


def _safe_name(name):
    name = (name or "").strip().strip("/")
    if not name or "/" in name or name.startswith("."):
        return None
    return name


def _map_path(repo):
    """Path to a repo's curated map, or None if the name is unsafe/absent."""
    repo = _safe_name(repo)
    if repo is None:
        return None
    return _vault_file(KNOW_DIR / repo, f"{repo}.md", "index.md")


def _slug(branch):
    """Must match utils/vault.py slug()."""
    base = branch.replace("/", "__")
    if re.search(r'[#|^\[\]\\:*?"<>\s]', branch) or "__" in branch:
        safe = re.sub(r'[#|^\[\]\\:*?"<>\s]', "_", base)
        return f"{safe}-{hashlib.sha1(branch.encode()).hexdigest()[:6]}"
    return base


def _valid_branch(branch):
    """A conservative git ref-name check; the value reaches git/grep argv and a prompt."""
    return bool(re.fullmatch(r"[\w.@+#/-]+", branch)) and ".." not in branch \
        and not branch.startswith(("-", "/")) and not branch.endswith(("/", ".lock"))


def _branch_note_path(repo, branch):
    repo = _safe_name(repo)
    if repo is None or not _valid_branch(branch):
        return None
    return KNOW_DIR / repo / "branches" / f"{repo}@{_slug(branch)}.md"


def _branch_sha(repo, branch):
    """Short sha of origin/<branch> in the mirror, or '' if the branch is absent."""
    if _safe_name(repo) is None or not _valid_branch(branch):
        return ""
    try:
        r = subprocess.run(["git", "-C", str(REPOS_DIR / repo), "rev-parse", "--short",
                            "--verify", "-q", f"refs/remotes/origin/{branch}"],
                           capture_output=True, text=True, timeout=10)
        return r.stdout.strip() if r.returncode == 0 else ""
    except Exception:
        return ""


def _map_summary(repo):
    """The one-line `summary:` from a repo's map frontmatter, or '' if none."""
    p = _map_path(repo)
    if not p or not p.is_file():
        return ""
    try:
        lines = p.read_text(encoding="utf-8").splitlines()
    except Exception:
        return ""
    if not lines or lines[0].strip() != "---":
        return ""
    for line in lines[1:]:           # scan only within the frontmatter block
        if line.strip() == "---":
            break
        if line.startswith("summary:"):
            v = line[len("summary:"):].strip()
            if len(v) >= 2 and v[0] == v[-1] == '"':
                v = re.sub(r'\\(.)', r'\1', v[1:-1])
            return v
    return ""


def _project_of(name):
    """Project code = the prefix before the first '_' or '-' delimiter. Repos in
    the org share a high-level project code (e.g. sierra_crawler-tiktok and
    sierra_sml-harvest-agent both belong to 'sierra'); the delimiter may be
    either '_' or '-', so we split on whichever comes first."""
    return re.split(r"[_-]", (name or "").strip(), maxsplit=1)[0]


def _mapped_repos():
    """Names of repos that have a curated map (.knowledge/<repo>/<repo>.md)."""
    if not KNOW_DIR.is_dir():
        return []
    return sorted(d.name for d in KNOW_DIR.iterdir()
                  if d.is_dir() and not d.name.startswith(".")
                  and ((d / f"{d.name}.md").is_file() or (d / "index.md").is_file()))


def _projects():
    """Map of project code -> sorted member repo names, over mapped repos."""
    groups = {}
    for name in _mapped_repos():
        groups.setdefault(_project_of(name), []).append(name)
    for members in groups.values():
        members.sort()
    return groups


def _overview_path(project):
    """Path to a project's synthesized overview, or None if the name is unsafe."""
    project = _safe_name(project)
    if project is None:
        return None
    return _vault_file(KNOW_DIR / project, f"{project}.overview.md", "overview.md")


# --- ask_librarian answer cache ----------------------------------------------
# Keyed on the normalised (question, project, repos, branch, depth). Dependencies are the
# repo@branch set the answer CITES (utils/citecheck.parse), each stored with its tip sha; with
# no citations the old scope rule applies. An entry is a hit only while every dependency sha is
# unchanged and the entry is younger than ASK_CACHE_MAX_AGE_DAYS. Old-format entries are misses.

def _map_commit(repo):
    """The `commit:` frontmatter field from a repo's curated map, or '' if none."""
    p = _map_path(repo)
    if not p or not p.is_file():
        return ""
    try:
        lines = p.read_text(encoding="utf-8").splitlines()
    except Exception:
        return ""
    if not lines or lines[0].strip() != "---":
        return ""
    for line in lines[1:]:
        if line.strip() == "---":
            break
        if line.startswith("commit:"):
            return line[len("commit:"):].strip()
    return ""


def _cache_scope_repos(repos):
    """Repos a cached answer's correctness depends on. `repos` is a hard limit
    (the sub-agent can't read outside it), so that's the exact dependency set.
    Without it — whether unscoped or only `project`-hinted, which does NOT stop
    the sub-agent reaching elsewhere — the only safe fingerprint is the whole
    mapped mirror; anything narrower could serve a stale answer silently after
    an out-of-scope repo it actually consulted changes."""
    if repos:
        return sorted(set(r.strip() for r in repos if r.strip()))
    return _mapped_repos()


def _cache_norm_question(question):
    q = re.sub(r"\s+", " ", (question or "").casefold()).strip()
    return q.rstrip(".?! ")


def _cache_key(question, project, repos, branch="", depth="standard"):
    norm_repos = ",".join(sorted(set(r.strip() for r in repos if r.strip()))) if repos else ""
    raw = "\x1f".join([_cache_norm_question(question), project or "", norm_repos,
                       branch or "", depth or "standard"])
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:24]


def _cache_path(key):
    # Sharded by the hash's first 2 hex chars (same trick as git's object store)
    # so one flat directory never has to hold every cached question — a lookup
    # is still one direct path check either way, this just keeps `ls`/backups/
    # the filesystem sane once there are thousands of entries.
    return CACHE_DIR / key[:2] / f"{key}.json"


def _repo_tip(repo, branch=""):
    """Full sha of a mirror repo's tip: origin/<branch>, or for the default branch
    the clone's HEAD plus origin/HEAD (either moving counts). '' if unresolvable."""
    def rev(ref):
        r = subprocess.run(["git", "-C", str(REPOS_DIR / repo), "rev-parse", "--verify", "-q", ref],
                           capture_output=True, text=True, timeout=10)
        return r.stdout.strip() if r.returncode == 0 else ""
    try:
        if branch:
            return rev(f"refs/remotes/origin/{branch}") if _valid_branch(branch) else ""
        head = rev("HEAD")
        return f"{head}|{rev('refs/remotes/origin/HEAD')}" if head else ""
    except Exception:
        return ""


def _cache_deps(repos, answer, branch=""):
    """{"repo@branch": tip sha} the answer depends on: the repos it cites (that exist
    in the mirror), else — no usable citation — the old scope rule."""
    deps = {}
    for c in citecheck.parse(answer):
        name = _safe_name(c.repo)
        if name is None or not (REPOS_DIR / name).is_dir():
            continue
        b = c.branch or branch or ""
        sha = _repo_tip(name, b)
        if sha:
            deps[f"{name}@{b or 'HEAD'}"] = sha
    if deps:
        return deps
    for r in _cache_scope_repos(repos):
        sha = _repo_tip(r, branch or "")
        if sha:
            deps[f"{r}@{branch or 'HEAD'}"] = sha
    return deps


def _cache_lookup(question, project, repos, branch="", depth="standard"):
    """The cached answer (with a provenance header), or None on a miss: no entry,
    old-format/corrupt entry, too old, or any dependency's tip moved."""
    if os.environ.get("LIBRARIAN_NO_CACHE") == "1":
        return None
    try:
        path = _cache_path(_cache_key(question, project, repos, branch, depth))
        if not path.is_file():
            return None
        entry = json.loads(path.read_text(encoding="utf-8"))
        deps, answer = entry.get("deps"), entry.get("answer")
        if not isinstance(deps, dict) or not deps or not answer:
            return None
        cached_at = datetime.fromisoformat(entry["cached_at"])
        if cached_at.tzinfo is None:
            cached_at = cached_at.astimezone()
        max_days = _config_int("ASK_CACHE_MAX_AGE_DAYS", 14)
        if (datetime.now().astimezone() - cached_at).total_seconds() >= max_days * 86400:
            return None
        for dep, sha in deps.items():
            repo, _, b = dep.partition("@")
            if _repo_tip(repo, "" if b == "HEAD" else b) != sha:
                return None
        return f"(cached answer; sources unchanged since {cached_at.date().isoformat()})\n\n{answer}"
    except Exception:
        return None


def _cache_store(question, project, repos, answer, branch="", depth="standard", cacheable=True):
    """Best-effort: a caching failure must never break a successful answer."""
    if not cacheable or os.environ.get("LIBRARIAN_NO_CACHE") == "1":
        return
    try:
        deps = _cache_deps(repos, answer, branch)
        if not deps:
            return
        path = _cache_path(_cache_key(question, project, repos, branch, depth))
        path.parent.mkdir(parents=True, exist_ok=True)
        entry = {
            "question": _cache_norm_question(question),
            "project": project or None,
            "repos": sorted(repos) if repos else None,
            "branch": branch or None,
            "depth": depth or "standard",
            "deps": deps,
            "answer": answer,
            "cached_at": datetime.now().astimezone().isoformat(timespec="seconds"),
        }
        path.write_text(json.dumps(entry, indent=2), encoding="utf-8")
    except Exception:
        pass


# --- tools: each returns a text string --------------------------------------

def list_repositories():
    t0 = _now()
    if not REPOS_DIR.is_dir():
        _log("list_repositories", "error", _now() - t0, "no mirror dir")
        return "error: mirror directory .repositories/ not found."
    repos = sorted((p for p in REPOS_DIR.iterdir() if p.is_dir()), key=lambda p: p.name)
    if not repos:
        _log("list_repositories", "ok", _now() - t0, "empty")
        return "Mirror is empty — no repositories cloned yet."

    def describe(p):
        if (p / ".git").exists():
            try:
                h = subprocess.run(["git", "-C", str(p), "rev-parse", "--short", "HEAD"],
                                   capture_output=True, text=True, timeout=10).stdout.strip()
                d = subprocess.run(["git", "-C", str(p), "log", "-1", "--format=%cI"],
                                   capture_output=True, text=True, timeout=10).stdout.strip()
                head = f"{p.name}  @{h}  (last commit {d})"
            except Exception:
                head = f"{p.name}  (git info unavailable)"
        else:
            head = f"{p.name}  (not a git repo)"
        # Append the curated one-liner so callers can pick a repo without a query.
        summary = _map_summary(p.name)
        return f"  {head}\n      {summary}" if summary else f"  {head}"

    # Group by project code so a caller can scope a question to one family.
    groups = {}
    for p in repos:
        groups.setdefault(_project_of(p.name), []).append(p)

    blocks = []
    for proj in sorted(groups):
        members = groups[proj]
        has_overview = _overview_path(proj) and _overview_path(proj).is_file()
        tag = "  [project overview available]" if has_overview else ""
        body = "\n".join(describe(p) for p in members)
        blocks.append(f"project {proj}  ({len(members)} repo(s)){tag}\n{body}")

    mapped = sum(1 for p in repos if _map_summary(p.name))
    hint = ("" if mapped == len(repos)
            else f"\n\n({mapped}/{len(repos)} have a knowledge-base map; "
                 "run utils/digest.sh to build the rest.)")
    header = (f"{len(repos)} repositories across {len(groups)} project(s). Pass a "
              "project code to ask_librarian/read_project_map to scope a question.\n\n")
    _log("list_repositories", "ok", _now() - t0, f"{len(repos)} repos / {len(groups)} projects")
    return header + "\n\n".join(blocks) + hint


def _read_branch_note(repo, branch, t0):
    p = _branch_note_path(repo, branch)
    if p is None:
        _log("read_repo_map", "error", _now() - t0, f"bad branch {repo!r}@{branch!r}")
        return f"error: invalid repo or branch ({repo!r}, {branch!r})."
    if p.is_file():
        _log("read_repo_map", "ok", _now() - t0, f"{repo}@{branch}")
        return p.read_text(encoding="utf-8")
    avail = sorted(f.stem.split("@", 1)[1] for f in p.parent.glob(f"{repo}@*.md")) \
        if p.parent.is_dir() else []
    sha = _branch_sha(repo, branch)
    _log("read_repo_map", "ok", _now() - t0, f"no branch note {repo}@{branch}")
    return (f"No knowledge-base note for branch '{branch}' of '{repo}'"
            + (f" (the branch exists in the mirror at {sha}; ask_librarian with `branch` reads it from git)."
               if sha else " (and the branch is not in the mirror).")
            + (f" Branch notes available (slugs, '/' shown as '__'): {', '.join(avail)}." if avail else ""))


def read_repo_map(repo=None, branch=None):
    """Return a curated knowledge-base map: the top-level index when no repo is
    named, a single repo's map, or — with `branch` — that branch's note (env
    branches: a full map; feature branches: a delta against the default branch).
    Cheap — pre-distilled, no Claude turn."""
    t0 = _now()
    branch = (branch or "").strip()
    if branch and not repo:
        return "error: 'branch' needs a 'repo' (see list_repositories)."
    if branch:
        return _read_branch_note(repo, branch, t0)
    if not repo:
        idx = KNOW_DIR / "index.md"
        if not idx.is_file():
            _log("read_repo_map", "ok", _now() - t0, "no index")
            return ("No knowledge base yet — run utils/digest.sh (or the sync loop) "
                    "to build .knowledge/. Use list_repositories meanwhile.")
        _log("read_repo_map", "ok", _now() - t0, "index")
        return idx.read_text(encoding="utf-8")

    p = _map_path(repo)
    if p is None:
        _log("read_repo_map", "error", _now() - t0, f"bad name {repo!r}")
        return f"error: invalid repo name {repo!r}."
    if not p.is_file():
        names = sorted(d.name for d in KNOW_DIR.iterdir() if d.is_dir()) \
            if KNOW_DIR.is_dir() else []
        avail = (" Available maps: " + ", ".join(names)) if names else ""
        _log("read_repo_map", "ok", _now() - t0, f"no map {repo}")
        return (f"No map for '{repo}' yet (run utils/digest.sh to build it)."
                f"{avail}")
    _log("read_repo_map", "ok", _now() - t0, repo)
    return p.read_text(encoding="utf-8")


def read_project_map(project):
    """Return a project's synthesized overview: what the family of repos does, the
    role of each member, the end-to-end flow and shared contracts within the
    project. Cheap — pre-distilled, no Claude turn. The right FIRST read when a
    question is scoped to a project code."""
    t0 = _now()
    if not project:
        _log("read_project_map", "error", _now() - t0, "no project")
        return "error: 'project' is required (see list_repositories for project codes)."
    p = _overview_path(project)
    if p is None:
        _log("read_project_map", "error", _now() - t0, f"bad name {project!r}")
        return f"error: invalid project code {project!r}."
    members = _projects().get(project, [])
    if p.is_file():
        _log("read_project_map", "ok", _now() - t0, project)
        return p.read_text(encoding="utf-8")
    # No synthesized overview. A single-repo project IS its repo map; fall back.
    if len(members) == 1:
        _log("read_project_map", "ok", _now() - t0, f"{project} (single-repo fallback)")
        return (f"Project '{project}' is a single repository; see its map:\n\n"
                + read_repo_map(members[0]))
    if members:
        listing = "\n".join(f"  - {m}: {_map_summary(m) or '(no summary)'}" for m in members)
        _log("read_project_map", "ok", _now() - t0, f"{project} (no overview)")
        return (f"No synthesized overview for project '{project}' yet (run "
                f"utils/digest.sh to build it). Its {len(members)} member repos:\n"
                f"{listing}\n\nUse read_repo_map on any of these meanwhile.")
    avail = ", ".join(sorted(_projects())) or "(none)"
    _log("read_project_map", "ok", _now() - t0, f"no project {project}")
    return f"No project '{project}' in the knowledge base. Known projects: {avail}."


def read_repo_history(repo):
    """Return a repo's decision log: a reverse-chronological record, mined from
    git history, of what changed and why. Cheap — pre-distilled, no Claude turn."""
    t0 = _now()
    if not repo:
        _log("read_repo_history", "error", _now() - t0, "no repo")
        return "error: 'repo' is required (see list_repositories)."
    base = _map_path(repo)
    if base is None:
        _log("read_repo_history", "error", _now() - t0, f"bad name {repo!r}")
        return f"error: invalid repo name {repo!r}."
    p = _vault_file(base.parent, f"{base.parent.name}.decisions.md", "decisions.md")
    if not p.is_file():
        _log("read_repo_history", "ok", _now() - t0, f"no log {repo}")
        return (f"No decision log for '{repo}' yet — it is appended as the sync loop "
                "picks up new commits (run utils/digest.sh to seed it now).")
    _log("read_repo_history", "ok", _now() - t0, repo)
    return p.read_text(encoding="utf-8")


def read_connections():
    """Return the cross-repo integration graph: who calls whom, shared contracts,
    and the end-to-end data flow across repos. Cheap — no Claude turn."""
    t0 = _now()
    p = KNOW_DIR / "connections.md"
    if not p.is_file():
        _log("read_connections", "ok", _now() - t0, "absent")
        return ("No cross-repo connections graph yet — it is built once at least two "
                "repos have maps (run utils/digest.sh). Use list_repositories meanwhile.")
    _log("read_connections", "ok", _now() - t0, "ok")
    return p.read_text(encoding="utf-8")


# Vendored/generated/lock files are noise for code search; excluded even when tracked by mistake.
_SEARCH_EXCLUDES = [":(exclude)*.min.*"] + [
    f":(exclude,glob)**/{n}" for n in ("package-lock.json", "yarn.lock", "pnpm-lock.yaml",
                                      "poetry.lock", "Cargo.lock", "go.sum", "*.lock")] + [
    f":(exclude,glob)**/{d}/**" for d in ("node_modules", "dist")]
SEARCH_WORKERS, SEARCH_REPO_TIMEOUT, SEARCH_TOTAL_TIMEOUT = 8, 10, 30
_NO_REF = ("bad revision", "unknown revision", "ambiguous argument", "invalid object name",
           "not a valid object", "unable to resolve revision")


def _grep_one(repo, pattern, ref, pathspecs, deadline):
    """git grep in one mirror clone -> (repo, lines, status); status: ok|noref|bad|timeout."""
    budget = min(SEARCH_REPO_TIMEOUT, deadline - _now())
    if budget <= 0:
        return repo, [], "timeout"
    cmd = ["git", "-C", str(REPOS_DIR / repo), "grep", "-nI", "--no-color", "-e", pattern, ref,
           "--", *pathspecs]
    try:
        res = subprocess.run(cmd, capture_output=True, text=True, errors="replace", timeout=budget)
    except subprocess.TimeoutExpired:
        return repo, [], "timeout"             # keep the other repos' results
    if res.returncode >= 2:                    # 1 = no match (fine); >=2 = bad regex / no such ref
        return repo, [], ("noref" if any(m in res.stderr for m in _NO_REF) else "bad")
    prefix = ref + ":"
    return repo, [ln[len(prefix):] for ln in res.stdout.splitlines() if ln.startswith(prefix)], "ok"


def _git_grep(pattern, names, ref, path_glob):
    """Parallel `git grep` over tracked files at `ref` -> ({repo: lines}, statuses by repo)."""
    pathspecs = list(_SEARCH_EXCLUDES)
    glob = (path_glob or "").strip().lstrip("/")
    glob = glob[2:] if glob.startswith("./") else glob
    if glob:
        pathspecs = [f":(glob){glob}", f":(glob)**/{glob}"] + pathspecs
    deadline = _now() + SEARCH_TOTAL_TIMEOUT
    with ThreadPoolExecutor(max_workers=SEARCH_WORKERS) as pool:
        results = list(pool.map(lambda r: _grep_one(r, pattern, ref, pathspecs, deadline), names))
    return ({r: ls for r, ls, st in results if st == "ok"}, {r: st for r, _, st in results})


def _search_names(repos):
    if repos:
        return sorted({n for n in (_safe_name(r) for r in repos) if n and (REPOS_DIR / n).is_dir()})
    return sorted(p.name for p in REPOS_DIR.iterdir() if (p / ".git").exists()) \
        if REPOS_DIR.is_dir() else []


def _search_branch(pattern, repos, branch, path_glob, t0):
    """git grep over origin/<branch> in each repo — no checkout, mirror untouched."""
    if not _valid_branch(branch):
        return f"error: invalid branch {branch!r}."
    names = _search_names(repos)
    if repos and not names:
        return "error: none of the named repos exist in the mirror."
    having = [r for r in names if _branch_sha(r, branch)]
    if not having:
        _log("search_code", "ok", _now() - t0, f"no repo has branch {branch}")
        return f"No searched repo has a branch named '{branch}' in the mirror."
    hits, status = _git_grep(pattern, having, f"origin/{branch}", path_glob)
    if having and all(status[r] == "bad" for r in having):
        _log("search_code", "error", _now() - t0, f"invalid pattern @{branch}: {pattern[:80]}")
        return f"error: invalid pattern {pattern!r}."
    lines = [f"{r}@{branch}/{ln}" for r in having for ln in hits.get(r, [])]
    if not lines:
        _log("search_code", "ok", _now() - t0, f"0 matches @{branch}: {pattern[:80]}")
        return f"No matches for: {pattern} (searched {len(having)} repo(s) on branch '{branch}')"
    _log("search_code", "ok", _now() - t0, f"{len(lines)} matches @{branch}: {pattern[:80]}")
    return _format_hits(lines, pattern, f" on branch '{branch}' ({len(having)} repo(s) have it)")


def _format_hits(lines, pattern, where=""):
    shown = [(ln if len(ln) <= LINE_CAP else ln[:LINE_CAP] + " …") for ln in lines[:SEARCH_CAP]]
    if len(lines) > SEARCH_CAP:
        head = f"{len(lines)} matches (showing {SEARCH_CAP}) for '{pattern}'{where}:"
    else:
        head = f"{len(lines)} match(es) for '{pattern}'{where}:"
    return head + "\n" + "\n".join(shown)


def search_code(pattern, repos=None, branch=None, path_glob=None):
    t0 = _now()
    pattern = (pattern or "").strip()
    if not pattern:
        return "error: 'pattern' is required."
    repos = repos or []
    branch = (branch or "").strip()
    if branch:
        return _search_branch(pattern, repos, branch, path_glob, t0)
    names = _search_names(repos)
    if not names:
        if repos:
            _log("search_code", "error", _now() - t0, "bad repos")
            return "error: none of the named repos exist in the mirror."
        _log("search_code", "ok", _now() - t0, f"0 matches: {pattern[:80]}")
        return f"No matches for: {pattern}"
    hits, status = _git_grep(pattern, names, "HEAD", path_glob)
    if all(st == "bad" for st in status.values()):
        _log("search_code", "error", _now() - t0, f"invalid pattern: {pattern[:80]}")
        return f"error: invalid pattern {pattern!r}."
    lines = [f"{r}/{ln}" for r in names for ln in hits.get(r, [])]
    if not lines:
        _log("search_code", "ok", _now() - t0, f"0 matches: {pattern[:80]}")
        return f"No matches for: {pattern}"
    _log("search_code", "ok", _now() - t0, f"{len(lines)} matches: {pattern[:80]}")
    return _format_hits(lines, pattern)


ASK_DEPTHS = ("quick", "standard", "deep")


def _ask_depth_plan(depth):
    """-> (depth, model, max_turns, None) or (None, None, None, error text). quick/standard use
    ASK_MODEL under a turn cap (ASK_MAX_TURNS_QUICK 8 / ASK_MAX_TURNS_STANDARD 20); deep uses
    LIBRARIAN_DEEP_MODEL (default sonnet, never opus) with no cap."""
    d = "standard" if depth is None or depth == "" else depth
    if d not in ASK_DEPTHS:
        return None, None, None, f"error: invalid depth {depth!r}; use one of: {', '.join(ASK_DEPTHS)}."
    if d == "deep":
        return d, _no_opus(_config("LIBRARIAN_DEEP_MODEL", "sonnet")), None, None
    key, default = ("ASK_MAX_TURNS_QUICK", 8) if d == "quick" else ("ASK_MAX_TURNS_STANDARD", 20)
    return d, ASK_MODEL, _config_int(key, default), None


def ask_librarian(question, repos=None, project=None, branch=None, depth="standard"):
    t0 = _now()
    question = (question or "").strip()
    if not question:
        return "error: 'question' is required."
    depth, model, max_turns, err = _ask_depth_plan(depth)
    if err:
        return err

    repos = repos or []
    project = (project or "").strip()
    branch = (branch or "").strip()
    if branch and not _valid_branch(branch):
        return f"error: invalid branch {branch!r}."
    scope_label = f"project={project}" if project else f"repos={repos or 'all'}"
    if branch:
        scope_label += f" branch={branch}"
    detail = f"{scope_label} q={question[:120]!r}"

    # A repeat of the same normalised (question, project, repos, branch, depth) is served
    # instantly while every repo@branch the cached answer cites is unchanged and the entry is
    # within the age limit — no Claude turn, so a retry after a client timeout succeeds.
    cached = _cache_lookup(question, project, repos, branch, depth)
    if cached is not None:
        ts = datetime.now().astimezone().isoformat(timespec="seconds")
        _feed(f"\n┌─ {ts}  ask_librarian  ({scope_label})  [cache hit]")
        _feed(f"│  Q: {question}")
        _feed("└─ served from cache (no Claude turn)")
        _log("ask_librarian", "cache-hit", _now() - t0, detail)
        return cached

    claude_exe = (shlex.split(CLAUDE_BIN) or ["claude"])[0]
    if not shutil.which(claude_exe):
        _log("ask_librarian", "error", _now() - t0, "no claude CLI")
        return f"error: the '{claude_exe}' CLI is not on PATH."

    # Build a context preamble. A project code is a soft scope hint: point the
    # sub-agent at that family's overview and members first, but don't forbid
    # reaching into other repos if the answer needs it. Explicit `repos` is a
    # harder limit.
    preamble = ""
    if project:
        members = _projects().get(project, [])
        scope = (f" Its member repos: {', '.join(members)}." if members else "")
        preamble += (
            f"The agent asking is working on the '{project}' project. Start from that "
            f"project's curated overview at .knowledge/{project}/{project}.overview.md, then its "
            f"member repos' maps under .knowledge/{project}_*/ — they are the most "
            f"likely place for the answer.{scope} Consult other repos only if the "
            f"answer clearly lies outside this project.\n\n")
    if repos:
        preamble += f"Limit your search to these repositories: {', '.join(repos)}.\n\n"
    if branch:
        preamble += (
            f"This question is about the git branch '{branch}', NOT the default branch. Where a "
            f"repo has one, read its branch note first: .knowledge/<repo>/branches/<repo>@"
            f"{_slug(branch)}.md (env branches: a full map; feature branches: a delta against "
            f"the default branch). Then CONFIRM against that branch's source through git, never "
            f"the working tree: `git -C .repositories/<repo> show origin/{branch}:<path>`, "
            f"`git -C .repositories/<repo> ls-tree -r --name-only origin/{branch}`, or "
            f"`git -C .repositories/<repo> log origin/<default>..origin/{branch}` (only these "
            f"read-only forms are permitted; use the `search_code` tool's `branch` option for "
            f"content search). Cite as "
            f"<repo>@{branch}/path/to/file.ext:line, and say plainly in the answer that it "
            f"describes branch '{branch}'. If a repo has no such branch, say so. Note when the "
            f"branch is unmerged or behind/ahead of the default branch (the note's frontmatter "
            f"has ahead/behind).\n\n")
    prompt = f"{preamble}{question}" if preamble else question
    try:
        import retrieval
        pack = retrieval.context_pack(question, repos, project, branch)
    except Exception as e:  # a hint failure must never break an ask
        _log("ask_librarian", "pack-failed", 0, f"{type(e).__name__}: {e}")
        pack = ""
    try:
        extras = retrieval.prompt_extras()      # citation rule + symlink note (new path only)
    except Exception as e:  # a hint failure must never break an ask
        _log("ask_librarian", "extras-failed", 0, f"{type(e).__name__}: {e}")
        extras = ""
    if extras:
        prompt = f"{extras}\n\n{prompt}"
    if pack:
        prompt = f"{pack}\n\n{prompt}"

    ts = datetime.now().astimezone().isoformat(timespec="seconds")
    _feed(f"\n┌─ {ts}  ask_librarian  ({scope_label})")
    _feed(f"│  Q: {question}")

    # One ledgered, process-group-safe call (claude_run, I-10/I-11). Streaming keeps the live
    # feed: every event is rendered for the tmux watcher while the answer is captured.
    seen = {"tools": 0, "capped": False}

    def _on_event(evt):
        rendered = _render_event(evt)
        if rendered:
            _feed(rendered)
        if evt.get("type") == "assistant":
            seen["tools"] += sum(1 for b in evt.get("message", {}).get("content", [])
                                 if isinstance(b, dict) and b.get("type") == "tool_use")
        elif evt.get("type") == "result" and (evt.get("subtype") == "error_max_turns"
                                              or evt.get("terminal_reason") == "max_turns"):
            seen["capped"] = True

    # NB: --max-turns is passed on the stream path (see test_SLA23_depth_flags). claude counts a
    # "turn" its own way: bench run B logged num_turns 21-28 with ok=true under a cap of 20, so
    # ledger num_turns can exceed the cap; only an error_max_turns result is a cap hit.
    res = claude_run.run("ask", prompt, model=model, allowed_tools=ALLOWED_TOOLS,
                         branch=branch or None, max_turns=max_turns, stream=True,
                         on_event=_on_event, timeout=ASK_TIMEOUT)
    detail += f" turns={res.num_turns} tools={seen['tools']}"
    if res.returncode != 0 and seen["capped"] and max_turns:
        # Turn cap hit: claude exits 1 with no result text. Return what it said so far, flagged
        # as partial, and never cache it.
        _feed(f"└─ turn cap of {max_turns} hit")
        _log("ask_librarian", "max-turns", _now() - t0, detail)
        note = (f"(note: the turn cap of {max_turns} was hit; this answer is partial. "
                f"Re-ask with depth=deep or standard for a full one.)")
        return f"{note}\n{res.text.strip() or '(no partial answer was produced)'}"
    if res.returncode != 0:
        _feed("└─ FAILED")
        _log("ask_librarian", "fail", _now() - t0, detail)
        return f"error: librarian query failed.\n{res.stderr_tail.strip()}"

    answer = res.text.strip()
    if answer and extras:                        # R22 post-pass, new path only
        try:
            answer = retrieval.fix_citations(answer, repos, branch)
        except Exception as e:
            _log("ask_librarian", "citefix-failed", 0, f"{type(e).__name__}: {e}")
    if answer:
        _cache_store(question, project, repos, answer, branch, depth)
    _feed(f"└─ done in {_now() - t0:.1f}s")
    _log("ask_librarian", "ok", _now() - t0, detail)
    return answer or "(no answer returned)"


# --- new free tools (I-9): thin wrappers over retrieval.py (SLA-22) ---------------

def _free_tool(tool, detail, fn, *args):
    """Run a retrieval function, log one line, and turn any failure into error text."""
    t0 = _now()
    detail = " ".join(detail.split())
    try:
        sys.path.insert(0, str(Path(__file__).resolve().parent))
        import retrieval
        out = getattr(retrieval, fn)(*args)
    except Exception as e:  # a free tool must never take the server down
        _log(tool, "fail", _now() - t0, f"{detail} {type(e).__name__}: {e}")
        return f"error: {tool} failed: {e}"
    ok = not out.startswith("error:")
    _log(tool, "ok" if ok else "fail", _now() - t0, detail)
    return out


def find(query, kind="any", repos=None, branch=None, limit=20):
    return _free_tool("find", f"q={_brief(query, 60)} kind={kind} branch={branch or ''}",
                      "find_text", query, kind, repos, branch, limit)


def graph(node, depth=1, edge_types=None):
    return _free_tool("graph", f"node={node} depth={depth}", "graph_text", node, depth, edge_types)


def impact(node, depth=2):
    return _free_tool("impact", f"node={node} depth={depth}", "impact_text", node, depth)


def branch_status(repo=None, text=None):
    return _free_tool("branch_status", f"repo={repo or ''} text={_brief(text, 60) if text else ''}",
                      "branch_status_text", repo, text)


def workspace(name=None):
    return _free_tool("workspace", f"name={name or ''}", "workspace_text", name)


# Tool metadata (used by the stdio server's hand-rolled tools/list).
TOOLS = [
    {
        "name": "ask_librarian",
        "description": (
            "Ask a natural-language question about the organization's repositories and get a "
            "synthesized answer with citations (repo/path/file:line; repo@branch/path/file:line for "
            "a branch). Use for explanations, an "
            "API/contract, how something works, or anything spanning repos. Costs a Claude turn "
            "the first time; an exact repeat of the same question/project/repos is served "
            "instantly from cache as long as the repos it depends on haven't changed since — safe "
            "to retry the same question after a client-side timeout. To just locate code, prefer "
            "search_code. If you know the project code you're working on (e.g. 'sierra', "
            "'holocron'), pass it as `project` to scope and speed up the answer. Pass `branch` "
            "(e.g. 'production', 'staging') to ask about a non-default branch; the answer then "
            "names the branch and cites repo@branch/path:line."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "question": {"type": "string", "description": "The question to answer."},
                "project": {"type": "string",
                            "description": "Optional project code (prefix shared by a family of repos, "
                                           "e.g. 'sierra'). Points the librarian at that project's "
                                           "overview and member repos first. See list_repositories."},
                "repos": {"type": "array", "items": {"type": "string"},
                          "description": "Optional: hard-limit the search to these repo names (see list_repositories)."},
                "branch": {"type": "string",
                           "description": "Optional git branch to ask about (e.g. 'production'); default is each "
                                          "repo's default branch. See a repo map's Branches line for what exists."},
                "depth": {"type": "string", "enum": ["quick", "standard", "deep"], "default": "standard",
                          "description": "Effort tier. quick = fast model, max 8 turns (ASK_MAX_TURNS_QUICK); "
                                         "standard (default) = same model, max 20 turns; deep = the "
                                         "stronger model (LIBRARIAN_DEEP_MODEL), no turn cap. Never Opus."},
            },
            "required": ["question"],
        },
    },
    {
        "name": "list_repositories",
        "description": (
            "List the repositories in the mirror, GROUPED BY PROJECT CODE, each with its last "
            "commit and a one-line summary from its knowledge-base map. Cheap (no Claude turn). "
            "Use to discover the project codes and coverage, then read_project_map for a family "
            "or read_repo_map for one repo, then ask scoped with `project`."
        ),
        "inputSchema": {"type": "object", "properties": {}},
    },
    {
        "name": "read_project_map",
        "description": (
            "Return a project's synthesized overview: what the family of repos does, each "
            "member's role, the end-to-end flow and shared contracts WITHIN the project, with "
            "repo/path:line pointers. Cheap (no Claude turn). Read this FIRST when a question is "
            "scoped to a project code (e.g. 'sierra') — it orients across the whole family before "
            "you drill into one repo with read_repo_map."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "project": {"type": "string",
                            "description": "Project code (prefix shared by a family of repos; see list_repositories)."},
            },
            "required": ["project"],
        },
    },
    {
        "name": "read_repo_map",
        "description": (
            "Return a curated, pre-distilled map of the codebase: with no argument, the "
            "top-level index of all repos; with a repo name, that repo's overview — purpose, "
            "entry points, key components, APIs/contracts, where docs live, and gotchas, each "
            "with repo/path:line pointers. With `branch`, return that branch's note instead "
            "(env branches: a full map; feature branches: a delta vs the default branch). "
            "Cheap (no Claude turn). Read this FIRST to orient "
            "and locate the right files, then search_code/ask_librarian to dig in."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "repo": {"type": "string",
                         "description": "Optional repo name (see list_repositories). Omit for the top-level index."},
                "branch": {"type": "string",
                           "description": "Optional branch of `repo` (e.g. 'production'): return its branch note."},
            },
        },
    },
    {
        "name": "read_repo_history",
        "description": (
            "Return a repo's decision log: a reverse-chronological, pre-distilled record of "
            "what changed and WHY, mined from its git history (newest first). Cheap (no Claude "
            "turn). Use for 'why does it work this way', 'when/why did X change', 'what changed "
            "recently' — questions about evolution and rationale, not current structure."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "repo": {"type": "string",
                         "description": "Repo name (see list_repositories)."},
            },
            "required": ["repo"],
        },
    },
    {
        "name": "read_connections",
        "description": (
            "Return the cross-repo integration graph: which repo calls/depends on which and "
            "how, the shared contracts/schemas (with repo/path:line), and the end-to-end data "
            "flow across the system. Cheap (no Claude turn). Use FIRST for any question that "
            "spans repos or asks how one service's output reaches another."
        ),
        "inputSchema": {"type": "object", "properties": {}},
    },
    {
        "name": "search_code",
        "description": (
            "Raw grep across the mirrored repos. Returns matching repo/path:line locations with "
            "snippets (capped at 50). Cheap (no Claude turn). Use to find where something lives "
            "when you'll read it yourself; use ask_librarian for synthesis. With `branch`, "
            "greps that branch via git (no checkout) and returns repo@branch/path:line."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "pattern": {"type": "string", "description": "Text or basic-regex pattern."},
                "repos": {"type": "array", "items": {"type": "string"},
                          "description": "Optional: limit to these repo names."},
                "branch": {"type": "string",
                           "description": "Optional git branch to search (e.g. 'production'); default is the "
                                          "mirror's checked-out tree."},
                "path_glob": {"type": "string",
                              "description": "Optional pathspec glob (e.g. '*.py') limiting the search."},
            },
            "required": ["pattern"],
        },
    },
    {
        "name": "find",
        "description": ("Free (no Claude turn) ranked lookup over notes, symbols and file paths. "
                        "Returns locate hints with citations."),
        "inputSchema": {"type": "object", "properties": {
            "query": {"type": "string", "description": "Search text."},
            "kind": {"type": "string", "enum": ["any", "note", "symbol", "path"], "default": "any"},
            "repos": {"type": "array", "items": {"type": "string"}, "description": "Optional repo filter."},
            "branch": {"type": "string", "description": "Optional branch filter."},
            "limit": {"type": "integer", "default": 20}}, "required": ["query"]},
    },
    {
        "name": "graph",
        "description": ("Free (no Claude turn): typed edges around a graph node (e.g. 'repo:alpha_api'), "
                        "rendered `type: a -> b (evidence, origin)`."),
        "inputSchema": {"type": "object", "properties": {
            "node": {"type": "string", "description": "Node id, `<type>:<key>`."},
            "depth": {"type": "integer", "default": 1},
            "edge_types": {"type": "array", "items": {"type": "string"}, "description": "Optional edge-type filter."}},
            "required": ["node"]},
    },
    {
        "name": "impact",
        "description": ("Free (no Claude turn): what depends on a node, up to `depth` hops, grouped by repo."),
        "inputSchema": {"type": "object", "properties": {
            "node": {"type": "string", "description": "Node id, `<type>:<key>`."},
            "depth": {"type": "integer", "default": 2}}, "required": ["node"]},
    },
    {
        "name": "branch_status",
        "description": ("Free (no Claude turn): promotion status between environment branches of a repo, or "
                        "which watched branches contain a commit (`text` = sha prefix or ticket text)."),
        "inputSchema": {"type": "object", "properties": {
            "repo": {"type": "string", "description": "Optional repo name."},
            "text": {"type": "string", "description": "Optional sha prefix (>= 7 chars) or text in commit subjects."}}},
    },
    {
        "name": "workspace",
        "description": ("Free (no Claude turn): a workspace's members, plans, contracts, agent setup and "
                        "memories; with no name, the list of workspaces."),
        "inputSchema": {"type": "object", "properties": {
            "name": {"type": "string", "description": "Optional workspace name."}}},
    },
]
