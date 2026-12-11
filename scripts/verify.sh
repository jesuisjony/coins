#!/usr/bin/env bash
set -euo pipefail
cd "$(git rev-parse --show-toplevel)"

python3 -m venv .venv
.venv/bin/pip install -q requests pandas pyarrow websocket-client

.venv/bin/python -m unittest discover -s listings/tests -t .

out=$(.venv/bin/python research/scripts/15_check_dataset.py) || { printf '%s\n' "$out"; exit 1; }
printf '%s\n' "$out"
grep -qx 'all dataset checks passed' <<<"$out"
