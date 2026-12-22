#!/usr/bin/env bash
#
# loop.sh — sync every repository listed in .repos.input.
#
# Reads the hidden input file, then for each repo link: clones it into
# .repositories/ if missing, or (if already there) fetches every branch with
# --prune and fast-forwards the checked-out one.
# Skips repos with uncommitted changes (never clobbers local work). Repos are
# synced in parallel (LIBRARIAN_SYNC_CONCURRENCY, default 8) since it's network-bound.
#
# Run init.sh first to create the input file. Safe to run repeatedly — this is
# what the sync daemon calls every interval.

set -uo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"   # code
# I-13: LIBRARIAN_ROOT (data root) wins over the repo dir; `.repositories` may be a symlink.
ROOT_DIR="${LIBRARIAN_ROOT:-$SCRIPT_DIR}"
export LIBRARIAN_ROOT="$ROOT_DIR"
REPOS_DIR="$ROOT_DIR/.repositories"
INPUT_FILE="$ROOT_DIR/.repos.input"

if [ ! -f "$INPUT_FILE" ]; then
  echo "error: $INPUT_FILE not found — run  bash init.sh  first" >&2
  exit 1
fi
mkdir -p "$REPOS_DIR"

# Central settings (sync concurrency, etc.) from librarian.conf; env still wins.
[ -f "$ROOT_DIR/librarian.conf" ] && . "$ROOT_DIR/librarian.conf"
export LIBRARIAN_CLAUDE_BIN="${LIBRARIAN_CLAUDE_BIN:-claude}"   # for digest.sh / claude_run.py

# Syncing is network-bound, so walking the list one repo at a time is slow. Run up
# to SYNC_CONC clone/pull jobs at once (override: LIBRARIAN_SYNC_CONCURRENCY).
SYNC_CONC="${LIBRARIAN_SYNC_CONCURRENCY:-8}"
[ "$SYNC_CONC" -lt 1 ] && SYNC_CONC=1

# 1: a force-pushed mirror clone is reset to its upstream instead of failing (I-4 / SLA-08).
RESET_ON_DIVERGE="${LIBRARIAN_MIRROR_RESET_ON_DIVERGE:-1}"

# Bounded-parallel runner: keep at most $max jobs in flight, then drain.
parallel_map() {
  local max="$1" func="$2"; shift 2
  local item
  for item in "$@"; do
    "$func" "$item" &
    while [ "$(jobs -rp | wc -l)" -ge "$max" ]; do wait -n 2>/dev/null || true; done
  done
  wait
}

# --- Parse the input into (url|name) entries (cheap, sequential) --------------
# Only string normalization/validation here; the network work runs in parallel.
entries=()
failed=0
failed_names=()
while IFS= read -r line || [ -n "$line" ]; do
  entry="$(echo "$line" | xargs)"        # trim whitespace
  [ -z "$entry" ] && continue            # blank line
  case "$entry" in \#*) continue ;; esac # comment

  # Normalize shorthand (org/repo) into an HTTPS URL.
  case "$entry" in
    *://*|git@*) url="$entry" ;;
    /*)          url="$entry" ;;          # local path to a bare repo (fixtures, mirrors on disk)
    */*)         url="https://github.com/$entry.git" ;;
    *)
      echo "FAIL   '$entry' (unrecognized format)"
      failed=$((failed + 1)); failed_names+=("$entry"); continue ;;
  esac

  name="$(basename "$url")"; name="${name%.git}"
  entries+=("$url|$name")
done < "$INPUT_FILE"

# --- Clone/pull every repo in parallel ---------------------------------------
# Each worker appends one "status<TAB>name" line to RESULTS. The lines are short
# (well under PIPE_BUF), so concurrent O_APPEND writes don't interleave — that's
# how we tally accurately even though counters can't cross the background-job fork.
RESULTS="$(mktemp)"
trap 'rm -f "$RESULTS"' EXIT

# Prints one result line and appends its "status<TAB>name" tally row to RESULTS.
record() {  # record <status> <name> <printed line>
  printf '%s\n' "$3"
  printf '%s\t%s\n' "$1" "$2" >> "$RESULTS"
}

