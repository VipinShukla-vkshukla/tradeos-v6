"""
TradeOS v7 — Engine Parameter Access Layer
===========================================
Single access point for all engine parameters from ENGINE_INTELLIGENCE_v2.

Replaces direct hardcoded values and strategy_config lookups.
Strategies call: get_engine_param("CTL", "min_monthly_rsi", 58)
"""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent.parent))

from config import cfg_float, cfg_int, cfg_bool
from swing.signals.engine_registry import (
    get_engine_param, get_engine_exit_policy, get_engine_sizing_rules,
    get_engine_regime_weight, get_engine_lifecycle, is_engine_runnable,
    counts_toward_composite, get_engine_group, ENGINE_PARAM_SPACES,
    ENGINE_GROUPS, ENGINE_TO_GROUP, ENGINE_REGIME_MAP,
)

# ═════════════════════════════════════════════════════════════════════════════════
# MAIN ACCESS FUNCTIONS
# ════════════════════════════════════════════════════════════════════════════════

def get_param(engine: str, param: str, default=None):
    """
    Get a single engine parameter.
    Priority: ENGINE_INTELLIGENCE_v2.entry_params > ENGINE_PARAM_SPACES default > provided default.
    """
    return get_engine_param(engine, param, default)


def get_params(engine: str) -> dict:
    """Get all entry params for an engine as a flat dict."""
    from swing.signals.engine_registry import get_engine_intelligence
    intel = get_engine_intelligence(engine)
    return {k: v.get("value") for k, v in intel.get("entry_params", {}).items()}


def get_exit_policy(engine: str) -> dict:
    """Get per-engine exit policy."""
    from swing.signals.engine_registry import get_engine_exit_policy
    return get_engine_exit_policy(engine)


def get_sizing_rules(engine: str) -> dict:
    """Get per-engine sizing rules."""
    from swing.signals.engine_registry import get_engine_sizing_rules
    return get_engine_sizing_rules(engine)


def get_regime_weight(engine: str, regime: str) -> float:
    """Get regime weight for engine."""
    from swing.signals.engine_registry import get_engine_regime_weight
    return get_engine_regime_weight(engine, regime)


def get_lifecycle(engine: str) -> str:
    """Get engine lifecycle state."""
    from swing.signals.engine_registry import get_engine_lifecycle
    return get_engine_lifecycle(engine)


def is_runnable(engine: str) -> bool:
    """Check if engine is runnable (not QUARANTINED/RETIRED)."""
    from swing.signals.engine_registry import is_engine_runnable
    return is_engine_runnable(engine)


def counts_toward_composite(engine: str) -> bool:
    """Check if engine contributes to composite score."""
    from swing.signals.engine_registry import counts_toward_composite
    return counts_toward_composite(engine)


def get_group(engine: str) -> str:
    """Get engine's group."""
    from swing.signals.engine_registry import get_engine_group
    return get_engine_group(engine)


# ═════════════════════════════════════════════════════════════════════════════════
# BACKWARD COMPATIBILITY — strategy_config fallbacks
# ═════════════════════════════════════════════════════════════════════════════════

def get_ctl_params() -> dict:
    """CTL params with ENGINE_INTELLIGENCE primary, strategy_config fallback."""
    return {
        "max_sector_rank": get_param("CTL", "max_sector_rank", 8),
        "min_monthly_rsi": get_param("CTL", "min_monthly_rsi", 58),
        "min_weekly_rsi": get_param("CTL", "min_weekly_rsi", 58),
        "min_6m_return": get_param("CTL", "min_6m_return", 0),
        "max_atr_pct": get_param("CTL", "max_atr_pct", 4.5),
        "min_market_cap": get_param("CTL", "min_market_cap", 300),
    }


