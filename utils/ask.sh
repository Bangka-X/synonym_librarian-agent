#!/usr/bin/env bash
#
# ask.sh — ask the librarian a question about the mirrored repositories.
#
# Spawns a fresh, read-only headless Claude query from the project root, so it
# loads CLAUDE.md and reads across .repositories/ to answer with citations.
# Stateless and concurrent: every call is independent.
#
# Usage:
#   bash utils/ask.sh [--depth quick|standard|deep] "how does authentication work in the billing service?"
#   echo "where are the API docs for service X?" | bash utils/ask.sh
#
# Uses the machine's logged-in Claude subscription (no API key, no --bare).

set -uo pipefail

# This script lives in utils/; the project root is one level up.
# I-13: LIBRARIAN_ROOT (data root) wins over the repo dir.
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ROOT_DIR="${LIBRARIAN_ROOT:-$(cd "$SCRIPT_DIR/.." && pwd)}"
export LIBRARIAN_ROOT="$ROOT_DIR"

# Load central settings (model selection, etc.) from librarian.conf at the repo
# root; an env var of the same name still wins. See that file to change the model.
[ -f "$ROOT_DIR/librarian.conf" ] && . "$ROOT_DIR/librarian.conf"
export LIBRARIAN_CLAUDE_BIN="${LIBRARIAN_CLAUDE_BIN:-claude}"   # conf-only value must reach claude_run.py

# Depth: quick|standard|deep (--depth X, or LIBRARIAN_ASK_DEPTH). Same tiers as the MCP tool:
# quick/standard run LIBRARIAN_ASK_MODEL (haiku) under a turn cap, deep runs LIBRARIAN_DEEP_MODEL
# (sonnet) uncapped. Policy: never Opus (claude_run.py downgrades it again).
DEPTH="${LIBRARIAN_ASK_DEPTH:-standard}"
ARGS=()
while [ $# -gt 0 ]; do
  case "$1" in
    --depth) [ $# -ge 2 ] || { echo "error: --depth needs a value (quick|standard|deep)." >&2; exit 1; }
             DEPTH="$2"; shift 2 ;;
    --depth=*) DEPTH="${1#--depth=}"; shift ;;
    --) shift; ARGS+=("$@"); break ;;
    *) ARGS+=("$1"); shift ;;
  esac
done
case "$DEPTH" in
  quick)    MODEL="${LIBRARIAN_ASK_MODEL:-haiku}";  MAX_TURNS="${ASK_MAX_TURNS_QUICK:-8}" ;;
  standard) MODEL="${LIBRARIAN_ASK_MODEL:-haiku}";  MAX_TURNS="${ASK_MAX_TURNS_STANDARD:-20}" ;;
  deep)     MODEL="${LIBRARIAN_DEEP_MODEL:-sonnet}"; MAX_TURNS="" ;;
  *) echo "error: invalid depth '$DEPTH'; use one of: quick, standard, deep." >&2; exit 1 ;;
esac
case "$MODEL" in *[Oo]pus*) MODEL=sonnet ;; esac

# Question from args, or from stdin if none were given.
QUESTION="${ARGS[*]:-}"
if [ -z "$QUESTION" ] && [ ! -t 0 ]; then
  QUESTION="$(cat)"
fi
if [ -z "${QUESTION// /}" ]; then
  echo "usage: bash utils/ask.sh [--depth quick|standard|deep] \"your question about the repos\"" >&2
  exit 1
fi

CLAUDE_BIN="${LIBRARIAN_CLAUDE_BIN:-claude}"
if ! command -v "${CLAUDE_BIN%% *}" >/dev/null 2>&1; then
  echo "error: the '${CLAUDE_BIN%% *}' CLI is not on PATH." >&2
  exit 1
fi

# Force subscription auth: an API key in the env would switch to metered
# billing, and --bare would bypass the OAuth/keychain credential entirely.
unset ANTHROPIC_API_KEY

# One ledgered call (kind ask) through claude_run.py, which runs from the data root so CLAUDE.md
# auto-loads and .repositories/ is in scope. Read-only tools only — the librarian answers, never
# modifies. The `git -C * <sub> *` forms read other branches (origin/<branch>) without a checkout.
# claude_run.py lives next to this script (the data root, LIBRARIAN_ROOT, may not hold utils/).
TOOLS="Read,Grep,Glob,Bash(git log:*),Bash(git show:*),Bash(git blame:*),Bash(git ls-tree:*),Bash(git -C * show *),Bash(git -C * log *),Bash(git -C * ls-tree *),Bash(git -C * blame *)"
cd "$ROOT_DIR"
TURN_ARGS=(); [ -n "$MAX_TURNS" ] && TURN_ARGS=(--max-turns "$MAX_TURNS")
exec python3 "$SCRIPT_DIR/claude_run.py" --kind ask --model "$MODEL" --tools "$TOOLS" \
  "${TURN_ARGS[@]}" -- "$QUESTION"
