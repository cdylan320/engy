#!/usr/bin/env bash
# Compile FlashInfer / CUDA-graph shapes before the miner admits probe traffic.
# Cold JIT on the first probe wave causes HTTP 499 (client closed) / 0% success.
set -euo pipefail
# shellcheck source=lib.sh
source "$(cd "$(dirname "$0")" && pwd)/lib.sh"
load_env
ensure_venv

if ! serve_up; then
  die "Serve is not up on :${SERVE_PORT} — run ./miner/run serve first"
fi

py="$(venv_python)"
step 1 "Warm serve kernels (JIT + decode graphs)"
info "This can take a few minutes the first time after a CUDA/FlashInfer change"

"$py" - <<PY
import json, time, urllib.request, concurrent.futures
URL = "${SERVE_URL}/generate"

def gen(text, max_new=32):
    payload = {
        "text": text,
        "sampling_params": {"max_new_tokens": max_new, "temperature": 0},
        "return_hidden_states": True,
    }
    data = json.dumps(payload).encode()
    req = urllib.request.Request(URL, data=data, headers={"Content-Type": "application/json"})
    t0 = time.time()
    with urllib.request.urlopen(req, timeout=600) as r:
        r.read()
    return time.time() - t0

# Sequential length ladder — covers chunked-prefill / FlashInfer specializations.
for ntok in (64, 512, 2048, 8192, 13000):
    text = ("warm token text " * ((ntok // 3) + 1))[: ntok * 6]
    dt = gen(f"warm-len-{ntok} " + text, max_new=16)
    print(f"  len~{ntok}: {dt:.1f}s", flush=True)

# Concurrent batches matching cuda-graph-max-bs-decode tiers.
for bs in (1, 2, 4, 8):
    prompt = "Warm concurrent decode. " * 24
    def one(i, bs=bs, prompt=prompt):
        return gen(f"warm-bs{bs}-{i} " + prompt, max_new=48)
    t0 = time.time()
    with concurrent.futures.ThreadPoolExecutor(bs) as ex:
        list(ex.map(one, range(bs)))
    print(f"  concurrent bs={bs}: {time.time()-t0:.1f}s", flush=True)

# Probe-shaped: 8× ~13k prompt (matches capacity-probe traffic).
base = ("The quick brown fox jumps over the lazy dog. " * 400)
prompt = base + "\nSummarize in one sentence."
def probe_one(i):
    return gen(f"warm-probe-{i} " + prompt, max_new=64)
t0 = time.time()
with concurrent.futures.ThreadPoolExecutor(8) as ex:
    rows = list(ex.map(probe_one, range(8)))
print(f"  probe-shaped 8x: wall={time.time()-t0:.1f}s max={max(rows):.1f}s", flush=True)
print("warmup done", flush=True)
PY

ok "Serve warmup complete"
