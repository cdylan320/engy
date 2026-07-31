#!/usr/bin/env python3
"""engy miner dashboard — live join of epoch leaderboard + provider hardware.

Serves a single-page UI and JSON API that scrape public Engy pages:
  https://provider.engy.ai/epochs/<n>
  https://engy.ai/providers

No auth required for the public boards. Dashboard workers pages need login
and are linked out, not scraped.
"""
from __future__ import annotations

import json
import os
import re
import threading
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

ROOT = Path(__file__).resolve().parent
STATIC = ROOT / "static"
DATA = ROOT / "data"
SNAP_PATH = DATA / "snapshots.json"
FIRST_SEEN_PATH = DATA / "first_seen.json"
FOCUS_DEFAULT = os.environ.get(
    "ENGY_FOCUS_HOTKEY",
    "5CwD62X14s5VLCznDJTVEHLtczAKjEfu8oCazFZghRvU2LGi",
)
PORT = int(os.environ.get("ENGY_DASH_PORT", "8787"))
REFRESH_S = int(os.environ.get("ENGY_DASH_REFRESH_S", "45"))
UA = "engy-miner-dashboard/1.0 (+local; public read-only)"

_lock = threading.Lock()
_cache: dict = {"ok": False, "error": "warming up", "fetched_at": None}
_stop = threading.Event()


def _get(url: str, *, rsc_path: str | None = None) -> str:
    headers = {"User-Agent": UA, "Accept": "*/*"}
    if rsc_path is not None:
        headers["RSC"] = "1"
        headers["Next-Url"] = rsc_path
    req = urllib.request.Request(url, headers=headers)
    with urllib.request.urlopen(req, timeout=45) as resp:
        return resp.read().decode("utf-8", "replace")


def _num(s: str) -> float:
    return float(str(s).replace(",", "").replace("%", "").strip() or 0)


def _parse_epoch_meta(html: str) -> dict:
    windows = re.findall(r"(2026-\d{2}-\d{2} \d{2}:\d{2}) UTC", html)
    progress = re.findall(r"([\d.]+)% into epoch", html)
    current = re.search(
        r'class="n">(\d+)</div>\s*<div class="l">current epoch</div>', html
    )
    to_next = re.search(
        r'class="n">([^<]+)</div>\s*<div class="l">to next epoch</div>', html
    )
    active = re.search(
        r'class="n">([\d,]+)</div>\s*<div class="l">active miners', html
    )
    reqs = re.search(
        r'class="n">([\d,]+)</div>\s*<div class="l">requests \(epoch', html
    )
    start = end = None
    if len(windows) >= 2:
        start = windows[0]
        end = windows[1]
    return {
        "epoch": int(current.group(1)) if current else None,
        "start_utc": start,
        "end_utc": end,
        "progress_pct": float(progress[0]) if progress else None,
        "to_next": to_next.group(1).strip() if to_next else None,
        "active_miners": int(active.group(1).replace(",", "")) if active else None,
        "epoch_requests": int(reqs.group(1).replace(",", "")) if reqs else None,
    }


def _parse_leaderboard(rsc: str) -> list[dict]:
    rows: list[dict] = []
    for m in re.finditer(
        r'"tr","(mnr-[a-f0-9]+):([^"]+)",\{"children":\[\["\$","td",null,'
        r'\{"title":"([^"]+)","children":\["([^"]+)"',
        rsc,
    ):
        mid, model, hotkey, short = m.group(1), m.group(2), m.group(3), m.group(4)
        chunk = rsc[m.end() : m.end() + 1400]
        nums = re.findall(r'"children":"([0-9,.%]+)"', chunk)
        if len(nums) < 5:
            continue
        score = _num(nums[3])
        rows.append(
            {
                "provider_id": mid,
                "model": model,
                "hotkey": hotkey,
                "short": short,
                "requests": int(_num(nums[0])),
                "success": _num(nums[1]),
                "tokens": int(_num(nums[2])),
                "score": int(score),
                "weight_pct": _num(nums[4]),
            }
        )
    # de-dupe by provider_id keeping first (rank order)
    seen: set[str] = set()
    out = []
    for r in rows:
        if r["provider_id"] in seen:
            continue
        seen.add(r["provider_id"])
        out.append(r)
    for i, r in enumerate(out, 1):
        r["rank"] = i
    return out


