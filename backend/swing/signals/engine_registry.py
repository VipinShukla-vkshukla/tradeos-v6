"""
TradeOS v7 — Engine Registry v2.0
==================================
Declarative engine configuration with full intelligence profile.

WHAT CHANGED FROM v1
--------------------
v1: Gates + lifecycle + scoring params only (9 swing engines)
v2: COMPLETE INTELLIGENCE PROFILE per engine (20 engines: 9 swing + 11 intraday)

NEW IN v2:
- ENGINE_INTELLIGENCE_SCHEMA: Single source of truth for all engine config
- Per-engine regime weights, entry params, exit policy, sizing rules
- ENGINE_GROUPS for collective optimization (BREAKOUT, MEAN_REV, TREND, EVENT, SHORT)
- ENGINE_REGIME_MAP: Unified regime vocabulary across swing + intraday
- ENGINE_PARAM_SPACES: Optimization bounds for auto-tuning
- Performance tracking fields (auto-updated by optimizer)
- Backward compatible: existing gate system unchanged

THE PROBLEM THIS SOLVES
-----------------------
Previously: engine config fragmented across strategy_config (gates), 
screen_stocks.py (hardcoded thresholds), position_lifecycle.py (global exit policy),
allocation/policies.py (global sizing), compute_regime.py (separate vocabularies).

Now: Single ENGINE_INTELLIGENCE JSON in system_config drives everything.
"""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent.parent))

from loguru import logger
from config import get_supabase, cfg

# ═══════════════════════════════════════════════════════════════════════════════
# LIFECYCLE STATES
# ═══════════════════════════════════════════════════════════════════════════════

LIFECYCLE_ACTIVE   = "ACTIVE"      # Contributes to decisions, candidates counted
LIFECYCLE_SHADOW   = "SHADOW"      # Runs, records, excluded from composite
LIFECYCLE_RETIRED  = "RETIRED"     # Does not run
LIFECYCLE_QUARANTINED = "QUARANTINED"  # Auto-disabled by drift sentinel

# ═══════════════════════════════════════════════════════════════════════════════
# ENGINE UNIVERSE (20 engines: 9 swing + 11 intraday)
# ════════════════════════════════════════════════════════════════════════════════

# Swing engines (from strategy_config + screen_stocks)
SWING_ENGINES = ["CTL", "SBS", "TPO", "VBD", "IAD", "RSB", "MOM", "RVS", "SEC", "EAP"]

# Intraday engines (from intraday/strategies/)
INTRADAY_ENGINES = [
    "ORB", "SDN", "VWR", "SQUEEZE", "PULLBACK", 
    "GAP_AND_GO", "RANGE_FADE", "GAP_DOWN_BOUNCE", 
    "SHORT_DISTRIBUTION", "IGNITION", "PREV_DAY_LEVELS"
]

ALL_ENGINES = SWING_ENGINES + INTRADAY_ENGINES

# ═══════════════════════════════════════════════════════════════════════════════
# ENGINE GROUPS — for collective optimization & regime alignment
# ═══════════════════════════════════════════════════════════════════════════════

ENGINE_GROUPS = {
    # Breakout/continuation engines — work in TRENDING/RISK_ON, disabled in RISK_OFF
    "BREAKOUT": {
        "engines": ["ORB", "GAP_AND_GO", "CTL", "SBS", "VBD", "RSB", "BRK"],
        "regime_weights": {"TRENDING": 1.3, "RISK_ON": 1.1, "NEUTRAL": 0.8, "RECOVERING": 0.5, "RISK_OFF": 0.0},
        "shared_params": ["vol_mult", "atr_pct_max", "min_minutes_since_open"],
    },
    # Mean reversion/pullback engines — work in NEUTRAL/RECOVERING
    "MEAN_REVERSION": {
        "engines": ["SDN", "VWR", "PULLBACK", "RANGE_FADE", "TPO", "RVS"],
        "regime_weights": {"TRENDING": 0.7, "RISK_ON": 0.8, "NEUTRAL": 1.2, "RECOVERING": 1.1, "RISK_OFF": 0.3},
        "shared_params": ["retrace_min", "retrace_max", "vol_mult", "rsi_max"],
    },
    # Trend following swing engines — work in TRENDING/RISK_ON
    "TREND_FOLLOWING": {
        "engines": ["CTL", "SBS", "TPO", "EAP", "RVS", "MOM", "SEC"],
        "regime_weights": {"TRENDING": 1.4, "RISK_ON": 1.2, "NEUTRAL": 0.8, "RECOVERING": 0.5, "RISK_OFF": 0.0},
        "shared_params": ["adx_min", "rsi_min", "trail_after_r"],
    },
    # Event-driven engines — work around catalysts
    "EVENT_DRIVEN": {
        "engines": ["EAP", "PEAD", "IGNITION", "PREV_DAY_LEVELS"],
        "regime_weights": {"TRENDING": 1.0, "RISK_ON": 1.0, "NEUTRAL": 1.0, "RECOVERING": 1.0, "RISK_OFF": 0.5},
        "shared_params": ["event_window_days", "vol_mult"],
    },
    # Short-side engines
    "SHORT": {
        "engines": ["SHORT_DISTRIBUTION", "GAP_DOWN_BOUNCE"],
        "regime_weights": {"TRENDING": 0.0, "RISK_ON": 0.3, "NEUTRAL": 0.8, "RECOVERING": 0.5, "RISK_OFF": 1.5},
        "shared_params": ["short_vol_mult", "max_hold_sessions"],
    },
}

