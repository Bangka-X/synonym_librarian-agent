#!/usr/bin/env python3
"""Change planner (I-7).

    plan(repo=None) -> [{"repo","branch","target":"map|branch","action":"skip|stamp|patch|full",
                         "old","new","changed_files":[],"reason"}]

Map rows (one per repo, default branch) are decided from `old..new` of the default branch:
  skip   old == new and a decisions log exists
  stamp  only non-code paths changed (DIGEST_STAMP_GLOBS) and none of them is cited in the map
  patch  <= DIGEST_PATCH_MAX_FILES files, no manifest/Dockerfile/entrypoint change, no new or
         removed top-level directory, patch_chain < DIGEST_PATCH_MAX_CHAIN, last full build
         (`indexed:`) within DIGEST_FULL_MAX_AGE_DAYS
  full   everything else: missing map, unreachable old sha, force-push/reset, any limit exceeded
Branch rows come from branches.plan (alias/identical -> stamp, everything else -> full).

Inputs: `.knowledge/.changed.json` (I-4) when present and without `"stub": true` (R5), else every
repo is compared by HEAD sha vs the map's `commit:`. Map frontmatter read: `commit`, `mode`,
`patch_chain` (default 0), `indexed` (date of the last FULL build; patch/stamp never change it).
Everything here is read-only git (rev-parse, diff, ls-tree, log); nothing is fetched or checked out.

CLI: planner.py plan [--repo X] --json | replay --days N [--root R]
`digest.sh --plan` prints `plan --json` and exits 0 without running Claude.
"""
import argparse
import fnmatch
import json
import os
import re
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import branches  # noqa: E402
import conf  # noqa: E402
import vault  # noqa: E402

DEFAULT_STAMP_GLOBS = ("docs/*", "*.md", "*.rst", "tests/*", "test/*", ".github/*", "*.lock",
                       "package-lock.json", "yarn.lock", "pnpm-lock.yaml", "poetry.lock",
                       "*.png", "*.jpg", "*.jpeg", "*.gif", "*.svg", "*.ico", "LICENSE")
MANIFEST_GLOBS = ("package.json", "pyproject.toml", "requirements*.txt", "go.mod", "Cargo.toml",
                  "pom.xml", "build.gradle*", "Gemfile", "composer.json", "Dockerfile*",
                  "docker-compose*")
ENTRY_RE = re.compile(r"^(main|app|index|server|__main__|manage|wsgi|asgi)\.(py|js|mjs|cjs|ts|tsx|jsx|go|rs|java|kt|rb|php|cs)$")
GIT_ENV = {**os.environ, "GIT_OPTIONAL_LOCKS": "0", "GIT_TERMINAL_PROMPT": "0", "LC_ALL": "C"}


# --- git (read-only) ----------------------------------------------------------

def _git(gitdir, *args):
    return subprocess.run(["git", "-C", str(gitdir), "-c", "core.quotepath=false", *args],
                          capture_output=True, text=True, env=GIT_ENV)


def _out(gitdir, *args):
    r = _git(gitdir, *args)
    return r.stdout.strip() if r.returncode == 0 else ""


def _default_branch(gitdir):
    r = _out(gitdir, "symbolic-ref", "--short", "refs/remotes/origin/HEAD")
    if r.startswith("origin/"):
        return r[len("origin/"):]
    b = _out(gitdir, "rev-parse", "--abbrev-ref", "HEAD")
    if b and b != "HEAD" and _out(gitdir, "rev-parse", "--verify", "-q", f"refs/remotes/origin/{b}"):
        return b
    for b in ("main", "master"):
        if _out(gitdir, "rev-parse", "--verify", "-q", f"refs/remotes/origin/{b}"):
            return b
    return ""


def _tip(gitdir, branch):
    """(ref, full sha) of the default branch tip: origin/<branch> when present, else HEAD."""
    for ref in ([f"origin/{branch}"] if branch else []) + ["HEAD"]:
        sha = _out(gitdir, "rev-parse", "--verify", "-q", f"{ref}^{{commit}}")
        if sha:
            return ref, sha
    return None, None


