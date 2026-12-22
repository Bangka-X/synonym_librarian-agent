#!/usr/bin/env bash
#
# upgrade.sh — bring an existing librarian data root up to the current layout,
# then say what the next backfill will cost. Idempotent: a second run changes no
# .knowledge content and makes no Claude call.
#
#   bash utils/upgrade.sh [--dry-run] [--force] [--no-backup]
#
#   1. Refuses (exit 2) while a `librarian*` tmux session runs FOR THIS ROOT (its pane
#      path resolves to the root) or a backfill holds the lock; --force overrides.
#      The tmux query is read-only: nothing is attached, started or killed.
#   2. Backs up .knowledge to <root>/.knowledge.bak-<YYYYmmdd-HHMMSS>.tar.gz
#      (skipped when .knowledge is missing or empty; --no-backup skips it).
#   3. vault.py ensure; vault.py migrate when the layout is legacy.
#   4. backfill.sh stage E only: facts, graph, matcher, promotion, search index. No Claude.
#   5. Prints the next-backfill estimate (formula printed with the numbers).
#
# LIBRARIAN_ROOT (I-13) is the data root; it defaults to the repo dir.
set -uo pipefail

UTILS_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ROOT_DIR="${LIBRARIAN_ROOT:-$(cd "$UTILS_DIR/.." && pwd)}"
export LIBRARIAN_ROOT="$ROOT_DIR"
KNOW_DIR="$ROOT_DIR/.knowledge"
VAULT_PY="$UTILS_DIR/vault.py"

DRY_RUN=0
FORCE=0
BACKUP=1

usage() {
  cat <<'USAGE'
usage: upgrade.sh [--dry-run] [--force] [--no-backup]
  --dry-run    print what would happen and the estimate; write nothing
  --force      proceed even if a librarian tmux session or a backfill runs for this root
  --no-backup  do not back up .knowledge before upgrading
USAGE
}

for arg in "$@"; do
  case "$arg" in
    --dry-run) DRY_RUN=1 ;;
    --force) FORCE=1 ;;
    --no-backup) BACKUP=0 ;;
    -h|--help) usage; exit 0 ;;
    *) echo "upgrade.sh: unknown argument '$arg'" >&2; usage >&2; exit 2 ;;
  esac
done

say() { printf '%s\n' "$*"; }

# --- busy checks -------------------------------------------------------------

# Names of `librarian*` tmux sessions whose pane runs in THIS root (R11). Read-only.
root_tmux_sessions() {
  command -v tmux >/dev/null 2>&1 || return 0
  local sessions name pane root_real
  sessions="$(tmux list-sessions -F '#{session_name}' 2>/dev/null)" || return 0
  root_real="$(realpath -m "$ROOT_DIR")"
  while IFS= read -r name; do
    case "$name" in librarian*) ;; *) continue ;; esac
    pane="$(tmux display-message -p -t "=$name" '#{pane_current_path}' 2>/dev/null || true)"
    [ -n "$pane" ] || continue
    [ "$(realpath -m "$pane")" = "$root_real" ] && printf '%s\n' "$name"
  done <<< "$sessions"
  return 0
}

backfill_running() {
  local lock="$KNOW_DIR/.backfill.lock" pid=""
  [ -f "$lock" ] && pid="$(cat "$lock" 2>/dev/null || true)"
  [ -n "$pid" ] && kill -0 "$pid" 2>/dev/null
}

busy_check() {
  local sessions busy=""
  sessions="$(root_tmux_sessions | paste -sd ' ' -)"
  [ -n "$sessions" ] && busy="tmux session(s) [$sessions]"
  backfill_running && busy="${busy:+$busy and }a backfill (lock held)"
  [ -z "$busy" ] && return 0
  if [ "$FORCE" -eq 1 ]; then
    say "warning: $busy running for this root; continuing because of --force"
    return 0
  fi
  echo "error: $busy running for this root ($ROOT_DIR); stop it first or pass --force" >&2
  exit 2
}

# --- steps -------------------------------------------------------------------

backup_knowledge() {
  if [ "$BACKUP" -eq 0 ]; then say "backup: skipped (--no-backup)"; return 0; fi
  if [ ! -d "$KNOW_DIR" ] || [ -z "$(ls -A "$KNOW_DIR" 2>/dev/null)" ]; then
    say "backup: skipped (.knowledge is missing or empty)"; return 0
  fi
  local out="$ROOT_DIR/.knowledge.bak-$(date +%Y%m%d-%H%M%S).tar.gz"
  if [ "$DRY_RUN" -eq 1 ]; then say "backup: would write $out"; return 0; fi
  tar -C "$ROOT_DIR" -czf "$out" .knowledge || { echo "error: backup failed" >&2; exit 1; }
  say "backup: $out"
}