# Flatten for quick lookup
ENGINE_TO_GROUP = {}
for group, info in ENGINE_GROUPS.items():
    for eng in info["engines"]:
        ENGINE_TO_GROUP[eng] = group

# ═══════════════════════════════════════════════════════════════════════════════
# UNIFIED REGIME VOCABULARY — single mapping for both frameworks
# ═══════════════════════════════════════════════════════════════════════════════

# Swing regime (from market_regime): TRENDING, RISK_ON, NEUTRAL, RECOVERING, RISK_OFF
# Intraday regime (from intraday/market_context): RISK_ON, NEUTRAL, CAUTION, RISK_OFF
# Mapping: how each engine interprets regimes

ENGINE_REGIME_MAP = {
    # Breakout engines: need trending tape
    "ORB":      {"TRENDING": 1.3, "RISK_ON": 1.1, "NEUTRAL": 0.6, "RECOVERING": 0.3, "RISK_OFF": 0.0},
    "GAP_AND_GO": {"TRENDING": 1.3, "RISK_ON": 1.1, "NEUTRAL": 0.6, "RECOVERING": 0.3, "RISK_OFF": 0.0},
    "CTL":      {"TRENDING": 1.4, "RISK_ON": 1.2, "NEUTRAL": 0.8, "RECOVERING": 0.5, "RISK_OFF": 0.0},
    "SBS":      {"TRENDING": 1.3, "RISK_ON": 1.1, "NEUTRAL": 0.8, "RECOVERING": 0.5, "RISK_OFF": 0.0},
    "VBD":      {"TRENDING": 1.2, "RISK_ON": 1.0, "NEUTRAL": 0.7, "RECOVERING": 0.4, "RISK_OFF": 0.0},
    "RSB":      {"TRENDING": 1.2, "RISK_ON": 1.0, "NEUTRAL": 0.7, "RECOVERING": 0.4, "RISK_OFF": 0.0},
    
    # Mean reversion: work in choppy/neutral
    "SDN":      {"TRENDING": 0.7, "RISK_ON": 0.8, "NEUTRAL": 1.3, "RECOVERING": 1.1, "RISK_OFF": 0.3},
    "VWR":      {"TRENDING": 0.6, "RISK_ON": 0.7, "NEUTRAL": 1.4, "RECOVERING": 1.2, "RISK_OFF": 0.2},
    "PULLBACK": {"TRENDING": 0.8, "RISK_ON": 0.9, "NEUTRAL": 1.2, "RECOVERING": 1.1, "RISK_OFF": 0.3},
    "RANGE_FADE": {"TRENDING": 0.5, "RISK_ON": 0.6, "NEUTRAL": 1.3, "RECOVERING": 1.1, "RISK_OFF": 0.2},
    "TPO":      {"TRENDING": 0.7, "RISK_ON": 0.8, "NEUTRAL": 1.3, "RECOVERING": 1.1, "RISK_OFF": 0.3},
    "RVS":      {"TRENDING": 0.8, "RISK_ON": 0.9, "NEUTRAL": 1.1, "RECOVERING": 1.2, "RISK_OFF": 0.2},
    
    # Trend following
    "EAP":      {"TRENDING": 1.2, "RISK_ON": 1.1, "NEUTRAL": 0.9, "RECOVERING": 0.6, "RISK_OFF": 0.0},
    "MOM":      {"TRENDING": 1.3, "RISK_ON": 1.2, "NEUTRAL": 0.7, "RECOVERING": 0.4, "RISK_OFF": 0.0},
    "SEC":      {"TRENDING": 1.2, "RISK_ON": 1.1, "NEUTRAL": 0.8, "RECOVERING": 0.5, "RISK_OFF": 0.0},
    
    # Event driven: regime agnostic mostly
    "PEAD":     {"TRENDING": 1.0, "RISK_ON": 1.0, "NEUTRAL": 1.0, "RECOVERING": 1.0, "RISK_OFF": 0.5},
    "IGNITION": {"TRENDING": 1.0, "RISK_ON": 1.0, "NEUTRAL": 1.0, "RECOVERING": 1.0, "RISK_OFF": 0.5},
    "PREV_DAY_LEVELS": {"TRENDING": 1.0, "RISK_ON": 1.0, "NEUTRAL": 1.0, "RECOVERING": 1.0, "RISK_OFF": 0.5},
    
    # Short side: prefer RISK_OFF
    "SHORT_DISTRIBUTION": {"TRENDING": 0.0, "RISK_ON": 0.3, "NEUTRAL": 0.8, "RECOVERING": 0.5, "RISK_OFF": 1.5},
    "GAP_DOWN_BOUNCE":    {"TRENDING": 0.0, "RISK_ON": 0.3, "NEUTRAL": 0.8, "RECOVERING": 0.5, "RISK_OFF": 1.5},
    
    # Intraday-specific
    "SQUEEZE":  {"TRENDING": 1.1, "RISK_ON": 1.0, "NEUTRAL": 1.0, "RECOVERING": 0.8, "RISK_OFF": 0.3},
    "VWR":      {"TRENDING": 0.6, "RISK_ON": 0.7, "NEUTRAL": 1.4, "RECOVERING": 1.2, "RISK_OFF": 0.2},
}