def get_sbs_params() -> dict:
    """SBS params with ENGINE_INTELLIGENCE primary, strategy_config fallback."""
    return {
        "max_sector_rank": get_param("SBS", "max_sector_rank", 10),
        "min_daily_rsi": get_param("SBS", "min_daily_rsi", 52),
        "min_weekly_rsi": get_param("SBS", "min_weekly_rsi", 54),
        "max_atr_pct": get_param("SBS", "max_atr_pct", 5.5),
        "min_vol_ratio": get_param("SBS", "min_vol_ratio", 1.1),
        "max_consol_pct": get_param("SBS", "max_consol_pct", 15),
        "min_market_cap": get_param("SBS", "min_market_cap", 300),
    }


def get_tpo_params(regime_name: str = "NEUTRAL") -> dict:
    """TPO params with ENGINE_INTELLIGENCE primary, strategy_config fallback."""
    base = {
        "max_dist_sma50": get_param("TPO", "max_dist_sma50", 4),
        "max_atr_pct": get_param("TPO", "max_atr_pct", 4),
        "max_ctl_rank": get_param("TPO", "max_ctl_rank", 15),
    }
    
    # Regime-aware RSI window
    if regime_name in ("TRENDING", "RISK ON"):
        base["min_rsi"], base["max_rsi"] = 44, 58
    elif regime_name == "RECOVERING":
        base["min_rsi"], base["max_rsi"] = 40, 53
    elif regime_name == "RISK OFF":
        base["min_rsi"], base["max_rsi"] = 38, 50
    else:
        base["min_rsi"] = get_param("TPO", "min_rsi", 42)
        base["max_rsi"] = get_param("TPO", "max_rsi", 55)
    
    return base


def get_pead_params() -> dict:
    """PEAD params from ENGINE_INTELLIGENCE."""
    return {
        "window_days": get_param("PEAD", "window_days", 5),
        "min_gap_pct": get_param("PEAD", "min_gap_pct", 2.0),
        "max_gap_pct": get_param("PEAD", "max_gap_pct", 12.0),
        "min_delivery_pct": get_param("PEAD", "min_delivery_pct", 45.0),
        "min_vol_ratio": get_param("PEAD", "min_vol_ratio", 1.5),
        "max_rsi": get_param("PEAD", "max_rsi", 80.0),
    }


def get_acc_params() -> dict:
    """ACC params from ENGINE_INTELLIGENCE."""
    return {
        "lookback_sessions": get_param("ACC", "lookback_sessions", 20),
        "min_elevated_days": get_param("ACC", "min_elevated_days", 8),
        "elevated_delivery_pct": get_param("ACC", "elevated_delivery_pct", 55.0),
        "max_pct_from_low": get_param("ACC", "max_pct_from_low", 25.0),
    }


def get_eap_params() -> dict:
    """EAP params from ENGINE_INTELLIGENCE."""
    return {
        "pre_event_days": get_param("EAP", "pre_event_days", 2),
        "pre_event_aggression": get_param("EAP", "pre_event_aggression", 1.0),
        "post_event_aggression": get_param("EAP", "post_event_aggression", 2.0),
        "risk_off_penalty": get_param("EAP", "risk_off_penalty", -2.0),
    }


def get_sec_params() -> dict:
    """SEC params from ENGINE_INTELLIGENCE."""
    return {
        "sector_rank": get_param("SEC", "sector_rank", 12),
        "daily_rsi_min": get_param("SEC", "daily_rsi_min", 48),
        "daily_rsi_max": get_param("SEC", "daily_rsi_max", 72),
    }


# ═════════════════════════════════════════════════════════════════════════════════
# INTRADAY ENGINE PARAMS
# ══════════════════════════════════════════════════════════════════════════════════

