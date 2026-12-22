#!/usr/bin/env python3
"""Promotion ledger (I-3). SLA-07.

    status(repo)    -> {"repo", "pairs": [{"from","to","ahead","behind",
                        "pending":[{"sha","subject","author","date"}]}], "watched": {canonical: sha}}
    contains(text)  -> [{"repo","sha","branches":[canonical...]}]
    brief(repo, branch) -> str   prompt text for branch_env_delta ("pending promotion")

CLI: promotion.py build            write .knowledge/.promotion.json, promotion.md (type `promotion`)
                                   and the `<!-- vault:promotion -->` block per repo map
     promotion.py status <repo> | contains <text> | brief <repo> <branch>
"""
import json
import os
import re
import sys
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import branches  # noqa: E402
import vault  # noqa: E402

CHAIN = ("development", "staging", "production")
MAX_PENDING = 20
BRIEF_LINES = 10
HEX_RE = re.compile(r"^[0-9a-fA-F]{7,40}$")
SEP = "\x1f"


def _git_repos() -> list[str]:
    if not vault.REPOS.is_dir():
        return []
    return sorted(d.name for d in vault.REPOS.iterdir() if (d / ".git").exists())


def _pair_names(present: dict) -> list[tuple[str, str]]:
    env = [c for c in CHAIN if c in present]
    pairs = list(zip(env, env[1:]))
    if "main" in present and "production" in present:
        pairs.append(("main", "production"))
    return pairs


def _pair(repo: str, frm, to) -> dict | None:
    tip = vault.git(repo, "log", "-1", "--format=%cI", to.ref)
    if frm.sha == to.sha:   # fully promoted: nothing pending in either direction
        return {"from": frm.canonical, "to": to.canonical, "ahead": 0, "behind": 0,
                "pending": [], "last_advanced": tip.stdout.strip()}
    r = vault.git(repo, "rev-list", "--left-right", "--count", f"{to.ref}...{frm.ref}")
    if r.returncode != 0:
        return None
    behind, ahead = (int(x) for x in r.stdout.split())
    log = vault.git(repo, "log", f"{to.ref}..{frm.ref}", "--no-merges", f"-n{MAX_PENDING}",
                    f"--format=%h{SEP}%s{SEP}%an{SEP}%as")
    pending = []
    for line in log.stdout.splitlines():
        sha, subject, author, date = (line.split(SEP) + ["", "", "", ""])[:4]
        pending.append({"sha": sha[:7], "subject": subject, "author": author, "date": date})
    return {"from": frm.canonical, "to": to.canonical, "ahead": ahead, "behind": behind,
            "pending": pending, "last_advanced": tip.stdout.strip()}


def status(repo: str) -> dict:
    present = {w.canonical: w for w in branches.watched(repo)}
    pairs = []
    for f, t in _pair_names(present):
        p = _pair(repo, present[f], present[t])
        if p:
            pairs.append(p)
    return {"repo": repo, "pairs": pairs, "watched": {c: w.sha for c, w in present.items()}}


def contains(text: str) -> list:
    out = []
    for repo in _git_repos():
        try:
            refs = branches.watched(repo)
        except ValueError:
            continue
        sha, hits = "", []
        if HEX_RE.match(text):
            r = vault.git(repo, "rev-parse", "--verify", "-q", f"{text}^{{commit}}")
            if r.returncode == 0:
                sha = r.stdout.strip()
                hits = [w.canonical for w in refs
                        if vault.git(repo, "merge-base", "--is-ancestor", sha, w.ref).returncode == 0]
        if not hits:
            best = -1
            for w in refs:
                r = vault.git(repo, "log", w.ref, "-n", "200", "--no-merges", "-i", "-F",
                              f"--grep={text}", "--format=%H %ct")
                lines = r.stdout.split("\n") if r.returncode == 0 else []
                lines = [ln for ln in lines if ln.strip()]
                if not lines:
                    continue
                hits.append(w.canonical)
                h, ct = lines[0].split()
                if int(ct) > best:
                    best, sha = int(ct), h
        if hits:
            out.append({"repo": repo, "sha": sha, "branches": hits})
    return out