# An origin with no branches is not a failure: `git clone` warns and succeeds with no
# refs/remotes/origin/*. Both checks must agree; a failing ls-remote counts as "not
# empty", so a network hiccup never looks like an empty repo.
is_empty_upstream() {
  local dest="$1" heads
  [ -z "$(git -C "$dest" for-each-ref refs/remotes/origin)" ] || return 1
  heads="$(timeout 30 git -C "$dest" ls-remote --heads origin 2>/dev/null)" || return 1
  [ -z "$heads" ]
}

sync_one() {
  local entry="$1" url name dest
  url="${entry%%|*}"; name="${entry#*|}"
  dest="$REPOS_DIR/$name"

  if [ ! -d "$dest/.git" ]; then
    if ! git clone --quiet "$url" "$dest"; then
      record fail "$name" "FAIL   $name (clone failed)"
    elif is_empty_upstream "$dest"; then
      record empty "$name" "empty  $name"
    else
      record clone "$name" "clone  $name"
    fi
    return
  fi

  # Always fetch before any skip decision: the mirror's refs feed the branch-change
  # record (.changed.json) even when the working tree is dirty and not merged.
  # Explicit fetch --all --prune (not pull's side-effect fetch): every remote branch
  # stays current, and branches deleted upstream drop out of refs/remotes.
  if ! git -C "$dest" fetch --all --prune --quiet; then
    record fail "$name" "FAIL   $name (fetch failed — network)"
    return
  fi
  # origin/HEAD names the repo's default branch (the baseline for branch deltas);
  # clones made before it was recorded get it repaired once.
  git -C "$dest" rev-parse --verify -q refs/remotes/origin/HEAD >/dev/null 2>&1 \
    || git -C "$dest" remote set-head origin --auto >/dev/null 2>&1 || true

  if is_empty_upstream "$dest"; then
    record empty "$name" "empty  $name"
  elif [ -n "$(git -C "$dest" status --porcelain 2>/dev/null)" ]; then
    record skip "$name" "skip   $name (dirty)"
  elif git -C "$dest" merge --ff-only --quiet '@{u}' 2>/dev/null; then
    record pull "$name" "pull   $name"
  elif [ "$RESET_ON_DIVERGE" = 1 ] && git -C "$dest" rev-parse -q --verify '@{u}' >/dev/null 2>&1 \
       && git -C "$dest" reset -q --hard '@{u}'; then
    # Clean tree, fetch worked, history rewritten upstream: the mirror is not a place
    # for local commits, so it follows the remote.
    record reset "$name" "reset  $name"
  else
    record fail "$name" "FAIL   $name (fast-forward failed — diverged)"
  fi
}

[ "${#entries[@]}" -gt 0 ] && parallel_map "$SYNC_CONC" sync_one "${entries[@]}"

# --- Tally (format errors already counted above) -----------------------------
cloned=0 pulled=0 skipped=0 empty=0 reset=0
while IFS=$'\t' read -r status name; do
  case "$status" in
    clone) cloned=$((cloned + 1)) ;;
    pull)  pulled=$((pulled + 1)) ;;
    skip)  skipped=$((skipped + 1)) ;;
    empty) empty=$((empty + 1)) ;;
    reset) reset=$((reset + 1)) ;;
    fail)  failed=$((failed + 1)); failed_names+=("$name") ;;
  esac
done < "$RESULTS"

echo "----"
echo "cloned: $cloned  pulled: $pulled  skipped: $skipped  empty: $empty  reset: $reset  failed: $failed"
[ "$failed" -gt 0 ] && echo "failed: ${failed_names[*]}"

# --- .knowledge/.changed.json (I-4), read by the planner ------------------------------------
# Branches whose origin sha moved or appeared since the last run, compared with the
# snapshot in .knowledge/.refs.json; the snapshot is then rewritten to the current refs.
# Both files are written atomically (tmp + rename). Stdlib only; git runs via subprocess.
python3 - "$ROOT_DIR" "$REPOS_DIR" "$RESULTS" "${failed_names[@]:-}" <<'PY' \
  || echo "(could not write .changed.json)"
import json
import os
import subprocess
import sys
from datetime import datetime

root, repos_dir, results, *failed = sys.argv[1:]
knowledge = os.path.join(root, ".knowledge")
refs_path = os.path.join(knowledge, ".refs.json")
ORIGIN_PREFIX = "refs/remotes/origin/"


