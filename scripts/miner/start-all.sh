#!/usr/bin/env bash
# Start serve (if needed) then miner — one command after install + download + key.
set -euo pipefail
# shellcheck source=lib.sh
source "$(cd "$(dirname "$0")" && pwd)/lib.sh"
load_env
require_miner_key

step 0 "Bring miner stack up (${MINER_PROFILE})"
"${ENG_ROOT}/scripts/miner/start-serve.sh"
# Warm JIT/CUDA-graph shapes before HELLO — cold first probes get cancelled (HTTP 499).
"${ENG_ROOT}/scripts/miner/warmup-serve.sh"
"${ENG_ROOT}/scripts/miner/start-miner.sh"
ok "All up"
"${ENG_ROOT}/scripts/miner/status.sh"
