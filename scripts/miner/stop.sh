#!/usr/bin/env bash
# Stop miner client and/or sglang serve.
set -euo pipefail
# shellcheck source=lib.sh
source "$(cd "$(dirname "$0")" && pwd)/lib.sh"
load_env

what="${1:-all}"

stop_pidfile() {
  local name="$1" file="$2"
  if pid_alive "$file"; then
    local p
    p="$(cat "$file")"
    info "Stopping ${name} (pid ${p})…"
    kill "$p" 2>/dev/null || true
    for _ in $(seq 1 30); do
      kill -0 "$p" 2>/dev/null || break
      sleep 1
    done
    if kill -0 "$p" 2>/dev/null; then
      warn "Force kill ${name}"
      kill -9 "$p" 2>/dev/null || true
    fi
    rm -f "$file"
    ok "${name} stopped"
  else
    info "${name} not running"
    rm -f "$file"
  fi
}

case "$what" in
  miner) stop_pidfile "miner" "$MINER_PID" ;;
  serve) stop_pidfile "serve" "$SERVE_PID" ;;
  all)
    stop_pidfile "miner" "$MINER_PID"
    stop_pidfile "serve" "$SERVE_PID"
    ;;
  *)
    die "Usage: ./miner/run down [all|miner|serve]"
    ;;
esac
