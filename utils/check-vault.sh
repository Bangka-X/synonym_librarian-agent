#!/usr/bin/env bash
#
# check-vault.sh — verify .knowledge/ is a clean Obsidian vault.
#
# Fails (exit 1) if two notes share a basename, or any [[wikilink]] (outside code)
# has no target note. Names that differ only by case are reported as warnings: they
# are distinct files but ambiguous in Obsidian's case-insensitive link resolution.
# digest.sh runs this at the end of every sync.
#
# Usage: bash utils/check-vault.sh

UTILS_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
export LIBRARIAN_ROOT="${LIBRARIAN_ROOT:-$(cd "$UTILS_DIR/.." && pwd)}"
exec python3 "$UTILS_DIR/vault.py" check
