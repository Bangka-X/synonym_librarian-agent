#!/usr/bin/env python3
"""Branch planning (I-2). Owner after G0: Head A.

    watched(repo) -> [WatchedRef]   the BRANCH_WATCH environments present on origin (SLA-05)
    plan(repo)    -> [BranchTask]   rows for branch notes that must be (re)generated

SLA-05: watched() resolves BRANCH_WATCH; plan() adds watched refs as env tasks (canonical set) on
top of the ported env-pattern + feature rules (modes full|update|identical; alias_of still None).

CLI:
  branches.py plan <repo>      TSV `branch kind sha base mode old canonical alias_of`
                               (first 6 columns identical to the ported branches-plan)
Stdlib only; reuses vault.py helpers (imported lazily on the vault side to avoid a cycle).
"""
import fnmatch
import sys
import time
from dataclasses import dataclass
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import conf  # noqa: E402
import vault  # noqa: E402


@dataclass(frozen=True)
class WatchedRef:
    canonical: str
    ref: str       # like "origin/prod"
    sha: str
    tree: str


@dataclass(frozen=True)
class BranchTask:
    branch: str
    kind: str                  # env | feature
    canonical: str | None
    sha: str
    base: str
    mode: str                  # alias | delta | full | update | identical
    old: str | None
    alias_of: str | None

    def row(self):
        """TSV columns: branch kind sha base mode old canonical alias_of."""
        return (self.branch, self.kind, self.sha, self.base, self.mode, self.old or "",
                self.canonical or "", self.alias_of or "")


DEFAULT_WATCH = ("main=main|master;development=development|develop|dev;"
                 "staging=staging|stg|uat;production=production|prod")


def parse_watch(spec: str) -> list[tuple[str, list[str]]]:
    """Parse BRANCH_WATCH `canonical=alias|alias;...` into [(canonical, [alias, ...])] in order.
    Raises ValueError (naming BRANCH_WATCH) on a missing `=`, an empty canonical or alias list,
    or a duplicate canonical."""
    out, seen = [], set()
    for part in spec.split(";"):
        part = part.strip()
        if not part:
            continue
        canonical, eq, rest = part.partition("=")
        canonical = canonical.strip()
        aliases = [a.strip() for a in rest.split("|") if a.strip()]
        if not eq or not canonical or not aliases:
            raise ValueError(f"invalid BRANCH_WATCH entry {part!r}: expected canonical=alias|alias")
        if canonical in seen:
            raise ValueError(f"invalid BRANCH_WATCH: duplicate canonical {canonical!r}")
        seen.add(canonical)
        out.append((canonical, aliases))
    if not out:
        raise ValueError("invalid BRANCH_WATCH: no entries")
    return out


def _rev(repo, rev):
    r = vault.git(repo, "rev-parse", "--verify", "-q", rev)
    return r.stdout.strip() if r.returncode == 0 else ""


def watched(repo: str) -> list[WatchedRef]:
    """BRANCH_WATCH environments present on origin, in watch-list order. For each canonical the
    FIRST alias that exists as refs/remotes/origin/<alias> is used (unknown aliases are skipped).
    The default branch is listed too when it is the picked alias; it is the baseline whose map is
    the repo map (plan() gives it no task). Raises ValueError on an invalid BRANCH_WATCH."""
    spec = parse_watch(conf.get("BRANCH_WATCH", DEFAULT_WATCH))
    out = []
    for canonical, aliases in spec:
        for alias in aliases:
            sha = _rev(repo, f"refs/remotes/origin/{alias}")
            if sha:
                tree = _rev(repo, f"refs/remotes/origin/{alias}^{{tree}}")
                out.append(WatchedRef(canonical, f"origin/{alias}", sha, tree))
                break
    return out


ALIAS_MARKER = "This branch is an alias:"
NOISE_GLOBS = ("*.lock", "package-lock.json", "yarn.lock", "pnpm-lock.yaml", "poetry.lock",
               "Cargo.lock", "go.sum", "*.min.js", "*.min.css", "*.map")


def _is_noise(path):
    name = path.rsplit("/", 1)[-1]
    return any(fnmatch.fnmatchcase(name, g) for g in NOISE_GLOBS)


def divergence_size(repo, base, name):
    """(files, lines) of `git diff --numstat origin/<base>...origin/<name>` without lockfiles and
    minified files. Binary files (`-`) count as one file and no lines."""
    r = vault.git(repo, "diff", "--numstat", "--no-renames", f"origin/{base}...origin/{name}")
    files = lines = 0
    for line in r.stdout.splitlines():
        parts = line.split("\t", 2)
        if len(parts) < 3 or _is_noise(parts[2]):
            continue
        files += 1
        if parts[0].isdigit() and parts[1].isdigit():
            lines += int(parts[0]) + int(parts[1])
    return files, lines


