# Validator–Miner Workflow Explained (engy SN53)

**Package:** `engy-sn53` **v0.4.4** · **Subnet:** Bittensor netuid **53**

This document explains how **miners** serve verified inference and how the
**light validator** in this repo puts master-signed epoch weights on chain.
Every critical step cites a **file path + line range** and includes the **real
code** from that range.

> **Role split (important):**  
> - **Miner** (`miner/`) — GPU + sglang + TOPLOC proof; dials the gateway.  
> - **Master / audit validator** (`engyval`, *not in this repo*) — samples,
>   recomputes TOPLOC, scores epochs, signs the weight vector.  
> - **Light validator** (`validator/`) — verifies that signature and calls
>   `set_weights` on chain. **It does not score miners.**

---

## 1. Big picture

```text
 Buyers (OpenAI / Anthropic SDKs)
              │
              ▼
     Gateway  api.engy.ai
     auth · billing · routing · proof tee
              │
     ┌────────┴────────┐
     │ websocket SERVE │
     ▼                 │
  Miner (GPU)          │  proofs tee'd out-of-band
  sglang + TOPLOC      │
     │                 ▼
     │         Master validator / provider
     │         sample · TOPLOC · score · sign
     │                 │
     │                 │  GET /api/subnet/v1/epoch/latest
     │                 ▼
     │         Light validator (this repo)
     │         verify signature · set_weights
     │                 │
     └─────────────────┼─────────────────────► Bittensor netuid 53
                       │                         (Yuma → emissions)
```

**Serving and trust are decoupled.** Buyer traffic never waits on scoring. The
light validator never sees prompts or completions.

---

## 2. End-to-end numbered workflow

### A. Inference path (miner ↔ gateway)

| Step | What happens |
|------|----------------|
| 1 | Operator starts **sglang** with `--enable-return-hidden-states` and `PYTHONPATH` including `miner/` so `sitecustomize.py` trims hidden states. |
| 2 | Miner dials `wss://api.engy.ai/gw` (N legs), sends **HELLO** with `miner_key`, `model`, `model_root`, capacity. |
| 3 | Gateway **ADMIT**s (or DENY). New miners get **probe traffic** before paid traffic. |
| 4 | Gateway sends **SERVE** `{corr_id, request[, stream]}`. |
| 5 | Miner tokenizes chat, calls sglang `/generate` with `return_hidden_states`. |
| 6 | Miner builds TOPLOC commitment; streams **CHUNK**s (optional); sends terminal **RESPONSE** with `commitment` + OpenAI-shaped `output`. |
| 7 | Gateway may **CANCEL**; miner aborts sglang and stays silent on the wire. |

### B. Trust / weights path (master + light validator)

| Step | What happens |
|------|----------------|
| 8 | Master samples requests, recomputes TOPLOC vs canonical checkpoint → `pass` / `cheat` / `unproven`. |
| 9 | Per epoch, provider scores `(miner, model)` from **billed** 2xx traffic × `score_rate`, gated by accept / TTFT / TPOT / cheat. |
| 10 | Provider publishes master-signed payload at `https://provider.engy.ai`. |
| 11 | Light validator polls every `POLL_S` (default 300s), verifies signature/digest, maps hotkeys→uids, calls `set_weights`. |
| 12 | Same vector is **resubmitted every ~120 blocks** so `last_update` stays inside `activity_cutoff` (~5000 blocks). |
| 13 | Yuma consensus turns weights into emissions. |

---

## 3. Light validator tick (diagram)

```text
 main()  ──poll every POLL_S──►  tick()
                                    │
                                    ▼
                              _run_tick()
                                    │
                    ┌───────────────┼───────────────┐
                    ▼               ▼               ▼
              read_state    _resolve_weights   (fetch+verify
                    │         or cached)         or fail)
                    │               │
                    │               ▼
                    │         pregate_skip? ──yes──► skipped:too-soon
                    │               │ no
                    │               ▼
                    │         open_chain (metagraph + block)
                    │               │
                    │               ▼
                    │         should_submit? ──no──► skipped:too-soon
                    │               │ yes
                    │               ▼
                    │         resolve_uids / standby fallback
                    │               │
                    │               ▼
                    │         set_weights ──fail──► submit-failed
                    │               │ ok
                    │               ▼
                    │         write_state (atomic)
                    │               │
                    └───────────────┴── finally: write heartbeat.json
                                    │
                                    ▼
                         emit_provider_heartbeat()
```

---

## 4. Validator code — walkthrough with real code

Package entrypoints (`pyproject.toml`):

```42:44:pyproject.toml
[project.scripts]
engy-sn53-validator = "validator.validator:main"
engy-sn53-health = "validator.validator:healthcheck"
```

Docker starts the same CLI after checking wallet env:

```21:28:docker/entrypoint-validator.sh
: "${ENGY_SN53_WALLET:?ENGY_SN53_WALLET is required (your bittensor wallet name)}"
: "${ENGY_SN53_WALLET_HOTKEY:?ENGY_SN53_WALLET_HOTKEY is required (your hotkey name)}"

log "api=${ENGY_SN53_API:-https://provider.engy.ai (default)} netuid=${ENGY_SN53_NETUID:-53} network=${ENGY_SN53_NETWORK:-finney}"
log "wallet=${ENGY_SN53_WALLET}/${ENGY_SN53_WALLET_HOTKEY}"
log "starting poll loop..."

exec engy-sn53-validator "$@"
```

---

### 4.1 Config & protocol constants — `validator/validator.py:46–75`

Wallet names are **required** (no silent default). API URL and master hotkey are
protocol constants with defaults; override them **as a pair** for staging.

```46:75:validator/validator.py
DEFAULT_API = "https://provider.engy.ai"
DEFAULT_MASTER_HOTKEY = "5DXSBCCKH5ENuyHFNaAvtaMfbhEEWpjSJB4rzc4mJfsc1uvJ"


def load_config() -> dict:
    env = os.environ
    # The wallet is the one thing that is genuinely this operator's. Defaulting
    # it to bittensor's "default" naming would let a misconfigured validator
    # sign with whatever wallet happens to carry that name — a different key
    # than intended, discovered only from on-chain behaviour.
    for req in ("ENGY_SN53_WALLET", "ENGY_SN53_WALLET_HOTKEY"):
        if not env.get(req):
            sys.exit(f"{req} is required (your bittensor wallet/hotkey name)")
    state_file = env.get("ENGY_SN53_STATE_FILE",
                         os.path.expanduser("~/.engy-sn53/state.json"))
    return {
        "api": env.get("ENGY_SN53_API") or DEFAULT_API,
        "master_hotkey": env.get("ENGY_SN53_MASTER_HOTKEY") or DEFAULT_MASTER_HOTKEY,
        "netuid": int(env.get("ENGY_SN53_NETUID", "53")),
        "network": env.get("ENGY_SN53_NETWORK", "finney"),
        "wallet": env["ENGY_SN53_WALLET"],
        "wallet_hotkey": env["ENGY_SN53_WALLET_HOTKEY"],
        "poll_s": int(env.get("ENGY_SN53_POLL_S", "300")),
        "resubmit_blocks": int(env.get("ENGY_SN53_RESUBMIT_BLOCKS",
                                       str(RESUBMIT_BLOCKS))),
        "state_file": state_file,
        "heartbeat_file": env.get(
            "ENGY_SN53_HEARTBEAT_FILE",
            os.path.join(os.path.dirname(state_file) or ".", "heartbeat.json")),
    }
```

