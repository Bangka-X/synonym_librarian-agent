"""SLA-10 tests: extractors I (tree, packages, deploy, env) and the blob-sha incremental cache.

Goldens in tests/fixtures/facts/ cover only the SLA-10 sections (GOLDEN_KEYS); they were produced by
the extractor and then reviewed field by field against the fixture content (build_mirror.py).
"""
import importlib
import json
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
UTILS = REPO / "utils"
FACTS_DIR = Path(__file__).resolve().parent / "fixtures" / "facts"
sys.path.insert(0, str(UTILS))

GOLDEN_KEYS = ["repo", "branch", "blobs", "tree", "entrypoints", "packages", "images", "services", "env"]


def tree_state(*dirs):
    out = {}
    for d in dirs:
        for p in sorted(Path(d).rglob("*")) if Path(d).exists() else []:
            if p.is_file():
                out[str(p)] = (p.stat().st_size, p.stat().st_mtime_ns)
    return out


@pytest.fixture(autouse=True)
def code_repo_untouched():
    """No test in this file may write runtime data into the code repo."""
    watched = [REPO / ".logs", REPO / ".knowledge", REPO / ".repositories"]
    before = tree_state(*watched)
    yield
    assert tree_state(*watched) == before, "a test wrote into the code repo"


@pytest.fixture
def ex(mirror):
    """The extract package bound to the mirror root (vault reads LIBRARIAN_ROOT at import)."""
    import vault
    importlib.reload(vault)
    import extract
    return extract


def add_branch(mirror, repo, branch, files, start="origin/main"):
    """Create `branch` on origin with one commit of `files`; fetch into the mirror clone."""
    wd = mirror.work / repo
    mirror.git(wd, "fetch", "-q", "origin")
    mirror.git(wd, "checkout", "-q", "-B", branch, start)
    mirror._commit(repo, files, f"scratch {branch}")
    mirror._push(repo, branch, force=True)
    mirror.git(mirror.repositories / repo, "fetch", "-q", "origin")


def evidences(obj):
    """Every `evidence` string in a facts document."""
    if isinstance(obj, dict):
        for k, v in obj.items():
            if k == "evidence":
                yield v
            else:
                yield from evidences(v)
    elif isinstance(obj, list):
        for v in obj:
            yield from evidences(v)


def cites_valid(mirror, facts):
    import citecheck
    text = "\n".join(evidences(facts))
    rep = citecheck.check(text, mirror.root)
    bad = [r for r in rep["results"] if not r["valid"]]
    return rep, bad


def test_sla10_golden_alpha_api_and_alpha_common(mirror, ex):
    """SLA-10: fixture facts for alpha_api and alpha_common match the reviewed golden files."""
    for repo in ("alpha_api", "alpha_common"):
        facts = ex.extract(repo)
        golden = json.loads((FACTS_DIR / f"{repo}.json").read_text())
        got = {k: facts[k] for k in GOLDEN_KEYS}
        assert got == golden
        assert facts["sha"] == mirror.sha(repo, "main")
        print(f"{repo}: golden match, {len(facts['blobs'])} blobs, sha {facts['sha'][:7]}")
    api = ex.extract("alpha_api")
    assert api["packages"]["publishes"][0]["name"] == "alpha-api"
    assert [d["name"] for d in api["packages"]["depends"]] == ["fastapi"]
    assert api["env"] == [{"name": "ALPHA_DB_URL", "evidence": "alpha_api/.env.example:1"}]
    assert api["tree"]["top_dirs"] == ["app", "docs", "migrations"]


