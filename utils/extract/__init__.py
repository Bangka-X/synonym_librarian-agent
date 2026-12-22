"""Deterministic fact extraction (I-5). Owner: Head B (SLA-10 modules tree/packages/deploy/env;
SLA-11 appends http/messaging/sql/mcp/symbols without touching this file).

    extract(repo, ref=None) -> facts dict (I-5 shape + extra keys extractor_version, extractor_modules)
    write_facts(facts) -> bool        atomic write of .knowledge/.facts/<repo>@<slug>.json
CLI: PYTHONPATH=utils python3 -m extract <repo> [--branch B ...]

Plugin contract (one module per file in this package, listed in _MODULE_NAMES):
    WANTS(path) -> bool                    does this module need the file's text? (path is repo-relative,
                                           never an excluded path)
    scan(ctx, path, text) -> dict          partial I-5 document: only the keys it fills, e.g.
                                           {"env": [{"name", "evidence"}]},
                                           {"packages": {"publishes": [...]}}. Every entry must carry
                                           `evidence` = ctx.cite(path, line) of the SAME file that was
                                           scanned (symbols carry `path` instead): the incremental cache
                                           attributes entries to files through that path.
    VERSION = 1   (optional int)           bump when the module's output changes: invalidates the cache.
    scan_tree(ctx, entries) -> dict        (optional) facts derived from the file list alone, no content:
                                           entries = [(path, blobsha, size)] of all non-excluded blobs.
                                           Recomputed on every run (free); not cached.
ctx: Ctx(repo, branch, default, sha); ctx.cite(path, line) -> "repo[@branch]/path:line".
"""
import argparse
import importlib
import json
import os
import re
import subprocess
import sys
from datetime import datetime, timezone
from fnmatch import fnmatch
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import conf  # noqa: E402
import vault  # noqa: E402

EXTRACTOR_VERSION = 1          # bump to invalidate every cached facts file
MAX_FILE_BYTES = 512 * 1024
EXCLUDED_DIRS = frozenset({"node_modules", "vendor", "dist", "build", ".venv", "__pycache__", ".git"})
EXCLUDED_GLOBS = ("*.min.*",)

# SLA-11 appends http, messaging, sql, mcp, symbols; modules that do not exist yet are skipped.
_MODULE_NAMES = ["tree", "packages", "deploy", "env", "http", "messaging", "sql", "mcp", "symbols"]

# (section, subsection or None) of every list that holds file-attributed entries.
SECTIONS = [("packages", "publishes"), ("packages", "depends"), ("images", "builds"),
            ("images", "deploys"), ("services", None), ("env", None), ("routes", None),
            ("http_clients", None), ("topics", "publish"), ("topics", "subscribe"),
            ("tables", None), ("mcp_servers", None), ("symbols", None)]

STATS = {"blobs_read": 0, "blobs_cached": 0}   # reset by every extract() call
ERRORS = []                                     # "module path: error" of the last extract() call


def _load_modules():
    mods = []
    for n in _MODULE_NAMES:
        full = f"{__name__}.{n}"
        try:
            mods.append(importlib.import_module(full))
        except ImportError as e:
            if e.name != full:   # a missing dependency inside an existing module is a real error
                raise
    return mods


MODULES = _load_modules()


def _mod_name(m):
    return m.__name__.rsplit(".", 1)[-1]


def empty_facts(repo, branch="", sha=""):
    return {"repo": repo, "branch": branch, "sha": sha, "generated": "", "blobs": {},
            "tree": {"top_dirs": [], "file_count": 0, "languages": {}}, "entrypoints": [],
            "packages": {"publishes": [], "depends": []},
            "images": {"builds": [], "deploys": []}, "services": [], "env": [], "routes": [],
            "http_clients": [], "topics": {"publish": [], "subscribe": []}, "tables": [],
            "mcp_servers": [], "symbols": []}


class Ctx:
    def __init__(self, repo, branch, default, sha=""):
        self.repo, self.branch, self.default, self.sha = repo, branch, default, sha
        self.prefix = repo if branch == default or not branch else f"{repo}@{branch}"

    def cite(self, path, line):
        return f"{self.prefix}/{path}:{line}"

    def file_of(self, evidence):
        """Path part of an evidence string made by cite(), else None."""
        if isinstance(evidence, str) and evidence.startswith(self.prefix + "/"):
            return evidence[len(self.prefix) + 1:].rsplit(":", 1)[0]
        return None


