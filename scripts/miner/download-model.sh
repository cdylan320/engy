#!/usr/bin/env bash
# Download the committed Qwen3.6-35B-A3B-FP8 checkpoint.
set -euo pipefail
# shellcheck source=lib.sh
source "$(cd "$(dirname "$0")" && pwd)/lib.sh"
load_env
ensure_venv

REPO_ID="${HF_REPO_ID:-Qwen/Qwen3.6-35B-A3B-FP8}"
DEST="$CHECKPOINT"

step 1 "Target checkpoint"
info "Hugging Face: ${REPO_ID}"
info "Local path:   ${DEST}"

if [[ -f "${DEST}/config.json" ]]; then
  ok "Checkpoint already present (config.json found)"
  if [[ "${FORCE_DOWNLOAD:-0}" != "1" ]]; then
    echo "  Re-run with FORCE_DOWNLOAD=1 to refresh."
    exit 0
  fi
  warn "FORCE_DOWNLOAD=1 — re-downloading"
fi

need_cmd mkdir
mkdir -p "$(dirname "$DEST")"

# shellcheck disable=SC1091
source "${MINER_VENV}/bin/activate"
py="$(venv_python)"

step 2 "Download (large — tens of GB; needs disk + network)"
export HF_HUB_ENABLE_HF_TRANSFER="${HF_HUB_ENABLE_HF_TRANSFER:-1}"
"$py" -m pip install -q "hf_transfer" 2>/dev/null || true

if "$py" -c "import huggingface_hub" >/dev/null 2>&1; then
  "$py" - <<PY
from huggingface_hub import snapshot_download
print("downloading ${REPO_ID} → ${DEST}")
snapshot_download(repo_id="${REPO_ID}", local_dir="${DEST}")
print("done")
PY
else
  die "huggingface_hub missing — run ./miner/run install"
fi

[[ -f "${DEST}/config.json" ]] || die "Download finished but ${DEST}/config.json missing"
ok "Model ready at ${DEST}"

echo
echo "${C_BOLD}Next:${C_RESET}  ./miner/run up"
