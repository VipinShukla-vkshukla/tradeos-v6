"""
TradeOS v7 — Engine Groups & Collective Intelligence
=====================================================
Engine group definitions, collective optimization, and group-level regime alignment.

Groups:
- BREAKOUT: ORB, GAP_AND_GO, CTL, SBS, VBD, RSB, BRK
- MEAN_REVERSION: SDN, VWR, PULLBACK, RANGE_FADE, TPO, RVS
- TREND_FOLLOWING: CTL, SBS, TPO, EAP, RVS, MOM, SEC
- EVENT_DRIVEN: EAP, PEAD, IGNITION, PREV_DAY_LEVELS
- SHORT: SHORT_DISTRIBUTION, GAP_DOWN_BOUNCE
"""

from __future__ import annotations

import sys
import math
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any
from dataclasses import dataclass, asdict
from collections import defaultdict

sys.path.insert(0, str(Path(__file__).parent.parent.parent))

from loguru import logger
from config import get_supabase, cfg_bool, fetch_all
from swing.signals.engine_registry import (
    load_intelligence, ENGINE_GROUPS, ENGINE_TO_GROUP, ENGINE_REGIME_MAP,
    get_engine_intelligence, get_engine_regime_weight, is_engine_runnable,
)


# ═════════════════════════════════════════════════════════════════════════════════
# GROUP DEFINITIONS
# ════════════════════════════════════════════════════════════════════════════════

@dataclass
class GroupProfile:
    name: str
    engines: list[str]
    regime_weights: dict[str, float]
    shared_params: list[str]
    correlation_threshold: float  # Max allowed intra-group correlation
    diversification_bonus: float  # Bonus for intra-group diversification


# Group profiles from ENGINE_GROUPS (imported from engine_registry)
GROUP_PROFILES = {}
for name, info in ENGINE_GROUPS.items():
    GROUP_PROFILES[name] = GroupProfile(
        name=name,
        engines=info["engines"],
        regime_weights=info["regime_weights"],
        shared_params=info.get("shared_params", []),
        correlation_threshold=0.7,
        diversification_bonus=0.1,
    )


# ═════════════════════════════════════════════════════════════════════════════════
# GROUP-LEVEL ANALYSIS
# ════════════════════════════════════════════════════════════════════════════════

def get_group_performance(group: str, days: int = 30) -> dict:
    """Get aggregate performance for an engine group."""
    intelligence = load_intelligence()
    engines = ENGINE_GROUPS.get(group, {}).get("engines", [])
    
    total_trades = 0
    weighted_net_r = 0.0
    weighted_wr = 0.0
    active_engines = 0
    
    for engine in engines:
        intel = intelligence.get("engines", {}).get(engine, {})
        if not is_engine_runnable(engine):
            continue
        
        perf = intel.get("performance", {})
        trades = perf.get("trades_30d", 0)
        net_r = perf.get("net_r_30d", 0)
        wr = perf.get("win_rate_30d", 0)
        
        if trades > 0:
            total_trades += trades
            weighted_net_r += net_r * trades
            weighted_wr += wr * trades
            active_engines += 1
    
    return {
        "group": group,
        "engines": engines,
        "active_engines": active_engines,
        "total_trades": total_trades,
        "net_r": round(weighted_net_r / total_trades, 4) if total_trades > 0 else 0.0,
        "win_rate": round(weighted_wr / total_trades, 4) if total_trades > 0 else 0.0,
        "regime_weights": ENGINE_GROUPS.get(group, {}).get("regime_weights", {}),
    }


def get_all_group_performance(days: int = 30) -> dict:
    """Get performance for all groups."""
    return {g: get_group_performance(g, days) for g in ENGINE_GROUPS.keys()}


