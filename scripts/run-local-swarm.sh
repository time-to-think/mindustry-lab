#!/usr/bin/env bash
set -Eeuo pipefail
source "$(CDPATH= cd -- "$(dirname "${BASH_SOURCE[0]}")" && pwd -P)/lib/common.sh"
export LLM_BASE_URL="${LLM_BASE_URL:-http://127.0.0.1:11435/v1}"
export LLM_MODEL="${LLM_MODEL:-qwen3:14b}"
export LLM_REASONING_EFFORT="${LLM_REASONING_EFFORT:-none}"
export LLM_MAX_TOKENS="${SWARM_MAX_OUTPUT_TOKENS:-2400}"
export RUN_DIR="${RUN_DIR:-$REPO_ROOT/runs}"
python_bin="$(find_python)"
cd "$REPO_ROOT"
exec "$python_bin" -m mindustry_agent.swarm.runner --structured-output "$@"