def _short(name: str) -> str:
    return name[len("origin/"):] if name.startswith("origin/") else name


def brief(repo: str, branch: str) -> str:
    """Compact pending-promotion text for the env pairs `branch` takes part in; "" on any problem."""
    try:
        name = _short(branch)
        present = {w.canonical: w for w in branches.watched(repo)}
        lines = []
        for f, t in _pair_names(present):
            if not ({name} & {f, t, _short(present[f].ref), _short(present[t].ref)}):
                continue
            p = _pair(repo, present[f], present[t])
            if not p or not (p["ahead"] or p["behind"]):
                continue
            lines.append(f"{f} -> {t}: {p['ahead']} ahead, {p['behind']} behind; pending:")
            lines += [f"- {c['sha']} {c['subject']}" for c in p["pending"]]
        return "\n".join(lines[:BRIEF_LINES]) + "\n" if lines else ""
    except (ValueError, OSError) as e:   # bad BRANCH_WATCH or git unavailable: the prompt goes without it
        print(f"promotion.py: brief {repo}@{branch} skipped: {e}", file=sys.stderr)
        return ""


def _oldest(pair: dict) -> str:
    dates = [c["date"] for c in pair["pending"] if c["date"]]
    return min(dates) if dates else ""


def _note(statuses: dict) -> str:
    rows = []
    for repo, st in statuses.items():
        for p in st["pairs"]:
            if p["to"] == "production" and p["ahead"] > 0:
                rows.append((_oldest(p), repo, p))
    rows.sort(key=lambda r: (not r[0], r[0], r[1], r[2]["from"]))
    lines = ["---", "type: promotion", "tags: [type/promotion]", "---", "# Promotion status", ""]
    if not rows:
        lines += ["Nothing is waiting for production.", ""]
    if rows:
        lines += ["| Repo | Pair | Ahead | Behind | Oldest pending | Pending |", "|---|---|---|---|---|---|"]
        for old, repo, p in rows:
            n = len(p["pending"])
            count = f"{n}+" if p["ahead"] > n else str(n)
            name = f"[[{repo}]]" if vault.map_file(repo).is_file() else repo   # no dangling links
            lines.append(f"| {name} | {p['from']} -> {p['to']} | {p['ahead']} | {p['behind']} "
                         f"| {old or '-'} | {count} |")
    return "\n".join(lines) + "\n"


def build() -> None:
    """Write .knowledge/.promotion.json, promotion.md and the per-repo-map promotion block."""
    statuses = {r: status(r) for r in _git_repos()}
    K = vault.K
    K.mkdir(parents=True, exist_ok=True)
    doc = {"generated": datetime.now(timezone.utc).isoformat(timespec="seconds"), "repos": statuses}
    tmp = K / f".promotion.json.{os.getpid()}.tmp"
    tmp.write_text(json.dumps(doc, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    os.replace(tmp, K / ".promotion.json")
    vault.write_if_changed(K / "promotion.md", _note(statuses))
    for repo, st in statuses.items():
        vault.apply_promotion_block(repo, vault.promotion_block(repo, st))


def main(argv=None):
    a = list(sys.argv[1:] if argv is None else argv)
    if not a:
        print(__doc__, file=sys.stderr)
        return 2
    cmd, rest = a[0], a[1:]
    if cmd == "build":
        build()
    elif cmd == "status" and len(rest) == 1:
        print(json.dumps(status(rest[0]), indent=2))
    elif cmd == "contains" and len(rest) == 1:
        print(json.dumps(contains(rest[0]), indent=2))
    elif cmd == "brief" and len(rest) == 2:
        sys.stdout.write(brief(*rest))
    else:
        print(__doc__, file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
