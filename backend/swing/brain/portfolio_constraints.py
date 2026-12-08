"""
TradeOS v7 — Portfolio Constraints (Engine-Aware)
==================================================
Engine-aware portfolio constraints that feed into Allocator.

Extends existing portfolio_constraints.py with engine-level constraints:
- Per-engine position limits
- Engine group concentration limits
- Regime-aware capacity limits
- Correlation-aware diversification
"""

from __future__ import annotations

import sys
from datetime import date
from pathlib import Path
from typing import Any
from dataclasses import dataclass, asdict
from collections import defaultdict

sys.path.insert(0, str(Path(__file__).parent.parent.parent))

from loguru import logger
from config import get_supabase, cfg, cfg_float, cfg_int
from swing.signals.engine_registry import (
    load_intelligence, get_engine_intelligence, get_engine_group,
    ENGINE_GROUPS, ENGINE_TO_GROUP, ENGINE_REGIME_MAP,
    get_engine_sizing_rules, get_engine_regime_weight, is_engine_runnable,
)


# ════════════════════════════════════════════════════════════════════════════════
# DATA STRUCTURES
# ═══════════════════════════════════════════════════════════════════════════════

@dataclass
class EngineConstraint:
    engine: str
    max_position_pct: float      # Max % of capital for this engine
    max_positions: int           # Max concurrent positions
    max_daily_signals: int       # Max new signals per day
    regime_capacity: dict        # Regime -> capacity multiplier
    group_limit_pct: float       # Max % for engine's group
    min_correlation_gap: float   # Min correlation gap vs existing positions


# ═════════════════════════════════════════════════════════════════════════════════
# CONSTRAINT BUILDING
# ════════════════════════════════════════════════════════════════════════════════

def build_engine_constraints(regime: str = "NEUTRAL", capital: float = None) -> dict[str, EngineConstraint]:
    """Build constraints for all runnable engines."""
    intelligence = load_intelligence()
    sizing_config = intelligence.get("meta", {}).get("optimizer_config", {})
    
    capital = capital or cfg_float("total_capital", 30000.0)
    
    constraints = {}
    for engine, intel in intelligence.get("engines", {}).items():
        if not is_engine_runnable(engine):
            continue
        
        sizing = intel.get("sizing_rules", {})
        regime_weight = intel.get("regime_weights", {}).get(regime, 1.0)
        group = ENGINE_TO_GROUP.get(engine, "UNGROUPED")
        group_info = ENGINE_GROUPS.get(group, {})
        
        # Base position size from sizing rules
        base_pct = sizing.get("max_position_pct", 8.0)
        regime_adj = regime_weight
        max_pos_pct = min(base_pct * regime_adj, 15.0)  # Cap at 15%
        
        # Group limit
        group_weight = group_info.get("regime_weights", {}).get(regime, 1.0)
        group_limit = min(group_weight * 30.0, 50.0)  # Group cap
        
        constraints[engine] = EngineConstraint(
            engine=engine,
            max_position_pct=max_pos_pct,
            max_positions=sizing.get("max_positions", 3),
            max_daily_signals=sizing.get("max_daily_signals", 5),
            regime_capacity={r: w for r, w in ENGINE_REGIME_MAP.get(engine, {}).items()},
            group_limit_pct=group_limit,
            min_correlation_gap=0.3,  # Min 0.3 correlation gap
        )
    
    return constraints


# ════════════════════════════════════════════════════════════════════════════════
# CONSTRAINT CHECKING
# ═══════════════════════════════════════════════════════════════════════════════

def check_engine_limits(
    engine: str,
    proposed_qty: int,
    proposed_value: float,
    capital: float,
    open_positions: list[dict],
    regime: str
) -> tuple[bool, str]:
    """Check if proposed position respects engine limits."""
    constraints = build_engine_constraints(regime)
    if engine not in constraints:
        return False, f"Engine {engine} not runnable"
    
    c = constraints[engine]
    
    # Position value check
    pct = proposed_value / capital * 100
    if pct > c.max_position_pct:
        return False, f"Exceeds engine max {c.max_position_pct:.1f}% (proposed: {pct:.1f}%)"
    
    # Position count check
    engine_positions = [p for p in open_positions if p.get("engine") == engine]
    if len(engine_positions) >= c.max_positions:
        return False, f"Engine max positions ({c.max_positions}) reached"
    
    # Daily signals check (would need signal_log count today)
    # TODO: implement daily signal count
    
    return True, "OK"


def check_group_limits(
    engine: str,
    proposed_value: float,
    capital: float,
    open_positions: list[dict],
    regime: str
) -> tuple[bool, str]:
    """Check group concentration limits."""
    constraints = build_engine_constraints(regime)
    if engine not in constraints:
        return False, f"Engine {engine} not runnable"
    
    c = constraints[engine]
    group = ENGINE_TO_GROUP.get(engine, "UNGROUPED")
    group_engines = ENGINE_GROUPS.get(group, {}).get("engines", [])
    
    # Current group exposure
    group_value = sum(p.get("invested_value", 0) for p in open_positions if p.get("engine") in group_engines)
    new_group_pct = (group_value + proposed_value) / capital * 100
    
    if new_group_pct > c.group_limit_pct:
        return False, f"Group {group} limit {c.group_limit_pct:.1f}% exceeded (would be {new_group_pct:.1f}%)"
    
    return True, "OK"