---

### 4.2 Main loop — `validator/validator.py:375–401`

Infinite poll: `tick` → provider heartbeat → `sleep(poll_s)`.

```375:401:validator/validator.py
def main() -> None:
    cfg = load_config()
    print(f"[engy-sn53-validator] api={cfg['api']} netuid={cfg['netuid']} "
          f"master={cfg['master_hotkey']}", flush=True)
    print(f"[health] heartbeat={cfg['heartbeat_file']} "
          f"stall_limit={stall_limit(cfg['poll_s'])}s", flush=True)
    _start_watchdog(cfg)
    version = _version()
    # The signing key is this validator's own wallet hotkey — loaded once, and
    # optional: a wallet that cannot be opened disables only the provider
    # heartbeat, never the submit loop.
    try:
        hb_keypair = _heartbeat.load_hotkey_keypair(cfg["wallet"], cfg["wallet_hotkey"])
    except Exception as e:
        print(f"[heartbeat] wallet load failed ({type(e).__name__}: {e}); "
              f"provider heartbeat disabled", flush=True)
        hb_keypair = None
    try:
        while True:
            try:
                tick(cfg, now=time.time())
            except Exception as e:
                print(f"[sync] tick error: {e}", flush=True)
            emit_provider_heartbeat(cfg, hb_keypair, version)
            time.sleep(cfg["poll_s"])
    except KeyboardInterrupt:
        pass
```

---

### 4.3 `tick` always stamps local liveness — `validator/validator.py:156–167`

A skipped or failed tick is still proof of life. The Docker HEALTHCHECK and
in-process watchdog read `heartbeat.json`.

```156:167:validator/validator.py
def tick(cfg: dict, *, now: float, client: httpx.Client | None = None,
         chain=None) -> str:
    """Run one poll cycle, stamping the heartbeat however it turns out.

    The heartbeat records "the loop completed a cycle", not "weights were
    applied" — a skipped or failed tick is still proof of life, and most ticks
    now legitimately skip: the resubmit interval is longer than the poll.
    """
    try:
        return _run_tick(cfg, now=now, client=client, chain=chain)
    finally:
        _write_heartbeat(cfg["heartbeat_file"], now)
```

Watchdog exits the process if no tick completes for `max(3 × poll_s, 900s)`:

```92:141:validator/validator.py
def stall_limit(poll_s: int) -> int:
    """How long without a completed tick counts as wedged.

    Three poll intervals, floored at 15 min: a merely slow tick (a chain submit
    retrying) must not trip the watchdog — only a loop that has missed several
    polls in a row.
    """
    return max(poll_s * 3, MIN_STALL_LIMIT_S)


def _write_heartbeat(path: str, now: float) -> None:
    try:
        os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
        with open(path, "w") as f:
            json.dump({"ts": now}, f)
    except OSError as e:  # never let a heartbeat failure kill the loop
        print(f"[health] heartbeat write failed: {e}", flush=True)


def _heartbeat_age(path: str, *, now: float) -> float | None:
    """Seconds since the last completed tick, or None if unknown."""
    try:
        with open(path) as f:
            ts = json.load(f).get("ts")
    except (OSError, ValueError, AttributeError):
        return None
    if not isinstance(ts, (int, float)) or isinstance(ts, bool):
        return None
    return max(0.0, float(now) - float(ts))


def _watchdog_check(path: str, *, poll_s: int, now: float, exit_fn=os._exit) -> None:
    age = _heartbeat_age(path, now=now)
    if age is None:
        return  # no heartbeat yet (startup) — not a stall
    limit = stall_limit(poll_s)
    if age > limit:
        print(f"[health] no completed tick in {age:.0f}s (limit {limit}s) — "
              f"exiting so the restart policy can recover", flush=True)
        exit_fn(1)


def _start_watchdog(cfg: dict) -> None:
    def loop():
        while True:
            time.sleep(WATCHDOG_INTERVAL_S)
            _watchdog_check(cfg["heartbeat_file"], poll_s=cfg["poll_s"],
                            now=time.time())

    threading.Thread(target=loop, daemon=True, name="watchdog").start()
```

---

### 4.4 Fetch + verify (trust core) — `validator/sync.py`

#### Fetch — `validator/sync.py:108–126`

```108:126:validator/sync.py
def fetch_weights(api_base: str, timeout: float = 30.0, client: httpx.Client | None = None) -> dict:
    own = client is None
    client = client or httpx.Client(timeout=timeout)
    try:
        url = f"{api_base.rstrip('/')}/api/subnet/v1/epoch/latest"
        with client.stream("GET", url) as resp:
            resp.raise_for_status()
            cl = resp.headers.get("content-length")
            if cl is not None and int(cl) > MAX_RESPONSE_BYTES:
                raise httpx.HTTPError(f"response too large ({cl} bytes)")
            body = bytearray()
            for chunk in resp.iter_bytes():
                body.extend(chunk)
                if len(body) > MAX_RESPONSE_BYTES:
                    raise httpx.HTTPError("response exceeded size cap")
            return json.loads(bytes(body))
    finally:
        if own:
            client.close()
```

#### Signature message — `validator/sync.py:36–37`

```36:37:validator/sync.py
def epoch_message(netuid: int, epoch_index: int, digest_hex: str) -> str:
    return f"engy-sn53:epoch:v1:{netuid}:{epoch_index}:{digest_hex}"
```

#### Full verify pipeline — `validator/sync.py:47–105`

Checks, in order:

1. `v == 1`, `netuid` matches local config  
2. Recompute `sha256(result_json)` and require it equals `digest`  
3. sr25519-verify message against **pinned** `master_hotkey` (never `signed_hotkey`)  
4. Parse `result_json`; take **`result["weights"]` only** — top-level `weights` is display metadata and must never be submitted  

