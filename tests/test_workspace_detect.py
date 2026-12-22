"""SLA-13: workspace detection, members, auto-enroll (utils/workspace.py)."""
import subprocess
import sys
from pathlib import Path

import pytest

TESTS = Path(__file__).resolve().parent
REPO = TESTS.parent
UTILS = REPO / "utils"
sys.path.insert(0, str(UTILS))

import workspace  # noqa: E402

GIT_ENV = {"GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t", "GIT_COMMITTER_NAME": "t",
           "GIT_COMMITTER_EMAIL": "t@t", "GIT_CONFIG_GLOBAL": "/dev/null",
           "GIT_CONFIG_NOSYSTEM": "1", "PATH": "/usr/bin:/bin:/usr/local/bin"}


def tree_state(*dirs):
    out = {}
    for d in dirs:
        for p in sorted(Path(d).rglob("*")) if Path(d).exists() else []:
            if p.is_file():
                out[str(p)] = (p.stat().st_size, p.stat().st_mtime_ns)
    return out


@pytest.fixture(autouse=True)
def code_repo_untouched():
    watched = [REPO / ".logs", REPO / ".knowledge", REPO / ".repositories"]
    before = tree_state(*watched)
    yield
    assert tree_state(*watched) == before, "a test wrote into the code repo"


def make_repo(root, name, files, origin_url=None):
    """Mini mirror repo at <root>/.repositories/<name> with origin/main at its tip."""
    p = Path(root) / ".repositories" / name
    p.mkdir(parents=True)

    def g(*a):
        subprocess.run(["git", "-C", str(p), "-c", "init.defaultBranch=main", *a], check=True,
                       capture_output=True, env=GIT_ENV)
    g("init", "-q")
    for rel, text in files.items():
        (p / rel).parent.mkdir(parents=True, exist_ok=True)
        (p / rel).write_text(text)
    if files:
        g("add", "-A")
        g("commit", "-q", "-m", "init")
        g("update-ref", "refs/remotes/origin/main", "HEAD")
        g("symbolic-ref", "refs/remotes/origin/HEAD", "refs/remotes/origin/main")
    if origin_url:
        g("remote", "add", "origin", origin_url)
    return p


@pytest.fixture
def synth(tmp_path, monkeypatch):
    root = tmp_path / "sroot"
    root.mkdir()
    monkeypatch.setenv("LIBRARIAN_ROOT", str(root))
    monkeypatch.delenv("WORKSPACE_AUTO_ENROLL", raising=False)
    return root


# ---------------------------------------------------------------- fixture mirror

def test_ws_workspace_detected(mirror):
    d = workspace.detect()
    print("detect:", d)
    assert [w["name"] for w in d] == ["ws_workspace"]
    w = d[0]
    assert w["signal"] == "sync.sh"
    assert len(w["members"]) == 5
    assert workspace.members("ws_workspace") == [
        "alpha_api", "alpha_worker", "alpha_common", "beta_web", "gamma_missing"]


def test_non_workspaces_and_empty_repo_skipped(mirror):
    names = {w["name"] for w in workspace.detect()}
    print("workspaces:", names)
    for r in ("alpha_api", "alpha_worker", "alpha_common", "beta_web", "empty_repo"):
        assert r not in names
    assert workspace.members("empty_repo") == []


def test_graph_nodes_includes_edges(mirror):
    g = workspace.graph_nodes("ws_workspace")
    edges = g["edges"]
    print([(e["dst"], e["evidence"]) for e in edges])
    assert len(edges) == 5 and {e["src"] for e in edges} == {"workspace:ws_workspace"}
    assert all(e["type"] == "includes" and e["origin"] == "declared" for e in edges)
    assert edges[0]["evidence"] == "ws_workspace/sync.sh:4"
    import json
    mirrored = {n["name"]: json.loads(n["attrs"])["mirrored"] for n in g["nodes"] if n["type"] == "repo"}
    assert mirrored == {"alpha_api": True, "alpha_worker": True, "alpha_common": True,
                        "beta_web": True, "gamma_missing": False}


