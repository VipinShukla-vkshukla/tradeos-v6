"""
AI and empirical priors for intraday — advisory, never in the hot path.

THE LATENCY CONSTRAINT THAT SHAPES EVERYTHING HERE
---------------------------------------------------
Step 19's DeepSeek call took 88.6 seconds, measured. The intraday decision loop
runs every 15 seconds. An LLM cannot sit inside that loop under any
circumstances — by the time it answered, the setup it was asked about would be
six cycles stale, and a stop that needed acting on at 11:02:15 would be acted on
at 11:03:44.

So the AI runs OUT OF BAND, on the slow timer, over the setups already detected.
It produces a per-symbol verdict that the fast loop merely LOOKS UP. The
mechanical engines stay authoritative for what a setup is and where its levels
are; the AI only ever answers "given everything else happening today, is this
one worth your limited capital".

TWO INPUTS, DELIBERATELY DIFFERENT IN KIND
-------------------------------------------
  EMPIRICAL   v_intraday_engine_scorecard — how each engine has ACTUALLY
              resolved, net of costs. This is the ML component, and it is
              deliberately a simple empirical prior rather than a fitted model:
              the swing system's gradient-boosted model is untrainable because
              it needs 90 samples and has 70, and a per-engine hit rate needs no
              such threshold. It starts neutral and sharpens as outcomes accrue,
              so there is no cold-start problem to wait out.

  JUDGEMENT   DeepSeek, given the day's setups, the index state and the events.
              Asked to rank and to VETO, never to invent a setup — mechanical
              rules beat an LLM at pattern recognition on price, and the LLM
              beats them at noticing that four of today's five setups are the
              same sector bet wearing different tickers.

Both are advisory. Neither can create a setup, and neither can override the cost
model — a trade that does not clear its round trip is not tradeable no matter
how confident anything is about it.
"""

from __future__ import annotations

import json
import sys
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent))

from loguru import logger
from config import IST, get_supabase, cfg_bool, cfg_float, cfg_int, today_ist


@dataclass
class Advice:
    symbol: str
    strategy: str
    verdict: str            # PREFER | NEUTRAL | AVOID
    confidence_delta: float # applied to the engine's own confidence
    reason: str
    source: str             # ai | prior | blend
    at: datetime = field(default_factory=lambda: datetime.now(IST))


# ── Empirical prior ─────────────────────────────────────────────────────────

def engine_priors(sb=None, min_samples: int | None = None) -> dict[str, dict]:
    """
    Per-engine hit rate and net expectancy from resolved setups.

    Returns {} until an engine has enough resolved samples to say anything —
    reporting a 100% hit rate off two setups would be worse than silence,
    because it reads as evidence and is noise.
    """
    sb = sb or get_supabase()
    need = min_samples if min_samples is not None else cfg_int("intraday_prior_min_samples", 15)
    try:
        rows = (sb.table("v_intraday_engine_scorecard")
                  .select("strategy,setups,wins,losses,hit_rate_pct,avg_net_pct")
                  .execute().data or [])
    except Exception as e:
        logger.debug(f"  priors unavailable: {e}")
        return {}

    out: dict[str, dict] = {}
    for r in rows:
        resolved = int(r.get("wins") or 0) + int(r.get("losses") or 0)
        if resolved < need:
            continue
        out[r["strategy"]] = {
            "hit_rate": float(r.get("hit_rate_pct") or 0),
            "avg_net": float(r.get("avg_net_pct") or 0),
            "samples": resolved,
        }
    return out


def prior_adjustment(strategy: str, priors: dict[str, dict]) -> tuple[float, str]:
    """
    Confidence delta from an engine's realised record.

    Bounded hard. A strong record should tilt a decision, never dominate it —
    intraday regimes change, and an engine that worked for three weeks is not
    guaranteed to work today. The bound is what stops this becoming
    performance-chasing.
    """
    p = priors.get(strategy)
    if not p:
        return 0.0, ""
    cap = cfg_float("intraday_prior_max_delta", 0.12)
    # Centre on the break-even the cost model implies rather than on 50%: a 50%
    # hit rate at 2R is good, and treating it as neutral would understate it.
    edge = (p["avg_net"] / max(cfg_float("intraday_prior_net_scale", 0.5), 0.01)) * cap
    edge = max(-cap, min(cap, edge))
    return round(edge, 3), (f"{strategy} has resolved {p['samples']} setups at "
                            f"{p['hit_rate']:.0f}% hit, {p['avg_net']:+.2f}% net")


# ── LLM judgement ───────────────────────────────────────────────────────────

