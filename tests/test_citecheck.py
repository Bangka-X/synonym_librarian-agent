import subprocess
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "utils"))
import citecheck  # noqa: E402


def git(repo, *args):
    subprocess.run(["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@t", *args],
                   check=True, capture_output=True)


@pytest.fixture
def root(tmp_path):
    repo = tmp_path / ".repositories" / "demo"
    (repo / "app").mkdir(parents=True)
    git(repo, "init", "-q", "-b", "main")
    (repo / "app" / "main.py").write_text("a\nb\nc\nd\ne\n")
    git(repo, "add", ".")
    git(repo, "commit", "-q", "-m", "init")
    # a remote-tracking-style ref for a feature branch with different content
    (repo / "app" / "main.py").write_text("a\nb\nc\nd\ne\nf\ng\nh\n")
    (repo / "extra.txt").write_text("x\n")
    git(repo, "add", ".")
    git(repo, "commit", "-q", "-m", "feat")
    git(repo, "update-ref", "refs/remotes/origin/feature/x", "HEAD")
    git(repo, "reset", "-q", "--hard", "HEAD~1")
    return tmp_path


def test_parse_forms_and_ignores_knowledge():
    cs = citecheck.parse("see demo/app/main.py:3, demo/app/main.py:2-4 and demo@dev/app/main.py:1 "
                         "also .knowledge/demo/demo.md:9 and localhost:8080 and demo/.knowledge/x.md:2")
    assert [c.text for c in cs] == ["demo/app/main.py:3", "demo/app/main.py:2-4",
                                    "demo@dev/app/main.py:1"]
    assert cs[1].end == 4 and cs[2].branch == "dev"


def test_all_valid_is_100_percent(root):
    rep = citecheck.check("demo/app/main.py:5 and demo/app/main.py:1-5", str(root))
    assert (rep["valid"], rep["invalid"], rep["ratio"]) == (2, 0, 1.0)


def test_flags_wrong_line_and_wrong_path(root):
    rep = citecheck.check("demo/app/main.py:6 demo/app/nope.py:1 other/app/main.py:1 "
                          "demo/app/main.py:3-9", str(root))
    assert rep["valid"] == 0 and rep["invalid"] == 4
    reasons = [r["reason"] for r in rep["results"]]
    assert "beyond end" in reasons[0] and reasons[1] == "path not found" and reasons[2] == "unknown repo"


def test_branch_form_with_slash_branch(root):
    rep = citecheck.check("demo@feature/x/app/main.py:8 demo@feature/x/extra.txt:1 "
                          "demo@feature/x/app/main.py:9 demo@nobranch/app/main.py:1", str(root))
    assert [r["valid"] for r in rep["results"]] == [True, True, False, False]


def test_cli_min_exit_code(root, capsys):
    f = root / "ans.md"
    f.write_text("demo/app/main.py:1 demo/app/main.py:99")
    assert citecheck.main([str(f), "--root", str(root), "--min", "0.95"]) == 1
    assert citecheck.main([str(f), "--root", str(root), "--min", "0.5"]) == 0
    capsys.readouterr()
    assert citecheck.main(["--text", "demo/app/main.py:2", "--root", str(root), "--json"]) == 0
    assert '"ratio": 1.0' in capsys.readouterr().out