```47:105:validator/sync.py
def verify_payload(payload: dict, *, master_hotkey: str,
                   netuid: int) -> tuple[bool, str, list | None, int | None]:
    """Verify a fetched payload and return (ok, reason, weights, epoch_index).

    `weights` (only set when ok) is the weight vector extracted from the
    VERIFIED `result_json` bytes — never the top-level `payload["weights"]`
    field, which is display metadata a compromised coordination layer could
    forge independently of the signature.

    Neither scheduling nor timing is decided here. This function answers one
    question — "did the master sign these exact bytes?" — and takes no clock
    or epoch input at all, so the same payload verifies identically whenever
    it is checked. When to submit, and refusing to go backwards, both belong
    to validator/schedule.py.
    """
    if not isinstance(payload, dict):
        return False, "malformed", None, None
    if payload.get("v") != 1:
        return False, "version", None, None
    if payload.get("netuid") != netuid:
        return False, "netuid", None, None

    result_json = payload.get("result_json")
    if not isinstance(result_json, str):
        return False, "malformed", None, None

    # Binding step: the served digest must equal the hash of the served bytes.
    local_digest = hashlib.sha256(result_json.encode("utf-8")).hexdigest()
    if local_digest != payload.get("digest"):
        return False, "digest", None, None

    idx = payload.get("epoch_index")
    sig = payload.get("signature", "")
    try:
        import sr25519
        from bittensor_wallet import Keypair
        pub = Keypair(ss58_address=master_hotkey).public_key
        raw_sig = bytes.fromhex(sig)
        # Verify against local_digest (recomputed), NOT payload["digest"] —
        # we already know they're equal at this point, but this makes the
        # binding explicit: sign what we hashed, not what we were told.
        message = epoch_message(netuid, idx, local_digest).encode()
        if len(raw_sig) != 64 or not sr25519.verify(raw_sig, message, pub):
            return False, "signature", None, None
    except (ValueError, TypeError):
        return False, "signature", None, None

    try:
        result = json.loads(result_json)
    except ValueError:
        return False, "malformed", None, None
    if (not isinstance(result, dict)
            or result.get("epoch_index") != idx
            or result.get("netuid") != netuid
            or not well_formed_weights(result.get("weights"))):
        return False, "malformed", None, None
    weights = result["weights"]

    return True, "ok", weights, idx
```

**Payload shape (conceptual):**

```json
{
  "v": 1,
  "netuid": 53,
  "epoch_index": 105,
  "digest": "<sha256 hex of result_json>",
  "result_json": "{\"epoch_index\":105,\"netuid\":53,\"weights\":[[\"5...\",1234],...]}",
  "signature": "<sr25519 hex>",
  "weights": "[[...]]  // DISPLAY ONLY — never submit this field"
}
```

---

### 4.5 Resolve weights (fresh or cache) — `validator/validator.py:170–207`

On provider outage or rejected payload, fall back to the last vector this
validator **actually landed** on chain. Weights stay constant within an epoch;
falling back only keeps the validator inside `activity_cutoff`.

```170:207:validator/validator.py
def _resolve_weights(cfg: dict, state: dict, *, now: float,
                     client: httpx.Client | None) -> tuple[list | None, int | None, str | None, bool, str | None]:
    """Pick the vector to submit: a freshly verified one, else the cache.

    Returns (weights, epoch_index, digest, from_cache, failure). `digest` is the
    master-signed digest of the chosen vector (the verified payload's, or the
    cached one on a fallback) — reported in the liveness heartbeat, never a
    submission input. `failure` is a tick return code when nothing could be
    resolved, and None otherwise.

    The cache holds the last vector this validator actually put on chain, so
    falling back to it changes nothing about what miners receive — weights are
    constant within an epoch. It exists so a provider outage cannot take the
    validator off chain: stopping would keep the same weights on chain while
    costing us our own consensus membership.
    """
    failure = "fetch-failed"
    try:
        payload = fetch_weights(cfg["api"], client=client)
    except (httpx.HTTPError, ValueError) as e:
        print(f"[sync] fetch failed: {e}", flush=True)
    else:
        ok, reason, weights, idx = verify_payload(
            payload, master_hotkey=cfg["master_hotkey"], netuid=cfg["netuid"])
        if ok:
            # payload["digest"] is verified equal to sha256(result_json) inside
            # verify_payload, so it is the digest of the bytes we accepted.
            return weights, idx, payload.get("digest"), False, None
        print(f"[sync] payload rejected: {reason}", flush=True)
        failure = f"rejected:{reason}"

    applied = last_applied(state)
    cached = cached_weights(state)
    if cached is None or applied is None:
        return None, None, None, False, failure
    print(f"[sync] no usable payload ({failure}) — resubmitting cached epoch "
          f"{applied} vector ({len(cached)} hotkeys)", flush=True)
    return cached, applied, cached_digest(state), True, None
```

---

### 4.6 When to submit — `validator/schedule.py:33–85`

| Rule | Behaviour |
|------|-----------|
| New epoch (`epoch > last_applied`) | Submit immediately |
| Older epoch (`epoch < last_applied`) | **Never** (monotonic replay guard) |
| Same epoch | Resubmit when `current_block - last_submit_block >= 120` |
| Block RPC down | Wall-clock fallback (`interval × 12s`) |
| Resubmit clearly early | `pregate_skip` avoids opening chain (< 80% of interval) |

```33:85:validator/schedule.py
RESUBMIT_BLOCKS = 120      # ≈24 min at 12s blocks
BLOCK_S = 12               # nominal block time, for wall-clock fallback only
PREGATE_FRACTION = 0.8     # pre-gate skips below 80% of the interval

# The chain hyperparameter this interval must stay above. Kept as a named
# constant so the margin is asserted in tests rather than assumed.
WEIGHTS_RATE_LIMIT = 100


def should_submit(*, epoch_index: int, last_applied: int | None,
                  current_block: int | None, last_submit_block: int | None,
                  now: float, last_submit_ts: float | None,
                  interval_blocks: int = RESUBMIT_BLOCKS) -> bool:
    """Submit a new epoch at once; resubmit the current one every interval."""
    if last_applied is None or epoch_index > last_applied:
        return True
    if epoch_index < last_applied:
        # Load-bearing, not defensive. The validator is not epoch-aware and
        # verification applies no freshness test, so this monotonic guard is
        # what stops a genuinely-signed old payload from being replayed onto
        # the chain — the residual attack when the serving infrastructure is
        # compromised but the master key is not. Local state only; no clock,
        # no notion of "current epoch", nothing the provider can influence.
        return False
    if current_block is None or last_submit_block is None:
        return _clock_says_due(now=now, last_submit_ts=last_submit_ts,
                               interval_blocks=interval_blocks)
    return current_block - last_submit_block >= interval_blocks


def _clock_says_due(*, now: float, last_submit_ts: float | None,
                    interval_blocks: int) -> bool:
    """Wall-clock fallback for when the block number is unavailable."""
    if last_submit_ts is None:
        return True
    elapsed = now - last_submit_ts
    # elapsed < 0 means the clock jumped backward, not that we just submitted
    return elapsed < 0 or elapsed >= interval_blocks * BLOCK_S


def pregate_skip(*, now: float, last_submit_ts: float | None,
                 interval_blocks: int = RESUBMIT_BLOCKS) -> bool:
    """True when it is clearly too early to bother opening a chain connection.

    Only consulted for a resubmission of the epoch already applied — a new
    epoch always goes straight to the chain. Deliberately conservative: it may
    only skip ticks that `should_submit` would refuse anyway, so a
    misjudgement here can never delay a due submission.
    """
    if last_submit_ts is None:
        return False
    elapsed = now - last_submit_ts
    return 0 <= elapsed < interval_blocks * BLOCK_S * PREGATE_FRACTION
```

