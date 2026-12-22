#!/usr/bin/env python3
"""Run bench/questions.txt through mcp/librarian_core.ask_librarian and report.

    python3 bench/run_bench.py --root SCRATCH_ROOT [--depth standard]
        [--no-cache] [--max-asks N] [--out results.json] [--questions FILE]

- LIBRARIAN_ROOT is set to --root BEFORE librarian_core is imported. The
  baseline core still derives its paths from its own file location, so if its
  ROOT_DIR differs from --root the path globals are re-pointed to --root.
- --depth is passed only if ask_librarian accepts a `depth` parameter
  (checked with inspect), so the same harness runs on the baseline.
- --no-cache: ask_librarian has no cache switch; the harness points the
  module's CACHE_DIR at a fresh temp dir (and sets LIBRARIAN_NO_CACHE=1 for
  any future switch), so every question misses the cache.
- Per ask: latency, num_turns / tokens / tool calls (from ledger lines written
  during the ask, else from the claude stream tapped via LIBRARIAN_STREAM_TAP
  or a Popen shim for the baseline), cache hit, citecheck ratio.
Never starts services; never touches anything outside --root's .logs/.knowledge.
"""
import argparse
import inspect
import json
import os
import statistics
import sys
import tempfile
import time
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "utils"))


def parse_questions(path):
    out = []
    for raw in Path(path).read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        scope, _, question = line.partition("|")
        kw = {"repos": None, "project": None, "branch": None}
        for part in scope.strip().split(";"):
            k, _, v = part.strip().partition("=")
            if k == "repos":
                kw["repos"] = None if v == "all" else [r for r in v.split(",") if r]
            elif k in ("project", "branch"):
                kw[k] = v
        out.append({"question": question.strip(), **kw})
    return out


class Recorder:
    """Collects stream events seen during one ask (baseline path)."""
    def __init__(self):
        self.reset()

    def reset(self):
        self.tool_calls = 0
        self.result = None

    def event(self, evt):
        if evt.get("type") == "assistant":
            for b in evt.get("message", {}).get("content", []):
                if b.get("type") == "tool_use":
                    self.tool_calls += 1
        elif evt.get("type") == "result":
            self.result = evt


def install_popen_shim(core, rec):
    """Tee the baseline's `claude` stream (it calls subprocess.Popen directly)."""
    import subprocess

    class _Tee:
        def __init__(self, stream):
            self._s = stream

        def __iter__(self):
            for line in self._s:
                try:
                    rec.event(json.loads(line))
                except (json.JSONDecodeError, AttributeError):
                    pass
                yield line

        def __getattr__(self, n):
            return getattr(self._s, n)

    class _Shim:
        def __getattr__(self, n):
            return getattr(subprocess, n)

        @staticmethod
        def Popen(*a, **kw):
            proc = subprocess.Popen(*a, **kw)
            if kw.get("stdout") is subprocess.PIPE:
                proc.stdout = _Tee(proc.stdout)
            return proc

    core.subprocess = _Shim()


def tap_tool_calls(tap_path):
    n = 0
    if tap_path.exists():
        for line in tap_path.read_text().splitlines():
            try:
                evt = json.loads(line)
            except json.JSONDecodeError:
                continue
            if evt.get("type") == "assistant":
                n += sum(1 for b in evt.get("message", {}).get("content", []) if b.get("type") == "tool_use")
    return n


def pct(vals, p):
    if not vals:
        return None
    s = sorted(vals)
    return s[min(len(s) - 1, max(0, round(p / 100 * (len(s) - 1))))]


