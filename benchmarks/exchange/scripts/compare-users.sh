#!/usr/bin/env bash
set -euo pipefail
benchmark=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd -P)
exec python3 "$benchmark/analysis/run_matrix.py" "$@"