def _name_status(gitdir, old, new):
    """[(status letter, path, old_path|None)] for old..new, or None if git failed."""
    r = _git(gitdir, "diff", "--name-status", "-z", "--find-renames", old, new)
    if r.returncode:
        return None
    parts = r.stdout.split("\0")
    out, i = [], 0
    while i < len(parts) and parts[i]:
        st = parts[i][0]
        if st in "RC":
            out.append((st, parts[i + 2], parts[i + 1]))
            i += 3
        else:
            out.append((st, parts[i + 1], None))
            i += 2
    return out


def _top_dirs(gitdir, rev):
    return set(_out(gitdir, "ls-tree", "-d", "--name-only", rev).splitlines())


# --- classification -----------------------------------------------------------

def stamp_globs():
    raw = conf.get("DIGEST_STAMP_GLOBS", "")
    globs = [g for g in re.split(r"[,|\s]+", raw) if g]
    return tuple(globs) or DEFAULT_STAMP_GLOBS


def _matches(path, globs):
    base = path.rsplit("/", 1)[-1]
    return any(fnmatch.fnmatchcase(path, g) or ("/" not in g and fnmatch.fnmatchcase(base, g)) for g in globs)


def _is_manifest(path):
    return any(fnmatch.fnmatchcase(path.rsplit("/", 1)[-1], g) for g in MANIFEST_GLOBS)


def limits():
    return (conf.get_int("DIGEST_PATCH_MAX_FILES", 15), conf.get_int("DIGEST_PATCH_MAX_CHAIN", 8),
            conf.get_int("DIGEST_FULL_MAX_AGE_DAYS", 30))


def classify(gitdir, old, new, *, chain, age_days, cited, entrypoints=(), globs=None, top_old=None):
    """Decide stamp|patch|full for old..new (full shas, old != new). `cited` is the set of paths
    the map text mentions, `age_days` the age of the last full build (None = unknown).
    -> (action, changed_files, reason, top_dirs_of_new|None)."""
    globs = globs or stamp_globs()
    max_files, max_chain, max_age = limits()
    ns = _name_status(gitdir, old, new)
    if ns is None:
        return "full", [], "diff failed: old sha unreachable", None
    files = sorted({p for _, p, o in ns} | {o for _, _, o in ns if o})
    if not files:
        return "stamp", [], "stamp: no file changes", None
    n_files = len({p for _, p, _ in ns})   # a rename counts once (its new path), not as two files
    hit = [f for f in files if _matches(f, globs)]
    if len(hit) == len(files):
        in_map = [f for f in files if f in cited]
        if not in_map:
            return "stamp", files, f"stamp: only non-code paths changed ({len(files)})", None
        stamp_blocker = f"cited in map: {in_map[0]}"
    else:
        stamp_blocker = ""
    if n_files > max_files:
        return "full", files, f"full: {n_files} files changed > {max_files}", None
    for f in files:
        if _is_manifest(f):
            return "full", files, f"full: manifest/Dockerfile changed: {f}", None
        if ENTRY_RE.match(f.rsplit("/", 1)[-1]) or f in entrypoints:
            return "full", files, f"full: entrypoint changed: {f}", None
    top_new = None
    if any("/" in p for st, p, _ in ns if st in "AD") or any(st in "RC" for st, _, _ in ns):
        top_old = _top_dirs(gitdir, old) if top_old is None else top_old
        top_new = _top_dirs(gitdir, new)
        if top_old != top_new:
            d = sorted(top_old ^ top_new)[0]
            return "full", files, f"full: top-level directory {'added' if d in top_new else 'removed'}: {d}", top_new
    if chain >= max_chain:
        return "full", files, f"full: patch chain {chain} >= {max_chain}", top_new
    if age_days is None:
        return "full", files, "full: last full build date unknown", top_new
    if age_days > max_age:
        return "full", files, f"full: last full build {age_days}d ago > {max_age}d", top_new
    why = f"patch: {n_files} files, chain {chain}/{max_chain}"
    if stamp_blocker:
        why += f" ({stamp_blocker})"
    return "patch", files, why, top_new


# --- repo state ---------------------------------------------------------------

