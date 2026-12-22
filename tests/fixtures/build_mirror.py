"""Deterministic, network-free fixture mirror for the librarian tests.

``build_mirror(root, seed=0)`` creates, under ``root``:

    .origins/<repo>.git      bare "upstream" repos (what a remote would be)
    .repositories/<repo>     clones of them, all remote branches fetched
    .work/<repo>             a scratch clone the helpers commit through
    .repos.input             one origin path per line (loop.sh input)
    .knowledge/              empty vault dir

Determinism: author/committer identity and dates are fixed, dates advance from
a fixed epoch (shifted by ``seed``), and git runs with an isolated HOME and no
global/system config. Same seed -> same shas.

The returned :class:`Mirror` exposes the known topology as data (``shas``,
``ahead_behind``) so tests assert against it rather than against new code.
Ahead/behind convention: ``ahead_behind[repo][(base, branch)] == (ahead,
behind)`` where *ahead* = commits on ``branch`` not on ``base`` and *behind* =
commits on ``base`` not on ``branch``.
"""
from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

EPOCH = 1_700_000_000  # 2023-11-14, fixed base for all commit dates
AUTHOR = ("Fixture Bot", "fixture@example.invalid")

REPOS = ["alpha_api", "alpha_worker", "alpha_common", "beta_web", "ws_workspace", "empty_repo"]


