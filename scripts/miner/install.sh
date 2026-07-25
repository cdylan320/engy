#!/usr/bin/env bash
# Install miner dependencies into MINER_VENV (sglang + TOPLOC stack).
set -euo pipefail
# shellcheck source=lib.sh
source "$(cd "$(dirname "$0")" && pwd)/lib.sh"

step 1 "Check host basics"
need_cmd python3
need_cmd pip3 || need_cmd python3
if ! command -v nvidia-smi >/dev/null 2>&1; then
  warn "nvidia-smi not found — GPU drivers may be missing"
else
  n="$(gpu_count)"
  ok "Found ${n} GPU(s)"
  nvidia-smi --query-gpu=index,name,memory.total --format=csv,noheader || true
fi

# Prefer creating .env.miner early so later steps work.
if [[ ! -f "$ENV_FILE" ]]; then
  step 2 "Create .env.miner from example"
  cp "${ENG_ROOT}/.env.miner.example" "$ENV_FILE"
  warn "Created ${ENV_FILE} — you must set MINER_KEY before starting the miner"
else
  step 2 "Using existing .env.miner"
  ok "$ENV_FILE"
fi

load_env

step 3 "Create Python venv at ${MINER_VENV}"
mkdir -p "$(dirname "$MINER_VENV")"
if [[ ! -x "$(venv_python)" ]]; then
  python3 -m venv "$MINER_VENV"
  ok "venv created"
else
  ok "venv already exists"
fi

# shellcheck disable=SC1091
source "${MINER_VENV}/bin/activate"
py="$(venv_python)"

step 4 "Upgrade pip / wheel"
"$py" -m pip install -U pip wheel setuptools

step 5 "Install sglang (model server)"
# Pin a modern sglang; sitecustomize was verified against 0.5.12.post1-class trees.
"$py" -m pip install "sglang[all]>=0.4.6"

step 6 "Install miner client deps"
"$py" -m pip install toploc transformers torch numpy requests websockets "huggingface_hub[cli]"

step 7 "Smoke-check imports"
"$py" -c "import sglang, torch, transformers, toploc, websockets; print('imports ok')"
ok "Install complete"

echo
echo "${C_BOLD}Next:${C_RESET}"
echo "  1. Edit .env.miner → set MINER_KEY (https://provider.engy.ai)"
echo "  2. ./miner/run download"
echo "  3. ./miner/run up"