def _parse_providers(rsc: str) -> dict[str, dict]:
    providers: dict[str, dict] = {}
    for m in re.finditer(
        r'\{"id":"(mnr-[a-f0-9]+)","name":"[^"]+","subnet":(true|false),'
        r'"model":"([^"]+)","hw":"([^"]+)","hwMix":(\[.*?\]),"nodes":(\d+),'
        r'"gpus":(\d+),"inflight":(\d+),"maxInflight":(\d+),'
        r'"p50TtftS":([0-9.eE+-]+),"tps":([0-9.eE+-]+),"peakTps":([0-9.eE+-]+)',
        rsc,
    ):
        providers[m.group(1)] = {
            "provider_id": m.group(1),
            "subnet": m.group(2) == "true",
            "model": m.group(3),
            "hardware": m.group(4),
            "hw_mix": json.loads(m.group(5)),
            "nodes": int(m.group(6)),
            "gpus": int(m.group(7)),
            "inflight": int(m.group(8)),
            "max_inflight": int(m.group(9)),
            "ttft_s": float(m.group(10)),
            "single_tps": float(m.group(11)),
            "throughput_tps": float(m.group(12)),
        }
    return providers


def _load_snaps() -> list[dict]:
    if not SNAP_PATH.exists():
        return []
    try:
        return json.loads(SNAP_PATH.read_text())
    except Exception:
        return []


def _save_snaps(snaps: list[dict]) -> None:
    DATA.mkdir(parents=True, exist_ok=True)
    SNAP_PATH.write_text(json.dumps(snaps[-48:], indent=2))  # ~36h @ 45s


def _load_first_seen() -> dict:
    if not FIRST_SEEN_PATH.exists():
        return {}
    try:
        return json.loads(FIRST_SEEN_PATH.read_text())
    except Exception:
        return {}


def _save_first_seen(db: dict) -> None:
    DATA.mkdir(parents=True, exist_ok=True)
    FIRST_SEEN_PATH.write_text(json.dumps(db, indent=2, sort_keys=True))


def _hw_chip(hw: str | None) -> str:
    """Chip family without cluster size (fallback)."""
    u = (hw or "").upper()
    checks = [
        ("H200 NVL", ("H200 NVL",)),
        ("H200", ("H200",)),
        ("H100", ("H100",)),
        ("L40S", ("L40S",)),
        ("5090", ("5090",)),
        ("4090", ("4090",)),
        ("PRO6000 Max-Q", ("MAX-Q",)),
        ("PRO6000 Server", ("SERVER EDITION",)),
        ("PRO6000 WS", ("WORKSTATION EDITION", "RTX PRO 6000", "PRO 6000")),
    ]
    for name, keys in checks:
        if any(k in u for k in keys):
            return name
    return "Other"


def _hw_family(hw: str | None) -> str:
    """Cluster profile, e.g. 8×5090 / 4×4090 / 1×PRO6000 Max-Q.

    Engy labels machines as '8x NVIDIA GeForce RTX 5090' even when a
    provider runs many such nodes — we key off that per-node shape.
    """
    raw = (hw or "").strip()
    if not raw:
        return "Other"
    u = raw.upper()
    m = re.match(r"^\s*(\d+)\s*[xX×]\s*", raw)
    n = int(m.group(1)) if m else None
    chip = _hw_chip(raw)
    if n is not None and chip != "Other":
        return f"{n}×{chip}"
    # Bare tags like '8x4090' with no NVIDIA fluff
    m2 = re.search(r"(\d+)\s*[xX×]\s*(5090|4090)\b", u)
    if m2:
        return f"{m2.group(1)}×{m2.group(2)}"
    return chip


