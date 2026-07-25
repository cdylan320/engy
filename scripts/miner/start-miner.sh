#!/usr/bin/env bash
# Start engy_miner.py (websocket client → gateway).
set -euo pipefail
# shellcheck source=lib.sh
source "$(cd "$(dirname "$0")" && pwd)/lib.sh"
load_env
ensure_venv
require_miner_key

step 1 "Preflight"
serve_up || die "sglang is not up on :${SERVE_PORT}
  Run:  ./miner/run serve
  Or:  ./miner/run up"

[[ -f "${CHECKPOINT}/config.json" ]] || die "Checkpoint missing: ${CHECKPOINT}"

if pid_alive "$MINER_PID"; then
  warn "Miner already running (pid $(cat "$MINER_PID"))"
  exit 0
fi

# shellcheck disable=SC1091
source "${MINER_VENV}/bin/activate"
py="$(venv_python)"
log="${MINER_LOG_DIR}/miner.log"

step 2 "Connect to gateway"
info "GW=${GW}"
info "MODEL=${MODEL}  MAX_INFLIGHT=${MAX_INFLIGHT}"
info "checkpoint=${CHECKPOINT}"
info "log → ${log}"

export GW MINER_KEY MODEL
export MAX_INFLIGHT
export CHECKPOINT
# Optional worker name
[[ -n "${ENGY_WORKER_NAME:-}" ]] && export ENGY_WORKER_NAME

extra=()
if [[ -n "${ENGY_WORKER_NAME:-}" ]]; then
  extra+=(--worker-name "$ENGY_WORKER_NAME")
fi

nohup env \
  GW="$GW" \
  MINER_KEY="$MINER_KEY" \
  MODEL="$MODEL" \
  MAX_INFLIGHT="$MAX_INFLIGHT" \
  "$py" "${MINER_DIR}/engy_miner.py" \
    --checkpoint "$CHECKPOINT" \
    --serve-url "$SERVE_URL" \
    "${extra[@]}" \
  >>"$log" 2>&1 &

echo $! >"$MINER_PID"
ok "miner pid $(cat "$MINER_PID")"

sleep 2
if ! pid_alive "$MINER_PID"; then
  err "Miner exited immediately — last log lines:"
  tail -n 40 "$log" || true
  rm -f "$MINER_PID"
  exit 1
fi

ok "Miner is running"
info "Watch logs:  ./miner/run logs"
info "Look for:    ADMITTED  (means the gateway accepted you)"
echo
echo "  Dashboard: https://provider.engy.ai"
echo "  Providers: https://engy.ai/providers"