class Mirror:
    """Handle on a built fixture. Tracks the commit clock so helpers stay deterministic."""

    def __init__(self, root: Path, seed: int = 0):
        self.root = Path(root)
        self.seed = seed
        self.origins = self.root / ".origins"
        self.repositories = self.root / ".repositories"
        self.work = self.root / ".work"
        self.home = self.root / ".home"
        self._tick = 0
        self.defaults: dict[str, str | None] = {}
        self.shas: dict[str, dict[str, str]] = {}  # repo -> branch -> full sha (origin tips)
        self.ahead_behind: dict[str, dict[tuple[str, str], tuple[int, int]]] = {}

    # -- git plumbing -------------------------------------------------------
    def env(self) -> dict[str, str]:
        e = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
        e.update({
            "HOME": str(self.home), "GIT_CONFIG_GLOBAL": "/dev/null", "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_TERMINAL_PROMPT": "0", "LC_ALL": "C",
            "GIT_AUTHOR_NAME": AUTHOR[0], "GIT_AUTHOR_EMAIL": AUTHOR[1],
            "GIT_COMMITTER_NAME": AUTHOR[0], "GIT_COMMITTER_EMAIL": AUTHOR[1],
        })
        return e

    def git(self, cwd: Path, *args: str, date: bool = False) -> str:
        env = self.env()
        if date:
            self._tick += 1
            stamp = f"{EPOCH + self.seed * 86400 + self._tick * 60} +0000"
            env["GIT_AUTHOR_DATE"] = env["GIT_COMMITTER_DATE"] = stamp
        r = subprocess.run(["git", "-c", "commit.gpgsign=false", "-c", "init.defaultBranch=main",
                            "-c", "protocol.file.allow=always", *args],
                           cwd=cwd, env=env, capture_output=True, text=True)
        if r.returncode != 0:
            raise RuntimeError(f"git {' '.join(args)} (in {cwd}) failed: {r.stderr.strip()}")
        return r.stdout.strip()

    def _commit(self, repo: str, files: dict[str, str | None], msg: str, allow_empty: bool = False) -> str:
        wd = self.work / repo
        for rel, content in files.items():
            p = wd / rel
            if content is None:
                p.unlink(missing_ok=True)
                continue
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(content)
        self.git(wd, "add", "-A")
        extra = ["--allow-empty"] if allow_empty else []
        self.git(wd, "commit", "-q", *extra, "-m", msg, date=True)
        return self.git(wd, "rev-parse", "HEAD")

    def _checkout(self, repo: str, branch: str, start: str | None = None) -> None:
        wd = self.work / repo
        if start is None:
            self.git(wd, "checkout", "-q", branch)
        else:
            self.git(wd, "checkout", "-q", "-B", branch, start)

    def _push(self, repo: str, branch: str, force: bool = False) -> None:
        args = ["push", "-q", *(["--force"] if force else []), "origin", f"{branch}:{branch}"]
        self.git(self.work / repo, *args)

    def _record(self, repo: str) -> None:
        """Refresh ``shas`` from the origin's branch tips."""
        out = self.git(self.origins / f"{repo}.git", "for-each-ref",
                       "--format=%(refname:short) %(objectname)", "refs/heads")
        self.shas[repo] = dict(line.split() for line in out.splitlines())

    def _count(self, repo: str, base: str, branch: str) -> tuple[int, int]:
        o = self.origins / f"{repo}.git"
        behind, ahead = self.git(o, "rev-list", "--left-right", "--count", f"{base}...{branch}").split()
        return int(ahead), int(behind)

    def _pairs(self, repo: str) -> None:
        names = sorted(self.shas[repo])
        self.ahead_behind[repo] = {(a, b): self._count(repo, a, b) for a in names for b in names if a != b}

    # -- public helpers -----------------------------------------------------
    def advance(self, repo: str, branch: str, files: dict[str, str | None], msg: str | None = None,
                fetch: bool = True) -> str:
        """Commit ``files`` (rel path -> content, ``None`` deletes) onto ``branch`` of the
        origin and return the new sha.

        ``fetch=True`` (default) also runs ``git fetch origin`` in the mirror clone, as
        loop.sh would. ``fetch=False`` leaves the mirror stale, so tests can exercise the
        sync code that has to notice the movement.
        """
        self.git(self.work / repo, "fetch", "-q", "origin")
        self._checkout(repo, branch, f"origin/{branch}")
        sha = self._commit(repo, files, msg or f"advance {branch}")
        self._push(repo, branch)
        if fetch:
            self.git(self.repositories / repo, "fetch", "-q", "origin")
        self._record(repo)
        self._pairs(repo)
        return sha

    def docs_only_commit(self, repo: str, branch: str | None = None, fetch: bool = True) -> str:
        """Commit a README-only change on ``branch`` (default: the repo's default branch)."""
        branch = branch or self.defaults[repo]
        return self.advance(repo, branch, {"docs/CHANGELOG.md": f"# Changelog\n\nentry {self._tick + 1}\n"},
                            msg="docs: update changelog", fetch=fetch)

    def force_push(self, repo: str, branch: str, back: int = 1, fetch: bool = True) -> str:
        """Rewrite ``branch`` on the origin: drop the last ``back`` commits and add one new
        commit, then ``push --force``. The old tip is no longer an ancestor of the new one.
        Returns the new sha."""
        self.git(self.work / repo, "fetch", "-q", "origin")
        self._checkout(repo, branch, f"origin/{branch}~{back}")
        sha = self._commit(repo, {"REWRITTEN.txt": f"history rewritten {self._tick + 1}\n"}, "rewrite: replace tip")
        self._push(repo, branch, force=True)
        if fetch:
            self.git(self.repositories / repo, "fetch", "-q", "--prune", "--force", "origin")
        self._record(repo)
        self._pairs(repo)
        return sha

    def sha(self, repo: str, branch: str, short: int | None = None) -> str:
        s = self.shas[repo][branch]
        return s[:short] if short else s

    def clone_path(self, repo: str) -> Path:
        return self.repositories / repo

    def origin_path(self, repo: str) -> Path:
        return self.origins / f"{repo}.git"


# ---------------------------------------------------------------------------
# fixture content