Why resubmit? On-chain weights do not expire; what expires is evidence the
validator is **alive**. Silence past `activity_cutoff` (~5000 blocks) drops the
validator from Yuma consensus.

---

### 4.7 Full tick body — `validator/validator.py:248–351`

```248:351:validator/validator.py
def _run_tick(cfg: dict, *, now: float, client: httpx.Client | None = None,
              chain=None) -> str:
    chain = chain or _chain
    state = read_state(cfg["state_file"])
    applied = last_applied(state)

    weights, epoch, digest, from_cache, failure = _resolve_weights(
        cfg, state, now=now, client=client)
    if failure is not None:
        return failure

    is_new_epoch = applied is None or epoch > applied
    interval = cfg.get("resubmit_blocks", RESUBMIT_BLOCKS)
    if not is_new_epoch and pregate_skip(now=now, last_submit_ts=last_submit_ts(state),
                                         interval_blocks=interval):
        # Most ticks land here. Say so: with a 300s poll and a ~24min interval,
        # four ticks in five legitimately skip, and a silent skip makes a
        # healthy validator indistinguishable from a wedged one in the log.
        due_in = interval * BLOCK_S - (now - (last_submit_ts(state) or now))
        print(f"[tick] epoch {epoch} already submitted; next resubmit in "
              f"~{max(0, due_in) / 60:.0f} min (not contacting the chain yet)",
              flush=True)
        return "skipped:too-soon"

    try:
        view = chain.open_chain(network=cfg["network"], netuid=cfg["netuid"])
    except Exception as e:
        # Broad on purpose: connecting can fail in as many ways as bittensor
        # has dependencies. The type name distinguishes a real outage from a
        # local bug.
        print(f"[chain] open failed ({type(e).__name__}: {e})", flush=True)
        return "chain-failed"

    previous_block = last_submit_block(state)
    if not should_submit(epoch_index=epoch, last_applied=applied,
                         current_block=view.block, last_submit_block=previous_block,
                         now=now, last_submit_ts=last_submit_ts(state),
                         interval_blocks=interval):
        waited = (view.block - previous_block
                  if view.block is not None and previous_block is not None else None)
        detail = (f"{interval - waited} more blocks" if waited is not None
                  else "waiting on the wall clock (block number unavailable)")
        print(f"[tick] epoch {epoch} already submitted at block {previous_block}; "
              f"resubmit in {detail}", flush=True)
        return "skipped:too-soon"

    target = burn_target(weights)
    if target is not None and target != EXPECTED_OWNER_HOTKEY:
        print(f"[chain] burn goes to {target}, expected owner "
              f"{EXPECTED_OWNER_HOTKEY} — submitting anyway; check the "
              f"provider's owner_hotkey", flush=True)

    dropped = chain.skipped_hotkeys(weights, view.hotkeys)
    if dropped:
        share = chain.dropped_weight_share(weights, view.hotkeys)
        print(f"[chain] {len(dropped)} payload hotkey(s) not registered on chain, "
              f"holding {share:.1%} of weight — dropped: {', '.join(dropped)}",
              flush=True)

    standby = None
    uids, ws = chain.resolve_uids(weights, view.hotkeys)
    if not uids or sum(ws) == 0:
        # Distinct from a chain error: the payload is fine, but none of it
        # lands. For a burn this is what a wrong provider owner_hotkey looks
        # like, so name that rather than leave a generic failure in the log.
        who = target or ", ".join(hk for hk, _ in weights[:5])
        print(f"[chain] none of the payload's hotkeys are registered on chain "
              f"({who}). For a burn this usually means the provider's "
              f"owner_hotkey is wrong.", flush=True)
        fallback, standby = _standby_vector(chain, state, view.hotkeys,
                                            from_cache=from_cache)
        if fallback is None:
            print("[chain] no standby vector available — submitting nothing, "
                  "keeping last weights", flush=True)
            return "submit-failed"
        uids, ws = chain.resolve_uids(fallback, view.hotkeys)

    if not chain.set_weights(view, wallet=cfg["wallet"],
                             wallet_hotkey=cfg["wallet_hotkey"],
                             netuid=cfg["netuid"], uids=uids, ws=ws):
        return "submit-failed"

    # Only now, and all four together: a partial advance would make the next
    # tick believe it had already submitted.
    #
    # A standby submission advances only the anchor. It marks the epoch seen so
    # the resubmit interval gates the next attempt, but leaves cached_weights
    # alone: the standby vector is a liveness stopgap, not this epoch's result,
    # and caching it would let a later provider outage resubmit it as if it had
    # been scored.
    write_state(cfg["state_file"], last_applied=epoch, last_submit_block=view.block,
                last_submit_ts=now,
                cached_weights=cached_weights(state) if standby else weights,
                cached_digest=cached_digest(state) if standby else digest)

    gap = ("?" if view.block is None or previous_block is None
           else view.block - previous_block)
    print(f"[sync] epoch {epoch}: submitted {len(uids)} uids "
          f"({gap} blocks since last submit)", flush=True)
    if standby:
        return standby
    if from_cache:
        return "resubmitted:cached"
    return "applied" if is_new_epoch else "resubmitted"
```

**Tick return codes**

| Code | Meaning |
|------|---------|
| `applied` | New epoch vector landed |
| `resubmitted` | Same epoch, fresh payload |
| `resubmitted:cached` | Provider down; resubmitted cache |
| `skipped:too-soon` | Inside resubmit interval |
| `fetch-failed` / `rejected:*` | No verified payload (and no cache) |
| `chain-failed` / `submit-failed` | Chain / extrinsic problem |
| `standby:cached` / `standby:burn` | Payload landed nothing; liveness fallback |

---

### 4.8 Standby when nothing lands — `validator/validator.py:210–245`

If every hotkey in the payload is unregistered, submitting empty would go silent.
Order: landable **cache** first, then **burn** to owner (`[[owner, 65535]]`).