def check_group_coherence(group: str, regime: str = None) -> dict:
    """Check if group engines are aligned in current regime."""
    intelligence = load_intelligence()
    engines = ENGINE_GROUPS.get(group, {}).get("engines", [])
    
    regime = regime or get_current_regime()
    group_weight = ENGINE_GROUPS.get(group, {}).get("regime_weights", {}).get(regime, 1.0)
    
    engine_weights = []
    signals = []
    for engine in engines:
        if not is_engine_runnable(engine):
            continue
        weight = get_engine_regime_weight(engine, regime)
        engine_weights.append(weight)
        
        # Get recent signals
        intel = load_intelligence().get("engines", {}).get(engine, {})
        signals.append(intel.get("performance", {}).get("trades_30d", 0))
    
    if not engine_weights:
        return {"group": group, "coherent": False, "reason": "No runnable engines"}
    
    # Check weight alignment (all engines should have similar regime weight)
    avg_weight = sum(engine_weights) / len(engine_weights)
    max_dev = max(abs(w - avg_weight) for w in engine_weights)
    
    # Check signal coherence (engines should fire together or not at all)
    signal_cv = (sum((s - sum(signals)/len(signals))**2 for s in signals) / len(signals))**0.5 if signals else 0
    signal_mean = sum(signals) / len(signals) if signals else 0
    signal_cv_norm = signal_cv / signal_mean if signal_mean > 0 else 0
    
    coherent = max_dev < 0.3 and signal_cv_norm < 1.0
    
    return {
        "group": group,
        "regime": regime,
        "group_weight": group_weight,
        "engine_weights": dict(zip(ENGINE_GROUPS[group]["engines"], engine_weights)),
        "avg_weight": round(avg_weight, 3),
        "max_deviation": round(max_dev, 3),
        "signal_cv": round(signal_cv_norm, 3),
        "coherent": coherent,
        "reason": "Aligned" if coherent else f"Deviation: {max_dev:.2f}, Signal CV: {signal_cv_norm:.2f}",
    }


def get_current_regime() -> str:
    """Get current market regime."""
    from config import get_supabase
    sb = get_supabase()
    row = sb.table("market_regime").select("computed_regime").order("date", desc=True).limit(1).execute().data
    return row[0].get("computed_regime", "NEUTRAL") if row else "NEUTRAL"


# ═════════════════════════════════════════════════════════════════════════════════
# GROUP-LEVEL REGIME ALIGNMENT
# ═════════════════════════════════════════════════════════════════════════════════

def get_group_regime_alignment(regime: str = None) -> dict:
    """Get group-level regime alignment for allocation."""
    regime = regime or get_current_regime()
    
    alignment = {}
    for group, profile in GROUP_PROFILES.items():
        weight = profile.regime_weights.get(regime, 1.0)
        perf = get_group_performance(group, 30)
        
        alignment[group] = {
            "weight": weight,
            "net_r_30d": perf["net_r"],
            "win_rate": perf["win_rate"],
            "trades": perf["total_trades"],
            "active_engines": perf["active_engines"],
            "signal": "OVERWEIGHT" if weight > 1.2 else "UNDERWEIGHT" if weight < 0.8 else "NEUTRAL",
        }
    
    # Sort by weight descending
    return dict(sorted(alignment.items(), key=lambda x: x[1]["weight"], reverse=True))


def recommend_group_allocation(capital: float, regime: str = None) -> dict:
    """Recommend capital allocation across groups for current regime."""
    regime = regime or get_current_regime()
    alignment = get_group_regime_alignment(regime)
    
    # Normalize weights
    total_weight = sum(a["weight"] for a in alignment.values())
    if total_weight == 0:
        return {}
    
    allocation = {}
    for group, a in alignment.items():
        pct = a["weight"] / total_weight * 100
        allocation[group] = {
            "allocation_pct": round(pct, 1),
            "capital": round(pct / 100 * capital, 2),
            "signal": a["signal"],
            "expected_net_r": a["net_r_30d"],
        }
    
    return allocation


# ═════════════════════════════════════════════════════════════════════════════════
# SHARED PARAMETER OPTIMIZATION
# ═════════════════════════════════════════════════════════════════════════════════