def test_sla10_other_fixture_repos(mirror, ex):
    """SLA-10: alpha_worker depends on alpha-common; beta_web publishes beta-web (npm) and depends on express."""
    w = ex.extract("alpha_worker")
    assert {"name": "alpha-common", "ecosystem": "pypi", "version": ">=0.1",
            "evidence": "alpha_worker/pyproject.toml:4"} in w["packages"]["depends"]
    assert ex.extract("alpha_common")["packages"]["publishes"] == [
        {"name": "alpha-common", "ecosystem": "pypi", "evidence": "alpha_common/pyproject.toml:2"}]
    b = ex.extract("beta_web")   # default branch is production
    assert b["branch"] == "production"
    assert b["packages"]["publishes"] == [
        {"name": "beta-web", "ecosystem": "npm", "evidence": "beta_web/package.json:2"}]
    assert b["packages"]["depends"] == [
        {"name": "express", "ecosystem": "npm", "version": "^4.19.0", "evidence": "beta_web/package.json:4"}]
    print("worker/common/web package facts ok")


def test_sla10_second_run_reads_zero_blobs_and_file_unchanged(mirror, ex, capsys):
    """SLA-10: an unchanged repo is re-extracted with 0 blobs read and the facts file is not rewritten."""
    assert ex.main(["alpha_api"]) == 0
    first = capsys.readouterr().out
    p = ex.facts_path("alpha_api", "main")
    assert p.name == "alpha_api@main.json" and p.parent.name == ".facts"
    body, mtime = p.read_bytes(), p.stat().st_mtime_ns
    assert ex.STATS["blobs_read"] == 7 and ex.STATS["blobs_cached"] == 0
    assert first.strip() == f"extract alpha_api@main sha={mirror.sha('alpha_api', 'main', 7)} blobs_read=7 cached=0"
    assert ex.main(["alpha_api"]) == 0
    second = capsys.readouterr().out
    assert ex.STATS == {"blobs_read": 0, "blobs_cached": 7}
    assert second.strip() == f"extract alpha_api@main sha={mirror.sha('alpha_api', 'main', 7)} blobs_read=0 cached=7"
    assert p.read_bytes() == body and p.stat().st_mtime_ns == mtime
    print(first.strip(), "|", second.strip())


def test_sla10_changed_file_rereads_only_that_blob(mirror, ex):
    """SLA-10: one changed file re-reads exactly that blob; other entries come from the cache."""
    ex.write_facts(ex.extract("alpha_api"))
    mirror.advance("alpha_api", "main", {"pyproject.toml":
                   '[project]\nname = "alpha-api"\nversion = "0.2.0"\ndependencies = ["fastapi", "pydantic>=2"]\n'})
    facts = ex.extract("alpha_api")
    assert ex.STATS == {"blobs_read": 1, "blobs_cached": 6}
    assert [d["name"] for d in facts["packages"]["depends"]] == ["fastapi", "pydantic"]
    assert facts["env"][0]["name"] == "ALPHA_DB_URL"          # cached entry survives
    # removing the env example drops its entries and costs no read
    ex.write_facts(facts)
    mirror.advance("alpha_api", "main", {".env.example": None})
    facts = ex.extract("alpha_api")
    assert ex.STATS["blobs_read"] == 0 and facts["env"] == []
    print("changed:", ex.STATS)


def test_sla10_extractor_version_invalidates_cache(mirror, ex, monkeypatch):
    """SLA-10: a different extractor_version (or module version) ignores the previous facts file."""
    ex.write_facts(ex.extract("alpha_common"))
    monkeypatch.setattr(ex, "EXTRACTOR_VERSION", ex.EXTRACTOR_VERSION + 1)
    ex.extract("alpha_common")
    assert ex.STATS["blobs_read"] == 3 and ex.STATS["blobs_cached"] == 0


def test_sla10_module_version_invalidates_cache(mirror, ex, monkeypatch):
    """SLA-10: bumping one module's VERSION ignores the previous facts file."""
    ex.write_facts(ex.extract("alpha_common"))
    monkeypatch.setattr(ex.packages, "VERSION", 99)
    ex.extract("alpha_common")
    assert ex.STATS["blobs_read"] == 3 and ex.STATS["blobs_cached"] == 0