def is_excluded(path):
    parts = path.split("/")
    if any(p in EXCLUDED_DIRS for p in parts[:-1]) or parts[-1] == ".git":
        return True
    return any(fnmatch(parts[-1], g) for g in EXCLUDED_GLOBS)


def facts_path(repo, branch):
    return conf.root() / ".knowledge" / ".facts" / f"{repo}@{vault.slug(branch)}.json"


# -- git --------------------------------------------------------------------------------------

def _git(repo, *args, input=None):
    gitdir = conf.root() / ".repositories" / repo
    return subprocess.run(["git", "-C", str(gitdir), *args], capture_output=True, input=input)


def _resolve(repo, branch, default):
    """Commit sha of origin/<branch> (HEAD for the default branch when that ref is missing), or ''."""
    cands = [f"refs/remotes/origin/{branch}"] + (["HEAD"] if branch == default else [])
    for c in cands:
        r = _git(repo, "rev-parse", "--verify", "-q", f"{c}^{{commit}}")
        if r.returncode == 0 and r.stdout.strip():
            return r.stdout.decode().strip()
    return ""


def _ls_tree(repo, sha):
    """[(path, blobsha, size)] for every blob of the commit; no content is read."""
    r = _git(repo, "ls-tree", "-r", "-z", "-l", "--full-tree", sha)
    if r.returncode:
        raise RuntimeError(f"git ls-tree failed for {repo}@{sha}: {r.stderr.decode().strip()}")
    out = []
    for rec in r.stdout.split(b"\0"):
        if not rec:
            continue
        meta, _, path = rec.partition(b"\t")
        parts = meta.split()
        if len(parts) == 4 and parts[1] == b"blob":
            out.append((path.decode("utf-8", "replace"), parts[2].decode(), int(parts[3])))
    return out


def _read_blobs(repo, shas):
    """{blobsha: bytes} through ONE `git cat-file --batch` call."""
    shas = sorted(set(shas))
    if not shas:
        return {}
    r = _git(repo, "cat-file", "--batch", input=("\n".join(shas) + "\n").encode())
    if r.returncode:
        raise RuntimeError(f"git cat-file failed for {repo}: {r.stderr.decode().strip()}")
    data, pos, out = r.stdout, 0, {}
    for _ in shas:
        nl = data.index(b"\n", pos)
        head = data[pos:nl].split()
        if len(head) != 3:
            raise RuntimeError(f"git cat-file: unexpected header {data[pos:nl]!r}")
        size = int(head[2])
        out[head[0].decode()] = data[nl + 1:nl + 1 + size]
        pos = nl + 1 + size + 1
    return out


# -- facts merge / cache ----------------------------------------------------------------------

def _bucket(facts, sec, sub):
    return facts[sec][sub] if sub else facts[sec]


def _merge(facts, partial):
    for sec, sub in SECTIONS:
        if sub:
            items = (partial.get(sec) or {}).get(sub) or []
        else:
            items = partial.get(sec) or []
        _bucket(facts, sec, sub).extend(items)


MAX_SYMBOLS = 2000


def _canon(entry):
    return json.dumps(entry, sort_keys=True, ensure_ascii=False)


def _finalize(facts):
    for sec, sub in SECTIONS:
        lst = _bucket(facts, sec, sub)
        uniq = {_canon(e): e for e in lst}
        lst[:] = [uniq[k] for k in sorted(uniq)]
    syms = facts["symbols"]
    syms.sort(key=lambda e: (e.get("path", ""), e.get("line", 0), e.get("name", "")))
    del syms[MAX_SYMBOLS:]   # cap per repo@branch, applied after cached and fresh results are merged
    facts["blobs"] = dict(sorted(facts["blobs"].items()))


def _entry_file(ctx, sec, entry):
    return entry.get("path") if sec == "symbols" else ctx.file_of(entry.get("evidence"))


def _previous(repo, branch, versions):
    """Previous facts for repo@branch if still valid for the current extractor, else None."""
    p = facts_path(repo, branch)
    try:
        prev = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if (not isinstance(prev, dict) or prev.get("repo") != repo or prev.get("branch") != branch
            or prev.get("extractor_version") != EXTRACTOR_VERSION
            or prev.get("extractor_modules") != versions):
        return None
    return prev