def _mode(repo, kind, name, sha, base_sha, old, base=None, alias_of=None):
    """Single place where the generation mode is chosen. Order, first match wins (env tasks):
      identical  tip commit == default-branch tip
      alias      tree equals an earlier tracked ref's tree (`alias_of`, computed by plan(); no Claude)
      delta      diff vs the default branch (three-dot, lock/minified files ignored) has
                 <= BRANCH_DELTA_MAX_FILES files and <= BRANCH_DELTA_MAX_LINES added+deleted lines
      full       otherwise
    digest.sh only treats `delta` (delta template) and `update` (full template with the previous
    note as context) specially, so the selected class maps to a mode as: delta -> `delta` (the old
    stamp is still reported in `old`); full + a stamped commit that is an ancestor of the tip and
    still resolvable -> `update`; full otherwise (also after a force-push). Feature branches never
    get alias/delta: `update` when the stamp is an ancestor, else `full`."""
    if kind == "env" and sha == base_sha:
        return "identical"
    if kind == "env" and alias_of:
        return "alias"
    if kind == "env" and base:
        files, lines = divergence_size(repo, base, name)
        if files <= conf.get_int("BRANCH_DELTA_MAX_FILES", 40) \
                and lines <= conf.get_int("BRANCH_DELTA_MAX_LINES", 3000):
            return "delta"
    if old and vault.git(repo, "cat-file", "-e", f"{old}^{{commit}}").returncode == 0 \
            and vault.is_ancestor(repo, old, f"origin/{name}"):
        return "update"
    return "full"


def _alias_targets(repo, base, names):
    """{branch: alias_of} for env branches whose tree equals that of an EARLIER tracked ref.
    Order: default branch, watched refs in watch order, then other env branches by name. A branch
    only aliases a ref earlier in this order, so aliases can never form a cycle."""
    order = [base] + [w.ref[len("origin/"):] for w in watched(repo)
                      if w.ref != f"origin/{base}"]
    order += sorted(n for n in names if n not in order)
    trees = {n: _rev(repo, f"refs/remotes/origin/{n}^{{tree}}") for n in order}
    out = {}
    for i, n in enumerate(order):
        if n not in names or not trees[n]:
            continue
        for earlier in order[:i]:
            if trees.get(earlier) == trees[n]:
                out[n] = earlier
                break
    return out


def _alias_note_matches(repo, body, alias_of):
    """True when an existing note at the same tip is still right about aliasing: an alias note
    only for the current alias target, and a non-alias note only when no alias applies (an alias
    costs no Claude call, so a stale alias or a newly equal tree is regenerated)."""
    is_alias = ALIAS_MARKER in (body or "")
    if not alias_of:
        return not is_alias
    return is_alias and vault.alias_body(repo, alias_of) in body


def plan(repo: str) -> list[BranchTask]:
    """Branches whose note must be (re)generated: env rows first (sorted by name), then features.
    Watched refs other than the default branch are env tasks carrying their canonical name even
    when BRANCH_ENV_PATTERN does not match; the default branch gets no task. Env-pattern branches
    outside the watch list keep canonical None. Feature rules are those of the old branches-plan."""
    base = vault.default_branch(repo)
    if not base:
        return []
    canon = {w.ref[len("origin/"):]: w.canonical for w in watched(repo)}
    max_age = vault.conf_int("BRANCH_MAX_AGE_DAYS", 60) * 86400
    cap = vault.conf_int("BRANCH_MAX_PER_REPO", 10)
    now = time.time()
    bs = vault.remote_branches(repo)
    base_sha = bs.get(base, ("", 0))[0]
    env, feat = [], []
    for name, (sha, ts) in bs.items():
        if name == base:
            continue
        if name in canon:
            env.append((name, sha, ts))
        elif any(fnmatch.fnmatchcase(name, p) for p in vault.SKIP_PATTERNS):
            continue
        elif vault.env_pattern_match(name):
            env.append((name, sha, ts))
        else:
            if now - ts > max_age:
                continue
            if vault.is_ancestor(repo, f"origin/{name}", f"origin/{base}"):
                continue                      # merged
            feat.append((name, sha, ts))
    feat.sort(key=lambda x: -x[2])
    aliases = _alias_targets(repo, base, {n for n, _, _ in env})
    rows = []
    for kind, items in (("env", env), ("feature", feat[:cap])):
        for name, sha, _ in sorted(items):
            old = None
            alias_of = aliases.get(name) if kind == "env" else None
            f = vault.branch_file(repo, name)
            if f.is_file():
                e, body = vault.split_fm(vault.read(f))
                old = vault.fm_get(e, "commit")
                if old and (old.startswith(sha) or sha.startswith(old)) \
                        and vault.fm_get(e, "status") in ("active", "stale") \
                        and _alias_note_matches(repo, body, alias_of):
                    continue
            mode = _mode(repo, kind, name, sha, base_sha, old, base, alias_of)
            rows.append(BranchTask(name, kind, canon.get(name), sha, base, mode, old or None,
                                   alias_of if mode == "alias" else None))
    return rows


def main(argv=None):
    import argparse
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("plan")
    p.add_argument("repo")
    a = ap.parse_args(argv)
    try:
        tasks = plan(a.repo)
    except ValueError as e:
        print(f"branches.py: {e}", file=sys.stderr)
        return 2
    for t in tasks:
        print("\t".join(t.row()))
    return 0


if __name__ == "__main__":
    sys.exit(main())