def test_sla10_excluded_paths_never_read_and_env_secrets_never_leak(mirror, ex, monkeypatch):
    """SLA-10: node_modules/vendor/dist/build/.venv/__pycache__/*.min.*/.env* are never read; .env values never appear."""
    secret = "SUPERSECRET123"
    files = {
        "node_modules/x/package.json": '{"name": "leaky-nm", "dependencies": {"leaky-dep": "1"}}\n',
        "vendor/v/requirements.txt": "leaky-vendor==1\n",
        "dist/a.js": "process.env.LEAK_DIST\n",
        "build/b.py": "import os\nos.getenv('LEAK_BUILD')\n",
        ".venv/lib/c.py": "import os\nos.getenv('LEAK_VENV')\n",
        "app/__pycache__/d.py": "import os\nos.getenv('LEAK_PYC')\n",
        "static/app.min.js": "process.env.LEAK_MIN\n",
        ".env": f"LEAK_DOTENV={secret}\n",
        ".env.local": f"LEAK_LOCAL={secret}\n",
        ".env.production": f"LEAK_PROD={secret}\n",
        "svc/.env": f"LEAK_SVC={secret}\n",
        "big.py": "import os\nos.getenv('LEAK_BIG')\n" + "#" * (600 * 1024) + "\n",
        "ok.py": "import os\nos.getenv('VISIBLE_ONE')\n",
    }
    add_branch(mirror, "alpha_api", "scratch", files)
    read = []
    orig = ex._read_blobs

    def spy(repo, shas):
        read.extend(shas)
        return orig(repo, shas)

    monkeypatch.setattr(ex, "_read_blobs", spy)
    facts = ex.extract("alpha_api", "scratch")
    blob_of = {p: mirror.git(mirror.repositories / "alpha_api", "rev-parse", f"origin/scratch:{p}") for p in files}
    for p, b in blob_of.items():
        if p != "ok.py":
            assert b not in read, f"{p} was read"
            assert p not in facts["blobs"]
    assert blob_of["ok.py"] in read
    dump = json.dumps(facts)
    for leak in ("LEAK_", "leaky", secret):
        assert leak not in dump
    assert {"name": "VISIBLE_ONE", "evidence": "alpha_api@scratch/ok.py:2"} in facts["env"]
    # 9 base files + .env, .env.local, .env.production, svc/.env, big.py, ok.py (counted, never read)
    assert facts["tree"]["file_count"] == 15
    assert not {"local", "production", "min", "env"} & set(facts["tree"]["languages"])


def test_sla10_every_evidence_resolves_through_citecheck(mirror, ex):
    """SLA-10: all evidence strings (default and non-default branch) resolve via citecheck."""
    total = 0
    for repo in ("alpha_api", "alpha_worker", "alpha_common", "beta_web", "ws_workspace"):
        facts = ex.extract(repo)
        rep, bad = cites_valid(mirror, facts)
        assert not bad, bad
        total += rep["total"]
    add_branch(mirror, "alpha_api", "feat/deploy", DEPLOY_FILES)
    facts = ex.extract("alpha_api", "feat/deploy")
    assert any(e.startswith("alpha_api@feat/deploy/") for e in evidences(facts))
    rep, bad = cites_valid(mirror, facts)
    assert not bad and rep["total"] > 10, (bad, rep["total"])
    print(f"{total + rep['total']} citations all valid")


def test_sla10_empty_repo_extracts_without_error(mirror, ex, capsys):
    """SLA-10: a repo with no refs gives empty facts (sha "") and writes no file."""
    facts = ex.extract("empty_repo")
    assert facts["sha"] == "" and facts["blobs"] == {} and facts["tree"]["file_count"] == 0
    assert facts["packages"] == {"publishes": [], "depends": []}
    assert ex.main(["empty_repo"]) == 0
    assert "sha= " in capsys.readouterr().out
    assert not (mirror.root / ".knowledge" / ".facts").exists() or not list((mirror.root / ".knowledge" / ".facts").iterdir())