def check_correlation_diversification(
    engine: str,
    symbol: str,
    open_positions: list[dict]
) -> tuple[bool, str]:
    """Check correlation with existing positions."""
    # Simplified: check if same sector/industry already has positions
    from config import get_supabase
    sb = get_supabase()
    
    # Get sector/industry of new symbol
    sym_data = sb.table("stock_data_daily").select("sector,industry").eq("symbol", symbol).order("date", desc=True).limit(1).execute().data
    if not sym_data:
        return True, "OK"
    
    new_sector = sym_data[0].get("sector")
    new_industry = sym_data[0].get("industry")
    
    # Check existing positions
    sector_count = 0
    industry_count = 0
    for p in open_positions:
        if p.get("sector") == new_sector:
            sector_count += 1
        if p.get("industry") == new_industry:
            industry_count += 1
    
    if sector_count >= 3:
        return False, f"Sector {new_sector} already has {sector_count} positions (max 2)"
    
    if industry_count >= 2:
        return False, f"Industry {new_industry} already has {industry_count} positions (max 1)"
    
    return True, "OK"


def check_regime_capacity(
    engine: str,
    regime: str,
    open_positions: list[dict]
) -> tuple[bool, str]:
    """Check if engine has capacity in current regime."""
    intelligence = load_intelligence()
    engine_intel = intelligence.get("engines", {}).get(engine, {})
    regime_weights = engine_intel.get("regime_weights", {})
    
    weight = regime_weights.get(regime, 1.0)
    if weight == 0:
        return False, f"Engine {engine} disabled in {regime} (weight=0)"
    
    if weight < 0.5:
        return False, f"Engine {engine} underweight in {regime} (weight={weight})"
    
    # Check existing positions for this engine in this regime
    engine_positions = [p for p in open_positions if p.get("engine") == engine]
    max_pos = engine_intel.get("sizing_rules", {}).get("max_positions", 3)
    
    if len(engine_positions) >= max_pos:
        return False, f"Engine {engine} at max positions ({max_pos})"
    
    return True, "OK"


# ════════════════════════════════════════════════════════════════════════════════
# MAIN VALIDATION
# ═══════════════════════════════════════════════════════════════════════════════

def validate_proposal(
    engine: str,
    symbol: str,
    proposed_qty: int,
    proposed_value: float,
    capital: float,
    open_positions: list[dict],
    regime: str
) -> tuple[bool, list[str]]:
    """
    Validate a proposed position against all portfolio constraints.
    Returns (allowed, reasons_if_rejected).
    """
    reasons = []
    
    # Engine limits
    ok, reason = check_engine_limits(engine, 0, capital * 0.1, capital, open_positions, regime)
    if not ok:
        reasons.append(f"Engine limits: {reason}")
    
    # Group limits
    ok, reason = check_group_limits(engine, 0, capital, open_positions, regime)
    if not ok:
        reasons.append(f"Group limits: {reason}")
    
    # Correlation
    ok, reason = check_correlation_diversification(engine, symbol, open_positions)
    if not ok:
        reasons.append(f"Correlation: {reason}")
    
    # Regime capacity
    ok, reason = check_regime_capacity(engine, regime, open_positions)
    if not ok:
        reasons.append(f"Regime capacity: {reason}")
    
    return len(reasons) == 0, reasons


def get_portfolio_capacity(capital: float, regime: str, open_positions: list[dict]) -> dict:
    """Get remaining capacity per engine/group."""
    constraints = build_engine_constraints(regime, capital)
    
    # Current usage
    engine_usage = defaultdict(float)
    group_usage = defaultdict(float)
    
    for p in open_positions:
        eng = p.get("engine")
        val = p.get("invested_value", 0)
        if eng:
            engine_usage[eng] += val
            group = ENGINE_TO_GROUP.get(eng, "UNGROUPED")
            group_usage[group] += val
    
    capacity = {}
    for engine, c in constraints.items():
        used_pct = engine_usage.get(engine, 0) / capital * 100
        remaining_pct = max(0, c.max_position_pct - used_pct)
        capacity[engine] = {
            "used_pct": round(used_pct, 2),
            "max_pct": c.max_position_pct,
            "remaining_pct": round(remaining_pct, 2),
            "remaining_value": round(remaining_pct / 100 * capital, 2),
            "positions_used": sum(1 for p in open_positions if p.get("engine") == engine),
            "max_positions": c.max_positions,
        }
    
    group_capacity = {}
    for group, engines in ENGINE_GROUPS.items():
        eng_list = engines.get("engines", [])
        used = sum(engine_usage.get(e, 0) for e in eng_list)
        c = constraints.get(eng_list[0]) if eng_list else None
        limit = c.group_limit_pct if c else 0
        group_capacity[group] = {
            "used_pct": round(used / capital * 100, 2),
            "limit_pct": limit,
            "remaining_pct": max(0, round(limit - used / capital * 100, 2)),
        }
    
    return {
        "by_engine": capacity,
        "by_group": group_capacity,
        "regime": regime,
        "capital": capital,
    }


if __name__ == "__main__":
    import argparse
    import json
    ap = argparse.ArgumentParser(description="TradeOS v7 — Portfolio Constraints")
    ap.add_argument("--regime", default="NEUTRAL", help="Current regime")
    ap.add_argument("--capacity", action="store_true", help="Show capacity report")
    ap.add_argument("--validate", nargs=3, metavar=("ENGINE", "SYMBOL", "VALUE"), help="Validate proposal")
    args = ap.parse_args()
    
    if args.capacity:
        cap = get_portfolio_capacity(30000, args.regime, [])
        print(json.dumps(cap, indent=2, default=str))
    elif args.validate:
        engine, symbol, value = args.validate
        ok, reasons = validate_proposal(engine, symbol, 100, float(value), 30000, [], args.regime)
        print(f"Allowed: {ok}")
        if reasons:
            print("Reasons:", reasons)
    else:
        constraints = build_engine_constraints(args.regime)
        print(json.dumps({k: asdict(v) for k, v in constraints.items()}, indent=2, default=str))