def _repos(only, root):
    d = root / ".repositories"
    names = sorted(p.name for p in d.iterdir() if (p / ".git").exists()) if d.is_dir() else []
    return [n for n in names if not only or n == only]


def _map_state(root, repo):
    """(frontmatter dict, body) of the repo map, or (None, "")."""
    mp = root / ".knowledge" / repo / f"{repo}.md"
    if not mp.is_file():
        return None, ""
    entries, body = vault.split_fm(mp.read_text(encoding="utf-8", errors="replace"))
    return {k: vault.fm_get(entries, k) for k, _ in entries if k}, body


def _cited(body, files):
    return {f for f in files if f in body}


def _int(v, default=0):
    try:
        return int(str(v).strip())
    except (TypeError, ValueError):
        return default


def _age_days(indexed, today=None):
    try:
        return ((today or date.today()) - date.fromisoformat(str(indexed).strip()[:10])).days
    except ValueError:
        return None


def _entrypoints(root, repo, branch):
    out = set()
    for f in (root / ".knowledge" / ".facts").glob(f"{repo}@*.json"):
        try:
            d = json.loads(f.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if d.get("repo") == repo and d.get("branch") in (branch, None):
            out |= {e.get("path") for e in d.get("entrypoints", []) if e.get("path")}
    return out


def _load_changed(root):
    f = root / ".knowledge" / ".changed.json"
    try:
        d = json.loads(f.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return None if not isinstance(d, dict) or d.get("stub") else d  # R5: stub == absent


def _row(repo, branch, action, old, new, files, reason):
    return {"repo": repo, "branch": branch, "target": "map", "action": action, "old": old,
            "new": new, "changed_files": files, "reason": reason}


def _map_row(root, name, changed):
    gitdir = root / ".repositories" / name
    branch = _default_branch(gitdir)
    ref, tip = _tip(gitdir, branch)
    if tip is None:
        return _row(name, branch, "skip", None, None, [], "empty repo: no commits")
    ch = changed or {}
    entry = (ch.get("repos", {}).get(name) or {}).get(branch) or {}
    if entry.get("new") and _out(gitdir, "rev-parse", "--verify", "-q", f"{entry['new']}^{{commit}}"):
        tip = _out(gitdir, "rev-parse", f"{entry['new']}^{{commit}}")
    new = tip[:7]
    if name in ch.get("failed", []):
        return _row(name, branch, "skip", None, new, [], "sync failed: nothing to compare")
    fm, body = _map_state(root, name)
    if fm is None:
        return _row(name, branch, "full", None, new, [], "full: no map")
    old = fm.get("commit") or entry.get("old")
    if name in ch.get("reset", []):
        return _row(name, branch, "full", old, new, [], "full: mirror reset / force-push")
    if not old:
        return _row(name, branch, "full", None, new, [], "full: map has no commit")
    old_full = _out(gitdir, "rev-parse", "--verify", "-q", f"{old}^{{commit}}")
    if not old_full:
        return _row(name, branch, "full", old, new, [], "full: old sha unreachable")
    decisions = root / ".knowledge" / name / f"{name}.decisions.md"
    if old_full == tip:
        if decisions.is_file():
            return _row(name, branch, "skip", old, new, [], "up to date")
        return _row(name, branch, "full", old, new, [], "full: no decisions log")
    if _git(gitdir, "merge-base", "--is-ancestor", old_full, tip).returncode:
        return _row(name, branch, "full", old, new, [], "full: history rewritten (old not an ancestor)")
    files_probe = _name_status(gitdir, old_full, tip) or []
    cited = _cited(body, {p for _, p, o in files_probe} | {o for _, _, o in files_probe if o})
    action, files, reason, _ = classify(
        gitdir, old_full, tip, chain=_int(fm.get("patch_chain")),
        age_days=_age_days(fm.get("indexed")), cited=cited,
        entrypoints=_entrypoints(root, name, branch))
    return _row(name, branch, action, old, new, files, reason)


def plan(repo=None) -> list[dict]:
    root = conf.root()
    changed = _load_changed(root)
    rows = []
    for name in _repos(repo, root):
        rows.append(_map_row(root, name, changed))
        if vault.map_file(name).is_file():
            for t in branches.plan(name):
                rows.append({"repo": name, "branch": t.branch, "target": "branch",
                             "action": "stamp" if t.mode in ("alias", "identical") else "full",
                             "old": t.old, "new": t.sha, "changed_files": [], "reason": t.mode})
    return rows


# --- replay -------------------------------------------------------------------

def _replay_repo(root, name, days, now, globs):
    gitdir = root / ".repositories" / name
    branch = _default_branch(gitdir)
    ref, _ = _tip(gitdir, branch)
    if ref is None:
        return []
    since = now - days * 86400
    iso = datetime.fromtimestamp(since, timezone.utc).strftime("%Y-%m-%dT%H:%M:%S+0000")
    log = _out(gitdir, "log", "--first-parent", f"--since={iso}", "--format=%H %ct", ref)
    buckets = {}
    for line in log.splitlines():  # newest first: the first commit seen per UTC day is the day's last
        sha, ts = line.split()
        buckets.setdefault(datetime.fromtimestamp(int(ts), timezone.utc).date(), sha)
    if not buckets:
        return []
    base = _out(gitdir, "rev-list", "--first-parent", "-1", f"--before={iso}", ref) or None
    _, body = _map_state(root, name)
    max_files, max_chain, max_age = limits()
    chain, last_full = 0, datetime.fromtimestamp(since, timezone.utc).date()
    prev, top_prev, events = base, None, []
    ents = _entrypoints(root, name, branch)
    for day in sorted(buckets):
        sha = buckets[day]
        if prev is None:
            action, reason, top_new = "full", "full: no map (first commit in window)", None
        else:
            ns = _name_status(gitdir, prev, sha) or []
            cited = _cited(body, {p for _, p, o in ns} | {o for _, _, o in ns if o})
            action, _, reason, top_new = classify(
                gitdir, prev, sha, chain=chain, age_days=(day - last_full).days, cited=cited,
                entrypoints=ents, globs=globs, top_old=top_prev)
        events.append((action, reason))
        chain = 0 if action == "full" else chain + (action == "patch")
        last_full = day if action == "full" else last_full
        prev, top_prev = sha, top_new
    return events


def replay(days, root=None):
    t0 = time.time()
    root = Path(root) if root else conf.root()
    names, globs, now = _repos(None, root), stamp_globs(), time.time()
    with ThreadPoolExecutor(max_workers=8) as ex:
        per_repo = list(ex.map(lambda n: _replay_repo(root, n, days, now, globs), names))
    events = [e for r in per_repo for e in r]
    counts = {a: sum(1 for x, _ in events if x == a) for a in ("full", "patch", "stamp")}
    total = len(events)
    pct = lambda n: f"{100 * n / total:5.1f}%" if total else "  n/a"  # noqa: E731
    print(f"replay {days}d root={root} repos={len(names)} change events={total}")
    for a in ("full", "patch", "stamp"):
        print(f"  {a:<6} {counts[a]:>5}  {pct(counts[a])}")
    print(f"  not full: {pct(total - counts['full'])}  (target >= 50%)")
    reasons = {}
    for a, r in events:
        if a == "full":
            key = re.sub(r"\d+", "N", r.replace("full: ", "")).split(":")[0].strip()
            reasons[key] = reasons.get(key, 0) + 1
    for k, n in sorted(reasons.items(), key=lambda kv: -kv[1]):
        print(f"    full because {k}: {n}")
    print(f"wall time {time.time() - t0:.1f}s")
    return {"events": total, **counts}


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("plan"); p.add_argument("--repo"); p.add_argument("--json", action="store_true")
    p = sub.add_parser("replay"); p.add_argument("--days", type=int, required=True); p.add_argument("--root")
    a = ap.parse_args(argv)
    if a.cmd == "replay":
        replay(a.days, a.root)
        return 0
    rows = plan(a.repo)
    if a.json:
        print(json.dumps(rows, indent=2))
    else:
        for r in rows:
            print(f"{r['action']:<6} {r['target']:<6} {r['repo']}@{r['branch']}  {r['reason']}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