def test_sla10_facts_file_path_and_default_branch_only(mirror, ex, capsys):
    """SLA-10: file is .knowledge/.facts/<repo>@<slug>.json; no --branch extracts the default branch only."""
    import vault
    add_branch(mirror, "alpha_api", "feat/x", {"x.txt": "x\n"})
    ex.main(["alpha_api"])
    d = mirror.root / ".knowledge" / ".facts"
    assert sorted(p.name for p in d.iterdir()) == ["alpha_api@main.json"]
    ex.main(["alpha_api", "--branch", "feat/x", "--branch", "development"])
    assert sorted(p.name for p in d.iterdir()) == [
        "alpha_api@development.json", f"alpha_api@{vault.slug('feat/x')}.json", "alpha_api@main.json"]
    assert vault.slug("feat/x") == "feat__x"
    f = json.loads((d / "alpha_api@feat__x.json").read_text())
    assert f["branch"] == "feat/x" and f["sha"] == mirror.git(mirror.repositories / "alpha_api", "rev-parse", "origin/feat/x")
    # environment BRANCH_WATCH branches are not extracted unless asked for
    print(capsys.readouterr().out)


def test_sla10_generated_not_rewritten_when_nothing_changed(mirror, ex, monkeypatch):
    """SLA-10: `generated` is kept from the previous file when no other field changed."""
    ex.write_facts(ex.extract("alpha_common"))
    p = ex.facts_path("alpha_common", "main")
    d = json.loads(p.read_text())
    d["generated"] = "2001-01-01T00:00:00Z"
    p.write_text(json.dumps(d, indent=2, ensure_ascii=False) + "\n")
    f = ex.extract("alpha_common")
    assert f["generated"] == "2001-01-01T00:00:00Z"
    assert ex.write_facts(f) is False


DEPLOY_FILES = {
    "docker-compose.yml": (
        "version: '3'\nservices:\n"
        "  api:\n    build: .\n    image: ghcr.io/acme/api:1.2\n    ports:\n      - \"8080:8000\"\n"
        "  db:\n    image: postgres:16\n    expose: [\"5432\"]\n"
        "  web:\n    image: ${REGISTRY}/web:${TAG}\n"),
    ".github/workflows/ci.yml": (
        "name: ci\non: push\njobs:\n  b:\n    steps:\n"
        "      - uses: docker/build-push-action@v5\n        with:\n          tags: |\n"
        "            registry.example.com/acme/worker:latest\n            acme/worker:${{ github.sha }}\n"
        "      - run: docker push acme/pushed:1\n"
        "      - run: docker build -t acme/built:dev .\n"),
    "k8s/deploy.yaml": (
        "kind: Deployment\nspec:\n  template:\n    spec:\n      containers:\n"
        "        - name: api\n          image: registry.example.com:5000/acme/api:2.0\n"
        "        - image: acme/sidecar@sha256:abc\n"),
    "charts/api/values.yaml": "image:\n  repository: acme/helm-api\n  tag: 3\n",
    "Procfile": "web: gunicorn app:app --port 5000\nworker: python worker.py\n",
    "package.json": ('{\n  "name": "scratch-app",\n  "private": true,\n  "dependencies": {\n    "a": "1",\n'
                     '    "b": "2"\n  },\n  "devDependencies": {"c": "3"}\n}\n'),
    "go.mod": ("module example.com/acme/svc\n\ngo 1.21\n\nrequire (\n\tgithub.com/x/y v1.2.3\n"
               "\tgithub.com/z/w v0.1.0 // indirect\n)\n\nrequire github.com/single/dep v2.0.0\n"),
    "Cargo.toml": '[package]\nname = "crate-x"\nversion = "0.1.0"\n\n[dependencies]\nserde = "1"\n'
                  'tokio = { version = "1.2", features = ["full"] }\n',
    "composer.json": '{\n  "name": "acme/php-lib",\n  "require": {\n    "php": ">=8",\n    "monolog/monolog": "^3"\n  }\n}\n',
    "requirements-dev.txt": "# dev\nPytest_Cov>=4 ; python_version > '3'\n-r base.txt\nhttps://x/y.whl\nRequests[socks]==2.31\n",
    "web/app.js": "const a = process.env.WEB_KEY;\nconst b = process.env['WEB_OTHER'];\n",
    "web/.env.template": "export TPL_VAR=1\n# COMMENTED=1\n",
    "svc/prod.env.example": "PROD_ONLY=1\n",
    "cfg.py": "import os\nA = os.environ['PY_A']\nB = os.environ.get(\"PY_B\", 'x')\nC = os.getenv('PY_C')\n",
}


