#!/usr/bin/env bash
# Show GPU / serve / miner health at a glance.
set -euo pipefail
# shellcheck source=lib.sh
source "$(cd "$(dirname "$0")" && pwd)/lib.sh"

if [[ -f "$ENV_FILE" ]]; then
  load_env
else
  warn "No .env.miner yet — showing host-only status"
  MINER_PROFILE="?"; SERVE_PORT=8000; TP_SIZE="?"; MAX_INFLIGHT="?"
  CHECKPOINT="?"; MINER_LOG_DIR="/var/log/engy-miner"
  SERVE_PID="${PID_DIR}/serve.pid"; MINER_PID="${PID_DIR}/miner.pid"
fi

echo
echo "${C_BOLD}engy miner status${C_RESET}"
echo "────────────────────────────────────────"
echo "  profile     ${MINER_PROFILE}"
echo "  checkpoint  ${CHECKPOINT}"
echo "  serve port  ${SERVE_PORT}"
echo "  tp / dp / inflight ${TP_SIZE:-?} / ${DP_SIZE:-1} / ${MAX_INFLIGHT:-?}"
echo

echo "${C_BOLD}GPUs${C_RESET}"
if command -v nvidia-smi >/dev/null 2>&1; then
  nvidia-smi --query-gpu=index,name,utilization.gpu,memory.used,memory.total --format=csv,noheader || true
else
  warn "nvidia-smi not available"
fi
echo

echo "${C_BOLD}Processes${C_RESET}"
if pid_alive "$SERVE_PID"; then
  ok "serve  running  pid=$(cat "$SERVE_PID")"
else
  err "serve  not running"
fi
if pid_alive "$MINER_PID"; then
  ok "miner  running  pid=$(cat "$MINER_PID")"
else
  err "miner  not running"
fi
echo

echo "${C_BOLD}sglang HTTP${C_RESET}"
if serve_up; then
  ok "http://127.0.0.1:${SERVE_PORT}/get_model_info → OK"
else
  err "serve not answering on :${SERVE_PORT}"
fi

# Only the OpenAI chat route runs these; the miner drives /generate and parses
# tool calls itself, so a serve without them still answers buyers correctly.
if pid_alive "$SERVE_PID"; then
  serve_cmdline="$(tr '\0' ' ' <"/proc/$(cat "$SERVE_PID")/cmdline" 2>/dev/null || true)"
  if [[ "$serve_cmdline" == *--tool-call-parser* && "$serve_cmdline" == *--reasoning-parser* ]]; then
    ok "tool-call + reasoning parsers enabled"
  else
    info "serve predates the tool-call/reasoning parser flags — applied on next restart"
    info "  no rush: the buyer path is /generate, which never ran those parsers"
  fi
fi
echo

if [[ -f "${MINER_LOG_DIR}/miner.log" ]]; then
  echo "${C_BOLD}Recent miner log${C_RESET}"
  tail -n 12 "${MINER_LOG_DIR}/miner.log" || true
fi
echo
echo "  Logs:     ./miner/run logs"
echo "  Provider: https://provider.engy.ai"
