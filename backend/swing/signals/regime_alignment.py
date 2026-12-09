"""
TradeOS v7 — Unified Regime Alignment
======================================
Single regime vocabulary across swing + intraday.
Maps intraday regimes (RISK_ON, NEUTRAL, CAUTION, RISK_OFF) 
to swing regimes (TRENDING, RISK_ON, NEUTRAL, RECOVERING, RISK_OFF).

Provides unified regime detection and engine weight computation
that both frameworks share.
"""

from __future__ import annotations

from datetime import datetime
from pathlib import Path
from typing import Any

import sys
sys.path.insert(0, str(Path(__file__).parent.parent.parent))

from loguru import logger
from config import get_supabase, cfg_bool, cfg_int
from swing.signals.engine_registry import (
    load_intelligence, ENGINE_REGIME_MAP, INTRADAY_TO_SWING_REGIME,
    DEFAULT_REGIME_WEIGHT, get_engine_regime_weight, is_engine_runnable,
    ENGINE_GROUPS, ENGINE_TO_GROUP,
)


# ════════════════════════════════════════════════════════════════════════════════
# REGIME VOCABULARY MAPPING
# ════════════════════════════════════════════════════════════════════════════════

# Swing regimes (from market_regime table): TRENDING, RISK_ON, NEUTRAL, RECOVERING, RISK_OFF
# Intraday regimes (from intraday/market_context): RISK_ON, NEUTRAL, CAUTION, RISK_OFF
# The mapping itself lives in engine_registry and is imported above. A second
# copy here shadowed it -- two dicts that happened to agree, which is exactly
# how the same word gets two answers after one edit.

SWING_TO_INTRADAY_REGIME = {
    "TRENDING": "RISK_ON",
    "RISK_ON": "RISK_ON",
    "NEUTRAL": "NEUTRAL",
    "RECOVERING": "CAUTION",
    "RISK_OFF": "RISK_OFF",
}


# ════════════════════════════════════════════════════════════════════════════════
# UNIFIED REGIME DETECTION
# ════════════════════════════════════════════════════════════════════════════════

def get_current_swing_regime() -> str:
    """Get current swing regime from market_regime table."""
    try:
        sb = get_supabase()
        row = sb.table("market_regime").select("computed_regime").order("date", desc=True).limit(1).execute().data
        if row and row[0].get("computed_regime"):
            return row[0]["computed_regime"]
    except Exception as e:
        logger.warning(f"Failed to get swing regime: {e}")
    return "NEUTRAL"


def get_current_intraday_regime() -> str:
    """Get current intraday regime from market_context."""
    try:
        sb = get_supabase()
        row = sb.table("intraday_market_context").select("regime").order("timestamp", desc=True).limit(1).execute().data
        if row and row[0].get("regime"):
            return row[0]["regime"]
    except Exception as e:
        logger.warning(f"Failed to get intraday regime: {e}")
    return "NEUTRAL"


def get_unified_regime() -> dict[str, str]:
    """Get both swing and intraday regimes with mapping."""
    swing_regime = get_current_swing_regime()
    intraday_regime = get_current_intraday_regime()
    
    return {
        "swing": swing_regime,
        "intraday": intraday_regime,
        "mapped_intraday_to_swing": INTRADAY_TO_SWING_REGIME.get(intraday_regime, "NEUTRAL"),
        "mapped_swing_to_intraday": SWING_TO_INTRADAY_REGIME.get(swing_regime, "NEUTRAL"),
    }


# ════════════════════════════════════════════════════════════════════════════════
# ENGINE REGIME WEIGHTS (Unified)
# ═════════════════════════════════════════════════════════════════════════════════

def get_engine_regime_weight_unified(engine: str, regime: str | None = None) -> float:
    """
    Get regime weight for engine using unified regime vocabulary.
    
    Args:
        engine: Engine name (e.g., "ORB", "CTL")
        regime: Optional regime override. If None, uses current unified regime.
    
    Returns:
        Regime weight for the engine (0.0 to 2.0+)
    """
    if regime is None:
        unified = get_unified_regime()
        # Use swing regime as primary for weight lookup
        regime = unified["swing"]
    
    # Load engine intelligence for custom weights
    try:
        intel = load_intelligence()
        engine_intel = intel.get("engines", {}).get(engine, {})
        custom_weights = engine_intel.get("regime_weights", {})
        if regime in custom_weights:
            return float(custom_weights[regime])
    except Exception:
        pass
    
    # Fallback to ENGINE_REGIME_MAP
    return get_engine_regime_weight(engine, regime)


def get_all_engine_weights(regime: str | None = None) -> dict[str, float]:
    """Get regime weights for all runnable engines."""
    if regime is None:
        unified = get_unified_regime()
        regime = unified["swing"]
    
    weights = {}
    for engine in list(ENGINE_REGIME_MAP.keys()):
        if is_engine_runnable(engine):
            weights[engine] = get_engine_regime_weight_unified(engine, regime)
    return weights