def get_shared_param_bounds(group: str) -> dict[str, dict]:
    """Get shared parameter bounds for group-level optimization."""
    profile = GROUP_PROFILES.get(group)
    if not profile:
        return {}
    
    bounds = {}
    for param in profile.shared_params:
        # Collect bounds across all engines in group
        min_val = float('inf')
        max_val = float('-inf')
        step = 0
        ptype = "float"
        
        from swing.signals.engine_registry import ENGINE_PARAM_SPACES
        for engine in profile.engines:
            spec = ENGINE_PARAM_SPACES.get(engine, {}).get(param)
            if spec:
                min_val = min(min_val, spec["min"])
                max_val = max(max_val, spec["max"])
                step = spec.get("step", step)
                ptype = spec.get("type", ptype)
        
        if min_val != float('inf'):
            bounds[param] = {
                "min": min_val,
                "max": max_val,
                "step": step,
                "type": ptype,
            }
    
    return bounds


def optimize_group_params(group: str, regime: str = None) -> dict:
    """Optimize shared parameters for a group in a specific regime."""
    # This would be called by Optimizer Agent for group-level optimization
    # Returns recommended shared param values
    bounds = get_shared_param_bounds(group)
    
    # Placeholder: would run group-level Bayesian optimization
    # For now, return midpoint of bounds
    recommendations = {}
    for param, spec in bounds.items():
        if spec["type"] == "int":
            recommendations[param] = (spec["min"] + spec["max"]) // 2
        else:
            recommendations[param] = round((spec["min"] + spec["max"]) / 2, 4)
    
    return {
        "group": group,
        "regime": regime or "ALL",
        "recommended_params": recommendations,
        "bounds_used": bounds,
    }


# ═════════════════════════════════════════════════════════════════════════════════
# CORRELATION & DIVERSIFICATION
# ═════════════════════════════════════════════════════════════════════════════════

def get_intra_group_correlation(group: str, days: int = 60) -> dict:
    """Calculate correlation matrix for engines in a group."""
    from config import get_supabase, db_retry
    from swing.signals.engine_registry import INTRADAY_ENGINES
    sb = get_supabase()
    engines = ENGINE_GROUPS.get(group, {}).get("engines", [])
    end_date = date.today()
    start_date = end_date - timedelta(days=days)
    
    # Get daily returns for each engine
    engine_returns = {}
    for engine in engines:
        if not is_engine_runnable(engine):
            continue
        
        # Use correct table based on framework
        if engine in INTRADAY_ENGINES:
            # Intraday: use intraday_setups
            # Time window (days=60) already bounds the result set. No artificial
            # limit — we need every row for an accurate correlation coefficient.
            rows = db_retry(lambda: fetch_all(lambda: sb.table("intraday_setups")
                      .select("trade_date,outcome_pct")
                      .eq("strategy", engine)
                      .gte("trade_date", str(start_date))
                      .lte("trade_date", str(end_date))),
                      what=f"{engine} correlation")
            daily = defaultdict(list)
            for r in rows:
                if r.get("outcome_pct") is not None:
                    daily[r["trade_date"]].append(float(r["outcome_pct"]))
        else:
            # Swing: use signal_output_daily
            # `strategy` is the engine column on signal_output_daily
            # (strategy_source is never-populated — see allocation/scoring.py line 908-909)
            # Time window already bounds the result set. No artificial limit.
            rows = db_retry(lambda: fetch_all(lambda: sb.table("signal_output_daily")
                      .select("date,outcome_return_pct")
                      .eq("strategy", engine)
                      .gte("date", str(start_date))
                      .lte("date", str(end_date)), order_by="symbol,date"),
                      what=f"{engine} correlation")
            daily = defaultdict(list)
            for r in rows:
                if r.get("outcome_return_pct") is not None:
                    daily[r["date"]].append(float(r["outcome_return_pct"]))
        
        # Average daily return
        if daily:
            engine_returns[engine] = {d: sum(vals)/len(vals) for d, vals in daily.items()}
    
    # Build correlation matrix
    engines_valid = list(engine_returns.keys())
    corr_matrix = {}
    for i, e1 in enumerate(engines_valid):
        corr_matrix[e1] = {}
        for e2 in engines_valid:
            # Align dates
            dates1 = set(engine_returns[e1].keys())
            dates2 = set(engine_returns[e2].keys())
            common = dates1 & dates2
            if len(common) < 10:
                corr_matrix[e1][e2] = None
                continue
            vals1 = [engine_returns[e1][d] for d in sorted(common)]
            vals2 = [engine_returns[e2][d] for d in sorted(common)]
            try:
                from scipy import stats
                corr, _ = stats.pearsonr(vals1, vals2)
                corr_matrix[e1][e2] = round(corr, 3)
            except:
                # Manual correlation
                n = len(vals1)
                mean1 = sum(vals1)/n
                mean2 = sum(vals2)/n
                num = sum((a-mean1)*(b-mean2) for a,b in zip(vals1, vals2))
                den1 = math.sqrt(sum((a-mean1)**2 for a in vals1))
                den2 = math.sqrt(sum((b-mean2)**2 for b in vals2))
                corr_matrix[e1][e2] = round(num/(den1*den2), 3) if den1*den2 > 0 else None
    
    return {
        "group": group,
        "engines": engines_valid,
        "correlation_matrix": corr_matrix,
        "avg_correlation": round(sum(v for row in corr_matrix.values() for v in row.values() if v is not None) / max(1, sum(1 for row in corr_matrix.values() for v in row.values() if v is not None)), 3),
    }


