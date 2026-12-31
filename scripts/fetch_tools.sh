#!/bin/bash
# Fetch conversion tools for Linux (FFmpeg, FFprobe, Pandoc)
set -euo pipefail

SCRIPT_DIR="$(cd -P "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "$SCRIPT_DIR/.." && pwd)"

exec python3 "$SCRIPT_DIR/fetch_tools.py" --platform linux --dest "$REPO_ROOT/tools" "$@"