def _alpha_api(m: Mirror) -> None:
    r = "alpha_api"
    c1 = {
        "README.md": "# alpha-api\n\nOrders API.\n",
        "pyproject.toml": '[project]\nname = "alpha-api"\nversion = "0.1.0"\ndependencies = ["fastapi"]\n',
        "app/__init__.py": "",
        "app/main.py": 'from fastapi import FastAPI\n\napp = FastAPI()\n\n\n@app.get("/health")\n'
                       'def health():\n    return {"ok": True}\n',
    }
    c2 = {
        "app/bus.py": 'def publish(topic, payload):\n    """Send payload to the message bus."""\n    print(topic, payload)\n',
        "app/orders.py": 'from fastapi import APIRouter\n\nfrom .bus import publish\n\nrouter = APIRouter()\n\n\n'
                         '@router.post("/v1/orders")\ndef create_order(payload: dict):\n'
                         '    publish("orders.created", payload)\n    return {"id": 1}\n',
    }
    c3 = {
        ".env.example": "ALPHA_DB_URL=postgresql://localhost/alpha\n",
        "migrations/001_create_orders.sql": "CREATE TABLE orders (\n  id SERIAL PRIMARY KEY,\n  total INTEGER NOT NULL\n);\n",
    }
    c4 = {"docs/overview.md": "# Overview\n\nalpha-api accepts orders and announces them.\n"}
    m._commit(r, c1, "feat: scaffold alpha-api")
    m._commit(r, c2, "feat: POST /v1/orders publishes orders.created")
    prod_sha = m.git(m.work / r, "rev-parse", "HEAD")  # production stays here (main~2)
    m._commit(r, c3, "feat: orders table and env example")
    m._commit(r, c4, "docs: overview")
    m._push(r, "main")
    m.git(m.work / r, "branch", "production", prod_sha)
    m._push(r, "production")
    m._checkout(r, "development", "main")
    m._commit(r, {"app/refunds.py": 'from .bus import publish\n\n\ndef refund(order_id):\n    publish("orders.refunded", {"id": order_id})\n'},
              "feat: refunds")
    m._commit(r, {"app/orders.py": m_read(m, r, "app/orders.py") + "\n\ndef list_orders():\n    return []\n"},
              "feat: list orders helper")
    m._commit(r, {"migrations/002_add_status.sql": "ALTER TABLE orders ADD COLUMN status TEXT;\n"},
              "feat: order status column")
    m._push(r, "development")
    # staging: a different commit with exactly development's tree (alias-by-tree case)
    m._checkout(r, "staging", "development")
    m._commit(r, {}, "chore: promote development to staging", allow_empty=True)
    m._push(r, "staging")


def m_read(m: Mirror, repo: str, rel: str) -> str:
    return (m.work / repo / rel).read_text()


def _alpha_worker(m: Mirror) -> None:
    r = "alpha_worker"
    m._commit(r, {
        "README.md": "# alpha-worker\n",
        "pyproject.toml": '[project]\nname = "alpha-worker"\nversion = "0.1.0"\ndependencies = ["alpha-common>=0.1", "httpx"]\n',
        "worker/__init__.py": "",
        "worker/consumer.py": 'import httpx\n\nBASE = "http://alpha-api.internal"\n\n\n'
                              '@subscribe("orders.created")\ndef on_order(event):\n'
                              '    httpx.post(f"{BASE}/v1/orders", json=event)\n',
    }, "feat: order consumer")
    m._push(r, "main")
    m._checkout(r, "production", "main")
    m._commit(r, {"worker/settings.py": "RETRIES = 3\n"}, "chore: production settings")
    m._push(r, "production")


def _alpha_common(m: Mirror) -> None:
    r = "alpha_common"
    m._commit(r, {
        "README.md": "# alpha-common\n",
        "pyproject.toml": '[project]\nname = "alpha-common"\nversion = "0.1.0"\n',
        "alpha_common/__init__.py": "",
        "alpha_common/money.py": "def cents(x):\n    return int(round(x * 100))\n",
    }, "feat: shared helpers")
    m._push(r, "main")


def _beta_web(m: Mirror) -> None:
    r = "beta_web"
    m._commit(r, {
        "README.md": "# beta-web\n",
        "package.json": '{\n  "name": "beta-web",\n  "version": "1.0.0",\n  "dependencies": {"express": "^4.19.0"}\n}\n',
        "server.js": "const express = require('express');\nconst app = express();\n\n"
                     "app.get('/health', (req, res) => res.json({ ok: true }));\n\napp.listen(3000);\n",
        "src/client.js": "export async function placeOrder(body) {\n"
                         "  return fetch('/v1/orders', { method: 'POST', body: JSON.stringify(body) });\n}\n",
    }, "feat: express server and order client")
    m._push(r, "production")
    m._checkout(r, "main", "production")
    m._commit(r, {"src/format.js": "export const money = (c) => (c / 100).toFixed(2);\n"}, "feat: money formatter")
    m._push(r, "main")
    m._checkout(r, "dev", "main")
    m._commit(r, {"src/theme.css": "body { color: #222; }\n"}, "style: theme")
    m._commit(r, {"src/theme.css": "body { color: #111; }\n"}, "style: darker theme")
    m._push(r, "dev")


def _memory(name: str, desc: str, typ: str, body: str) -> str:
    return f"---\nname: {name}\ndescription: {desc}\nmetadata:\n  type: {typ}\n---\n\n{body}\n"