def get_orb_params() -> dict:
    return {
        "window_min": get_param("ORB", "window_min", 15),
        "min_range_frac": get_param("ORB", "min_range_frac", 0.15),
        "max_range_frac": get_param("ORB", "max_range_frac", 0.70),
        "max_chase_pct": get_param("ORB", "max_chase_pct", 0.60),
        "min_break_frac": get_param("ORB", "min_break_frac", 0.10),
        "retest_tolerance_pct": get_param("ORB", "retest_tolerance_pct", 0.15),
        "min_volume_ratio": get_param("ORB", "min_volume_ratio", 1.20),
        "require_above_pdh": get_param("ORB", "require_above_pdh", 1.0) >= 1.0,
        "stop_buffer_pct": get_param("ORB", "stop_buffer_pct", 0.10),
        "max_risk_pct": get_param("ORB", "max_risk_pct", 1.20),
        "target_r": get_param("ORB", "target_r", 2.0),
        "measured_move_target_enabled": get_param("ORB", "measured_move_target_enabled", True),
        "retest_confirmation_enabled": get_param("ORB", "retest_confirmation_enabled", True),
        "min_minutes_since_open": get_param("ORB", "min_minutes_since_open", 45.0),
    }


def get_sdn_params() -> dict:
    return {
        "window_bars": get_param("SDN", "window_bars", 8),
        "vol_mult": get_param("SDN", "vol_mult", 1.5),
        "dist_sma20_max": get_param("SDN", "dist_sma20_max", 1.0),
        "rsi_max": get_param("SDN", "rsi_max", 65),
        "adx_min": get_param("SDN", "adx_min", 12),
        "retrace_min_pct": get_param("SDN", "retrace_min_pct", 0.5),
    }


def get_vwr_params() -> dict:
    return {
        "lookback_bars": get_param("VWR", "lookback_bars", 12),
        "min_bars_below": get_param("VWR", "min_bars_below", 3),
        "max_extension_pct": get_param("VWR", "max_extension_pct", 0.45),
        "min_reclaim_pct": get_param("VWR", "min_reclaim_pct", 0.10),
        "stop_buffer_pct": get_param("VWR", "stop_buffer_pct", 0.20),
        "target_r": get_param("VWR", "target_r", 2.0),
    }


def get_vce_params() -> dict:
    return {
        "window_bars": get_param("VCE", "window_bars", 8),
        "max_contraction_ratio": get_param("VCE", "max_contraction_ratio", 0.65),
        "min_range_atr_frac": get_param("VCE", "min_range_atr_frac", 0.08),
        "max_chase_pct": get_param("VCE", "max_chase_pct", 0.45),
        "min_break_frac": get_param("VCE", "min_break_frac", 0.10),
        "min_volume_ratio": get_param("VCE", "min_volume_ratio", 1.40),
        "stop_buffer_pct": get_param("VCE", "stop_buffer_pct", 0.10),
        "target_r": get_param("VCE", "target_r", 2.0),
    }


def get_pullback_params() -> dict:
    return {
        "retrace_min": get_param("PULLBACK", "retrace_min", 0.5),
        "retrace_max": get_param("PULLBACK", "retrace_max", 0.618),
        "vol_mult": get_param("PULLBACK", "vol_mult", 1.2),
        "adx_min": get_param("PULLBACK", "adx_min", 15),
    }


def get_range_fade_params() -> dict:
    return {
        "range_min_pct": get_param("RANGE_FADE", "range_min_pct", 1.0),
        "vol_mult": get_param("RANGE_FADE", "vol_mult", 1.0),
        "target_r": get_param("RANGE_FADE", "target_r", 1.5),
    }


def get_gap_and_go_params() -> dict:
    return {
        "gap_min_pct": get_param("GAP_AND_GO", "gap_min_pct", 1.5),
        "vol_mult": get_param("GAP_AND_GO", "vol_mult", 2.0),
        "target_r": get_param("GAP_AND_GO", "target_r", 2.0),
        "max_hold_minutes": get_param("GAP_AND_GO", "max_hold_minutes", 120),
    }


def get_gap_down_bounce_params() -> dict:
    return {
        "gap_down_min_pct": get_param("GAP_DOWN_BOUNCE", "gap_down_min_pct", -2.0),
        "bounce_vol_mult": get_param("GAP_DOWN_BOUNCE", "bounce_vol_mult", 1.8),
        "target_r": get_param("GAP_DOWN_BOUNCE", "target_r", 1.5),
    }