```210:245:validator/validator.py
def _lands(chain, weights: list | None, hotkeys_on_chain: list[str]) -> bool:
    """Whether this vector would put any non-zero weight on chain."""
    if not weights:
        return False
    uids, ws = chain.resolve_uids(weights, hotkeys_on_chain)
    return bool(uids) and sum(ws) > 0


def _standby_vector(chain, state: dict, hotkeys_on_chain: list[str], *,
                    from_cache: bool) -> tuple[list, str] | tuple[None, None]:
    """What to submit when the provider's vector lands nothing, and which kind.

    Submitting nothing is the one failure mode the resubmit machinery exists to
    prevent: once last_update passes activity_cutoff the chain treats this
    validator as inactive and drops its weights from consensus, so a provider
    that emits unregistered hotkeys would cost us the epoch's dividends on top
    of its own bug.

    The cache comes first — it is the last vector this validator actually
    landed, so resubmitting it keeps miners on the weights they already had.
    Only when there is no landable cache (nothing has ever been submitted, or
    its miners have since deregistered) do we burn, which changes the
    distribution and is therefore the last resort rather than the first.
    """
    if not from_cache:  # already tried, and it is what got us here
        cached = cached_weights(state)
        if _lands(chain, cached, hotkeys_on_chain):
            print(f"[chain] standby: resubmitting the last vector this "
                  f"validator landed ({len(cached)} hotkeys)", flush=True)
            return cached, "standby:cached"
    if EXPECTED_OWNER_HOTKEY in hotkeys_on_chain:
        print(f"[chain] standby: no landable cache — burning to "
              f"{EXPECTED_OWNER_HOTKEY} to stay inside activity_cutoff",
              flush=True)
        return [[EXPECTED_OWNER_HOTKEY, U16]], "standby:burn"
    return None, None
```

---

### 4.9 Chain: open, map UIDs, set weights — `validator/chain.py`

#### Open metagraph — `validator/chain.py:71–76`

```71:76:validator/chain.py
def open_chain(*, network: str, netuid: int) -> ChainView:
    """Connect and read the metagraph and current block. Raises on failure."""
    import bittensor as bt
    sub = bt.Subtensor(network=network)
    meta = sub.metagraph(netuid)
    return ChainView(sub=sub, hotkeys=list(meta.hotkeys), block=_read_block(sub))
```

#### Hotkey → uid + renormalize to 65535 — `validator/chain.py:90–102`

```90:102:validator/chain.py
def resolve_uids(weights: list[list], hotkeys_on_chain: list[str]) -> tuple[list[int], list[int]]:
    uid_by_hotkey = {hk: uid for uid, hk in enumerate(hotkeys_on_chain)}
    present = sorted((uid_by_hotkey[hk], w) for hk, w in weights if hk in uid_by_hotkey)
    if not present:
        return [], []
    total = sum(w for _, w in present)
    if total == 0:
        return [uid for uid, _ in present], [0 for _ in present]
    scaled = [(uid, w * U16 // total) for uid, w in present]
    gap = U16 - sum(w for _, w in scaled)
    top = max(range(len(scaled)), key=lambda i: (scaled[i][1], -scaled[i][0]))
    scaled[top] = (scaled[top][0], scaled[top][1] + gap)
    return [uid for uid, _ in scaled], [w for _, w in scaled]
```

#### Extrinsic result parsing (critical) — `validator/chain.py:124–167`

`bool(ExtrinsicResponse)` is always true in bittensor 10.x — even on rejection.
State must advance only when `success` is truly true.

```124:167:validator/chain.py
def _extrinsic_result(res) -> tuple[bool, str]:
    """Whether the chain accepted the extrinsic, and why not if it did not.

    bittensor 10.x returns an ExtrinsicResponse. It mimics a tuple —
    ``res[0]`` is the success flag, ``len(res)`` is 2 — but it is NOT a tuple
    instance and defines no ``__bool__``, so ``bool(res)`` is True for a
    REJECTED extrinsic just as surely as an accepted one.

    Reading it that way turns every rejection into a recorded success: state
    advances, the loop waits out a full resubmit interval, and no weights ever
    reach the chain while the validator looks perfectly healthy. Observed in
    production — `set_weights(1 uids) -> True` against a uid whose on-chain
    weights stayed empty and whose last_update never moved, because the hotkey
    had no validator permit.

    The message matters as much as the flag: "No validator permit" is a
    problem an operator can act on, where a bare False is not.
    """
    success = getattr(res, "success", None)
    if success is not None:
        return bool(success), str(getattr(res, "message", "") or "")
    if isinstance(res, tuple):                      # older SDKs: (bool, msg)
        return bool(res[0]), str(res[1]) if len(res) > 1 else ""
    return bool(res), ""


def set_weights(view: ChainView, *, wallet: str, wallet_hotkey: str, netuid: int,
                uids: list[int], ws: list[int]) -> bool:
    """Submit. False on any failure — the caller must not advance state."""
    try:
        import bittensor as bt
        wal = bt.Wallet(name=wallet, hotkey=wallet_hotkey)
        res = view.sub.set_weights(wallet=wal, netuid=netuid, uids=uids, weights=ws,
                                   version_key=0, wait_for_inclusion=True)
        ok, why = _extrinsic_result(res)
        print(f"[chain] set_weights({len(uids)} uids) -> {ok}"
              f"{f' ({why})' if why else ''}", flush=True)
        return ok
    except Exception as e:
        # Broad on purpose: bittensor raises too varied a set for narrow
        # catching to be robust. The type name keeps a local AttributeError
        # from reading as a chain outage.
        print(f"[chain] set_weights failed ({type(e).__name__}: {e})", flush=True)
        return False
```

Burn detection (sole nonzero recipient):

```43:51:validator/chain.py
def burn_target(weights: list[list]) -> str | None:
    """The sole recipient when this vector is a burn, else None.

    A burn is one hotkey holding all the weight (the provider emits
    `[[owner, 65535]]` when an epoch has no billed traffic). Zero-weight rows
    are ignored — a vector can carry scored-but-zero miners alongside it.
    """
    nonzero = [hk for hk, w in weights if w > 0]
    return nonzero[0] if len(nonzero) == 1 else None
```

---

### 4.10 Persistent state — `validator/state.py:20–89`

Written **only after a successful submit**, atomically (`tmp` + `os.replace`).

```20:89:validator/state.py
def read_state(path: str) -> dict:
    """The state file as a dict; {} if missing, unreadable, or not a JSON object."""
    try:
        with open(path) as f:
            data = json.load(f)
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _int(v) -> int | None:
    # bool subclasses int — True must never read as epoch 1
    return v if isinstance(v, int) and not isinstance(v, bool) else None


def last_applied(state: dict) -> int | None:
    return _int(state.get("last_applied"))


def last_submit_block(state: dict) -> int | None:
    return _int(state.get("last_submit_block"))


def last_submit_ts(state: dict) -> float | None:
    v = state.get("last_submit_ts")
    if isinstance(v, bool) or not isinstance(v, (int, float)):
        return None
    return float(v)


def cached_weights(state: dict) -> list | None:
    """The last successfully submitted vector, or None if absent/malformed.

    Validated with the same predicate as a freshly verified payload: this
    vector goes straight to the chain during a provider outage, so a corrupt
    file must not become a corrupt submission.
    """
    w = state.get("cached_weights")
    return w if well_formed_weights(w) else None


def cached_digest(state: dict) -> str | None:
    """The consensus digest (master-signed) of the last vector this validator
    submitted, or None if absent/malformed. Travels with `cached_weights`:
    reported in the liveness heartbeat so the provider can reconcile which
    finalized result this validator is actually running on chain. Display/
    telemetry only — never a submission input — so a corrupt value simply drops
    the digest, it never reaches the chain."""
    d = state.get("cached_digest")
    return d if isinstance(d, str) and d else None


def write_state(path: str, *, last_applied: int, last_submit_block: int | None,
                last_submit_ts: float, cached_weights: list | None,
                cached_digest: str | None = None) -> None:
    """Replace the state file atomically. Call only after a successful submit.

    `cached_weights` is None when the submission was a standby vector: the
    anchor advances, but there is no scored vector worth caching. `cached_digest`
    travels with it — the digest of that scored vector, or None on a standby.
    """
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w") as f:
        json.dump({"last_applied": last_applied,
                   "last_submit_block": last_submit_block,
                   "last_submit_ts": last_submit_ts,
                   "cached_weights": cached_weights,
                   "cached_digest": cached_digest}, f)
    os.replace(tmp, path)
```

