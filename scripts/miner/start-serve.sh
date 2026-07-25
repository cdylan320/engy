#!/usr/bin/env bash
# Start sglang serve for Qwen3.6 FP8 (default profile: 8x RTX 5090).
set -euo pipefail
# shellcheck source=lib.sh
source "$(cd "$(dirname "$0")" && pwd)/lib.sh"
load_env
ensure_venv

step 1 "Preflight"
[[ -f "${CHECKPOINT}/config.json" ]] || die "Model missing at ${CHECKPOINT}
  Run:  ./miner/run download"

n="$(gpu_count)"
if (( n < TP_SIZE )); then
  die "Profile ${MINER_PROFILE} needs TP_SIZE=${TP_SIZE} GPUs, but nvidia-smi sees ${n}.
  Fix GPUs or change MINER_PROFILE / TP_SIZE in .env.miner"
fi
ok "GPUs: ${n} (using tp-size=${TP_SIZE})"

if serve_up; then
  warn "sglang already answering on :${SERVE_PORT} — not starting a second one"
  exit 0
fi

if pid_alive "$SERVE_PID"; then
  warn "Old serve pidfile exists but port is down — clearing"
  rm -f "$SERVE_PID"
fi

# shellcheck disable=SC1091
source "${MINER_VENV}/bin/activate"
py="$(venv_python)"
log="${MINER_LOG_DIR}/serve.log"

step 2 "Launch sglang (${MINER_PROFILE})"
info "checkpoint=${CHECKPOINT}"
info "tp=${TP_SIZE} max-running-requests=${MAX_RUNNING_REQUESTS} mem-fraction=${MEM_FRACTION_STATIC}"
info "log → ${log}"

# PYTHONPATH must include miner/ so sitecustomize.py trims hidden states.
export PYTHONPATH="${MINER_DIR}${PYTHONPATH:+:$PYTHONPATH}"

nohup "$py" -m sglang.launch_server \
  --model-path "$CHECKPOINT" \
  --served-model-name Qwen3.6 \
  --tp-size "$TP_SIZE" \
  --trust-remote-code \
  --kv-cache-dtype "$KV_CACHE_DTYPE" \
  --mem-fraction-static "$MEM_FRACTION_STATIC" \
  --chunked-prefill-size "$CHUNKED_PREFILL_SIZE" \
  --max-running-requests "$MAX_RUNNING_REQUESTS" \
  --context-length "$CONTEXT_LENGTH" \
  --enable-return-hidden-states \
  --enable-cache-report \
  --host 127.0.0.1 \
  --port "$SERVE_PORT" \
  >>"$log" 2>&1 &

echo $! >"$SERVE_PID"
ok "sglang pid $(cat "$SERVE_PID")"

wait_for_serve 900
ok "Serve is up at ${SERVE_URL}"
echo
echo "${C_BOLD}Next:${C_RESET}  ./miner/run miner    ${C_DIM}(or ./miner/run up does both)${C_RESET}"