_PROMPT = """You are an experienced Indian intraday equity trader reviewing setups a mechanical system has validated. Levels, stops, targets are FIXED — do not restate.

Rank and veto using context engines cannot see:
- Sector concentration (multiple setups = one sector bet)
- Market state (index direction vs setups)
- Event risk already flagged
- Redundancy with open positions

Capital: max {max_new} new today, {open_count} open.

MARKET: {market}
OPEN: {open_syms}

SETUPS:
{setups}

Reply ONLY with JSON:
{{"ranked": [{{"symbol": "X", "strategy": "ORB", "verdict": "PREFER|NEUTRAL|AVOID", "reason": "<12 words>"}}], "note": "<one sentence>"}}"""


def _call_ai(payload: str) -> dict | None:
    try:
        from ai.ai_router import raw_completion
        raw = raw_completion(payload, max_tokens=cfg_int("intraday_ai_max_tokens", 4000),
                             call_site="intraday_ai_advisor", framework="INTRADAY")
        if not raw:
            return None
        t = raw.strip()
        if t.startswith("```"):
            t = t.split("```")[1]
            t = t[4:] if t.lower().startswith("json") else t
        i, j = t.find("{"), t.rfind("}")
        if i < 0 or j <= i:
            return None
        raw = t[i:j + 1]
        try:
            return json.loads(raw)
        except json.JSONDecodeError:
            # Same two-stage repair the market-intelligence parser already
            # uses: close a truncated tail, then hand truly malformed shapes
            # to json_repair (soft dependency). One implementation, both
            # readers, so a shape one can parse the other cannot is not a
            # difference in recovery luck.
            from ai.market_intelligence_engine import (
                _close_truncated_json, _repair_with_json_repair)
            fixed = _close_truncated_json(raw)
            if fixed:
                try:
                    return json.loads(fixed)
                except json.JSONDecodeError:
                    pass
            return _repair_with_json_repair(raw)
    except Exception as e:
        logger.warning(f"  intraday AI call failed: {e}")
        return None


# ── Async AI Review (runs in background thread, caches result) ──────────────
import threading
import time

_ai_cache: dict[str, tuple[dict[str, Advice], float]] = {}  # key -> (advice, timestamp)
_ai_lock = threading.Lock()
_ai_thread: threading.Thread | None = None
_ai_stop = threading.Event()

def _ai_cache_key(setups: list, market_state: str, open_symbols: list[str]) -> str:
    """Generate cache key from setup signatures."""
    sigs = sorted(f"{s.symbol}:{s.strategy}:{s.confidence:.2f}" for s in setups)
    return f"{market_state}:{','.join(open_symbols)}:{','.join(sigs)}"

def _run_ai_review_async(setups: list, market_state: str, open_symbols: list[str], sb):
    """Background thread: run AI review and cache result."""
    try:
        advice = _review_sync(setups, market_state, open_symbols, sb)
        key = _ai_cache_key(setups, market_state, open_symbols)
        with _ai_lock:
            _ai_cache[key] = (advice, time.time())
        logger.info(f"  intraday AI: async review completed, cached {len(advice)} advice")
    except Exception as e:
        logger.warning(f"  intraday AI async review failed: {e}")