def test_graph_write_via_add_edges(mirror, monkeypatch):
    graph = pytest.importorskip("graph")
    if not hasattr(graph, "NODE_TYPES"):
        pytest.skip("graph.py is still the skeleton")
    calls = []
    monkeypatch.setattr(graph, "open_db", lambda *a, **k: None)
    monkeypatch.setattr(graph, "add_edges", lambda e: calls.append(e))
    assert workspace.write_graph() == 5
    assert len(calls[0]) == 5


# ---------------------------------------------------------------- enroll

BLOCK = ("# --- auto: workspace ws_workspace ---\n"
         "https://github.com/acme/gamma_missing\n"
         "# --- end auto: workspace ws_workspace ---\n")


def test_enroll_gamma_missing_once_and_idempotent(mirror):
    f = Path(mirror.root) / ".repos.input"
    before = f.read_text()
    assert workspace.enroll() == ["https://github.com/acme/gamma_missing"]
    after = f.read_text()
    print(after)
    assert after == before + BLOCK
    assert after.startswith(before)  # other lines untouched
    snap = f.read_bytes()
    assert workspace.enroll() == []
    assert f.read_bytes() == snap
    assert workspace.enroll("ws_workspace") == []
    assert f.read_bytes() == snap


def test_enroll_without_trailing_newline_and_existing_block(mirror):
    f = Path(mirror.root) / ".repos.input"
    f.write_text("/some/local/path.git")  # no final newline
    workspace.enroll()
    assert f.read_text() == "/some/local/path.git\n" + BLOCK
    # existing block entries are kept, only new ones added inside the block
    f.write_text("a\n# --- auto: workspace ws_workspace ---\nhttps://x/y/old\n"
                 "# --- end auto: workspace ws_workspace ---\nz\n")
    assert workspace.enroll() == ["https://github.com/acme/gamma_missing"]
    assert f.read_text() == ("a\n# --- auto: workspace ws_workspace ---\nhttps://x/y/old\n"
                             "https://github.com/acme/gamma_missing\n"
                             "# --- end auto: workspace ws_workspace ---\nz\n")


def test_enroll_skips_url_already_listed_normalised(mirror):
    f = Path(mirror.root) / ".repos.input"
    f.write_text("HTTPS://GitHub.com/Acme/Gamma_Missing.git/\n")
    assert workspace.enroll() == []
    assert f.read_text() == "HTTPS://GitHub.com/Acme/Gamma_Missing.git/\n"


def test_enroll_disabled_is_noop(mirror, monkeypatch):
    monkeypatch.setenv("WORKSPACE_AUTO_ENROLL", "0")
    f = Path(mirror.root) / ".repos.input"
    before = f.read_bytes()
    assert workspace.enroll() == []
    assert f.read_bytes() == before


def test_cli_detect_and_enroll(mirror):
    env = {**GIT_ENV, "LIBRARIAN_ROOT": str(mirror.root)}
    r = subprocess.run([sys.executable, str(UTILS / "workspace.py"), "detect"], env=env,
                       capture_output=True, text=True)
    assert r.returncode == 0 and r.stdout == "ws_workspace\tsync.sh\t5 members\n", r
    r = subprocess.run([sys.executable, str(UTILS / "workspace.py"), "enroll"], env=env,
                       capture_output=True, text=True)
    assert r.returncode == 0 and r.stdout == "https://github.com/acme/gamma_missing\n"
    r = subprocess.run([sys.executable, str(UTILS / "workspace.py"), "ingest"], env=env,
                       capture_output=True, text=True)
    assert r.returncode == 0 and r.stdout == ""


# ---------------------------------------------------------------- synthetic repos

