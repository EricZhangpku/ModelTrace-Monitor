#!/bin/sh
set -eu
cd "$(dirname "$0")"
umask 077
dest="$HOME/.modeltrace-monitor/marketplace"
mkdir -p "$dest"
cp -R .agents .codex-plugin .mcp.json bridge.py monitor.py engine.py icon.svg index.html pyproject.toml uv.lock "$dest/"
mkdir -p "$dest/vendor/data"
cp vendor/*.py vendor/LICENSE "$dest/vendor/"
cp vendor/data/unified_bank.json "$dest/vendor/data/"
codex plugin marketplace add "$dest"
codex plugin add modeltrace-monitor@modeltrace-local
