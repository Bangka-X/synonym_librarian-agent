"""Shared pytest fixtures: a fresh deterministic mirror per test and a fake claude."""
import json
import os
import sys
from pathlib import Path

import pytest

TESTS = Path(__file__).resolve().parent
REPO_ROOT = TESTS.parent
FAKE_CLAUDE = TESTS / "fakes" / "fake_claude.py"
sys.path.insert(0, str(TESTS / "fixtures"))
sys.path.insert(0, str(REPO_ROOT / "utils"))
sys.path.insert(0, str(REPO_ROOT / "mcp"))

from build_mirror import build_mirror  # noqa: E402


@pytest.fixture
def mirror(tmp_path, monkeypatch):
    """Fresh fixture mirror under tmp_path. Sets LIBRARIAN_ROOT, LIBRARIAN_CLAUDE_BIN
    (fake) and FAKE_CLAUDE_LOG; returns the Mirror (see tests/fixtures/build_mirror.py)."""
    root = tmp_path / "root"
    m = build_mirror(root)
    monkeypatch.setenv("LIBRARIAN_ROOT", str(root))
    monkeypatch.setenv("LIBRARIAN_CLAUDE_BIN", str(FAKE_CLAUDE))
    monkeypatch.setenv("FAKE_CLAUDE_LOG", str(tmp_path / "fake_claude.log"))
    for k in ("FAKE_CLAUDE_SLEEP", "FAKE_CLAUDE_EXIT", "FAKE_CLAUDE_REPLY"):
        monkeypatch.delenv(k, raising=False)
    return m


def fake_calls():
    """Parsed FAKE_CLAUDE_LOG records (list of dicts); empty if no call happened."""
    path = os.environ.get("FAKE_CLAUDE_LOG")
    if not path or not os.path.exists(path):
        return []
    with open(path) as f:
        return [json.loads(line) for line in f if line.strip()]


def fake_call_count():
    return len(fake_calls())