---

### 4.11 Provider heartbeat — `validator/heartbeat.py:36–101`

Signed with **this validator’s** hotkey (not the master key). Best-effort; never
raises into the submit loop.

```36:101:validator/heartbeat.py
def canonical_message(netuid: int, method: str, path: str, ts: int,
                      body: bytes = b"") -> str:
    return (f"engy-sn53:api:v1:{netuid}:{method.upper()}:{path}:{ts}:"
            f"{hashlib.sha256(body).hexdigest()}")


def signed_headers(keypair, netuid: int, method: str, path: str,
                   body: bytes = b"", *, ts: int | None = None) -> dict[str, str]:
    ts = int(time.time()) if ts is None else ts
    msg = canonical_message(netuid, method, path, ts, body)
    return {
        "X-Validator-Hotkey": keypair.ss58_address,
        "X-Validator-Ts": str(ts),
        "X-Validator-Sig": keypair.sign(msg.encode()).hex(),
        "Content-Type": "application/json",
    }


def build_body(version: str, synced_epoch: int | None,
               digest: str | None) -> dict:
    """The heartbeat JSON. `consensus` (the consensus digest) is attached only
    when we have both the epoch and its digest — the provider files a
    reconciliation claim for exactly that (epoch, digest) pair. A standby
    submission (no scored vector) reports liveness and the epoch, but no digest
    to reconcile."""
    body: dict = {"v": 1, "version": version}
    if synced_epoch is not None:
        body["synced_epoch"] = synced_epoch
        if digest:
            body["consensus"] = {"epoch_index": synced_epoch, "digest": digest}
    return body


def load_hotkey_keypair(wallet: str, wallet_hotkey: str):
    """The wallet hotkey Keypair used to SIGN heartbeats (this validator's own
    identity). Lazy bittensor import so the verify/test paths never need the
    chain extra."""
    import bittensor as bt
    return bt.Wallet(name=wallet, hotkey=wallet_hotkey).hotkey


def post_heartbeat(api_base: str, keypair, netuid: int, *, version: str,
                   synced_epoch: int | None, digest: str | None,
                   client: httpx.Client | None = None,
                   timeout: float = 10.0) -> bool:
    """POST the signed heartbeat. Returns True on a 200, False on any failure —
    never raises, so the caller's submit loop is never disturbed."""
    body = json.dumps(build_body(version, synced_epoch, digest),
                      separators=(",", ":")).encode()
    headers = signed_headers(keypair, netuid, "POST", HEARTBEAT_PATH, body)
    own = client is None
    client = client or httpx.Client(timeout=timeout)
    try:
        url = f"{api_base.rstrip('/')}{HEARTBEAT_PATH}"
        resp = client.post(url, content=body, headers=headers)
        if resp.status_code != 200:
            print(f"[heartbeat] rejected: {resp.status_code} "
                  f"{resp.text[:120]}", flush=True)
            return False
        return True
    except (httpx.HTTPError, ValueError) as e:
        print(f"[heartbeat] send failed: {str(e)[:120]}", flush=True)
        return False
    finally:
        if own:
            client.close()
```

Wired from the main loop:

```361:372:validator/validator.py
def emit_provider_heartbeat(cfg: dict, keypair, version: str) -> None:
    """Report liveness + the digest this validator is running on chain to the
    provider's /admin view. Reads what was last submitted from state, so it
    reflects on-chain truth (not merely what was just fetched). Best-effort:
    post_heartbeat never raises, and a None keypair (wallet unavailable) skips
    it entirely — the local heartbeat file remains the real watchdog signal."""
    if keypair is None:
        return
    state = read_state(cfg["state_file"])
    _heartbeat.post_heartbeat(
        cfg["api"], keypair, cfg["netuid"], version=version,
        synced_epoch=last_applied(state), digest=cached_digest(state))
```

---

## 5. Miner code — walkthrough with real code

### 5.1 Wire protocol frames — `miner/engy_miner.py:57–106`

```57:106:miner/engy_miner.py
class P:
    HELLO = "hello"
    RESPONSE = "response"
    CHUNK = "chunk"          # miner -> pool: {corr_id, delta} (streaming)
    HEARTBEAT = "heartbeat"
    SERVE = "serve"          # pool -> miner: {corr_id, request}
    CANCEL = "cancel"        # pool -> miner: {corr_id} buyer is gone, stop NOW
    PING = "ping"            # pool -> miner: keepalive
    RECONNECT = "reconnect"  # pool -> miner: gateway draining, re-dial
    ADMIT = "admit"
    DENY = "deny"

    @staticmethod
    def hello(miner_key, model, model_root, hw=None, capacity=None,
              worker_name="", worker_id=""):
        # worker_name names this machine among the connections sharing one
        # miner_key; a repeat HELLO with the same (key, worker_name) supersedes
        # the previous connection. Sent under both field names; a gateway that
        # doesn't use them ignores them. worker_id is this process's uuid (fresh
        # per restart) so the gateway can tell a re-dial from a new process.
        # These keep the miner admissible on the current gateway.
        f = {"type": "hello", "miner_key": miner_key, "model": model,
             "model_root": model_root, "hw": hw or {}, "versions": {},
             "capacity": capacity or {}, "worker_name": worker_name,
             "instance_id": worker_name}
        if worker_id:
            f["worker_id"] = worker_id
        return f

    @staticmethod
    def heartbeat(inflight=0, idle_seconds=0.0, capacity=None):
        f = {"type": "heartbeat", "inflight": inflight, "idle_seconds": idle_seconds}
        if capacity:
            f["capacity"] = capacity
        return f

    @staticmethod
    def chunk(corr_id, delta):
        # engy/pool/protocol.py: {corr_id, delta} only; delta is an OpenAI-style
        # dict. No commitment here -- the proof covers every generated token, so
        # it can only exist once generation ends. It rides the terminal response.
        return {"type": "chunk", "corr_id": corr_id, "delta": delta or {}}

    @staticmethod
    def response(corr_id, request_id, commitment, output=None, error=None):
        f = {"type": "response", "corr_id": corr_id, "request_id": request_id,
             "commitment": commitment, "output": output or {}}
        if error:
            f["error"] = error
        return f
```

