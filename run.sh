#!/usr/bin/env sh
set -eu
cd "$(dirname "$0")"
PYTHONIOENCODING=utf-8 exec python3 run_brief.py "$@"