def test_sla10_deploy_packages_env_parsers(mirror, ex):
    """SLA-10: compose/workflow/k8s/helm/Procfile, all manifest types and env sources, with exact lines."""
    add_branch(mirror, "alpha_api", "feat/deploy", DEPLOY_FILES)
    f = ex.extract("alpha_api", "feat/deploy")
    c = "alpha_api@feat/deploy/"
    builds = {(i["name"], i["evidence"]) for i in f["images"]["builds"]}
    assert builds == {("acme/api", c + "docker-compose.yml:5"),
                      ("acme/worker", c + ".github/workflows/ci.yml:9"),
                      ("acme/worker", c + ".github/workflows/ci.yml:10"),
                      ("acme/pushed", c + ".github/workflows/ci.yml:11"),
                      ("acme/built", c + ".github/workflows/ci.yml:12")}
    deploys = {(i["name"], i["evidence"]) for i in f["images"]["deploys"]}
    assert deploys == {("postgres", c + "docker-compose.yml:9"),
                       ("acme/api", c + "k8s/deploy.yaml:7"), ("acme/sidecar", c + "k8s/deploy.yaml:8"),
                       ("acme/helm-api", c + "charts/api/values.yaml:2")}
    svcs = {(s["name"], s["port"], s["evidence"]) for s in f["services"]}
    assert svcs == {("api", 8000, c + "docker-compose.yml:3"), ("db", 5432, c + "docker-compose.yml:8"),
                    ("web", 0, c + "docker-compose.yml:11"),
                    ("web", 5000, c + "Procfile:1"), ("worker", 0, c + "Procfile:2")}
    pk = f["packages"]
    pub = {(p["name"], p["ecosystem"], p["evidence"]) for p in pk["publishes"]}
    assert pub == {("alpha-api", "pypi", c + "pyproject.toml:2"), ("example.com/acme/svc", "go", c + "go.mod:1"),
                   ("crate-x", "cargo", c + "Cargo.toml:2"), ("acme/php-lib", "composer", c + "composer.json:2")}
    assert "scratch-app" not in json.dumps(pk["publishes"])      # private npm package publishes nothing
    dep = {(d["name"], d["ecosystem"], d["version"], d["evidence"]) for d in pk["depends"]}
    assert dep >= {("a", "npm", "1", c + "package.json:5"), ("b", "npm", "2", c + "package.json:6"),
                   ("c", "npm", "3", c + "package.json:8"),
                   ("github.com/x/y", "go", "v1.2.3", c + "go.mod:6"),
                   ("github.com/single/dep", "go", "v2.0.0", c + "go.mod:10"),
                   ("serde", "cargo", "1", c + "Cargo.toml:6"), ("tokio", "cargo", "1.2", c + "Cargo.toml:7"),
                   ("monolog/monolog", "composer", "^3", c + "composer.json:5"),
                   ("pytest-cov", "pypi", ">=4", c + "requirements-dev.txt:2"),
                   ("requests", "pypi", "==2.31", c + "requirements-dev.txt:5")}
    assert not any(d["name"] in ("php", "github.com/z/w") for d in pk["depends"])
    env = {(e["name"], e["evidence"]) for e in f["env"]}
    assert env >= {("WEB_KEY", c + "web/app.js:1"), ("WEB_OTHER", c + "web/app.js:2"),
                   ("TPL_VAR", c + "web/.env.template:1"), ("PROD_ONLY", c + "svc/prod.env.example:1"),
                   ("PY_A", c + "cfg.py:2"), ("PY_B", c + "cfg.py:3"), ("PY_C", c + "cfg.py:4")}
    assert not any(e["name"] == "COMMENTED" for e in f["env"])
    print(f"deploy fixture: {len(builds)} builds, {len(deploys)} deploys, {len(svcs)} services, {len(dep)} deps")
