#!/usr/bin/env bash
set -euo pipefail

PORT="${HI_EDGE_HTTP_PORT:-8765}"
CONFIG="${HI_EDGE_CONFIG:-}"

script_dir="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
app="$(cd "$script_dir/.." && pwd)"
root="$(cd "$app/.." && pwd)"
data="$root/data"

if [[ -z "$CONFIG" ]]; then
  CONFIG="$root/config/edge-map.yaml"
fi

export HI_EDGE_ROOT="$root"
export HI_EDGE_CONFIG="$CONFIG"
export TMP="$data/tmp"
export TEMP="$data/tmp"
export PIP_CACHE_DIR="$data/cache/pip"
export npm_config_cache="$data/cache/npm"
export PYTHONPATH="$app${PYTHONPATH:+:$PYTHONPATH}"

mkdir -p "$data/logs"

python3 -m hi_edge_map --config "$CONFIG" --port "$PORT"