def check_diversification(group: str, proposed_engine: str, symbol: str, open_positions: list[dict]) -> tuple[bool, str]:
    """Check if adding this position maintains group diversification."""
    profile = GROUP_PROFILES.get(ENGINE_TO_GROUP.get(proposed_engine, ""))
    if not profile:
        return True, "OK"
    
    # Count existing positions in same group
    group_engines = profile.engines
    group_positions = [p for p in open_positions if p.get("engine") in group_engines]
    
    if len(group_positions) >= 5:  # Max 5 positions per group
        return False, f"Group {profile.name} at max positions (5)"
    
    # Check sector concentration within group
    from config import get_supabase
    sb = get_supabase()
    sym_data = sb.table("stock_data_daily").select("sector").eq("symbol", symbol).order("date", desc=True).limit(1).execute().data
    if not sym_data:
        return True, "OK"
    
    new_sector = sym_data[0].get("sector")
    sector_count = sum(1 for p in group_positions if p.get("sector") == new_sector)
    
    if sector_count >= 2:
        return False, f"Sector {new_sector} already has {sector_count} positions in {profile.name} group"
    
    return True, "OK"


if __name__ == "__main__":
    import argparse
    import json
    ap = argparse.ArgumentParser(description="TradeOS v7 — Engine Groups")
    ap.add_argument("--performance", action="store_true", help="Show group performance")
    ap.add_argument("--coherence", help="Check group coherence")
    ap.add_argument("--allocation", action="store_true", help="Show group allocation")
    ap.add_argument("--correlation", help="Show intra-group correlation")
    ap.add_argument("--optimize", help="Optimize group params")
    args = ap.parse_args()
    
    if args.performance:
        print(json.dumps(get_all_group_performance(), indent=2, default=str))
    elif args.coherence:
        print(json.dumps(check_group_coherence(args.coherence), indent=2, default=str))
    elif args.allocation:
        print(json.dumps(recommend_group_allocation(30000), indent=2, default=str))
    elif args.correlation:
        print(json.dumps(get_intra_group_correlation(args.correlation), indent=2, default=str))
    elif args.optimize:
        print(json.dumps(optimize_group_params(args.optimize), indent=2, default=str))
    else:
        print("Engine Groups:")
        for g, p in GROUP_PROFILES.items():
            print(f"  {g}: {p.engines} | Regime weights: {p.regime_weights}")