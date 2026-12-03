"""
TradeOS v7 — Regime Alignment (Swing ↔ Intraday)
=================================================
Unified regime vocabulary and alignment between Swing (5-state) and Intraday (4-state).

Swing regimes (from compute_regime):
    TRENDING, RISK_ON, NEUTRAL, RECOVERING, RISK_OFF

Intraday regimes (from market_context):
    RISK_ON, NEUTRAL, CAUTION, RISK_OFF

Mapping:
    Swing TRENDING     → Intraday RISK_ON
    Swing RISK_ON      → Intraday RISK_ON
    Swing NEUTRAL      → Intraday NEUTRAL
    Swing RECOVERING   → Intraday CAUTION (recovering = caution for intraday)
    Swing RISK_OFF     → Intraday RISK_OFF

Engine regime weights are defined in ENGINE_REGIME_MAP (engine_registry.py).
This module provides the unified interface.
"""

from __future__ import annotations

from typing import Optional

# Swing → Intraday regime mapping
SWING_TO_INTRADAY_REGIME = {
    "TRENDING": "RISK_ON",
    "RISK ON": "RISK_ON",
    "RISK_ON": "RISK_ON",
    "NEUTRAL": "NEUTRAL",
    "RECOVERING": "CAUTION",
    "RISK OFF": "RISK_OFF",
    "RISK_OFF": "RISK_OFF",
}

# Intraday → Swing regime mapping (reverse)
INTRADAY_TO_SWING_REGIME = {
    "RISK_ON": "RISK_ON",
    "NEUTRAL": "NEUTRAL",
    "CAUTION": "RECOVERING",
    "RISK_OFF": "RISK_OFF",
}

# Unified regime vocabulary (all possible regimes)
ALL_REGIMES = {
    "TRENDING", "RISK_ON", "RISK ON", "NEUTRAL", "RECOVERING", "RISK_OFF", "RISK OFF",
    "CAUTION", "RISK_OFF"
}

# Regime display names
REGIME_DISPLAY = {
    "TRENDING": "📈 TRENDING",
    "RISK_ON": "🟢 RISK ON",
    "RISK ON": "🟢 RISK ON",
    "NEUTRAL": "⚪ NEUTRAL",
    "RECOVERING": "🟡 RECOVERING",
    "CAUTION": "🟡 CAUTION",
    "RISK_OFF": "🔴 RISK OFF",
    "RISK OFF": "🔴 RISK OFF",
}


def swing_to_intraday_regime(swing_regime: str) -> str:
    """Convert swing regime to intraday regime."""
    return SWING_TO_INTRADAY_REGIME.get(swing_regime.upper(), "NEUTRAL")


def intraday_to_swing_regime(intraday_regime: str) -> str:
    """Convert intraday regime to swing regime."""
    return INTRADAY_TO_SWING_REGIME.get(intraday_regime.upper(), "NEUTRAL")


def get_engine_regime_weight(engine: str, regime: str) -> float:
    """
    Get regime weight for an engine.
    
    Accepts either swing or intraday regime name.
    """
    from swing.signals.engine_registry import ENGINE_REGIME_MAP, DEFAULT_REGIME_WEIGHT
    
    # Normalize regime to swing terminology
    swing_regime = intraday_to_swing_regime(regime)
    
    engine_map = ENGINE_REGIME_MAP.get(engine, {})
    return engine_map.get(swing_regime, DEFAULT_REGIME_WEIGHT.get(swing_regime, 1.0))


def get_regime_alignment(engine: str, swing_regime: str, intraday_regime: str) -> dict:
    """
    Check if swing and intraday regimes are aligned for an engine.
    Returns alignment info for logging/debugging.
    """
    expected_intraday = swing_to_intraday_regime(swing_regime)
    aligned = intraday_regime.upper() == expected_intraday.upper()
    
    return {
        "engine": engine,
        "swing_regime": swing_regime,
        "intraday_regime": intraday_regime,
        "expected_intraday": expected_intraday,
        "aligned": aligned,
        "weight": get_engine_regime_weight(engine, intraday_regime),
    }


def log_regime_alignment(engine: str, swing_regime: str, intraday_regime: str) -> None:
    """Log regime alignment for debugging."""
    from loguru import logger
    align = get_regime_alignment(engine, swing_regime, intraday_regime)
    if not align["aligned"]:
        logger.warning(
            f"  {engine}: regime misaligned — swing={align['swing_regime']} "
            f"→ intraday={align['intraday_regime']} (expected {align['expected_intraday']}) "
            f"| weight={align['weight']:.2f}"
        )
    else:
        logger.debug(
            f"  {engine}: regime aligned — swing={align['swing_regime']} "
            f"→ intraday={align['intraday_regime']} | weight={align['weight']:.2f}"
        )


if __name__ == "__main__":
    # Test mappings
    print("Swing → Intraday:")
    for swing in ["TRENDING", "RISK ON", "NEUTRAL", "RECOVERING", "RISK OFF"]:
        print(f"  {swing} → {swing_to_intraday_regime(swing)}")
    
    print("\nIntraday → Swing:")
    for intra in ["RISK_ON", "NEUTRAL", "CAUTION", "RISK_OFF"]:
        print(f"  {intra} → {intraday_to_swing_regime(intra)}")
    
    print("\nAlignment checks:")
    test_cases = [
        ("ORB", "TRENDING", "RISK_ON"),
        ("SDN", "NEUTRAL", "NEUTRAL"),
        ("CTL", "RISK OFF", "RISK_OFF"),
        ("VWR", "RECOVERING", "CAUTION"),
    ]
    for engine, swing, intra in test_cases:
        print(f"  {engine}: {get_regime_alignment(engine, swing, intra)}")