upgrade_vault() {
  if [ "$DRY_RUN" -eq 1 ]; then
    say "vault: layout version $(python3 "$VAULT_PY" version 2>/dev/null || echo unknown) (dry run: ensure/migrate not run)"
    return 0
  fi
  local rc=0
  python3 "$VAULT_PY" ensure >/dev/null 2>&1 || rc=$?
  case "$rc" in
    0) say "vault: layout version $(python3 "$VAULT_PY" version)" ;;
    3)
      say "vault: legacy layout detected, running migrate"
      python3 "$VAULT_PY" migrate || { echo "error: vault migrate failed" >&2; exit 1; }
      ;;
    *) echo "error: vault ensure failed (exit $rc)" >&2; exit 1 ;;
  esac
}

run_stage_e() {
  if [ "$DRY_RUN" -eq 1 ]; then say "stage E: would run facts, graph, matcher, promotion, index (no Claude)"; return 0; fi
  BACKFILL_STAGE_E_ONLY=1 bash "$UTILS_DIR/backfill.sh" run || { echo "error: backfill stage E failed" >&2; exit 1; }
  say "stage E: done (facts, graph, matcher, promotion, index; no Claude)"
}

# Estimate of the next backfill, from planner.py plan --json (maps, workspaces
# via workspace.detect) and branches.py plan (branch notes, all mirrored repos).
print_estimate() {
  python3 - "$UTILS_DIR" "$ROOT_DIR" "$DRY_RUN" <<'PY'
import json, math, os, re, subprocess, sys

utils, root, dry = sys.argv[1], sys.argv[2], sys.argv[3] == "1"
env = dict(os.environ, LIBRARIAN_ROOT=root)

def run(*args):
    r = subprocess.run([sys.executable, *args], capture_output=True, text=True, env=env)
    if r.returncode != 0:
        sys.stderr.write(r.stderr)
        sys.exit(1)
    return r.stdout

rows = json.loads(run(os.path.join(utils, "planner.py"), "plan", "--json") or "[]")
repos_dir = os.path.join(root, ".repositories")
repos = sorted(d for d in os.listdir(repos_dir) if os.path.isdir(os.path.join(repos_dir, d, ".git"))) \
    if os.path.isdir(repos_dir) else []

branch_modes = {}
for repo in repos:
    for line in run(os.path.join(utils, "branches.py"), "plan", repo).splitlines():
        cols = line.split("\t")
        if len(cols) >= 5:
            branch_modes[cols[4]] = branch_modes.get(cols[4], 0) + 1

map_rows = [r for r in rows if r["target"] == "map"]
actions = {a: sum(1 for r in map_rows if r["action"] == a) for a in ("full", "patch", "stamp", "skip")}
decision_repos = actions["full"] + actions["patch"] + actions["stamp"]

digest = open(os.path.join(utils, "digest.sh"), encoding="utf-8").read()
m = re.search(r"^DEC_BATCH_MAX=(\d+)", digest, re.M)
batch_max = int(m.group(1)) if m else 8
dec_batches = math.ceil(decision_repos / batch_max)

ws_code = "import sys; sys.path.insert(0, sys.argv[1]); import workspace; print(len(workspace.detect()))"
workspaces = int(run("-c", ws_code, utils).strip() or 0)

modes = {k: branch_modes.get(k, 0) for k in ("alias", "delta", "full", "update", "identical")}
calls = (actions["full"] + actions["patch"] + modes["delta"] + modes["full"] + modes["update"]
         + workspaces + dec_batches)

print()
print("next backfill estimate" + (" (dry run: pre-upgrade state)" if dry else ""))
print(f"  maps by planner action: full={actions['full']} patch={actions['patch']} "
      f"stamp={actions['stamp']} skip={actions['skip']}")
print(f"  branch notes by mode:   alias={modes['alias']} delta={modes['delta']} full={modes['full']} "
      f"update={modes['update']} identical={modes['identical']}")
print(f"  workspace notes:        {workspaces}")
print(f"  decision repos:         {decision_repos} -> {dec_batches} batch(es) of up to {batch_max}")
print("  calls = maps_full + maps_patch + branch_delta + branch_full + branch_update")
print("          + workspaces + ceil(decision_repos / batch_max)")
print(f"  calls = {actions['full']} + {actions['patch']} + {modes['delta']} + {modes['full']} + "
      f"{modes['update']} + {workspaces} + {dec_batches} = {calls}")
print("  alias, identical and stamp rows cost 0 Claude calls")
PY
}

# --- main --------------------------------------------------------------------

say "librarian data root: $ROOT_DIR"
[ "$DRY_RUN" -eq 1 ] && say "dry run: nothing will be written"
busy_check
backup_knowledge
upgrade_vault
run_stage_e
print_estimate
[ "$DRY_RUN" -eq 1 ] || say "upgrade complete (re-running is safe)"
exit 0