def _review_sync(setups: list, market_state: str, open_symbols: list[str],
           sb=None) -> dict[str, Advice]:
    """Synchronous review (extracted from original review function)."""
    if not setups or not cfg_bool("intraday_ai_enabled", True):
        return {}

    sb = sb or get_supabase()
    priors = engine_priors(sb)
    out: dict[str, Advice] = {}

    # Priors first — they cost nothing and work even when the LLM does not.
    for s in setups:
        delta, why = prior_adjustment(s.strategy, priors)
        if delta:
            out[s.symbol] = Advice(s.symbol, s.strategy, "NEUTRAL", delta, why, "prior")

    # ── SEND EACH IDEA ONCE — 12-Aug-2026 ───────────────────────────────────
    best_by_idea: dict[tuple, object] = {}
    for s in setups:
        k = (s.symbol, s.strategy)
        prev = best_by_idea.get(k)
        if prev is None or s.confidence > prev.confidence:
            best_by_idea[k] = s
    ranked = sorted(best_by_idea.values(), key=lambda x: -x.confidence)
    cap = cfg_int("intraday_ai_max_setups", 15)
    sent = ranked[:cap] if cap > 0 else ranked
    if len(sent) < len(setups):
        logger.info(f"  intraday AI: {len(setups)} detections -> {len(best_by_idea)} "
                    f"distinct -> {len(sent)} sent "
                    f"({100 * (1 - len(sent) / max(1, len(setups))):.0f}% fewer prompt lines)")

    lines = []
    for s in sent:
        lines.append(
            f"- {s.symbol} [{s.strategy}] e={s.entry:.2f} s={s.stop:.2f} t={s.target:.2f} "
            f"rr={s.rr:.1f} c={s.confidence:.2f} | {s.rationale[:40]}"
        )

    body = _PROMPT.format(
        max_new=cfg_int("intraday_max_new_positions", 2),
        open_count=len(open_symbols),
        market=market_state,
        open_syms=", ".join(open_symbols) or "none",
        setups="\n".join(lines),
    )

    data = _call_ai(body)
    if not data:
        if out:
            logger.info(f"  intraday AI unavailable — using empirical priors for "
                        f"{len(out)} setup(s)")
        return out

    for r in (data.get("ranked") or []):
        sym = r.get("symbol")
        if not sym:
            continue
        verdict = (r.get("verdict") or "NEUTRAL").upper()
        delta = {"PREFER": cfg_float("intraday_ai_prefer_delta", 0.10),
                 "AVOID": -cfg_float("intraday_ai_avoid_delta", 0.25)}.get(verdict, 0.0)
        prior = out.get(sym)
        if prior:
            delta += prior.confidence_delta
            reason = f"{r.get('reason', '')} · {prior.reason}"
            src = "blend"
        else:
            reason, src = r.get("reason", ""), "ai"
        out[sym] = Advice(sym, r.get("strategy", ""), verdict,
                          round(delta, 3), reason, src)

    note = data.get("note")
    if note:
        logger.info(f"  intraday AI: {note}")
    logger.info(f"  intraday AI reviewed {len(sent)} setup(s), "
                f"{sum(1 for a in out.values() if a.verdict == 'AVOID')} vetoed")

    try:
        sb.table("ai_context").upsert({
            "date": today_ist().isoformat(),
            "symbol": "__INTRADAY_REVIEW__",
            "conviction_reason": json.dumps(data),
            "ai_note": note or "",
            "provider": "deepseek",
            "fallback_used": False,
        }, on_conflict="date,symbol").execute()
    except Exception as e:
        logger.debug(f"  intraday AI context write skipped: {e}")

    return out


def review(setups: list, market_state: str, open_symbols: list[str],
           sb=None) -> dict[str, Advice]:
    """
    Async AI review with caching. Returns cached result if available,
    otherwise returns priors immediately and triggers async refresh.
    
    Called on SLOW timer (~300s). Never blocks the fast loop.
    """
    if not setups or not cfg_bool("intraday_ai_enabled", True):
        return {}

    sb = sb or get_supabase()
    key = _ai_cache_key(setups, market_state, open_symbols)
    
    # Check cache first (max age 300s = slow timer interval)
    with _ai_lock:
        cached = _ai_cache.get(key)
        if cached and (time.time() - cached[1]) < 300:
            logger.debug(f"  intraday AI: cache hit ({len(cached[0])} advice)")
            return cached[0]
    
    # No valid cache — compute priors immediately (fast, local)
    priors = engine_priors(sb)
    out: dict[str, Advice] = {}
    for s in setups:
        delta, why = prior_adjustment(s.strategy, priors)
        if delta:
            out[s.symbol] = Advice(s.symbol, s.strategy, "NEUTRAL", delta, why, "prior")
    
    # Trigger async refresh if not already running
    global _ai_thread, _ai_stop
    if _ai_thread is None or not _ai_thread.is_alive():
        _ai_stop.clear()
        _ai_thread = threading.Thread(
            target=_run_ai_review_async,
            args=(setups, market_state, open_symbols, sb),
            daemon=True,
            name="intraday-ai-review"
        )
        _ai_thread.start()
        logger.debug("  intraday AI: async review started")
    else:
        logger.debug("  intraday AI: async review already running, skipped")
    
    # Return priors immediately — async will update cache for next call
    logger.info(f"  intraday AI: returning {len(out)} priors, async refresh triggered")
    return out


def apply(setup, advice: dict[str, Advice]) -> tuple[bool, float, str]:
    """
    Apply advice to one setup. Returns (allow, adjusted_confidence, note).

    AVOID no longer hard-blocks — measured 29-Aug-2026 against 24 sessions
    (17,545 resolved detections): what AI vetoed resolved at -0.034% net
    while what it approved and got TAKEN resolved at -0.302% net, inverted
    in both sub-periods and within every engine checked (docs/FINDINGS.md).
    AVOID now applies its own negative confidence_delta like PREFER does,
    and the existing confidence floor / gates decide from there.
    `intraday_ai_avoid_hard_block` restores the old block for instant rollback.
    """
    a = advice.get(setup.symbol)
    if not a:
        return True, setup.confidence, ""
    if a.verdict == "AVOID" and cfg_bool("intraday_ai_avoid_hard_block", False):
        return False, setup.confidence, f"AI veto: {a.reason}"
    adj = max(0.05, min(0.99, setup.confidence + a.confidence_delta))
    return True, round(adj, 2), (f"{a.source}: {a.reason}" if a.reason else "")