def get_group_regime_weights_unified(group: str, regime: str | None = None) -> dict[str, float]:
    """Get regime weights for all engines in a group."""
    if regime is None:
        unified = get_unified_regime()
        regime = unified["swing"]
    
    weights = {}
    group_info = ENGINE_GROUPS.get(group, {})
    for engine in group_info.get("engines", []):
        if is_engine_runnable(engine):
            weights[engine] = get_engine_regime_weight_unified(engine, regime)
    return weights


# ════════════════════════════════════════════════════════════════════════════════
# REGIME-AWARE SCREENING & ALLOCATION HELPERS
# ═════════════════════════════════════════════════════════════════════════════════

def filter_engines_by_regime(engines: list[str], regime: str | None = None, min_weight: float = 0.5) -> list[str]:
    """Filter engines that have sufficient regime weight."""
    if regime is None:
        unified = get_unified_regime()
        regime = unified["swing"]
    
    return [
        e for e in engines 
        if get_engine_regime_weight_unified(e, regime) >= min_weight
    ]


def get_regime_aligned_engines(framework: str, regime: str | None = None) -> dict[str, float]:
    """Get all engines for a framework with their regime weights."""
    if regime is None:
        unified = get_unified_regime()
        regime = unified["swing"]
    
    from swing.signals.engine_registry import INTRADAY_ENGINES, SWING_ENGINES
    
    engines = INTRADAY_ENGINES if framework == "INTRADAY" else SWING_ENGINES
    weights = {}
    for engine in engines:
        if is_engine_runnable(engine):
            weights[engine] = get_engine_regime_weight_unified(engine, regime)
    return weights


def compute_regime_weighted_score(engine: str, base_score: float, regime: str | None = None) -> float:
    """Apply regime weight to a base engine score."""
    weight = get_engine_regime_weight_unified(engine, regime)
    return base_score * weight


# ═══════════════════════════════════════════════════════════════════════════════
# REGIME TRANSITION HANDLING
# ════════════════════════════════════════════════════════════════════════════════

def detect_regime_transition() -> dict | None:
    """Detect if regime has changed since last check."""
    try:
        sb = get_supabase()
        # Check last 2 swing regimes
        rows = sb.table("market_regime").select("computed_regime,date").order("date", desc=True).limit(2).execute().data
        if len(rows) >= 2:
            current = rows[0]["computed_regime"]
            previous = rows[1]["computed_regime"]
            if current != previous:
                return {
                    "transition": True,
                    "from": previous,
                    "to": rows[0]["computed_regime"],
                    "date": rows[0]["date"],
                }
    except Exception:
        pass
    return None


def get_regime_transition_action() -> dict:
    """Get recommended action on regime transition."""
    transition = detect_regime_transition()
    if not transition:
        return {"action": "NONE", "reason": "No regime transition"}
    
    from_regime = transition["from"]
    to_regime = transition["to"]
    
    # Define transition actions
    actions = {
        ("TRENDING", "RISK_OFF"): "REDUCE_RISK",
        ("RISK_ON", "RISK_OFF"): "REDUCE_RISK",
        ("NEUTRAL", "RISK_OFF"): "REDUCE_RISK",
        ("RECOVERING", "RISK_OFF"): "REDUCE_RISK",
        ("RISK_OFF", "RECOVERING"): "INCREASE_RISK_GRADUAL",
        ("RISK_OFF", "NEUTRAL"): "INCREASE_RISK_GRADUAL",
        ("RISK_OFF", "RISK_ON"): "INCREASE_RISK",
        ("RECOVERING", "TRENDING"): "INCREASE_RISK",
    }
    
    action = actions.get((from_regime, to_regime), "MONITOR")
    
    return {
        "action": action,
        "transition": transition,
        "recommended_position_adjustment": {
            "REDUCE_RISK": -0.5,      # Reduce positions by 50%
            "INCREASE_RISK": 0.3,     # Increase by 30%
            "INCREASE_RISK_GRADUAL": 0.15,
            "MONITOR": 0.0,
        }.get(action, 0.0),
    }


# ═══════════════════════════════════════════════════════════════════════════════
# EXPORTS
# ════════════════════════════════════════════════════════════════════════════════

__all__ = [
    # Regime mapping
    "INTRADAY_TO_SWING_REGIME",
    "SWING_TO_INTRADAY_REGIME",
    # Unified detection
    "get_current_swing_regime",
    "get_current_intraday_regime",
    "get_unified_regime",
    # Engine weights
    "get_engine_regime_weight_unified",
    "get_all_engine_weights",
    "get_group_regime_weights_unified",
    # Screening helpers
    "filter_engines_by_regime",
    "get_regime_aligned_engines",
    "compute_regime_weighted_score",
    # Transitions
    "detect_regime_transition",
    "get_regime_transition_action",
]