def get_squeeze_params() -> dict:
    return {
        "bb_width_max": get_param("SQUEEZE", "bb_width_max", 5.0),
        "vol_mult": get_param("SQUEEZE", "vol_mult", 1.5),
        "target_r": get_param("SQUEEZE", "target_r", 2.0),
    }


def get_short_distribution_params() -> dict:
    return {
        "short_vol_mult": get_param("SHORT_DISTRIBUTION", "short_vol_mult", 1.5),
        "rsi_max": get_param("SHORT_DISTRIBUTION", "rsi_max", 65),
        "max_hold_sessions": get_param("SHORT_DISTRIBUTION", "max_hold_sessions", 5),
    }


def get_ignition_params() -> dict:
    return {
        "news_impact_threshold": get_param("IGNITION", "news_impact_threshold", 1.0),
        "vol_mult": get_param("IGNITION", "vol_mult", 2.0),
    }


def get_prev_day_levels_params() -> dict:
    return {
        "level_touch_tolerance": get_param("PREV_DAY_LEVELS", "level_touch_tolerance", 0.25),
        "vol_mult": get_param("PREV_DAY_LEVELS", "vol_mult", 1.3),
    }


def get_vbd_params() -> dict:
    return {
        "pct_chg_min": get_param("VBD", "pct_chg_min", 3.0),
        "pct_chg_max": get_param("VBD", "pct_chg_max", 12.0),
        "vol_r_min": get_param("VBD", "vol_r_min", 1.8),
        "delivery_min": get_param("VBD", "delivery_min", 35.0),
        "consol_max": get_param("VBD", "consol_max", 999.0),
        "above_50": get_param("VBD", "above_50", True),
        "adx_min": get_param("VBD", "adx_min", 0.0),
        "market_cap_min": get_param("VBD", "market_cap_min", 300.0),
    }


def get_iad_params() -> dict:
    return {
        "delivery_min": get_param("IAD", "delivery_min", 50.0),
        "vol_r_min": get_param("IAD", "vol_r_min", 1.2),
        "market_cap_min": get_param("IAD", "market_cap_min", 300.0),
        "above_50": get_param("IAD", "above_50", True),
        "consol_max": get_param("IAD", "consol_max", 20.0),
        "sector_rank_max": get_param("IAD", "sector_rank_max", 14.0),
    }


def get_rsb_params() -> dict:
    return {
        "rs_vs_nifty_min": get_param("RSB", "rs_vs_nifty_min", 4.0),
        "consol_max": get_param("RSB", "consol_max", 12.0),
        "above_50": get_param("RSB", "above_50", True),
        "market_cap_min": get_param("RSB", "market_cap_min", 300.0),
        "daily_rsi_min": get_param("RSB", "daily_rsi_min", 48.0),
        "sector_rank_max": get_param("RSB", "sector_rank_max", 12.0),
    }


def get_mom_params() -> dict:
    return {
        "above_50": get_param("MOM", "above_50", True),
        "sma50_gt_200": get_param("MOM", "sma50_gt_200", True),
        "above_st": get_param("MOM", "above_st", True),
        "adx_min": get_param("MOM", "adx_min", 18.0),
        "daily_rsi_min": get_param("MOM", "daily_rsi_min", 52.0),
        "daily_rsi_max": get_param("MOM", "daily_rsi_max", 74.0),
        "weekly_rsi_min": get_param("MOM", "weekly_rsi_min", 54.0),
        "macd_hist_min": get_param("MOM", "macd_hist_min", 0.0001),
        "market_cap_min": get_param("MOM", "market_cap_min", 300.0),
        "sector_rank_max": get_param("MOM", "sector_rank_max", 12.0),
    }


