#!/usr/bin/env bash
# Shared helpers for miner scripts. Sourced by other scripts — do not run alone.
set -euo pipefail

ENG_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
MINER_DIR="${ENG_ROOT}/miner"
ENV_FILE="${ENG_ROOT}/.env.miner"
PID_DIR="${ENG_ROOT}/.miner-run"
SERVE_PID="${PID_DIR}/serve.pid"
MINER_PID="${PID_DIR}/miner.pid"

# ── colors ──────────────────────────────────────────────────────────
if [[ -t 1 ]]; then
  C_RESET=$'\033[0m'; C_BOLD=$'\033[1m'; C_DIM=$'\033[2m'
  C_GREEN=$'\033[32m'; C_YELLOW=$'\033[33m'; C_RED=$'\033[31m'
  C_CYAN=$'\033[36m'; C_BLUE=$'\033[34m'
else
  C_RESET=; C_BOLD=; C_DIM=; C_GREEN=; C_YELLOW=; C_RED=; C_CYAN=; C_BLUE=
fi

ok()   { echo "${C_GREEN}✓${C_RESET} $*"; }
warn() { echo "${C_YELLOW}!${C_RESET} $*"; }
err()  { echo "${C_RED}✗${C_RESET} $*" >&2; }
info() { echo "${C_CYAN}→${C_RESET} $*"; }
step() { echo; echo "${C_BOLD}${C_BLUE}[$1]${C_RESET} ${C_BOLD}$2${C_RESET}"; }

die() { err "$*"; exit 1; }

need_cmd() {
  command -v "$1" >/dev/null 2>&1 || die "Missing command: $1 — install it and retry"
}

load_env() {
  if [[ ! -f "$ENV_FILE" ]]; then
    die "No .env.miner yet.
  Run:  cp .env.miner.example .env.miner
  Then: edit .env.miner and set MINER_KEY (from https://provider.engy.ai)"
  fi
  # shellcheck disable=SC1090
  set -a; source "$ENV_FILE"; set +a

  MINER_KEY="${MINER_KEY:-}"
  MINER_PROFILE="${MINER_PROFILE:-8x5090}"
  CHECKPOINT="${CHECKPOINT:-/data/models/Qwen/Qwen3.6-35B-A3B-FP8}"
  SERVE_PORT="${SERVE_PORT:-8000}"
  MINER_VENV="${MINER_VENV:-$HOME/.engy-miner/venv}"
  # Expand $HOME if the .env left it literal
  MINER_VENV="${MINER_VENV/\$HOME/$HOME}"
  MINER_LOG_DIR="${MINER_LOG_DIR:-$HOME/.engy-miner/logs}"
  MINER_LOG_DIR="${MINER_LOG_DIR/\$HOME/$HOME}"
  CHECKPOINT="${CHECKPOINT/\$HOME/$HOME}"
  GW="${GW:-wss://api.engy.ai/gw}"
  MODEL="${MODEL:-qwen3.6-35b-a3b}"
  SERVE_URL="${SERVE_URL:-http://127.0.0.1:${SERVE_PORT}}"

  apply_profile
  mkdir -p "$PID_DIR" "$MINER_LOG_DIR"
}

# Map friendly profiles → sglang / miner knobs (overridable via env).
# Qwen3.6-35B-A3B-FP8 MoE d_ff=512 needs TP≤4 (FP8 block_n=128). On 8-GPU
# boxes use TP=4 + DP=2 so all cards stay busy; MAX_INFLIGHT = per-replica
# max-running-requests × DP_SIZE, never below the gateway minimum of 8.
apply_profile() {
  case "$MINER_PROFILE" in
    8x5090)
      : "${TP_SIZE:=4}"
      : "${DP_SIZE:=2}"
      : "${MAX_RUNNING_REQUESTS:=16}"
      : "${MEM_FRACTION_STATIC:=0.85}"
      : "${MAX_INFLIGHT:=32}"
      ;;
    8x4090)
      : "${TP_SIZE:=4}"
      : "${DP_SIZE:=2}"
      : "${MAX_RUNNING_REQUESTS:=12}"
      : "${MEM_FRACTION_STATIC:=0.83}"
      : "${MAX_INFLIGHT:=24}"
      ;;
    4x5090)
      : "${TP_SIZE:=4}"
      : "${DP_SIZE:=1}"
      : "${MAX_RUNNING_REQUESTS:=12}"
      : "${MEM_FRACTION_STATIC:=0.85}"
      : "${MAX_INFLIGHT:=12}"
      ;;
    4x4090)
      : "${TP_SIZE:=4}"
      : "${DP_SIZE:=1}"
      : "${MAX_RUNNING_REQUESTS:=8}"
      : "${MEM_FRACTION_STATIC:=0.83}"
      : "${MAX_INFLIGHT:=8}"
      ;;
    2x5090|2x4090)
      : "${TP_SIZE:=2}"
      : "${DP_SIZE:=1}"
      # 8 is the floor the gateway admits, so the serve has to actually run 8.
      : "${MAX_RUNNING_REQUESTS:=8}"
      : "${MEM_FRACTION_STATIC:=0.85}"
      : "${MAX_INFLIGHT:=8}"
      ;;
    h200|h100)
      : "${TP_SIZE:=1}"
      : "${DP_SIZE:=1}"
      : "${MAX_RUNNING_REQUESTS:=16}"
      : "${MEM_FRACTION_STATIC:=0.90}"
      : "${MAX_INFLIGHT:=16}"
      ;;
    custom)
      : "${TP_SIZE:=${TP_SIZE:?Set TP_SIZE for custom profile}}"
      : "${DP_SIZE:=${DP_SIZE:-1}}"
      : "${MAX_RUNNING_REQUESTS:=${MAX_RUNNING_REQUESTS:?Set MAX_RUNNING_REQUESTS}}"
      : "${MEM_FRACTION_STATIC:=0.85}"
      : "${MAX_INFLIGHT:=${MAX_INFLIGHT:-$((MAX_RUNNING_REQUESTS * DP_SIZE))}}"
      ;;
    *)
      die "Unknown MINER_PROFILE='$MINER_PROFILE'. Use: 8x5090 8x4090 4x5090 4x4090 2x5090 h200 custom"
      ;;
  esac
  : "${DP_SIZE:=1}"
  : "${CONTEXT_LENGTH:=262144}"
  : "${CHUNKED_PREFILL_SIZE:=8192}"
  : "${KV_CACHE_DTYPE:=fp8_e4m3}"
  # Qwen3.6 emits tool calls as nested XML inside a <think> block; without a
  # parser sglang returns that markup as content with tool_calls: null, and
  # every agentic request fails. Required by docs/MINER.md.
  : "${TOOL_CALL_PARSER:=qwen3_coder}"
  : "${REASONING_PARSER:=qwen3}"

  clamp_max_inflight
}