def test_single_clone_deploy_sh_not_a_workspace(synth):
    make_repo(synth, "svc", {"deploy.sh": "#!/bin/bash\ngit clone https://github.com/acme/other.git /tmp/x\n"})
    assert workspace.detect() == []


def test_yaml_signal_and_org_repo_members(synth):
    make_repo(synth, "umbrella", {
        ".librarian-workspace.yaml":
            "name: umb\nmembers:\n  - acme/one\n  - https://github.com/acme/two.git\n  - acme/one\nother: x\n"},
        origin_url="https://github.com/acme/umbrella.git")
    make_repo(synth, "one", {"a": "1"})
    d = workspace.detect()
    print(d)
    assert d == [{"name": "umbrella", "signal": ".librarian-workspace.yaml",
                  "members": ["acme/one", "https://github.com/acme/two.git"]}]
    assert workspace.members("umbrella") == ["one", "two"]
    assert workspace.enroll() == ["https://github.com/acme/two.git"]
    assert (synth / ".repos.input").read_text() == (
        "# --- auto: workspace umbrella ---\nhttps://github.com/acme/two.git\n"
        "# --- end auto: workspace umbrella ---\n")


def test_yaml_org_repo_resolved_against_origin_host(synth):
    make_repo(synth, "umbrella", {".librarian-workspace.yaml": "members:\n  - acme/one\n  - acme/two\n"},
              origin_url="git@git.example.com:acme/umbrella.git")
    assert workspace.enroll() == ["git@git.example.com:acme/one", "git@git.example.com:acme/two"]


def test_gitmodules_signal(synth):
    make_repo(synth, "mono", {".gitmodules": (
        '[submodule "a"]\n\tpath = a\n\turl = git@github.com:acme/a.git\n'
        '[submodule "b"]\n\tpath = b\n\turl = https://github.com/acme/b\n'
        '[submodule "rel"]\n\tpath = c\n\turl = ../c\n')})
    d = workspace.detect()
    assert d == [{"name": "mono", "signal": ".gitmodules",
                  "members": ["git@github.com:acme/a.git", "https://github.com/acme/b"]}]
    assert workspace.members("mono") == ["a", "b"]


def test_weak_shell_signal_needs_mirrored_member(synth):
    third = "git clone https://github.com/x/p1\ngit clone https://github.com/y/p2\n"
    make_repo(synth, "tools", {"setup.sh": third})
    assert workspace.detect() == []          # unrelated third-party repos
    make_repo(synth, "p1", {"f": "1"})
    d = workspace.detect()
    print(d)
    assert [(w["name"], w["signal"]) for w in d] == [("tools", "setup.sh")]


def test_sync_sh_wins_over_later_signals_and_nested_shell_ignored(synth):
    make_repo(synth, "ws", {
        "sync.sh": "REPOS=(https://h.io/o/a https://h.io/o/b)\n",
        "scripts/x.sh": "git clone https://h.io/o/c\ngit clone https://h.io/o/d\n",
        "repos.txt": "https://h.io/o/e\nhttps://h.io/o/f\n"})
    d = workspace.detect()
    assert d[0]["signal"] == "sync.sh" and d[0]["members"] == ["https://h.io/o/a", "https://h.io/o/b"]
    make_repo(synth, "ws2", {"scripts/x.sh": "git clone https://h.io/o/c\ngit clone https://h.io/o/d\n"})
    assert "ws2" not in {w["name"] for w in workspace.detect()}


def test_repos_txt_signal_and_sorted_output(synth):
    make_repo(synth, "zeta", {"repos.txt": "# list\nhttps://h.io/o/a\nhttps://h.io/o/m1\n"})
    make_repo(synth, "m1", {"f": "1"})
    make_repo(synth, "alpha", {"sync.sh": "git clone https://h.io/o/a\ngit clone https://h.io/o/b\n"})
    assert [(w["name"], w["signal"]) for w in workspace.detect()] == [
        ("alpha", "sync.sh"), ("zeta", "repos.txt")]