def _strip_volatile(f):
    return {k: v for k, v in f.items() if k != "generated"}


def extract(repo, ref=None):
    STATS.update(blobs_read=0, blobs_cached=0)
    ERRORS.clear()
    default = vault.default_branch(repo) or ""
    branch = ref or default
    versions = {_mod_name(m): getattr(m, "VERSION", 1) for m in MODULES}
    meta = {"extractor_version": EXTRACTOR_VERSION, "extractor_modules": versions}
    sha = _resolve(repo, branch, default) if branch else ""
    if not sha:
        return {**empty_facts(repo, branch, ""), **meta}

    ctx = Ctx(repo, branch, default, sha)
    entries = [e for e in _ls_tree(repo, sha) if not is_excluded(e[0])]
    facts = {**empty_facts(repo, branch, sha), **meta}
    for m in MODULES:
        if hasattr(m, "scan_tree"):
            part = m.scan_tree(ctx, entries)
            for k in ("tree", "entrypoints"):
                if k in part:
                    facts[k] = part[k]
            _merge(facts, part)

    prev = _previous(repo, branch, versions)
    prev_blobs = prev.get("blobs", {}) if prev else {}
    prev_by_file = {}
    if prev:
        for sec, sub in SECTIONS:
            for e in _bucket(prev, sec, sub) if sec in prev else []:
                f = _entry_file(ctx, sec, e)
                if f is not None:
                    prev_by_file.setdefault(f, []).append((sec, sub, e))

    wanted = [(p, b) for p, b, size in entries
              if size <= MAX_FILE_BYTES and any(m.WANTS(p) for m in MODULES)]
    todo = []
    for path, blob in wanted:
        if prev_blobs.get(path) == blob:
            facts["blobs"][path] = blob
            STATS["blobs_cached"] += 1
            for sec, sub, e in prev_by_file.get(path, []):
                _bucket(facts, sec, sub).append(e)
        else:
            todo.append((path, blob))

    content = _read_blobs(repo, [b for _, b in todo])
    STATS["blobs_read"] = len(content)
    for path, blob in todo:
        raw = content[blob]
        if b"\0" in raw[:8000]:      # binary: never scanned, but its blob is recorded so it is not re-read
            facts["blobs"][path] = blob
            continue
        text = raw.decode("utf-8", "replace")
        ok = True
        for m in MODULES:
            if not m.WANTS(path):
                continue
            try:
                _merge(facts, m.scan(ctx, path, text))
            except Exception as e:   # one bad file must not kill the repo; it is retried next run
                ERRORS.append(f"{_mod_name(m)} {path}: {e!r}")
                print(f"extract: {_mod_name(m)} failed on {repo}/{path}: {e!r}", file=sys.stderr)
                ok = False
        if ok:
            facts["blobs"][path] = blob

    _finalize(facts)
    now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    facts["generated"] = now
    if prev and _strip_volatile(prev) == _strip_volatile(facts):
        facts["generated"] = prev.get("generated", now)
    return facts


def write_facts(facts):
    """Atomically write facts to their I-5 path. Returns False when the file is already
    identical (nothing rewritten), True when written. Empty repos (sha "") are not written."""
    if not facts.get("sha"):
        return False
    p = facts_path(facts["repo"], facts["branch"])
    body = json.dumps(facts, indent=2, ensure_ascii=False) + "\n"
    try:
        if p.read_text(encoding="utf-8") == body:
            return False
    except OSError:
        pass
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_name(f".{p.name}.{os.getpid()}.tmp")
    tmp.write_text(body, encoding="utf-8")
    os.replace(tmp, p)
    return True


def main(argv=None):
    ap = argparse.ArgumentParser(prog="python3 -m extract")
    ap.add_argument("repo")
    ap.add_argument("--branch", action="append",
                    help="branch to extract (repeatable); default: the repo's default branch only")
    a = ap.parse_args(argv)
    for b in a.branch or [None]:
        facts = extract(a.repo, b)
        write_facts(facts)
        print(f"extract {a.repo}@{facts['branch']} sha={facts['sha'][:7]} "
              f"blobs_read={STATS['blobs_read']} cached={STATS['blobs_cached']}")
    return 0