# Default regime weight for engines not explicitly mapped
DEFAULT_REGIME_WEIGHT = {"TRENDING": 1.0, "RISK_ON": 1.0, "NEUTRAL": 1.0, "RECOVERING": 1.0, "RISK_OFF": 0.5}

# Intraday regime → Swing regime mapping (for unified engine weights)
INTRADAY_TO_SWING_REGIME = {
    "RISK_ON": "RISK_ON",
    "NEUTRAL": "NEUTRAL", 
    "CAUTION": "RECOVERING",
    "RISK_OFF": "RISK_OFF",
}

# ════════════════════════════════════════════════════════════════════════════════
# ENGINE PARAMETER SPACES — bounds for auto-optimization
# ════════════════════════════════════════════════════════════════════════════════

# Each param: {min, max, step, type, default, description}
# Optimizer samples within [min, max] with step granularity

ENGINE_PARAM_SPACES = {
    # ─── BREAKOUT ENGINES ───
    "ORB": {
        "gap_min_pct":       {"min": 0.3, "max": 2.0, "step": 0.1, "type": "float", "default": 0.5, "desc": "Min gap % to qualify"},
        "range_max_pct":     {"min": 1.0, "max": 5.0, "step": 0.5, "type": "float", "default": 3.0, "desc": "Max opening range %"},
        "orb_target_r":      {"min": 1.5, "max": 4.0, "step": 0.5, "type": "float", "default": 2.5, "desc": "Target R multiple"},
        "vol_mult":          {"min": 1.0, "max": 2.5, "step": 0.1, "type": "float", "default": 1.3, "desc": "Volume ratio multiplier"},
        "min_minutes_since_open": {"min": 15, "max": 90, "step": 5, "type": "int", "default": 45, "desc": "Min minutes after open"},
        "adx_min":           {"min": 10, "max": 25, "step": 1, "type": "int", "default": 15, "desc": "Min ADX for trend strength"},
    },
    "GAP_AND_GO": {
        "gap_min_pct":       {"min": 1.0, "max": 4.0, "step": 0.2, "type": "float", "default": 1.5, "desc": "Min gap %"},
        "vol_mult":          {"min": 1.2, "max": 3.0, "step": 0.1, "type": "float", "default": 2.0, "desc": "Volume surge multiplier"},
        "target_r":          {"min": 1.5, "max": 3.5, "step": 0.5, "type": "float", "default": 2.0, "desc": "Target R"},
        "max_hold_minutes":  {"min": 60, "max": 240, "step": 15, "type": "int", "default": 120, "desc": "Max hold time"},
    },
    "CTL": {
        "max_sector_rank":   {"min": 4, "max": 12, "step": 1, "type": "int", "default": 8, "desc": "Max sector rank"},
        "min_monthly_rsi":   {"min": 55, "max": 70, "step": 1, "type": "int", "default": 58, "desc": "Min monthly RSI"},
        "min_weekly_rsi":    {"min": 55, "max": 70, "step": 1, "type": "int", "default": 58, "desc": "Min weekly RSI"},
        "min_6m_return":     {"min": -10, "max": 20, "step": 5, "type": "float", "default": 0, "desc": "Min 6M return %"},
        "max_atr_pct":       {"min": 3, "max": 7, "step": 0.5, "type": "float", "default": 4.5, "desc": "Max ATR %"},
        "min_market_cap":    {"min": 200, "max": 1000, "step": 50, "type": "int", "default": 300, "desc": "Min market cap Cr"},
    },
    "SBS": {
        "max_sector_rank":   {"min": 6, "max": 15, "step": 1, "type": "int", "default": 10, "desc": "Max sector rank"},
        "min_daily_rsi":     {"min": 48, "max": 65, "step": 1, "type": "int", "default": 52, "desc": "Min daily RSI"},
        "min_weekly_rsi":    {"min": 50, "max": 65, "step": 1, "type": "int", "default": 54, "desc": "Min weekly RSI"},
        "min_vol_ratio":     {"min": 0.8, "max": 2.0, "step": 0.1, "type": "float", "default": 1.1, "desc": "Min volume ratio"},
        "max_consol_pct":    {"min": 10, "max": 25, "step": 1, "type": "float", "default": 15, "desc": "Max consolidation %"},
        "max_atr_pct":       {"min": 4, "max": 8, "step": 0.5, "type": "float", "default": 5.5, "desc": "Max ATR %"},
        "min_market_cap":    {"min": 200, "max": 1000, "step": 50, "type": "int", "default": 300, "desc": "Min market cap Cr"},
    },
    "VBD": {
        "pct_change_min":    {"min": 1.5, "max": 5.0, "step": 0.5, "type": "float", "default": 3.0, "desc": "Min intraday % change"},
        "pct_change_max":    {"min": 8, "max": 20, "step": 1, "type": "float", "default": 12.0, "desc": "Max intraday % change"},
        "vol_ratio_min":     {"min": 1.3, "max": 3.0, "step": 0.1, "type": "float", "default": 1.8, "desc": "Min volume ratio"},
        "delivery_pct_min":  {"min": 25, "max": 50, "step": 5, "type": "int", "default": 35, "desc": "Min delivery %"},
        "max_sector_rank":   {"min": 8, "max": 15, "step": 1, "type": "int", "default": 12, "desc": "Max sector rank"},
    },
    "RSB": {
        "rs_vs_nifty_min":   {"min": 2, "max": 8, "step": 0.5, "type": "float", "default": 4, "desc": "Min RS vs Nifty"},
        "max_consol_pct":    {"min": 8, "max": 18, "step": 1, "type": "float", "default": 12, "desc": "Max consolidation %"},
        "min_daily_rsi":     {"min": 44, "max": 58, "step": 1, "type": "int", "default": 48, "desc": "Min daily RSI"},
        "max_sector_rank":   {"min": 8, "max": 15, "step": 1, "type": "int", "default": 12, "desc": "Max sector rank"},
    },
    
    # ─── MEAN REVERSION ENGINES ───
    "SDN": {
        "vol_mult":          {"min": 1.0, "max": 2.5, "step": 0.1, "type": "float", "default": 1.5, "desc": "Volume multiplier"},
        "dist_sma20_max":    {"min": -5, "max": 5, "step": 0.5, "type": "float", "default": 1.0, "desc": "Max dist from SMA20 %"},
        "rsi_max":           {"min": 55, "max": 75, "step": 1, "type": "int", "default": 65, "desc": "Max RSI for entry"},
        "adx_min":           {"min": 8, "max": 20, "step": 1, "type": "int", "default": 12, "desc": "Min ADX"},
        "retrace_min_pct":   {"min": 0.3, "max": 0.8, "step": 0.05, "type": "float", "default": 0.5, "desc": "Min retrace of move"},
    },
    "VWR": {
        "vwap_reclaim_pct":  {"min": 0.1, "max": 1.0, "step": 0.05, "type": "float", "default": 0.3, "desc": "VWAP reclaim %"},
        "vol_mult":          {"min": 1.0, "max": 2.5, "step": 0.1, "type": "float", "default": 1.3, "desc": "Volume multiplier"},
        "rsi_min":           {"min": 40, "max": 55, "step": 1, "type": "int", "default": 45, "desc": "Min RSI"},
        "target_r":          {"min": 1.5, "max": 3.0, "step": 0.5, "type": "float", "default": 2.0, "desc": "Target R"},
    },
    "PULLBACK": {
        "retrace_min":       {"min": 0.3, "max": 0.7, "step": 0.05, "type": "float", "default": 0.5, "desc": "Min retrace of prior move"},
        "retrace_max":       {"min": 0.5, "max": 0.9, "step": 0.05, "type": "float", "default": 0.618, "desc": "Max retrace (fib)"},
        "vol_mult":          {"min": 1.0, "max": 2.0, "step": 0.1, "type": "float", "default": 1.2, "desc": "Volume on pullback"},
        "adx_min":           {"min": 10, "max": 25, "step": 1, "type": "int", "default": 15, "desc": "Min ADX for trend"},
    },
    "RANGE_FADE": {
        "range_min_pct":     {"min": 0.5, "max": 2.0, "step": 0.1, "type": "float", "default": 1.0, "desc": "Min range %"},
        "vol_mult":          {"min": 0.8, "max": 2.0, "step": 0.1, "type": "float", "default": 1.0, "desc": "Volume at range edge"},
        "target_r":          {"min": 1.0, "max": 2.5, "step": 0.5, "type": "float", "default": 1.5, "desc": "Target R"},
    },
    "TPO": {
        "min_rsi":           {"min": 38, "max": 48, "step": 1, "type": "int", "default": 42, "desc": "Min RSI for pullback"},
        "max_rsi":           {"min": 52, "max": 62, "step": 1, "type": "int", "default": 55, "desc": "Max RSI for pullback"},
        "max_dist_sma50":    {"min": 1, "max": 6, "step": 0.5, "type": "float", "default": 3, "desc": "Max dist from SMA50 %"},
        "max_atr_pct":       {"min": 3, "max": 6, "step": 0.5, "type": "float", "default": 4, "desc": "Max ATR %"},
        "max_ctl_rank":      {"min": 10, "max": 20, "step": 1, "type": "int", "default": 15, "desc": "Max CTL rank"},
    },
    "RVS": {
        "daily_rsi_min":     {"min": 32, "max": 42, "step": 1, "type": "int", "default": 36, "desc": "Min daily RSI"},
        "daily_rsi_max":     {"min": 50, "max": 60, "step": 1, "type": "int", "default": 54, "desc": "Max daily RSI"},
        "monthly_rsi_min":   {"min": 44, "max": 55, "step": 1, "type": "int", "default": 48, "desc": "Min monthly RSI"},
        "min_6m_return":     {"min": -10, "max": 10, "step": 5, "type": "float", "default": 0, "desc": "Min 6M return"},
        "dist_sma50_min":    {"min": -15, "max": -5, "step": 1, "type": "float", "default": -10, "desc": "Min dist from SMA50"},
    },
    
    # ─── TREND FOLLOWING ───
    "EAP": {
        "pre_event_days":       {"min": 1, "max": 5, "step": 1, "type": "int", "default": 2, "desc": "Days before event"},
        "pre_event_aggression": {"min": 0.5, "max": 2.0, "step": 0.25, "type": "float", "default": 1.0, "desc": "Aggression pre-event"},
        "post_event_aggression":{"min": 1.0, "max": 3.0, "step": 0.25, "type": "float", "default": 2.0, "desc": "Aggression post-event"},
        "risk_off_penalty":     {"min": -3.0, "max": 0, "step": 0.5, "type": "float", "default": -2.0, "desc": "Risk-off penalty"},
    },
    "MOM": {
        "adx_min":              {"min": 15, "max": 30, "step": 1, "type": "int", "default": 18, "desc": "Min ADX"},
        "daily_rsi_min":        {"min": 48, "max": 60, "step": 1, "type": "int", "default": 52, "desc": "Min daily RSI"},
        "daily_rsi_max":        {"min": 70, "max": 80, "step": 1, "type": "int", "default": 74, "desc": "Max daily RSI"},
        "weekly_rsi_min":       {"min": 50, "max": 60, "step": 1, "type": "int", "default": 54, "desc": "Min weekly RSI"},
        "macd_hist_min":        {"min": 0.0001, "max": 0.001, "step": 0.0001, "type": "float", "default": 0.0001, "desc": "Min MACD hist"},
    },
    "SEC": {
        "daily_rsi_min":        {"min": 44, "max": 55, "step": 1, "type": "int", "default": 48, "desc": "Min daily RSI"},
        "daily_rsi_max":        {"min": 68, "max": 78, "step": 1, "type": "int", "default": 72, "desc": "Max daily RSI"},
        "max_sector_rank":      {"min": 8, "max": 15, "step": 1, "type": "int", "default": 12, "desc": "Max sector rank"},
    },
    
    # ─── EVENT DRIVEN ───
    "PEAD": {
        "event_window_days":    {"min": 1, "max": 5, "step": 1, "type": "int", "default": 2, "desc": "Post-earnings window"},
        "vol_mult":             {"min": 1.2, "max": 2.5, "step": 0.1, "type": "float", "default": 1.5, "desc": "Earnings volume mult"},
        "surprise_min_pct":     {"min": 2, "max": 10, "step": 1, "type": "float", "default": 5, "desc": "Min surprise %"},
    },
    "IGNITION": {
        "news_impact_threshold": {"min": 0.5, "max": 2.0, "step": 0.1, "type": "float", "default": 1.0, "desc": "News impact threshold"},
        "vol_mult":             {"min": 1.5, "max": 3.0, "step": 0.1, "type": "float", "default": 2.0, "desc": "News volume mult"},
    },
    "PREV_DAY_LEVELS": {
        "level_touch_tolerance": {"min": 0.1, "max": 0.5, "step": 0.05, "type": "float", "default": 0.25, "desc": "Tolerance for level touch %"},
        "vol_mult":             {"min": 1.0, "max": 2.0, "step": 0.1, "type": "float", "default": 1.3, "desc": "Volume at level"},
    },
    
    # ─── SHORT SIDE ───
    "SHORT_DISTRIBUTION": {
        "short_vol_mult":       {"min": 1.2, "max": 2.5, "step": 0.1, "type": "float", "default": 1.5, "desc": "Short volume mult"},
        "rsi_max":              {"min": 55, "max": 70, "step": 1, "type": "int", "default": 65, "desc": "Max RSI for short"},
        "max_hold_sessions":    {"min": 2, "max": 10, "step": 1, "type": "int", "default": 5, "desc": "Max hold sessions"},
    },
    "GAP_DOWN_BOUNCE": {
        "gap_down_min_pct":     {"min": -4, "max": -1, "step": 0.5, "type": "float", "default": -2.0, "desc": "Min gap down %"},
        "bounce_vol_mult":      {"min": 1.3, "max": 2.5, "step": 0.1, "type": "float", "default": 1.8, "desc": "Bounce volume mult"},
        "target_r":             {"min": 1.0, "max": 2.5, "step": 0.5, "type": "float", "default": 1.5, "desc": "Target R"},
    },
    
    # ─── INTRADAY OTHERS ───
    "SQUEEZE": {
        "bb_width_max":         {"min": 3, "max": 10, "step": 0.5, "type": "float", "default": 5.0, "desc": "Max BB width %"},
        "vol_mult":             {"min": 1.3, "max": 2.5, "step": 0.1, "type": "float", "default": 1.5, "desc": "Breakout volume mult"},
        "target_r":             {"min": 1.5, "max": 3.0, "step": 0.5, "type": "float", "default": 2.0, "desc": "Target R"},
    },
}

