#!/usr/bin/env bash
# Tail serve and/or miner logs.
set -euo pipefail
# shellcheck source=lib.sh
source "$(cd "$(dirname "$0")" && pwd)/lib.sh"
load_env

which="${1:-both}"
serve_log="${MINER_LOG_DIR}/serve.log"
miner_log="${MINER_LOG_DIR}/miner.log"

mkdir -p "$MINER_LOG_DIR"
touch "$serve_log" "$miner_log"

case "$which" in
  serve)  exec tail -n 80 -f "$serve_log" ;;
  miner)  exec tail -n 80 -f "$miner_log" ;;
  both|*)
    info "Following ${serve_log} + ${miner_log}  (Ctrl-C to stop)"
    exec tail -n 40 -f "$serve_log" "$miner_log"
    ;;
esac