def _ws_workspace(m: Mirror) -> None:
    r = "ws_workspace"
    sync = ('#!/usr/bin/env bash\n# Sync all workspace repos.\nREPOS=(\n'
            '  https://github.com/acme/alpha_api\n  https://github.com/acme/alpha_worker\n'
            '  https://github.com/acme/alpha_common\n  https://github.com/acme/beta_web\n'
            '  https://github.com/acme/gamma_missing\n)\n\nfor r in "${REPOS[@]}"; do\n  echo "sync $r"\ndone\n')
    contracts = ("# Contracts\n\n"
                 "### Contract C1: alpha_api → alpha_worker, beta_web\n"
                 "- Kind: http\n- Owner: alpha team\n- Surface: POST /v1/orders\n\n"
                 "### Contract C2: alpha_common → alpha_api, alpha_worker\n"
                 "- Kind: package\n- Owner: platform team\n- Surface: alpha-common on the internal index\n")
    m._commit(r, {
        "CLAUDE.md": "# Workspace\n\nAcme order platform workspace. Repos listed in sync.sh.\n",
        "sync.sh": sync,
        "todos/planned/X/brief.md": "# X\n\nShip order refunds across alpha_api and alpha_worker.\n",
        "todos/planned/contracts.md": contracts,
        "memory/MEMORY.md": "# Memory index\n\n- [Orders](project_orders.md)\n- [Prefs](user_prefs.md)\n- [Runbook](reference_runbook.md)\n",
        "memory/project_orders.md": _memory("orders-project", "Order platform status", "project",
                                            "Orders flow alpha_api -> orders.created -> alpha_worker."),
        "memory/user_prefs.md": _memory("user-prefs", "How the user likes answers", "user", "Prefers terse answers."),
        "memory/reference_runbook.md": _memory("runbook", "Where the runbook lives", "reference",
                                               "Runbook: docs/runbook.md in alpha_api."),
    }, "feat: workspace scaffolding")
    m._push(r, "main")


def _build_repo(m: Mirror, repo: str, default: str | None) -> None:
    origin = m.origins / f"{repo}.git"
    m.git(m.root, "init", "-q", "--bare", f"--initial-branch={default or 'main'}", str(origin))
    m.defaults[repo] = default
    if default is not None:
        m.git(m.root, "clone", "-q", str(origin), str(m.work / repo))
        m.git(m.work / repo, "checkout", "-q", "-B", default)  # unborn branch name for first commit
    else:
        m.git(m.root, "clone", "-q", str(origin), str(m.work / repo))


def build_mirror(root, seed: int = 0) -> Mirror:
    """Build the fixture under ``root`` (created if missing) and return its :class:`Mirror`."""
    root = Path(root)
    m = Mirror(root, seed)
    for d in (m.origins, m.repositories, m.work, m.home, root / ".knowledge"):
        d.mkdir(parents=True, exist_ok=True)

    plan = [("alpha_api", "main", _alpha_api), ("alpha_worker", "main", _alpha_worker),
            ("alpha_common", "main", _alpha_common), ("beta_web", "production", _beta_web),
            ("ws_workspace", "main", _ws_workspace), ("empty_repo", None, None)]
    for repo, default, content in plan:
        _build_repo(m, repo, default)
        if content:
            content(m)
            m._record(repo)
            m._pairs(repo)
        else:
            m.shas[repo] = {}
            m.ahead_behind[repo] = {}
        m.git(m.root, "clone", "-q", str(m.origins / f"{repo}.git"), str(m.repositories / repo))

    (root / ".repos.input").write_text("".join(f"{m.origins / (r + '.git')}\n" for r in REPOS))
    return m


# Expected topology, written down independently of the builder (asserted in test_harness).
EXPECTED_AHEAD_BEHIND = {
    # (repo, base, branch): (ahead, behind)
    ("alpha_api", "main", "development"): (3, 0),
    ("alpha_api", "main", "staging"): (4, 0),
    ("alpha_api", "development", "staging"): (1, 0),
    ("alpha_api", "main", "production"): (0, 2),
    ("alpha_api", "production", "development"): (5, 0),
    ("alpha_worker", "main", "production"): (1, 0),
    ("beta_web", "production", "main"): (1, 0),
    ("beta_web", "main", "dev"): (2, 0),
    ("beta_web", "production", "dev"): (3, 0),
}