def _elapsed_hours(meta: dict) -> float:
    start = meta.get("start_utc")
    if not start:
        return 24.0
    try:
        t0 = datetime.strptime(start, "%Y-%m-%d %H:%M").replace(tzinfo=timezone.utc)
        return max((datetime.now(timezone.utc) - t0).total_seconds() / 3600.0, 0.25)
    except ValueError:
        return 24.0


def _remaining_hours(meta: dict) -> float | None:
    end = meta.get("end_utc")
    if not end:
        return None
    try:
        t1 = datetime.strptime(end, "%Y-%m-%d %H:%M").replace(tzinfo=timezone.utc)
        return max((t1 - datetime.now(timezone.utc)).total_seconds() / 3600.0, 0.0)
    except ValueError:
        return None


def _rate_map(snaps: list[dict], meta: dict) -> dict[str, float]:
    """hotkey -> score/hour, preferring a ≥10min rolling window."""
    rates: dict[str, float] = {}
    if len(snaps) >= 2:
        cur = snaps[-1]
        prev = None
        for candidate in reversed(snaps[:-1]):
            if cur["ts"] - candidate["ts"] >= 600:
                prev = candidate
                break
        if prev is None and cur["ts"] - snaps[-2]["ts"] >= 120:
            prev = snaps[-2]
        if prev is not None:
            dt_h = max((cur["ts"] - prev["ts"]) / 3600.0, 1e-6)
            prev_s = {m["hotkey"]: m["score"] for m in prev.get("miners", [])}
            cur_s = {m["hotkey"]: m["score"] for m in cur.get("miners", [])}
            for hk, sc in cur_s.items():
                if hk in prev_s:
                    r = (sc - prev_s[hk]) / dt_h
                    if r > 1:
                        rates[hk] = r
    elapsed = _elapsed_hours(meta)
    if snaps:
        for m in snaps[-1].get("miners", []):
            rates.setdefault(m["hotkey"], m["score"] / elapsed)
    return rates


def _annotate_first_seen(
    miners: list[dict], epoch: int, meta: dict, snaps_this_epoch: int
) -> None:
    """Attach entered/first_seen fields. Engy does not publish join time publicly."""
    db = _load_first_seen()
    now = datetime.now(timezone.utc)
    epoch_start_iso = None
    if meta.get("start_utc"):
        try:
            epoch_start_iso = (
                datetime.strptime(meta["start_utc"], "%Y-%m-%d %H:%M")
                .replace(tzinfo=timezone.utc)
                .isoformat()
            )
        except ValueError:
            pass
    changed = False
    for m in miners:
        key = f"{epoch}:{m['hotkey']}"
        if key not in db:
            # Engy does not publish join time. If a miner already has score when we
            # first observe them mid-epoch, they were almost certainly active
            # since (or near) epoch open — stamp epoch start as a lower bound.
            if m.get("score", 0) > 0 and epoch_start_iso and _elapsed_hours(meta) > 1:
                db[key] = {
                    "ts": epoch_start_iso,
                    "source": "estimated_present_since_epoch_open",
                    "score_at_seen": m["score"],
                }
            elif snaps_this_epoch <= 1 and epoch_start_iso:
                db[key] = {
                    "ts": epoch_start_iso,
                    "source": "present_at_epoch_open_or_before_radar",
                    "score_at_seen": m["score"],
                }
            else:
                db[key] = {
                    "ts": now.isoformat(),
                    "source": "first_observed_by_radar",
                    "score_at_seen": m["score"],
                }
            changed = True
        else:
            # One-time repair: early radar stamped everyone "now" mid-epoch.
            info = db[key]
            if (
                info.get("source") == "first_observed_by_radar"
                and m.get("score", 0) > 10000
                and epoch_start_iso
                and _elapsed_hours(meta) > 6
            ):
                try:
                    seen = datetime.fromisoformat(info["ts"])
                    if seen.tzinfo is None:
                        seen = seen.replace(tzinfo=timezone.utc)
                    # If first-seen is recent relative to epoch length, rewrite.
                    if (now - seen).total_seconds() < 6 * 3600:
                        db[key] = {
                            "ts": epoch_start_iso,
                            "source": "estimated_present_since_epoch_open",
                            "score_at_seen": info.get("score_at_seen", m["score"]),
                        }
                        changed = True
                except ValueError:
                    pass
        info = db[key]
        m["entered_at"] = info["ts"]
        m["entered_source"] = info["source"]
        try:
            t = datetime.fromisoformat(info["ts"])
            if t.tzinfo is None:
                t = t.replace(tzinfo=timezone.utc)
            m["entered_age_hours"] = round(
                (now - t).total_seconds() / 3600.0, 2
            )
        except ValueError:
            m["entered_age_hours"] = None
    if changed:
        # Drop other epochs to keep file small
        keep = {k: v for k, v in db.items() if k.startswith(f"{epoch}:")}
        _save_first_seen(keep)


