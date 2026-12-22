#!/usr/bin/env bash
# Thin wrapper: bench.sh --root SCRATCH_ROOT [--depth D] [--no-cache] [--max-asks N] [--out FILE]
# Never run against the live root; LIBRARIAN_ROOT is exported from --root by run_bench.py.
set -euo pipefail
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
exec python3 "$HERE/../bench/run_bench.py" "$@"
