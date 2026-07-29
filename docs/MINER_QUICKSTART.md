# Miner quickstart (newbie) — 8× RTX 5090

Easy path to run an engy SN53 miner on a GPU VPS. One command does most of the
work: **`./miner/run`**.

Live dashboards:

- Keys & scores: [provider.engy.ai](https://provider.engy.ai)
- Hardware board: [engy.ai/providers](https://engy.ai/providers)

---

## What you are starting

```text
  buyers → api.engy.ai → your miner (this VPS)
                              │
                              ├─ sglang  (loads Qwen on 8× 5090)
                              └─ engy_miner.py  (websocket + TOPLOC proof)
```

You need:

1. A Linux GPU VPS with **8× RTX 5090**, NVIDIA drivers, and lots of disk (~80+ GB free for the model).
2. A **miner key** from [provider.engy.ai](https://provider.engy.ai) → **Gateway key**.
3. This repo (or at least the `miner/` folder + scripts).

---

## 5 commands (copy-paste)

From the repo root on your VPS:

```bash
# 0) (once) make the runner executable
chmod +x miner/run scripts/miner/*.sh

# 1) Install Python deps (sglang + miner)
./miner/run install

# 2) Create .env.miner and paste your MINER_KEY
./miner/run configure

# 3) Download Qwen3.6-35B-A3B-FP8 (big download)
./miner/run download

# 4) Sanity check GPUs / key / model
./miner/run doctor

# 5) Start everything
./miner/run up
```

Then:

```bash
./miner/run status     # are serve + miner alive?
./miner/run logs       # watch for "ADMITTED"
./miner/run down       # stop when you need to
```

When the gateway accepts you, logs show **`ADMITTED`**. New workers get **probe
traffic** first; paid traffic (and score) come after you look healthy.

---

## Config (`.env.miner`)

Created from [`.env.miner.example`](../.env.miner.example).

| Setting | Default | What it is |
|---------|---------|------------|
| `MINER_KEY` | *(required)* | Your gateway key |
| `MINER_PROFILE` | `8x5090` | Sets TP size + concurrency for you |
| `CHECKPOINT` | `/data/models/Qwen/Qwen3.6-35B-A3B-FP8` | Model path |
| `GW` | `wss://api.engy.ai/gw` | Production gateway |
| `MODEL` | `qwen3.6-35b-a3b` | Only miner-open model at launch |

**8× 5090 profile** (applied automatically):

| Knob | Value |
|------|-------|
| `TP_SIZE` | 8 |
| `MAX_RUNNING_REQUESTS` | 16 |
| `MAX_INFLIGHT` | 16 |
| `MEM_FRACTION_STATIC` | 0.85 |

Other profiles if your box differs: `8x4090`, `4x5090`, `4x4090`, `2x5090`, `h200`.

`MAX_INFLIGHT` — how many requests you tell the gateway you can run at once —
has a **minimum of 8**; the gateway does not admit a smaller declaration. The
scripts raise anything lower and warn, but the real fix is a serve that runs 8
(`MAX_RUNNING_REQUESTS` × `DP_SIZE`), otherwise requests queue past the model's
timeout and are abandoned.

If your model disk is not `/data`, edit `CHECKPOINT` before `./miner/run download`.

### Tool calls (agentic buyers)

The serve is started with `--tool-call-parser qwen3_coder --reasoning-parser
qwen3`, matching the reference config in [MINER.md](MINER.md).

**These flags do not affect the buyer path.** They apply only to sglang's
OpenAI chat route, and the miner does not use it: it drives `/generate`, the
one endpoint that returns the hidden states TOPLOC needs, and parses Qwen3.6's
`<tool_call>` XML into OpenAI `tool_calls` itself (`_assemble_message` in
`miner/engy_miner.py`). A serve started without the flags still returns correct
structured tool calls to buyers. Upstream's "0 of 100 tool-call requests
succeeded" measurement describes a serve consumed through the OpenAI route.

So there is no reason to restart a healthy serve just to add them — the model
reload costs real downtime and buys nothing. They apply at the next restart.
Override with `TOOL_CALL_PARSER` / `REASONING_PARSER` in `.env.miner` if you
serve a different model.

---

## Everyday cheatsheet

| Goal | Command |
|------|---------|
| Start | `./miner/run up` |
| Stop | `./miner/run down` |
| Health | `./miner/run status` |
| Logs | `./miner/run logs` |
| Serve only | `./miner/run serve` |
| Miner only | `./miner/run miner` |
| Re-check host | `./miner/run doctor` |

Logs live under `$HOME/.engy-miner/logs/` (`serve.log`, `miner.log`).

---

## What “good” looks like

1. `./miner/run status` → serve **OK**, miner **running**, GPUs busy under load.
2. Miner log contains **`ADMITTED`** (not `DENIED`).
3. After probes pass, you appear on [provider.engy.ai](https://provider.engy.ai) miners / epoch boards.
4. Success rate stays near **100%**. One failed gate (accept / latency / cheat) can zero your epoch score.

---

## Common problems

| Symptom | Fix |
|---------|-----|
| `MINER_KEY is required` | `./miner/run configure` and paste the key |
| Not enough GPUs | Confirm `nvidia-smi` shows 8 cards; or change `MINER_PROFILE` |
| Model download fails | Check disk space + network; set `CHECKPOINT` to a writable path |
| Serve never becomes ready | `./miner/run logs serve` — often OOM or wrong `TP_SIZE` |
| `DENIED` | Bad/expired key, or model_root mismatch — use the official FP8 checkpoint |
| Buyers get `<tool_call>` markup as text, `tool_calls: null` | Miner-side parsing failed — check the model emits `<tool_call>` XML, not the serve flags |
| Gateway rejects your concurrency | `MAX_INFLIGHT` below 8 — raise it and `MAX_RUNNING_REQUESTS` to match |
| Score stays 0 | Still on probe traffic, or a quality gate failed — check provider UI |

---

## Security notes

- Keep `.env.miner` private (`MINER_KEY` is your identity).
- Scripts bind sglang to **`127.0.0.1`** only (gateway talks to the miner over the outbound websocket — you do **not** need to open inbound ports for the miner).
- Do not commit `.env.miner` to git.

---

## Deeper docs

- Protocol / scoring: [SN53_ONE_PAGER.md](SN53_ONE_PAGER.md)
- Raw miner details: [MINER.md](MINER.md)
- Full workflow + code map: [VALIDATOR_MINER_WORKFLOW.md](VALIDATOR_MINER_WORKFLOW.md)