Miner ↔ gateway frame map:

| Direction | `type` | Purpose |
|-----------|--------|---------|
| Miner → GW | `hello` | Register key, model, `model_root`, capacity |
| GW → Miner | `admit` / `deny` | Admission |
| GW → Miner | `serve` | Work unit |
| Miner → GW | `chunk` | Streaming delta (no proof yet) |
| Miner → GW | `response` | Final completion + TOPLOC commitment |
| Miner → GW | `heartbeat` | Liveness + capacity (&lt;90s stale) |
| GW → Miner | `cancel` | Buyer gone — abort |
| GW → Miner | `ping` / `reconnect` | Keepalive / drain |

---

### 5.2 TOPLOC commitment — `miner/engy_miner.py:565–573`

```565:573:miner/engy_miner.py
def _build_commitment(prompt_full, all_oids, rows_list):
    """One TOPLOC proof over the whole collected hidden-state sequence."""
    n = len(rows_list)
    acts = [torch.from_numpy(np.asarray(rows_list[i], dtype=np.float32)).to(torch.bfloat16)
            for i in range(n)]
    proofs = build_proofs_base64(acts, decode_batching_size=DBS, topk=TOPK, skip_prefill=True)
    return {"model_root": _model_root, "output_token_ids": all_oids,
            "toploc": {"proofs": proofs, "topk": TOPK, "decode_batching_size": DBS,
                       "skip_prefill": True, "n_tokens": n, "prompt_ids": prompt_full}}
```

The master auditor later recomputes activations from the canonical checkpoint
and compares top-k fingerprints. Score = mean top-k mismatch / `topk` (128);
cheat by P99 threshold. Sampled GEMM recompute is designed but not yet the
shipping gate for all models (see `docs/SN53_ONE_PAGER.md`).

---

### 5.3 One request end-to-end — `miner/engy_miner.py:757–811`

```757:811:miner/engy_miner.py
def _process(request: dict, emit=None, job=None):
    """One routed request end-to-end (runs in a worker thread): chat-template ->
    chunked generation with hidden states -> proof + OpenAI completion body.

    `job` carries cancellation: if the gateway says the buyer is gone this raises
    _Cancelled at the next checkpoint, and the `finally` below still returns the
    serve slot."""
    # Messages pass verbatim (keeps tool_calls, tool results, `name`); tools render
    # into the template. Thinking stays on unless the buyer's chat_template_kwargs
    # says otherwise — we honor it but never force it off (the refminer standard).
    messages = _normalize_messages(request.get("messages", []))
    tools = request.get("tools")
    tmpl = dict(request.get("chat_template_kwargs") or {})
    if tools:
        tmpl["tools"] = tools
    prompt = _tokenizer.apply_chat_template(
        messages, tokenize=False, add_generation_prompt=True, **tmpl)
    prompt_ids = [int(i) for i in _tokenizer(prompt).input_ids]
    think_open = prompt.rstrip().endswith("<think>")   # template opened <think>
    max_new = min(int(request.get("max_tokens") or MAX_TOKENS), OUT_MAX)

    # Streaming: reparse raw serve text into structured reasoning/content/tool_call
    # deltas (the shape the serve's OpenAI parsers would emit).
    stream = _QwenStream(tools, think_open, emit) if emit is not None else None

    # Never clamp, never refuse: the miner's job is to finish every request the
    # gateway routes to it. Truncating a buyer's output or rejecting a long
    # prompt is not ours to decide — serve memory is managed on the serve.
    serve = _pick_serve()
    if job is not None:
        job.serve = serve            # _on_cancel needs this to address the abort
    try:
        all_oids, rows_list, prompt_extra, cached = _generate_chunked(
            serve, prompt_ids, max_new, (stream.feed if stream else None), job)
    finally:
        _release_serve(serve)
    if stream is not None:
        stream.finish()

    prompt_full = prompt_ids + prompt_extra
    commitment = _build_commitment(prompt_full, all_oids, rows_list)
    text = _tokenizer.decode(all_oids, skip_special_tokens=True)
    msg, finish = _assemble_message(text, tools, think_open)
    n_prompt, n = len(prompt_full), len(rows_list)
    usage = {"prompt_tokens": n_prompt, "completion_tokens": n,
             "total_tokens": n_prompt + n}
    if cached:
        # OpenAI-standard shape; the gateway bills a prefix-cache read at its
        # discounted rate off this field. Clamped: the serve counts cache hits
        # against the ids WE sent, which on a folded-prefix chunk 1 can exceed
        # the prompt we report, and an over-report would discount real tokens.
        usage["prompt_tokens_details"] = {"cached_tokens": min(cached, n_prompt)}
    output = {"choices": [{"index": 0, "finish_reason": finish, "message": msg}],
              "usage": usage}
    return commitment, output
```

---

### 5.4 Serve frame handler — `miner/engy_miner.py:863–936`

```863:936:miner/engy_miner.py
async def _serve(ws, frame):
    """Stream the generation to the gateway, then close with the proof.

    Streaming is the GATEWAY's choice, signalled by `stream` on the serve frame
    (engy/pool/protocol.py serve()); without it the original single-frame path
    runs. _process is on a worker thread and must not touch the websocket, so it
    hands deltas back through an asyncio.Queue and this coroutine owns every send.

    The proof rides the terminal `response`: it covers every generated token and
    the miner reads the hidden states out of the final /generate event, so it cannot
    precede the last token. Note that once a chunk is on the wire it cannot be
    recalled — a request that streams then fails to prove has already delivered
    text, where the non-streaming path raised before the buyer saw anything."""
    corr, req = frame["corr_id"], frame["request"]
    rid = req.get("engy_request_id") or uuid.uuid4().hex
    loop = asyncio.get_running_loop()
    q: asyncio.Queue = asyncio.Queue()

    def emit(delta):                      # worker thread -> event loop (structured dict)
        loop.call_soon_threadsafe(q.put_nowait, delta)

    streaming = bool(frame.get("stream"))
    # Registered BEFORE the work is queued: a CANCEL can arrive while the request
    # is still waiting for a free generation thread.
    job = _job_register(corr)
    fut = loop.run_in_executor(_GEN_POOL, _process, req,
                               emit if streaming else None, job)
    fut.add_done_callback(lambda _: loop.call_soon_threadsafe(q.put_nowait, None))
    try:
        while True:
            delta = await q.get()
            if delta is None:             # generation finished (or failed)
                break
            await ws.send(json.dumps(P.chunk(corr, delta)))
        commitment, output = await fut    # re-raises whatever _process raised
        await ws.send(json.dumps(P.response(corr, rid, commitment, output=output)))
    except _Cancelled:
        # Deliberately silent on the wire: the gateway released this slot and
        # popped its pending entry when it sent the CANCEL, so a response or an
        # error frame now would be addressed to nobody.
        print(f"[engy-miner] cancelled {corr}", flush=True)
    except Exception as e:
        print("[engy-miner] serve error:", repr(e), flush=True)
        try:
            await ws.send(json.dumps(P.response(corr, rid, None, error=repr(e)[:300])))
        except Exception:
            pass                          # leg already gone; the gateway will time out
    finally:
        _job_done(corr)


async def _run(ws, cap, tag):
    await ws.send(json.dumps(P.hello(MINER_KEY, MODEL, _model_root, hw=HW, capacity=cap,
                                     worker_name=WORKER_NAME, worker_id=WORKER_ID)))
    print(f"[engy-miner] {tag} HELLO sent (inflight={cap['max_inflight']}); awaiting work", flush=True)
    hb = asyncio.create_task(_heartbeat(ws, cap))
    try:
        async for msg in ws:
            frame = json.loads(msg)
            t = frame.get("type")
            if t == P.SERVE:
                asyncio.create_task(_serve(ws, frame))
            elif t == P.CANCEL:                     # buyer gone; stop generating
                _on_cancel(frame.get("corr_id"), tag)
            elif t == P.PING:
                await ws.send(json.dumps(P.heartbeat(capacity=cap)))
            elif t == P.RECONNECT:                  # gateway draining for deploy
                return
            elif t == P.ADMIT:
                print(f"[engy-miner] {tag} ADMITTED", flush=True)
            elif t == P.DENY:
                print(f"[engy-miner] {tag} DENIED:", frame.get("reason"), flush=True)
    finally:
        hb.cancel()
```

