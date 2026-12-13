"""Estimated API cost calculator for Antigravity CLI sessions.

Prefers native ``cost.total_usd`` from the statusLine payload when present;
otherwise estimates cumulative session cost from ``transcript.jsonl`` using
per-step token counts and model rates, with an atomic per-session disk cache.
"""

from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from agy_hud.config import get_agy_cli_dir
from agy_hud.transcript import resolve_transcript_path

MAX_CACHED_SESSIONS = 32

# USD per 1M tokens: (input, output, cache_read, cache_write)
MODEL_PRICING: list[tuple[re.Pattern[str], tuple[float, float, float, float]]] = [
    (re.compile(r"4[-_ ]hydrogen", re.I), (1.50, 7.50, 0.075, 1.50)),
    (re.compile(r"4[-_ ]neon", re.I), (3.00, 15.00, 0.15, 3.00)),
    (re.compile(r"4[-_ ]carbon", re.I), (4.00, 20.00, 0.20, 4.00)),
    (re.compile(r"4[-_ ]argon", re.I), (2.00, 10.00, 0.10, 2.00)),
    (re.compile(r"opus[-_ ]?5[.-]5", re.I), (4.00, 20.00, 0.20, 5.00)),
    (re.compile(r"sonnet[-_ ]?5[.-]5", re.I), (2.00, 10.00, 0.10, 2.50)),
    (re.compile(r"opus", re.I), (5.00, 25.00, 0.50, 6.25)),
    (re.compile(r"sonnet", re.I), (3.00, 15.00, 0.30, 3.75)),
    (re.compile(r"haiku", re.I), (0.80, 4.00, 0.08, 1.00)),
    (re.compile(r"flash", re.I), (0.30, 2.50, 0.03, 0.30)),
]
DEFAULT_RATES: tuple[float, float, float, float] = (1.50, 7.50, 0.075, 1.50)


@dataclass(frozen=True)
class CostEstimate:
    usd: float
    estimated: bool = True


def rates_for_model(name: str) -> tuple[float, float, float, float]:
    """Return (input, output, cache_read, cache_write) USD per 1M tokens."""
    if not name:
        return DEFAULT_RATES
    for pattern, rates in MODEL_PRICING:
        if pattern.search(name):
            return rates
    return DEFAULT_RATES


def get_cost_cache_path() -> Path:
    return get_agy_cli_dir() / ".agy-hud-cost.json"


def _load_cache(cache_path: Path) -> dict[str, dict[str, Any]]:
    try:
        loaded = json.loads(cache_path.read_text(encoding="utf-8"))
        if isinstance(loaded, dict):
            return {
                str(k): v
                for k, v in loaded.items()
                if isinstance(v, dict) and isinstance(v.get("sig"), str)
            }
    except Exception:
        pass
    return {}


def _save_cache(cache_path: Path, cache: dict[str, dict[str, Any]]) -> None:
    try:
        if len(cache) > MAX_CACHED_SESSIONS:
            for old_key in list(cache.keys())[:-MAX_CACHED_SESSIONS]:
                cache.pop(old_key, None)
        cache_path.parent.mkdir(parents=True, exist_ok=True)
        tmp = cache_path.with_suffix(f".tmp.{os.getpid()}")
        tmp.write_text(json.dumps(cache), encoding="utf-8")
        os.replace(tmp, cache_path)
    except Exception:
        pass


def estimate_from_transcript(
    path: Path,
    fallback_model: str = "",
    *,
    cache_path: Path | None = None,
) -> float:
    """Compute cumulative estimated API cost (USD) across a transcript.jsonl file."""
    try:
        st = path.stat()
    except OSError:
        return 0.0

    cpath = cache_path or get_cost_cache_path()
    path_key = str(path)
    sig = f"{st.st_size}|{st.st_mtime_ns}"
    cache = _load_cache(cpath)
    entry = cache.get(path_key)
    if entry and entry.get("sig") == sig:
        try:
            return float(entry.get("usd") or 0.0)
        except (TypeError, ValueError):
            pass

    by_step: dict[Any, tuple[str, int, int, int, int]] = {}
    idx_fallback = 0
    try:
        with path.open("r", encoding="utf-8", errors="replace") as f:
            for line in f:
                if '"PLANNER_RESPONSE"' not in line and '"CHECKPOINT"' not in line:
                    continue
                try:
                    row = json.loads(line)
                except Exception:
                    continue
                if row.get("type") not in ("PLANNER_RESPONSE", "CHECKPOINT"):
                    continue
                step = row.get("step_index")
                if step is None:
                    idx_fallback += 1
                    step = f"_{idx_fallback}"
                model = str(row.get("model") or fallback_model)
                t_in = int(row.get("input_tokens") or 0)
                t_out = int(row.get("output_tokens") or 0)
                t_cr = int(row.get("cache_read_tokens") or row.get("cache_read_input_tokens") or 0)
                t_cw = int(row.get("cache_creation_tokens") or row.get("cache_creation_input_tokens") or 0)
                by_step[step] = (model, t_in, t_out, t_cr, t_cw)
    except OSError:
        return 0.0

    total_usd = 0.0
    for model, t_in, t_out, t_cr, t_cw in by_step.values():
        r_in, r_out, r_cr, r_cw = rates_for_model(model)
        total_usd += (t_in * r_in + t_out * r_out + t_cr * r_cr + t_cw * r_cw) / 1_000_000.0

    cache[path_key] = {"sig": sig, "usd": total_usd}
    _save_cache(cpath, cache)
    return total_usd


def estimate_session_cost(
    data: dict[str, Any],
    *,
    cache_path: Path | None = None,
) -> CostEstimate | None:
    """Resolve native or transcript-estimated session cost from a statusLine payload."""
    cost = data.get("cost")
    if isinstance(cost, dict):
        total = cost.get("total_usd")
        if isinstance(total, (int, float)) and total > 0:
            return CostEstimate(usd=float(total), estimated=bool(cost.get("estimated")))

    transcript = resolve_transcript_path(data)
    if transcript is None:
        return None

    model_obj = data.get("model")
    fallback_model = ""
    if isinstance(model_obj, dict):
        fallback_model = str(model_obj.get("id") or model_obj.get("display_name") or "")
    elif isinstance(model_obj, str):
        fallback_model = model_obj

    usd = estimate_from_transcript(transcript, fallback_model, cache_path=cache_path)
    if usd <= 0:
        return None
    return CostEstimate(usd=usd, estimated=True)


def format_cost(estimate: CostEstimate | None) -> str:
    """Format a CostEstimate for HUD display (e.g. '~$1.42' or '$0.004')."""
    if estimate is None or estimate.usd <= 0:
        return ""
    prefix = "~" if estimate.estimated else ""
    amt = f"${estimate.usd:.2f}" if estimate.usd >= 0.01 else f"${estimate.usd:.3f}"
    return f"{prefix}{amt}"