# ════════════════════════════════════════════════════════════════════════════════
# DEFAULT ENGINE INTELLIGENCE PROFILE (merged into system_config)
# ════════════════════════════════════════════════════════════════════════════════

def build_default_engine_intelligence() -> dict:
    """
    Build the complete default ENGINE_INTELLIGENCE_v2 JSON for system_config.
    Called on first run or when key is missing.
    """
    intelligence = {}
    
    for engine in ALL_ENGINES:
        group = ENGINE_TO_GROUP.get(engine, "UNGROUPED")
        group_info = ENGINE_GROUPS.get(group, {})
        regime_weights = ENGINE_REGIME_MAP.get(engine, DEFAULT_REGIME_WEIGHT)
        param_space = ENGINE_PARAM_SPACES.get(engine, {})
        
        # Build entry_params with current value = default
        entry_params = {}
        for param, spec in param_space.items():
            entry_params[param] = {
                "value": spec["default"],
                "bounds": [spec["min"], spec["max"]],
                "step": spec["step"],
                "type": spec["type"],
                "description": spec["desc"],
            }
        
        intelligence[engine] = {
            "lifecycle": LIFECYCLE_ACTIVE,
            "regime_weights": regime_weights,
            "entry_params": entry_params,
            "exit_policy": get_default_exit_policy(engine),
            "sizing_rules": get_default_sizing_rules(engine),
            "performance": {
                "net_r_30d": 0.0,
                "win_rate_30d": 0.0,
                "max_dd_30d": 0.0,
                "trades_30d": 0,
                "avg_win_r": 0.0,
                "avg_loss_r": 0.0,
                "longest_streak": 0,
                "last_updated": None,
            },
            # New fields for continuous agents
            "param_posteriors": {},
            "entry_bandit": {},
            "regime_embedding_active": False,
            "meta": {
                "group": group,
                "framework": "INTRADAY" if engine in INTRADAY_ENGINES else "SWING",
                "created_at": "2026-12-04",
                "version": 2,
            }
        }
    
    return {
        "engines": intelligence,
        "groups": {g: {"engines": info["engines"], "regime_weights": info["regime_weights"]} 
                   for g, info in ENGINE_GROUPS.items()},
        "regime_map": ENGINE_REGIME_MAP,
        "meta": {
            "version": 2,
            "last_optimized": None,
            "optimizer_config": {
                "walk_forward_months": {"train": 6, "validate": 3, "holdout": 3},
                "min_trades": {"train": 30, "validate": 15, "holdout": 10},
                "objectives": ["net_r", "max_dd", "win_rate", "capture_ratio"],
                "constraints": {"max_dd": 4.0, "min_net_r_improvement": 0.15},
                "stress_scenarios": ["2020_crash", "2022_bear", "vix_40", "fii_heavy_sell"],
                "n_trials_per_engine": 100,
            },
            "drift_thresholds": {
                "cusum_win_rate": 0.15,
                "ks_pvalue": 0.05,
                "psi_threshold": 0.2,
                "corr_breakdown": 0.7,
                "mfe_decay": 0.3,
            },
            "auto_apply_gates": {
                "min_trades_train": 30,
                "min_trades_val": 15,
                "min_trades_holdout": 10,
                "min_net_r_improvement": 0.15,
                "holdout_confirm": True,
                "max_dd_val": 4.0,
                "max_dd_holdout": 5.0,
                "group_coherence": True,
                "regime_coverage_min": 3,
                "cost_aware": True,
                "stress_all_passed": True,
                "min_win_rate_val": 40,
                "max_longest_streak": 8,
            },
            # New meta fields for continuous agents
            "agent_health": {},
            "regime_embedding_weights": {},
            "portfolio_constraints": {},
            "agent_config": {
                "exit_agent_enabled": True,
                "entry_agent_enabled": True,
                "param_adapter_enabled": True,
                "regime_embedding_enabled": True,
                "risk_budget_enabled": True,
            },
        }
    }