---

### 5.5 Miner startup — `miner/engy_miner.py:957–997`

```957:997:miner/engy_miner.py
def main():
    global MINER_KEY, WORKER_NAME, SERVE_URLS, _tokenizer, _model_root
    p = argparse.ArgumentParser(description="engy-miner (verifiable-inference miner)")
    p.add_argument("--checkpoint", default=CHECKPOINT, required=not CHECKPOINT,
                   help="model checkpoint (tokenizer + model_root)")
    p.add_argument("--serve-url", default=",".join(SERVE_URLS),
                   help="one or comma-separated sglang serve URLs (least-in-flight balanced)")
    p.add_argument("--worker_name", "--worker-name", "--instance-id",
                   dest="worker_name", default=None,
                   help="this machine's worker name when several machines share "
                        "one MINER_KEY; default derives from hostname+model+serves")
    args = p.parse_args()

    if not GW:
        raise SystemExit("[engy-miner] set GW to the gateway websocket URL "
                         "(e.g. GW=wss://<gateway-host>/gw)")
    MINER_KEY = os.environ["MINER_KEY"]
    SERVE_URLS = [u.strip() for u in args.serve_url.split(",") if u.strip()]
    WORKER_NAME = args.worker_name or _worker_name()
    print(f"[engy-miner] loading tokenizer + spec from {args.checkpoint}", flush=True)
    _tokenizer = AutoTokenizer.from_pretrained(args.checkpoint, trust_remote_code=True)
    # model_root = the identity we declare to the gateway (HELLO) and stamp on every
    # proof, so it can confirm we serve the model we claim. A cheap checkpoint hash
    # (config.json + shard manifest) — the gateway computes it the SAME way (see
    # gateway toploc canonical) so the two match; the real weight check is the recompute.
    _model_root = _model_root_of(args.checkpoint)

    n = _worker_count()
    legs, per_leg = _leg_plan(n)
    # Which workers to dial when we open fewer legs than the gateway has: pick at
    # RANDOM, not 0..legs-1. Every small miner starting at leg 0 piles the whole
    # fleet onto worker 0 while the rest sit idle; a random subset spreads them.
    leg_ids = sorted(random.sample(range(n), legs)) if legs < n else list(range(n))
    cap = _leg_cap(per_leg)
    print(f"[engy-miner] dialing {legs} of {n} worker(s) of {GW} as {MODEL} "
          f"root={_model_root[:12]} serves={SERVE_URLS} leg_inflight={per_leg} "
          f"total_inflight={legs * per_leg} legs={leg_ids}", flush=True)
    print(f"[engy-miner] hw: {HW.get('gpus')} | {HW.get('gpu_mem_gb')}GB/gpu "
          f"| {HW.get('cpus')} cpu | {HW.get('ram_gb')}GB ram | host={HW.get('host')}",
          flush=True)
    asyncio.run(_serve_all(n, leg_ids, cap))
```

---

## 6. Scoring & emissions (provider-side; not in this repo)

From `docs/SN53_ONE_PAGER.md`:

```text
tokens(r) = prompt_tokens + completion_tokens
score     = floor( Σ tokens(r) · score_rate[model] / 1000 )   if every gate passes
          = 0                                                 otherwise
```

**Counted requests:** HTTP 2xx **and** `cost_micro > 0` (anti wash-trading).

| Gate | Fails when |
|------|------------|
| Acceptance | 2xx rate &lt; 99% |
| TTFT p99 | Over model `qual_ttft_p99_ms` |
| TPOT p99 | Over model `qual_tpot_p99_ms` |
| Cheat | `cheat` verdicts &gt; 1% of rendered |

Normalize scores onto `weight_u16` summing to **65535**. No billed traffic →
burn `[[owner, 65535]]`. The light validator only mirrors the signed result.

---

## 7. File map (core line ranges)

| File | Lines | Role |
|------|-------|------|
| `validator/validator.py` | 50–75, 156–351, 375–401 | Config, tick, main loop |
| `validator/sync.py` | 36–126 | Fetch + cryptographic verify |
| `validator/schedule.py` | 33–85 | When to submit / pregate |
| `validator/chain.py` | 43–167 | Metagraph, UIDs, `set_weights` |
| `validator/state.py` | 20–89 | Atomic persisted schedule/cache |
| `validator/heartbeat.py` | 33–101 | Provider liveness POST |
| `miner/engy_miner.py` | 57–106, 565–573, 757–997 | Protocol, proof, serve, main |
| `miner/sitecustomize.py` | full | Trim sglang hidden states |
| `docker/entrypoint-validator.sh` | 1–28 | Wallet check → CLI |
| `tests/test_validator.py` | (full suite) | Executable tick workflow spec |
| `docs/SN53_ONE_PAGER.md` | full | Protocol / scoring source of truth |
| `docs/VALIDATOR.md` | full | Operator runbook |
| `docs/MINER.md` | full | Miner install / sglang |

---

## 8. One-sentence mental model

**Miners prove every completion with TOPLOC over a websocket to the gateway;
the master scores epochs and signs a weight vector; the light validator in this
repo verifies that signature and keeps the same vector on Bittensor netuid 53
by submitting ~every 120 blocks.**

For operators: see [VALIDATOR.md](VALIDATOR.md) and [MINER.md](MINER.md).
For product/protocol detail: see [SN53_ONE_PAGER.md](SN53_ONE_PAGER.md).