def get_rvs_params() -> dict:
    return {
        "daily_rsi_min": get_param("RVS", "daily_rsi_min", 36.0),
        "daily_rsi_max": get_param("RVS", "daily_rsi_max", 54.0),
        "monthly_rsi_min": get_param("RVS", "monthly_rsi_min", 48.0),
        "sma50_gt_200": get_param("RVS", "sma50_gt_200", True),
        "ret_6m_min": get_param("RVS", "ret_6m_min", 0.0),
        "dist_sma50_min": get_param("RVS", "dist_sma50_min", -10.0),
        "market_cap_min": get_param("RVS", "market_cap_min", 300.0),
        "sector_rank_max": get_param("RVS", "sector_rank_max", 12.0),
    }


def get_sec_params() -> dict:
    """SEC params from ENGINE_INTELLIGENCE."""
    return {
        "sector_rank": get_param("SEC", "sector_rank", 12),
        "daily_rsi_min": get_param("SEC", "daily_rsi_min", 48),
        "daily_rsi_max": get_param("SEC", "daily_rsi_max", 72),
    }


# ═══════════════════════════════════════════════════════════════════════════════════
# REGIME WEIGHTS & LIFECYCLE
# ════════════════════════════════════════════════════════════════════════════════════

def get_regime_weight(engine: str, regime: str) -> float:
    from swing.signals.engine_registry import get_engine_regime_weight
    return get_engine_regime_weight(engine, regime)


def get_engine_lifecycle(engine: str) -> str:
    from swing.signals.engine_registry import get_engine_lifecycle
    return get_engine_lifecycle(engine)


def is_engine_runnable(engine: str) -> bool:
    from swing.signals.engine_registry import is_engine_runnable
    return is_engine_runnable(engine)


def counts_toward_composite(engine: str) -> bool:
    from swing.signals.engine_registry import counts_toward_composite
    return counts_toward_composite(engine)


def get_group(engine: str) -> str:
    from swing.signals.engine_registry import get_engine_group
    return get_engine_group(engine)


# ════════════════════════════════════════════════════════════════════════════════════
# SCORING HELPERS — for screen_stocks.py migration
# ════════════════════════════════════════════════════════════════════════════════════

def score_band(value: float, bands: list[tuple[float, float, float]]) -> float:
    """
    Score a value against bands: [(min, max, score), ...]
    Returns score for first matching band, or 0.
    """
    for lo, hi, score in bands:
        if lo <= value <= hi:
            return score
    return 0.0


def score_threshold(value: float, thresholds: list[tuple[float, float]]) -> float:
    """
    Score against thresholds: [(threshold, score), ...] sorted descending.
    Returns score for first threshold met.
    """
    for threshold, score in thresholds:
        if value >= threshold:
            return score
    return 0.0


def score_range(value: float, ranges: list[tuple[float, float, float]]) -> float:
    """
    Score against ranges: [(min, max, score), ...]
    """
    for lo, hi, score in ranges:
        if lo <= value <= hi:
            return score
    return 0.0


# ══════════════════════════════════════════════════════════════════════════════════════
# EXPORTS
# ═════════════════════════════════════════════════════════════════════════════════════════

__all__ = [
    # Core
    "get_param", "get_params", "get_exit_policy", "get_sizing_rules",
    "get_regime_weight", "get_lifecycle", "is_engine_runnable",
    "counts_toward_composite", "get_group",
    # Swing engines
    "get_ctl_params", "get_sbs_params", "get_tpo_params",
    "get_pead_params", "get_acc_params", "get_eap_params",
    "get_vbd_params", "get_iad_params", "get_rsb_params", "get_mom_params",
    "get_rvs_params", "get_sec_params",
    # Intraday engines
    "get_orb_params", "get_sdn_params", "get_vwr_params", "get_vce_params",
    "get_pullback_params", "get_range_fade_params", "get_gap_and_go_params",
    "get_gap_down_bounce_params", "get_squeeze_params",
    "get_short_distribution_params", "get_ignition_params", "get_prev_day_levels_params",
    "get_vbd_params", "get_iad_params", "get_rsb_params", "get_mom_params",
    "get_rvs_params", "get_sec_params",
    # Regime & lifecycle
    "get_regime_weight", "get_engine_lifecycle", "is_engine_runnable",
    # Scoring helpers
    "score_band", "score_threshold", "score_range",
]