def write_atomic(path, doc):
    tmp = f"{path}.{os.getpid()}.tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(doc, f, indent=2, sort_keys=True)
        f.write("\n")
    os.replace(tmp, path)


def origin_branches(repo_path):
    """{branch: sha} for refs/remotes/origin/* (origin/HEAD excluded), or None if git fails."""
    try:
        run = subprocess.run(
            ["git", "-C", repo_path, "for-each-ref", "--format=%(objectname) %(refname)", "refs/remotes/origin"],
            capture_output=True, text=True, timeout=60)
    except subprocess.TimeoutExpired:
        return None
    if run.returncode != 0:
        return None
    branches = {}
    for line in run.stdout.splitlines():
        sha, ref = line.split(" ", 1)
        branch = ref[len(ORIGIN_PREFIX):]
        if branch != "HEAD":
            branches[branch] = sha
    return branches


previous = {}
if os.path.exists(refs_path):
    with open(refs_path, encoding="utf-8") as f:
        previous = json.load(f)

current = {}
for name in sorted(os.listdir(repos_dir)):
    if os.path.isdir(os.path.join(repos_dir, name, ".git")):
        branches = origin_branches(os.path.join(repos_dir, name))
        # A repo git cannot read keeps its last snapshot, so it is not reported as all-new.
        current[name] = branches if branches is not None else previous.get(name, {})

repos = {}
for name, branches in current.items():
    before = previous.get(name, {})
    for branch, sha in branches.items():
        if before.get(branch) != sha:
            repos.setdefault(name, {})[branch] = {"old": before.get(branch), "new": sha}

statuses = {"empty": set(), "reset": set()}
with open(results, encoding="utf-8") as f:
    for line in f:
        status, _, name = line.rstrip("\n").partition("\t")
        if status in statuses:
            statuses[status].add(name)

os.makedirs(knowledge, exist_ok=True)
doc = {
    "generated": datetime.now().astimezone().isoformat(timespec="seconds"),
    "repos": repos,
    "empty": sorted(statuses["empty"]),
    "failed": sorted({name for name in failed if name}),
    "reset": sorted(statuses["reset"]),
}
write_atomic(os.path.join(knowledge, ".changed.json"), doc)
write_atomic(refs_path, current)
PY

# --- Refresh the knowledge base ---------------------------------------------
# After syncing source, rebuild the curated maps in .knowledge/ for any repo
# whose commit changed (digest.sh is incremental, so unchanged repos are free).
# Runs even if some repos failed above — the ones that synced still merit a map.
# Skip with LIBRARIAN_NO_DIGEST=1, or if digest.sh isn't present.
#
# Defer while a cold-start backfill is in progress: it is already building every
# map (in parallel) and holds the lock, so running digest.sh now would race it.
# Consider it active if the lock pid is alive, OR (belt-and-suspenders, covering
# the brief boot window before the pid is written) its tmux session exists.
BACKFILL_LOCK="$ROOT_DIR/.knowledge/.backfill.lock"
backfill_active() {
  if [ -f "$BACKFILL_LOCK" ]; then
    local pid; pid="$(cat "$BACKFILL_LOCK" 2>/dev/null || true)"
    [ -n "$pid" ] && kill -0 "$pid" 2>/dev/null && return 0
  fi
  # The session name is shared by every librarian checkout on the host, so it only counts when
  # its pane runs in THIS root (read-only query; never attach, kill or start).
  if tmux has-session -t "=librarian-backfill" 2>/dev/null; then
    local pane; pane="$(tmux display-message -p -t "=librarian-backfill" '#{pane_current_path}' 2>/dev/null || true)"
    [ -n "$pane" ] && [ "$(realpath "$pane" 2>/dev/null)" = "$(realpath "$ROOT_DIR" 2>/dev/null)" ] && return 0
  fi
  return 1
}
if backfill_active; then
  echo "----"
  echo "cold-start backfill in progress — deferring knowledge refresh this cycle."
elif [ -z "${LIBRARIAN_NO_DIGEST:-}" ] && [ -f "$SCRIPT_DIR/utils/digest.sh" ]; then
  echo "----"
  echo "refreshing knowledge base..."
  bash "$SCRIPT_DIR/utils/digest.sh" || true
fi

[ "$failed" -gt 0 ] && exit 1
exit 0