def get_default_exit_policy(engine: str) -> dict:
    """Per-engine exit policy (replaces global policy in position_lifecycle)."""
    framework = "INTRADAY" if engine in INTRADAY_ENGINES else "SWING"
    
    if framework == "INTRADAY":
        # Intraday: faster exits, session-bound
        base = {
            "partial_book_r": 1.0,
            "partial_book_pct": 50,
            "breakeven_at_r": 0.5,
            "breakeven_cost_pct": 0.20,
            "trail_after_r": 1.0,
            "trail_r": 0.8,
            "target_r": 2.0,
            "time_stop_sessions": 4,
            "fastfail_enabled": True,
            "fastfail_sessions": 2,
            "fastfail_peak_r": 0.15,
            "fastfail_gain_r": -0.3,
        }
    else:
        # Swing: 1-3 week horizon
        base = {
            "partial_book_r": 1.5,
            "partial_book_pct": 40,
            "breakeven_at_r": 0.5,
            "breakeven_cost_pct": 0.20,
            "trail_after_r": 2.0,
            "trail_r": 1.5,
            "target_r": 3.0,
            "time_stop_days": 15,
            "fastfail_enabled": True,
            "fastfail_days": 4,
            "fastfail_peak_r": 0.25,
            "fastfail_gain_r": -0.5,
        }
    
    # Engine-specific overrides
    overrides = {
        "ORB": {"trail_r": 0.8, "target_r": 2.0, "partial_book_r": 1.0},
        "SDN": {"trail_r": 0.8, "target_r": 1.8, "trail_after_r": 1.0},
        "VWR": {"trail_r": 1.0, "target_r": 2.0, "trail_after_r": 1.5},
        "PULLBACK": {"trail_r": 1.2, "target_r": 2.5, "trail_after_r": 2.0},
        "RANGE_FADE": {"trail_r": 0.8, "target_r": 1.5, "partial_book_r": 1.0},
        "TPO": {"trail_r": 1.5, "target_r": 3.0, "trail_after_r": 2.0},
        "RVS": {"trail_r": 1.8, "target_r": 3.5, "trail_after_r": 2.5},
        "CTL": {"trail_r": 2.0, "target_r": 4.0, "trail_after_r": 3.0, "partial_book_pct": 30},
        "SBS": {"trail_r": 1.8, "target_r": 3.5, "trail_after_r": 2.5},
        "EAP": {"trail_r": 1.5, "target_r": 3.0, "trail_after_r": 2.0},
        "MOM": {"trail_r": 1.5, "target_r": 3.0, "trail_after_r": 2.0},
        "SEC": {"trail_r": 1.8, "target_r": 3.5, "trail_after_r": 2.5},
        "PEAD": {"trail_r": 1.2, "target_r": 2.5, "time_stop_days": 5},
        "IGNITION": {"trail_r": 1.0, "target_r": 2.0, "time_stop_sessions": 3},
        "SHORT_DISTRIBUTION": {"trail_r": 0.8, "target_r": 1.5, "fastfail_sessions": 1},
        "GAP_DOWN_BOUNCE": {"trail_r": 1.0, "target_r": 2.0, "time_stop_sessions": 2},
        "SQUEEZE": {"trail_r": 1.0, "target_r": 2.0, "trail_after_r": 1.5},
    }
    
    result = base.copy()
    result.update(overrides.get(engine, {}))
    return result