def _median(vals: list[float]) -> float:
    if not vals:
        return 0.0
    s = sorted(vals)
    return s[len(s) // 2]


def _build_suggestion(
    miners: list[dict],
    focus_hotkey: str,
    places: int,
    snaps: list[dict],
    meta: dict,
) -> dict:
    """Data-driven hardware advice — no LLM. Uses measured score/hour ÷ GPUs."""
    me = next((m for m in miners if m["hotkey"] == focus_hotkey), None)
    if me is None:
        return {"ok": False, "reason": "focus miner missing"}

    target_rank = max(1, me["rank"] - places)
    target = miners[target_rank - 1]
    gap = max(0, target["score"] - me["score"])
    rates = _rate_map(snaps, meta)
    my_rate = rates.get(focus_hotkey, me["score"] / _elapsed_hours(meta))
    tgt_rate = rates.get(target["hotkey"], target["score"] / _elapsed_hours(meta))

    # Per-family efficiency from miners with known GPU counts.
    families: dict[str, list[dict]] = {}
    for m in miners:
        gpus = int(m.get("gpus") or 0)
        if gpus <= 0:
            continue
        fam = _hw_family(m.get("hardware"))
        rate = rates.get(m["hotkey"], m["score"] / _elapsed_hours(meta))
        families.setdefault(fam, []).append(
            {
                "hotkey": m["hotkey"],
                "rank": m["rank"],
                "gpus": gpus,
                "nodes": int(m.get("nodes") or 0),
                "hardware": m.get("hardware"),
                "rate": rate,
                "rate_per_gpu": rate / gpus,
                "score": m["score"],
            }
        )

    fam_stats = []
    for fam, rows in families.items():
        rpg = [r["rate_per_gpu"] for r in rows]
        gpus = [r["gpus"] for r in rows]
        # Prefer families with enough samples for confidence.
        fam_stats.append(
            {
                "family": fam,
                "samples": len(rows),
                "median_score_per_gpu_hour": round(_median(rpg), 1),
                "p75_score_per_gpu_hour": round(
                    sorted(rpg)[min(len(rpg) - 1, int(len(rpg) * 0.75))], 1
                ),
                "median_gpus": int(_median([float(g) for g in gpus])),
                "best_rank": min(r["rank"] for r in rows),
                "confidence": (
                    "high" if len(rows) >= 5 else ("medium" if len(rows) >= 2 else "low")
                ),
            }
        )
    fam_stats.sort(key=lambda x: -x["median_score_per_gpu_hour"])

    remaining = _remaining_hours(meta)
    # Plan horizons: catch within 24h if possible, else remaining epoch.
    horizons = []
    if remaining and remaining > 1:
        horizons.append(("epoch_end", remaining))
    horizons.append(("24h", 24.0))
    horizons.append(("72h", 72.0))

    my_gpus = int(me.get("gpus") or 1)
    my_fam = _hw_family(me.get("hardware"))
    my_rpg = my_rate / max(my_gpus, 1)

    plans = []
    for fam in fam_stats:
        rpg = fam["median_score_per_gpu_hour"]
        if rpg <= 1:
            continue
        for label, hours in horizons:
            # Rate needed so that in `hours` we close the gap while target also grows.
            needed_rate = tgt_rate + (gap / hours if hours > 0 else gap)
            extra_rate = max(0.0, needed_rate - my_rate)
            extra_gpus = int((extra_rate / rpg) + 0.999) if extra_rate > 0 else 0
            # Cluster size: use that family's typical nodes packing (gpus per node).
            med_gpus = max(fam["median_gpus"], 1)
            # Infer GPUs/machine from a typical hardware string in this family.
            sample_hw = next(
                (r["hardware"] for r in families[fam["family"]] if r.get("hardware")),
                "",
            )
            m_count = re.match(r"\s*(\d+)\s*x\s", sample_hw or "", re.I)
            gpus_per_node = int(m_count.group(1)) if m_count else 1
            if gpus_per_node < 1:
                gpus_per_node = 1
            nodes = int((extra_gpus + gpus_per_node - 1) // gpus_per_node) if extra_gpus else 0
            plans.append(
                {
                    "family": fam["family"],
                    "horizon": label,
                    "horizon_hours": round(hours, 1),
                    "extra_gpus": extra_gpus,
                    "extra_nodes": nodes,
                    "gpus_per_node_assumed": gpus_per_node,
                    "assumed_score_per_gpu_hour": rpg,
                    "needed_score_per_hour": round(needed_rate, 1),
                    "confidence": fam["confidence"],
                    "samples": fam["samples"],
                }
            )

    # Best plans: minimize extra_gpus among high/medium confidence, prefer faster hardware.
    def plan_key(p):
        conf = {"high": 0, "medium": 1, "low": 2}[p["confidence"]]
        return (conf, p["extra_gpus"], -p["assumed_score_per_gpu_hour"])

    # Primary recommendation: catch within epoch if possible with high-conf family
    primary = None
    for prefer_horizon in ("epoch_end", "24h", "72h"):
        cands = [
            p
            for p in plans
            if p["horizon"] == prefer_horizon and p["confidence"] in ("high", "medium")
        ]
        if cands:
            primary = sorted(cands, key=plan_key)[0]
            break
    if primary is None and plans:
        primary = sorted(plans, key=plan_key)[0]

    # Show profile rows (8×5090, 4×4090, …). Prefer fastest, but always
    # keep common rental profiles visible even if they rank lower.
    featured = {
        "8×5090",
        "8×4090",
        "4×5090",
        "4×4090",
        "2×5090",
        "1×PRO6000 Max-Q",
        "1×PRO6000 WS",
        "8×PRO6000 WS",
    }
    by_name = {f["family"]: f for f in fam_stats}
    top_grow = list(fam_stats[:12])
    for name in featured:
        row = by_name.get(name)
        if row and row not in top_grow:
            top_grow.append(row)
    top_grow.sort(key=lambda x: -x["median_score_per_gpu_hour"])

    same_fam = next((f for f in fam_stats if f["family"] == my_fam), None)
    scale_same = None
    if same_fam and same_fam["median_score_per_gpu_hour"] > 1:
        rpg = same_fam["median_score_per_gpu_hour"]
        # Use your own observed rpg if better calibrated
        use_rpg = max(my_rpg, rpg * 0.5)  # don't assume brand-new cards beat yours wildly if you're low
        # Prefer family median for *added* capacity (new machines tend toward median)
        use_rpg = same_fam["median_score_per_gpu_hour"]
        hours = remaining if remaining and remaining > 1 else 24.0
        needed_rate = tgt_rate + gap / hours
        extra = max(0.0, needed_rate - my_rate)
        extra_gpus = int(extra / use_rpg + 0.999) if extra > 0 else 0
        scale_same = {
            "family": my_fam,
            "extra_gpus": extra_gpus,
            "extra_nodes": extra_gpus,  # Max-Q / workstation usually 1 gpu/node
            "horizon_hours": round(hours, 1),
            "note": "Scale your current hardware family using that family's median score/GPU/hour",
        }

    summary_lines = []
    if primary:
        summary_lines.append(
            f"Fastest measured path to #{target_rank}: add ~{primary['extra_nodes']}× "
            f"{primary['family']} "
            f"({primary['extra_gpus']} GPUs) to catch in ~{primary['horizon_hours']}h "
            f"(confidence {primary['confidence']}, n={primary['samples']})."
        )
    if scale_same:
        summary_lines.append(
            f"Same-hardware path: add ~{scale_same['extra_nodes']} more "
            f"{my_fam} GPU(s) over ~{scale_same['horizon_hours']}h."
        )
    if top_grow:
        summary_lines.append(
            "Highest score/GPU/hour families right now: "
            + ", ".join(
                f"{f['family']} ({f['median_score_per_gpu_hour']:,.0f}/gpu/h, n={f['samples']})"
                for f in top_grow[:3]
            )
            + "."
        )

    return {
        "ok": True,
        "method": "empirical_score_per_gpu_hour",
        "llm": False,
        "note": (
            "Suggestions use live leaderboard score growth ÷ GPU count. "
            "No LLM — deterministic from measured rates. Accuracy rises after "
            "the radar has ≥10 minutes of snapshots."
        ),
        "you": {
            "rank": me["rank"],
            "family": my_fam,
            "gpus": my_gpus,
            "nodes": me.get("nodes"),
            "score_per_hour": round(my_rate, 1),
            "score_per_gpu_hour": round(my_rpg, 1),
            "hardware": me.get("hardware"),
        },
        "target": {
            "rank": target_rank,
            "places": places,
            "short": target["short"],
            "gap_score": gap,
            "score_per_hour": round(tgt_rate, 1),
        },
        "hardware_leaderboard": top_grow,
        "primary": primary,
        "scale_current_family": scale_same,
        "alt_plans": sorted(
            [p for p in plans if p["horizon"] == (primary or {}).get("horizon", "24h")],
            key=plan_key,
        )[:6],
        "summary": summary_lines,
    }


def _eta_climb(
    miners: list[dict],
    focus_hotkey: str,
    places: int,
    snaps: list[dict],
    meta: dict | None = None,
) -> dict:
    """ETA to climb `places` ranks (e.g. 59 → 54 when places=5)."""
    if not miners:
        return {"reachable": False, "reason": "no miners"}
    me = next((m for m in miners if m["hotkey"] == focus_hotkey), None)
    if me is None:
        return {"reachable": False, "reason": "focus hotkey not on leaderboard"}

    places = max(1, int(places))
    target_rank = me["rank"] - places
    if target_rank < 1:
        return {
            "reachable": True,
            "already": True,
            "rank": me["rank"],
            "places": places,
            "target_rank": 1,
            "target": 1,
            "eta_hours": 0,
            "message": f"Already near the top — cannot climb {places} more places",
        }

    target = miners[target_rank - 1]
    gap = max(0, target["score"] - me["score"])
    meta = meta or {}

    my_rate = tgt_rate = None
    method = "epoch-average"
    if len(snaps) >= 2:
        # Prefer the oldest snap that is at least ~10 minutes back, else last-2.
        cur = snaps[-1]
        prev = None
        for candidate in reversed(snaps[:-1]):
            if cur["ts"] - candidate["ts"] >= 600:
                prev = candidate
                break
        if prev is None:
            prev = snaps[-2]
        dt_h = max((cur["ts"] - prev["ts"]) / 3600.0, 1e-6)
        prev_scores = {m["hotkey"]: m["score"] for m in prev.get("miners", [])}
        cur_scores = {m["hotkey"]: m["score"] for m in cur.get("miners", [])}
        if (
            dt_h >= 0.15
            and focus_hotkey in prev_scores
            and focus_hotkey in cur_scores
            and target["hotkey"] in prev_scores
            and target["hotkey"] in cur_scores
        ):
            my_rate = (cur_scores[focus_hotkey] - prev_scores[focus_hotkey]) / dt_h
            tgt_rate = (cur_scores[target["hotkey"]] - prev_scores[target["hotkey"]]) / dt_h
            # Ignore near-zero windows (no traffic between polls) — fall back.
            if my_rate > 1 or tgt_rate > 1:
                method = "rolling"
            else:
                my_rate = tgt_rate = None

    if my_rate is None or tgt_rate is None:
        start = meta.get("start_utc")
        if start:
            try:
                t0 = datetime.strptime(start, "%Y-%m-%d %H:%M").replace(tzinfo=timezone.utc)
                elapsed_h = max(
                    (datetime.now(timezone.utc) - t0).total_seconds() / 3600.0, 0.25
                )
            except ValueError:
                elapsed_h = 24.0
        else:
            elapsed_h = 24.0
        my_rate = me["score"] / elapsed_h
        tgt_rate = target["score"] / elapsed_h
        method = "epoch-average"

    rel = my_rate - tgt_rate
    out = {
        "reachable": rel > 0 and gap >= 0,
        "already": False,
        "rank": me["rank"],
        "places": places,
        "target_rank": target_rank,
        "target": target_rank,  # UI compat
        "gap_score": gap,
        "my_score_per_hour": round(my_rate, 1),
        "target_score_per_hour": round(tgt_rate, 1),
        "relative_score_per_hour": round(rel, 1),
        "method": method,
        "target_hotkey": target["hotkey"],
        "target_short": target["short"],
        "target_score": target["score"],
        "my_score": me["score"],
    }
    if gap == 0:
        out["reachable"] = True
        out["already"] = True
        out["eta_hours"] = 0
        out["message"] = f"Tied with #{target_rank} — one more token edges you up"
        return out
    if rel <= 0:
        out["eta_hours"] = None
        out["message"] = (
            f"Need +{gap:,.0f} score to reach #{target_rank} ({target['short']}), "
            f"but your pace ({my_rate:,.0f}/h) is not faster than theirs ({tgt_rate:,.0f}/h)."
        )
        return out

    eta_h = gap / rel
    out["eta_hours"] = round(eta_h, 2)
    end = meta.get("end_utc")
    remaining_h = None
    if end:
        try:
            t1 = datetime.strptime(end, "%Y-%m-%d %H:%M").replace(tzinfo=timezone.utc)
            remaining_h = max((t1 - datetime.now(timezone.utc)).total_seconds() / 3600.0, 0)
        except ValueError:
            pass
    out["epoch_remaining_hours"] = round(remaining_h, 2) if remaining_h is not None else None

    days, rem = divmod(eta_h, 24)
    hrs = int(rem)
    mins = int((rem - hrs) * 60)
    if days >= 1:
        human = f"{int(days)}d {hrs}h"
    elif hrs >= 1:
        human = f"{hrs}h {mins}m"
    else:
        human = f"{max(mins, 1)}m"

    if remaining_h is not None and eta_h > remaining_h:
        out["reachable_this_epoch"] = False
        out["message"] = (
            f"~{human} to climb {places} places (#{me['rank']} → #{target_rank}), "
            f"longer than the ~{remaining_h:.1f}h left in this epoch."
        )
    else:
        out["reachable_this_epoch"] = True
        out["message"] = (
            f"~{human} to climb {places} places: #{me['rank']} → #{target_rank} "
            f"(pass {target['short']}) at current catch-up pace"
        )
    return out


def refresh() -> None:
    global _cache
    try:
        epochs_html = _get("https://provider.engy.ai/epochs")
        meta = _parse_epoch_meta(epochs_html)
        epoch = meta.get("epoch") or 7
        board_rsc = _get(
            f"https://provider.engy.ai/epochs/{epoch}",
            rsc_path=f"/epochs/{epoch}",
        )
        miners = _parse_leaderboard(board_rsc)
        prov_rsc = _get("https://engy.ai/providers", rsc_path="/providers")
        providers = _parse_providers(prov_rsc)

        joined = []
        for m in miners:
            p = providers.get(m["provider_id"], {})
            joined.append({**m, **{k: v for k, v in p.items() if k != "model"}})

        # keep provider-only rows that have no epoch score yet? skip — user asked for miners by epochs
        focus = FOCUS_DEFAULT
        me = next((m for m in joined if m["hotkey"] == focus), None)

        snap = {
            "ts": time.time(),
            "epoch": epoch,
            "miners": [
                {"hotkey": m["hotkey"], "score": m["score"], "rank": m["rank"]}
                for m in joined
            ],
        }
        snaps = _load_snaps()
        if not snaps or snap["ts"] - snaps[-1]["ts"] >= 30:
            snaps.append(snap)
            _save_snaps(snaps)

        snaps_epoch = [s for s in snaps if s.get("epoch") == epoch]
        _annotate_first_seen(joined, epoch, meta, len(snaps_epoch))
        me = next((m for m in joined if m["hotkey"] == focus), None)

        eta = _eta_climb(joined, focus, 5, snaps, meta)
        suggestion = _build_suggestion(joined, focus, 5, snaps, meta)

        payload = {
            "ok": True,
            "error": None,
            "fetched_at": datetime.now(timezone.utc).isoformat(),
            "sources": {
                "epochs": "https://provider.engy.ai/epochs",
                "leaderboard": f"https://provider.engy.ai/epochs/{epoch}",
                "providers": "https://engy.ai/providers",
            },
            "meta": meta,
            "focus_hotkey": focus,
            "you": me,
            "eta_rank5": eta,  # climb +5 places (legacy key name)
            "suggestion": suggestion,
            "miners": joined,
            "provider_count": len(providers),
            "miner_count": len(joined),
            "refresh_s": REFRESH_S,
        }
        with _lock:
            _cache = payload
        print(
            f"[dash] epoch={epoch} miners={len(joined)} providers={len(providers)} "
            f"you_rank={me['rank'] if me else '-'} eta={eta.get('eta_hours')}",
            flush=True,
        )
    except Exception as e:
        with _lock:
            _cache = {
                **_cache,
                "ok": False,
                "error": f"{type(e).__name__}: {e}",
                "fetched_at": datetime.now(timezone.utc).isoformat(),
            }
        print(f"[dash] refresh failed: {e}", flush=True)


def _poller() -> None:
    while not _stop.is_set():
        refresh()
        _stop.wait(REFRESH_S)


class Handler(BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):  # quieter
        pass

    def _send(self, code: int, body: bytes, ctype: str) -> None:
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):  # noqa: N802
        path = urlparse(self.path).path
        if path in ("/", "/index.html"):
            html = (STATIC / "index.html").read_bytes()
            return self._send(200, html, "text/html; charset=utf-8")
        if path == "/api/snapshot":
            qs = parse_qs(urlparse(self.path).query)
            focus = (qs.get("focus") or [None])[0]
            with _lock:
                data = dict(_cache)
            if focus and data.get("ok") and data.get("miners"):
                data["focus_hotkey"] = focus
                data["you"] = next(
                    (m for m in data["miners"] if m["hotkey"] == focus), None
                )
                snaps = _load_snaps()
                places = int((qs.get("places") or ["5"])[0])
                data["eta_rank5"] = _eta_climb(
                    data["miners"], focus, places, snaps, data.get("meta") or {}
                )
                data["suggestion"] = _build_suggestion(
                    data["miners"], focus, places, snaps, data.get("meta") or {}
                )
            body = json.dumps(data).encode()
            return self._send(200, body, "application/json")
        if path == "/api/health":
            return self._send(200, b'{"ok":true}', "application/json")
        return self._send(404, b"not found", "text/plain")


def main() -> None:
    DATA.mkdir(parents=True, exist_ok=True)
    print(f"[dash] starting on http://127.0.0.1:{PORT}", flush=True)
    print(f"[dash] focus={FOCUS_DEFAULT}", flush=True)
    t = threading.Thread(target=_poller, daemon=True)
    t.start()
    # first refresh happens in poller; also kick one sync for faster first paint
    httpd = ThreadingHTTPServer(("0.0.0.0", PORT), Handler)
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        _stop.set()
        httpd.shutdown()


if __name__ == "__main__":
    main()
