"""SLA-16 citation re-anchoring tests, run against the deterministic fixture mirror.

Each test builds its own file history on the origin through ``Mirror.advance`` (the mirror
clone is fetched, so both ends of old..new exist there) and calls ``citefix.reanchor``.
Assertions use the known content and ``citecheck.check`` as the independent resolver.
"""
import json
import subprocess
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "utils"))
import citecheck  # noqa: E402
import citefix  # noqa: E402

REPO = Path(__file__).resolve().parent.parent


@pytest.fixture(autouse=True)
def code_repo_untouched():
    """No test in this file may write runtime data into the code repo (.logs, .knowledge, ...)."""
    def snapshot():
        out = {}
        for d in (REPO / ".logs", REPO / ".knowledge", REPO / ".repositories"):
            if d.exists():
                out.update({str(p): (p.stat().st_size, p.stat().st_mtime_ns)
                            for p in sorted(d.rglob("*")) if p.is_file()})
        return out
    before = snapshot()
    yield
    assert snapshot() == before, "a test wrote into the code repo"


CITE_BODY = "".join(f"line {i}\n" for i in range(1, 21))


def _base(m, repo="alpha_api", path="app/cite.py", body=CITE_BODY):
    """Commit a 20-line file on main and return the old sha (the start of the range)."""
    m.advance(repo, "main", {path: body})
    return m.sha(repo, "main")


def _lines(m, repo, sha, path):
    return m.git(m.clone_path(repo), "show", f"{sha}:{path}").splitlines()


def _reanchor(text, old, new, repo="alpha_api"):
    return citefix.reanchor(text, repo, old, new)


def test_SLA16_insert_five_lines_above_shifts_citation_by_five(mirror):
    old = _base(mirror)
    new = mirror.advance("alpha_api", "main",
                         {"app/cite.py": "".join(f"new {i}\n" for i in range(5)) + CITE_BODY})
    text, stale = _reanchor("see alpha_api/app/cite.py:10 for the loop", old, new)
    assert text == "see alpha_api/app/cite.py:15 for the loop"
    assert stale == []
    assert _lines(mirror, "alpha_api", new, "app/cite.py")[14] == "line 10"
    print("SLA-16 insert 5 above: 10 -> 15, stale=[]")


def test_SLA16_deleting_lines_above_shifts_citation_up(mirror):
    old = _base(mirror)
    new = mirror.advance("alpha_api", "main", {"app/cite.py": "".join(f"line {i}\n" for i in range(3, 21))})
    text, stale = _reanchor("alpha_api/app/cite.py:10", old, new)
    assert text == "alpha_api/app/cite.py:8" and stale == []
    print("SLA-16 delete 2 above: 10 -> 8, stale=[]")


def test_SLA16_editing_cited_line_is_stale_and_text_kept(mirror):
    old = _base(mirror)
    body = CITE_BODY.replace("line 10\n", "line ten, edited\n")
    new = mirror.advance("alpha_api", "main", {"app/cite.py": body})
    note = "alpha_api/app/cite.py:10 and alpha_api/app/cite.py:11"
    text, stale = _reanchor(note, old, new)
    assert text == note, "stale citations are kept exactly as written"
    assert stale == [{"citation": "alpha_api/app/cite.py:10", "repo": "alpha_api",
                      "path": "app/cite.py", "line": 10, "reason": "edited"}]
    print(f"SLA-16 edit cited line: stale={stale}")


def test_SLA16_renamed_file_updates_path_and_keeps_lines(mirror):
    old = _base(mirror)
    new = mirror.advance("alpha_api", "main", {"app/cite.py": None, "app/renamed.py": CITE_BODY})
    text, stale = _reanchor("alpha_api/app/cite.py:10-12", old, new)
    assert text == "alpha_api/app/renamed.py:10-12" and stale == []
    print("SLA-16 renamed: alpha_api/app/cite.py:10-12 -> alpha_api/app/renamed.py:10-12")


def test_SLA16_renamed_file_with_insert_above_shifts_after_rename(mirror):
    old = _base(mirror)
    body = "pad\n" + CITE_BODY
    new = mirror.advance("alpha_api", "main", {"app/cite.py": None, "app/renamed.py": body})
    text, stale = _reanchor("alpha_api/app/cite.py:10", old, new)
    assert text == "alpha_api/app/renamed.py:11" and stale == []


def test_SLA16_deleted_file_is_stale(mirror):
    old = _base(mirror)
    new = mirror.advance("alpha_api", "main", {"app/cite.py": None})
    note = "alpha_api/app/cite.py:3"
    text, stale = _reanchor(note, old, new)
    assert text == note
    assert stale == [{"citation": "alpha_api/app/cite.py:3", "repo": "alpha_api",
                      "path": "app/cite.py", "line": 3, "reason": "deleted"}]


def test_SLA16_citation_to_file_absent_at_old_is_missing(mirror):
    old = _base(mirror)
    new = mirror.advance("alpha_api", "main", {"app/other.py": "x = 1\n"})
    text, stale = _reanchor("alpha_api/app/other.py:1", old, new)
    assert text == "alpha_api/app/other.py:1"
    assert stale and stale[0]["reason"] == "missing"


def test_SLA16_range_shifts_both_ends(mirror):
    old = _base(mirror)
    new = mirror.advance("alpha_api", "main",
                         {"app/cite.py": "".join(f"new {i}\n" for i in range(5)) + CITE_BODY})
    text, stale = _reanchor("alpha_api/app/cite.py:10-12", old, new)
    assert text == "alpha_api/app/cite.py:15-17" and stale == []