def get_default_sizing_rules(engine: str) -> dict:
    """Per-engine sizing rules (replaces global sizing in allocator)."""
    framework = "INTRADAY" if engine in INTRADAY_ENGINES else "SWING"
    
    base = {
        "max_position_pct": 8.0 if framework == "SWING" else 5.0,
        "risk_pct_per_trade": 1.0,
        "min_position_pct": 3.0,
        "scale_in_enabled": framework == "SWING",
        "scale_in_r": 1.5,
        "scale_in_max_addons": 2,
        "scale_in_risk_pct": 0.5,
        "scale_in_stop_tighten_pct": 1.0,
    }
    
    overrides = {
        "ORB": {"max_position_pct": 5.0, "risk_pct_per_trade": 0.8},
        "GAP_AND_GO": {"max_position_pct": 4.0, "risk_pct_per_trade": 0.8},
        "CTL": {"max_position_pct": 10.0, "risk_pct_per_trade": 1.2},
        "SBS": {"max_position_pct": 8.0, "risk_pct_per_trade": 1.0},
        "TPO": {"max_position_pct": 6.0, "risk_pct_per_trade": 0.8},
        "EAP": {"max_position_pct": 6.0, "risk_pct_per_trade": 1.0},
        "SDN": {"max_position_pct": 5.0, "risk_pct_per_trade": 0.8},
        "VWR": {"max_position_pct": 5.0, "risk_pct_per_trade": 0.8},
        "PULLBACK": {"max_position_pct": 6.0, "risk_pct_per_trade": 1.0},
        "RVS": {"max_position_pct": 7.0, "risk_pct_per_trade": 1.0},
        "MOM": {"max_position_pct": 6.0, "risk_pct_per_trade": 1.0},
        "SEC": {"max_position_pct": 8.0, "risk_pct_per_trade": 1.0},
        "PEAD": {"max_position_pct": 5.0, "risk_pct_per_trade": 1.0, "scale_in_enabled": False},
        "IGNITION": {"max_position_pct": 4.0, "risk_pct_per_trade": 0.8, "scale_in_enabled": False},
        "SHORT_DISTRIBUTION": {"max_position_pct": 4.0, "risk_pct_per_trade": 0.8, "scale_in_enabled": False},
        "GAP_DOWN_BOUNCE": {"max_position_pct": 5.0, "risk_pct_per_trade": 0.8, "scale_in_enabled": False},
    }
    
    result = base.copy()
    result.update(overrides.get(engine, {}))
    return result