# The gateway does not admit a declaration below MIN_INFLIGHT.
MIN_INFLIGHT=8

clamp_max_inflight() {
  if (( MAX_INFLIGHT < MIN_INFLIGHT )); then
    warn "MAX_INFLIGHT=${MAX_INFLIGHT} is below the gateway minimum of ${MIN_INFLIGHT} — raising it"
    warn "  serve concurrency is max-running-requests × dp-size = ${MAX_RUNNING_REQUESTS} × ${DP_SIZE}; raise MAX_RUNNING_REQUESTS to match"
    MAX_INFLIGHT="$MIN_INFLIGHT"
  fi
}

require_miner_key() {
  [[ -n "${MINER_KEY}" ]] || die "MINER_KEY is empty in .env.miner
  Get one at https://provider.engy.ai → Gateway key, then paste it into .env.miner"
}

venv_python() {
  echo "${MINER_VENV}/bin/python"
}

ensure_venv() {
  [[ -x "$(venv_python)" ]] || die "Python venv missing at ${MINER_VENV}
  Run:  ./miner/run install"
}

gpu_count() {
  if command -v nvidia-smi >/dev/null 2>&1; then
    nvidia-smi -L 2>/dev/null | wc -l | tr -d ' '
  else
    echo 0
  fi
}

serve_up() {
  # Prefer curl when present; fall back to venv python (some images ship without curl).
  if command -v curl >/dev/null 2>&1; then
    curl -sf "http://127.0.0.1:${SERVE_PORT}/get_model_info" >/dev/null 2>&1
    return $?
  fi
  local py
  py="$(venv_python 2>/dev/null || true)"
  [[ -x "$py" ]] || py=python3
  "$py" - <<PY >/dev/null 2>&1
import urllib.request
urllib.request.urlopen("http://127.0.0.1:${SERVE_PORT}/get_model_info", timeout=2).read()
PY
}

pid_alive() {
  local f="$1"
  [[ -f "$f" ]] || return 1
  local p
  p="$(cat "$f" 2>/dev/null || true)"
  [[ -n "$p" ]] && kill -0 "$p" 2>/dev/null
}

wait_for_serve() {
  local timeout="${1:-600}"
  local i=0
  info "Waiting for sglang on :${SERVE_PORT} (up to ${timeout}s)…"
  while (( i < timeout )); do
    if serve_up; then
      ok "sglang is ready"
      return 0
    fi
    sleep 2
    i=$((i + 2))
    if (( i % 30 == 0 )); then
      info "still loading model… (${i}s)"
    fi
  done
  die "sglang did not become ready in ${timeout}s — check ${MINER_LOG_DIR}/serve.log"
}