def mean(vals):
    return round(statistics.mean(vals), 2) if vals else None


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--root", required=True, help="scratch LIBRARIAN_ROOT")
    ap.add_argument("--depth")
    ap.add_argument("--no-cache", action="store_true")
    ap.add_argument("--max-asks", type=int, default=10)
    ap.add_argument("--questions", default=str(REPO / "bench" / "questions.txt"))
    ap.add_argument("--out", default="bench-results.json")
    ap.add_argument("--label", default="")
    a = ap.parse_args(argv)

    root = Path(a.root).resolve()
    os.environ["LIBRARIAN_ROOT"] = str(root)
    if a.no_cache:
        os.environ["LIBRARIAN_NO_CACHE"] = "1"
    sys.path.insert(0, str(REPO / "mcp"))
    import librarian_core as core
    import ledger
    import citecheck

    if Path(core.ROOT_DIR).resolve() != root:  # baseline ignores LIBRARIAN_ROOT
        core.ROOT_DIR = root
        core.REPOS_DIR = root / ".repositories"
        core.KNOW_DIR = root / ".knowledge"
        core.CACHE_DIR = core.KNOW_DIR / ".qa-cache"
        core.LOG_DIR = root / ".logs"
        core.LOG_FILE = core.LOG_DIR / "librarian.log"
        core.FEED_FILE = core.LOG_DIR / "librarian-feed.log"
    tmp_cache = None
    if a.no_cache and hasattr(core, "CACHE_DIR"):
        tmp_cache = tempfile.TemporaryDirectory(prefix="bench-qa-cache-")
        core.CACHE_DIR = Path(tmp_cache.name)

    takes_depth = "depth" in inspect.signature(core.ask_librarian).parameters
    rec = Recorder()
    install_popen_shim(core, rec)
    tap = Path(tempfile.mkdtemp(prefix="bench-tap-")) / "tap.jsonl"
    os.environ["LIBRARIAN_STREAM_TAP"] = str(tap)

    rows = []
    for q in parse_questions(a.questions)[: a.max_asks]:
        kwargs = {k: q[k] for k in ("repos", "project", "branch")}
        if a.depth and takes_depth:
            kwargs["depth"] = a.depth
        rec.reset()
        tap.unlink(missing_ok=True)
        since = ledger.now_iso()
        t0 = time.monotonic()
        answer = core.ask_librarian(q["question"], **kwargs)
        latency = time.monotonic() - t0
        asks = ledger.read(since=since, root_dir=root, kind="ask")
        res = rec.result or {}
        usage = res.get("usage") or {}

        def total(key, fallback):
            vals = [r[key] for r in asks if r.get(key) is not None]
            return sum(vals) if vals else fallback

        turns = total("num_turns", res.get("num_turns"))
        cite = citecheck.check(answer, root)
        rows.append({
            "question": q["question"], "scope": {k: v for k, v in kwargs.items() if v},
            "latency_s": round(latency, 2), "num_turns": turns,
            "tool_calls": rec.tool_calls or tap_tool_calls(tap),
            "input_tokens": total("input_tokens", usage.get("input_tokens")),
            "output_tokens": total("output_tokens", usage.get("output_tokens")),
            "cache_read_tokens": total("cache_read_tokens", usage.get("cache_read_input_tokens")),
            # no Claude call (no ledger line, no stream result) == served from cache
            "cache_hit": not asks and rec.result is None,
            "error": answer.startswith("error:"),
            "citations": cite["total"], "citations_valid": cite["valid"],
            "citation_ratio": cite["ratio"],
        })
        print(f"[{len(rows)}] {latency:6.1f}s turns={turns} tools={rows[-1]['tool_calls']} "
              f"hit={rows[-1]['cache_hit']} cite={cite['valid']}/{cite['total']}", flush=True)

    live = [r for r in rows if not r["cache_hit"] and not r["error"]]
    lat = [r["latency_s"] for r in rows if not r["error"]]
    cit_total = sum(r["citations"] for r in rows)
    cit_valid = sum(r["citations_valid"] for r in rows)
    nums = lambda k: [r[k] for r in live if r[k] is not None]  # noqa: E731
    summary = {
        "label": a.label, "depth": a.depth if takes_depth else None,
        "depth_supported": takes_depth, "no_cache": a.no_cache, "asks": len(rows),
        "errors": sum(r["error"] for r in rows),
        "cache_hits": sum(r["cache_hit"] for r in rows),
        "latency_p50_s": pct(lat, 50), "latency_p90_s": pct(lat, 90),
        "mean_turns": mean(nums("num_turns")), "mean_tool_calls": mean([r["tool_calls"] for r in live]),
        "citations": cit_total, "citations_valid": cit_valid,
        "citation_validity": round(cit_valid / cit_total, 4) if cit_total else None,
        "input_tokens": sum(nums("input_tokens")), "output_tokens": sum(nums("output_tokens")),
        "cache_read_tokens": sum(nums("cache_read_tokens")),
    }
    Path(a.out).write_text(json.dumps({"summary": summary, "asks": rows}, indent=2))
    print(json.dumps(summary, indent=2))
    if tmp_cache:
        tmp_cache.cleanup()
    return 0


if __name__ == "__main__":
    sys.exit(main())