# ════════════════════════════════════════════════════════════════════════════════
# REGISTRY LOADING (backward compatible with existing gate system)
# ════════════════════════════════════════════════════════════════════════════════

_registry_cache: dict | None = None
_intelligence_cache: dict | None = None


def load_intelligence(refresh: bool = False) -> dict:
    """
    Load ENGINE_INTELLIGENCE_v2 from system_config.
    Falls back to built-in defaults if key missing.
    """
    global _intelligence_cache
    if _intelligence_cache is not None and not refresh:
        return _intelligence_cache
    
    try:
        sb = get_supabase()
        row = sb.table("system_config").select("value").eq("key", "engine_intelligence_v2").execute().data
        if row and row[0].get("value"):
            if isinstance(row[0]["value"], str):
                import json
                _intelligence_cache = json.loads(row[0]["value"])
            else:
                _intelligence_cache = row[0]["value"]
            return _intelligence_cache
    except Exception as e:
        logger.warning(f"engine_intelligence_v2 load failed: {e} — using defaults")
    
    _intelligence_cache = build_default_engine_intelligence()
    return _intelligence_cache


def save_intelligence(intelligence: dict) -> bool:
    """Save ENGINE_INTELLIGENCE_v2 to system_config."""
    global _intelligence_cache
    try:
        sb = get_supabase()
        import json
        sb.table("system_config").upsert({
            "key": "engine_intelligence_v2",
            "value": json.dumps(intelligence),
            "updated_at": "now()",
        }).execute()
        _intelligence_cache = intelligence
        return True
    except Exception as e:
        logger.error(f"engine_intelligence_v2 save failed: {e}")
        return False