def test_SLA16_range_with_edited_end_line_is_stale(mirror):
    old = _base(mirror)
    body = CITE_BODY.replace("line 12\n", "changed\n")
    new = mirror.advance("alpha_api", "main", {"app/cite.py": body})
    text, stale = _reanchor("alpha_api/app/cite.py:10-12", old, new)
    assert text == "alpha_api/app/cite.py:10-12"
    assert stale == [{"citation": "alpha_api/app/cite.py:10-12", "repo": "alpha_api",
                      "path": "app/cite.py", "line": 10, "reason": "edited"}]


def test_SLA16_range_with_edit_only_inside_is_not_stale(mirror):
    # Per the contract, only an end of the range decides staleness; an interior edit does not.
    old = _base(mirror)
    body = CITE_BODY.replace("line 11\n", "changed\n")
    new = mirror.advance("alpha_api", "main", {"app/cite.py": body})
    text, stale = _reanchor("alpha_api/app/cite.py:10-12", old, new)
    assert text == "alpha_api/app/cite.py:10-12" and stale == []


def test_SLA16_other_repo_citations_untouched(mirror):
    old = _base(mirror)
    new = mirror.advance("alpha_api", "main",
                         {"app/cite.py": "".join(f"new {i}\n" for i in range(5)) + CITE_BODY})
    note = ("alpha_worker/worker/consumer.py:6 beta_web/src/client.js:1 "
            "alpha_api/app/cite.py:10 alpha_api@main/app/cite.py:10")
    text, stale = _reanchor(note, old, new)
    assert text == ("alpha_worker/worker/consumer.py:6 beta_web/src/client.js:1 "
                    "alpha_api/app/cite.py:15 alpha_api@main/app/cite.py:15")
    assert stale == []


def test_SLA16_code_fence_and_non_citations_handled_uniformly(mirror):
    old = _base(mirror)
    new = mirror.advance("alpha_api", "main",
                         {"app/cite.py": "".join(f"new {i}\n" for i in range(5)) + CITE_BODY})
    note = "ratio 3/4:5 and localhost:8080\n```\nalpha_api/app/cite.py:10\n```"
    text, _ = _reanchor(note, old, new)
    assert text == "ratio 3/4:5 and localhost:8080\n```\nalpha_api/app/cite.py:15\n```"


def test_SLA16_docs_only_range_keeps_sample_map_resolvable(mirror):
    old_docs = mirror.sha("alpha_api", "main")
    new = mirror.advance("alpha_api", "main", {
        "docs/overview.md": "# Overview\n\nAdded paragraph.\n\nalpha-api accepts orders and announces them.\n"})
    # the mirror's working tree (HEAD) is fast-forwarded the way loop.sh/stamp would
    mirror.git(mirror.clone_path("alpha_api"), "merge", "-q", "--ff-only", "origin/main")
    sample = ("Orders: alpha_api/docs/overview.md:3 and alpha_api/app/orders.py:10 ; "
              "worker: alpha_worker/worker/consumer.py:6 ; web: beta_web/src/client.js:1")
    text, stale = _reanchor(sample, old_docs, new)
    assert stale == []
    assert "alpha_api/docs/overview.md:5" in text
    assert "alpha_api/app/orders.py:10" in text and "beta_web/src/client.js:1" in text
    assert _lines(mirror, "alpha_api", new, "docs/overview.md")[4] == \
        "alpha-api accepts orders and announces them."
    rep = citecheck.check(text, str(mirror.root))
    assert rep["ratio"] == 1.0, rep["results"]
    print(f"SLA-16 docs-only range: {rep['valid']}/{rep['total']} citations resolve")


def test_SLA16_unresolvable_range_raises(mirror):
    old = _base(mirror)
    with pytest.raises(citefix.RangeError):
        _reanchor("alpha_api/app/cite.py:10", old, "no-such-ref")
    with pytest.raises(citefix.RangeError):
        citefix.reanchor("alpha_api/app/cite.py:10", "no_such_repo", old, old)


def test_SLA16_cli_prints_json_and_writes_file(mirror, tmp_path, capsys):
    old = _base(mirror)
    new = mirror.advance("alpha_api", "main",
                         {"app/cite.py": "".join(f"new {i}\n" for i in range(5)) + CITE_BODY})
    f = tmp_path / "note.md"
    f.write_text("alpha_api/app/cite.py:10\n", encoding="utf-8")
    assert citefix.main(["reanchor", "--repo", "alpha_api", "--old", old, "--new", new, str(f)]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out == {"text": "alpha_api/app/cite.py:15\n", "stale": []}
    assert f.read_text(encoding="utf-8") == "alpha_api/app/cite.py:10\n"  # no --write
    assert citefix.main(["reanchor", "--repo", "alpha_api", "--old", old, "--new", new,
                         "--write", str(f)]) == 0
    capsys.readouterr()
    assert f.read_text(encoding="utf-8") == "alpha_api/app/cite.py:15\n"


def test_SLA16_cli_fails_loudly_on_bad_range(mirror, tmp_path, capsys):
    old = _base(mirror)
    f = tmp_path / "note.md"
    f.write_text("alpha_api/app/cite.py:10\n", encoding="utf-8")
    assert citefix.main(["reanchor", "--repo", "alpha_api", "--old", "nope", "--new", old, str(f)]) == 2
    assert "unresolvable" in capsys.readouterr().err


def test_SLA16_non_ascii_path_citation_is_shifted(mirror):
    """SLA-16: a cited path with non-ASCII characters is shifted too (git quotepath off)."""
    path = "app/café_ü.py"
    old = _base(mirror, path=path)
    new = mirror.advance("alpha_api", "main", {path: "".join(f"new {i}\n" for i in range(5)) + CITE_BODY})
    text, stale = _reanchor(f"alpha_api/{path}:10-12", old, new)
    assert text == f"alpha_api/{path}:15-17" and stale == []
