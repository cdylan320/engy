#!/usr/bin/env bash
# Local 8-concurrent capacity check against sglang /generate.
# Mirrors what the gateway probes: N in-flight requests with hidden states
# (TOPLOC). Does not talk to the gateway — only your local serve.
#
# Usage:
#   ./miner/run concurrent              # short prompts, 8-wide
#   ./miner/run concurrent --probe      # ~13k-token prompts (closer to real probes)
#   ./miner/run concurrent --n 8 --max-new 64 --timeout 180
set -euo pipefail
# shellcheck source=lib.sh
source "$(cd "$(dirname "$0")" && pwd)/lib.sh"
load_env
ensure_venv

N="${CONCURRENT_N:-8}"
MAX_NEW="${CONCURRENT_MAX_NEW:-64}"
TIMEOUT_S="${CONCURRENT_TIMEOUT_S:-180}"
MODE="short"   # short | probe
PASS_WALL_S="${CONCURRENT_PASS_WALL_S:-}"  # optional hard wall limit

while [[ $# -gt 0 ]]; do
  case "$1" in
    --probe|-p) MODE=probe; shift ;;
    --short) MODE=short; shift ;;
    --n) N="$2"; shift 2 ;;
    --max-new) MAX_NEW="$2"; shift 2 ;;
    --timeout) TIMEOUT_S="$2"; shift 2 ;;
    --pass-wall) PASS_WALL_S="$2"; shift 2 ;;
    -h|--help)
      cat <<EOF
Check that local serve can handle N concurrent /generate requests.

  ./miner/run concurrent              short prompts (default)
  ./miner/run concurrent --probe      long ~13k-token prompts
  ./miner/run concurrent --n 8 --max-new 64 --timeout 180

Pass = all N return HTTP 200 within --timeout (default ${TIMEOUT_S}s each).
Optional --pass-wall SECONDS fails if the whole batch wall time exceeds that.
EOF
      exit 0
      ;;
    *) die "Unknown arg: $1 (try --help)" ;;
  esac
done

if ! serve_up; then
  die "Serve is not answering on :${SERVE_PORT}
  Start it first:  ./miner/run serve   (or ./miner/run up)"
fi

py="$(venv_python)"
step 1 "8-concurrent local bench"
info "url=${SERVE_URL}/generate  n=${N}  mode=${MODE}  max_new=${MAX_NEW}  timeout=${TIMEOUT_S}s"
info "Declared capacity: MAX_INFLIGHT=${MAX_INFLIGHT}  max-running=${MAX_RUNNING_REQUESTS}×dp=${DP_SIZE}"

export _BENCH_URL="${SERVE_URL}/generate"
export _BENCH_N="$N"
export _BENCH_MAX_NEW="$MAX_NEW"
export _BENCH_TIMEOUT="$TIMEOUT_S"
export _BENCH_MODE="$MODE"
export _BENCH_PASS_WALL="${PASS_WALL_S:-}"

"$py" - <<'PY'
import json, os, sys, time, urllib.error, urllib.request, concurrent.futures

URL = os.environ["_BENCH_URL"]
N = int(os.environ["_BENCH_N"])
MAX_NEW = int(os.environ["_BENCH_MAX_NEW"])
TIMEOUT = float(os.environ["_BENCH_TIMEOUT"])
MODE = os.environ["_BENCH_MODE"]
PASS_WALL = os.environ.get("_BENCH_PASS_WALL") or ""
PASS_WALL_S = float(PASS_WALL) if PASS_WALL.strip() else None

if MODE == "probe":
    # ~13k tokens-ish — matches capacity-probe shaped traffic seen in serve logs
    base = ("The quick brown fox jumps over the lazy dog. " * 400)
    prompt = base + "\nSummarize the above in one sentence."
else:
    prompt = ("Write a short technical paragraph about GPU inference. " * 8)

def one(i: int):
    payload = {
        "text": f"[concurrent-{MODE}-{i}] " + prompt,
        "sampling_params": {"max_new_tokens": MAX_NEW, "temperature": 0},
        "return_hidden_states": True,  # TOPLOC path — same as real miner traffic
    }
    data = json.dumps(payload).encode()
    req = urllib.request.Request(URL, data=data, headers={"Content-Type": "application/json"})
    t0 = time.time()
    try:
        with urllib.request.urlopen(req, timeout=TIMEOUT) as r:
            body = r.read()
            code = r.status
        return {
            "i": i,
            "ok": code == 200,
            "code": code,
            "s": round(time.time() - t0, 3),
            "bytes": len(body),
            "err": None,
        }
    except Exception as e:
        return {
            "i": i,
            "ok": False,
            "code": None,
            "s": round(time.time() - t0, 3),
            "bytes": 0,
            "err": f"{type(e).__name__}: {e}",
        }

print(f"firing {N} concurrent requests (mode={MODE})…", flush=True)
t0 = time.time()
with concurrent.futures.ThreadPoolExecutor(max_workers=N) as ex:
    rows = list(ex.map(one, range(N)))
wall = time.time() - t0

ok_n = sum(1 for r in rows if r["ok"])
lat = sorted(r["s"] for r in rows)
print()
print(f"results ({ok_n}/{N} ok)")
print(f"  per-req seconds: {lat}")
print(f"  wall: {wall:.2f}s   min={lat[0]:.2f}s  p50={lat[len(lat)//2]:.2f}s  max={lat[-1]:.2f}s")
for r in sorted(rows, key=lambda x: x["i"]):
    if not r["ok"]:
        print(f"  FAIL [{r['i']}] t={r['s']}s code={r['code']} err={r['err']}")

passed = ok_n == N
if PASS_WALL_S is not None and wall > PASS_WALL_S:
    print(f"  FAIL wall {wall:.2f}s > pass-wall {PASS_WALL_S:.2f}s")
    passed = False

print()
if passed:
    print(f"PASS — serve handled {N} concurrent /generate with hidden-states")
    print("This is the local check crabby's '8 concurrent' gate cares about.")
    sys.exit(0)
else:
    print(f"FAIL — only {ok_n}/{N} succeeded (or wall limit exceeded)")
    print("Fix serve latency/stability before re-onboarding.")
    sys.exit(1)
PY