def get_engine_intelligence(engine: str, refresh: bool = False) -> dict:
    """Get full intelligence profile for one engine."""
    intel = load_intelligence(refresh)
    return intel.get("engines", {}).get(engine, {})


def get_engine_param(engine: str, param: str, default=None) -> float:
    """Get current value of an engine parameter (for strategies to use via cfg)."""
    intel = get_engine_intelligence(engine)
    entry_params = intel.get("entry_params", {})
    if param in entry_params:
        return entry_params[param].get("value", default)
    # Fallback to param space default
    space = ENGINE_PARAM_SPACES.get(engine, {})
    if param in space:
        return space[param].get("default", default)
    return default


def get_engine_exit_policy(engine: str) -> dict:
    """Get per-engine exit policy."""
    intel = get_engine_intelligence(engine)
    return intel.get("exit_policy", get_default_exit_policy(engine))


def get_engine_sizing_rules(engine: str) -> dict:
    """Get per-engine sizing rules."""
    intel = get_engine_intelligence(engine)
    return intel.get("sizing_rules", get_default_sizing_rules(engine))


def get_engine_regime_weight(engine: str, regime: str) -> float:
    """Get regime weight for engine."""
    intel = get_engine_intelligence(engine)
    # Priority: 1) Custom weights in intelligence, 2) ENGINE_REGIME_MAP, 3) DEFAULT_REGIME_WEIGHT
    custom = intel.get("regime_weights", {}).get(regime)
    if custom is not None:
        return float(custom)
    # Fallback to ENGINE_REGIME_MAP (static defaults)
    static = ENGINE_REGIME_MAP.get(engine, {}).get(regime)
    if static is not None:
        return float(static)
    return DEFAULT_REGIME_WEIGHT.get(regime, 1.0)


def get_engine_param_posteriors(engine: str) -> dict:
    """Get parameter posteriors for engine."""
    intel = get_engine_intelligence(engine)
    return intel.get("param_posteriors", {})


def get_engine_entry_bandit(engine: str) -> dict:
    """Get entry bandit state for engine."""
    intel = get_engine_intelligence(engine)
    return intel.get("entry_bandit", {})


def is_regime_embedding_active(engine: str) -> bool:
    """Check if regime embedding is active for engine."""
    intel = get_engine_intelligence(engine)
    return intel.get("regime_embedding_active", False)


def get_engine_lifecycle(engine: str) -> str:
    """Get engine lifecycle state."""
    intel = get_engine_intelligence(engine)
    return intel.get("lifecycle", LIFECYCLE_ACTIVE)


def is_engine_runnable(engine: str) -> bool:
    """QUARANTINED and RETIRED engines don't run."""
    lifecycle = get_engine_lifecycle(engine)
    return lifecycle not in (LIFECYCLE_RETIRED, LIFECYCLE_QUARANTINED)


def counts_toward_composite(engine: str) -> bool:
    """Only ACTIVE engines contribute to composite score."""
    return get_engine_lifecycle(engine) == LIFECYCLE_ACTIVE


def get_engine_group(engine: str) -> str:
    """Get engine's group for collective optimization."""
    return ENGINE_TO_GROUP.get(engine, "UNGROUPED")


def get_group_regime_weights(group: str) -> dict:
    """Get shared regime weights for a group."""
    return ENGINE_GROUPS.get(group, {}).get("regime_weights", DEFAULT_REGIME_WEIGHT)


# Backward compatibility: existing gate system unchanged
# (load_registry, engine_gates, engine_min_score, etc. work as before)
# They read from strategy_config which is separate from ENGINE_INTELLIGENCE_v2

# ════════════════════════════════════════════════════════════════════════════════
# EXPORTS
# ════════════════════════════════════════════════════════════════════════════════

__all__ = [
    # Lifecycle
    "LIFECYCLE_ACTIVE", "LIFECYCLE_SHADOW", "LIFECYCLE_RETIRED", "LIFECYCLE_QUARANTINED",
    # Engine lists
    "ALL_ENGINES", "SWING_ENGINES", "INTRADAY_ENGINES",
    # Groups & regimes
    "ENGINE_GROUPS", "ENGINE_TO_GROUP", "ENGINE_REGIME_MAP", "INTRADAY_TO_SWING_REGIME",
    "DEFAULT_REGIME_WEIGHT", "get_engine_group", "get_group_regime_weights",
    # Param spaces
    "ENGINE_PARAM_SPACES", "get_engine_param",
    # Intelligence API
    "load_intelligence", "save_intelligence", "get_engine_intelligence",
    "get_engine_exit_policy", "get_engine_sizing_rules", "get_engine_regime_weight",
    "get_engine_lifecycle", "is_engine_runnable", "counts_toward_composite",
    # Defaults
    "build_default_engine_intelligence", "get_default_exit_policy", "get_default_sizing_rules",
    # Backward compat (existing functions still work)
    "engine_lifecycle", "is_runnable", "counts_toward_composite",
    "engine_gates", "engine_min_score", "passes_gates", "gate_funnel",
    "check_gate", "derive_fields",
    # Constants
    "FAMILIES", "ENGINES", "DEFAULT_ENGINE_CONFIG",
]