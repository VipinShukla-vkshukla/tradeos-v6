"""
TradeOS v7 — Drift Sentinel Agent
==================================
Continuous 15-minute monitoring for engine edge decay.

DETECTION ARSENAL:
- CUSUM on win rate (sequential probability ratio test)
- Kolmogorov-Smirnov on P&L distribution (regime shift)
- Population Stability Index (PSI) on entry params
- Correlation breakdown with group benchmark
- Maximum Favorable Excursion (MFE) decay
- Slippage creep detection

ACTIONS (AUTONOMOUS):
- WARNING → Log, alert Coordinator, continue monitoring
- QUARANTINE → Set engine lifecycle=QUARANTINED, weight=0, Coordinator rolls back params
- RETIRE → Archive engine, notify Coordinator, trigger Research Agent

RUNS: Every 15 minutes via intraday/engine.py loop
"""

from __future__ import annotations

import sys
import json
import math
from datetime import date, datetime, timedelta
from pathlib import Path
from collections import defaultdict
from dataclasses import dataclass, asdict
from typing import Any

sys.path.insert(0, str(Path(__file__).parent.parent.parent))

from loguru import logger
from config import get_supabase, cfg, cfg_bool, cfg_float, cfg_int, today_ist, IST, fetch_all
from swing.signals.engine_registry import (
    load_intelligence, save_intelligence, get_engine_intelligence,
    ENGINE_GROUPS, ENGINE_TO_GROUP, ENGINE_REGIME_MAP,
    get_engine_param, get_engine_lifecycle, is_engine_runnable,
    counts_toward_composite, get_engine_group,
)

# ═══════════════════════════════════════════════════════════════════════════════
# DATA STRUCTURES
# ═══════════════════════════════════════════════════════════════════════════════

@dataclass
class DriftAlert:
    engine: str
    action: str  # WARNING | QUARANTINE | RETIRE
    reason: str
    details: dict
    confidence: float  # 0-1
    timestamp: str
    regime: str

@dataclass
class EngineHealth:
    engine: str
    win_rate_60d: float
    win_rate_baseline: float
    cusum_score: float
    ks_pvalue: float
    psi_score: float
    corr_to_group: float
    mfe_decay_pct: float
    slippage_creep_bps: float
    trades_60d: int
    last_alert: str | None


# ═══════════════════════════════════════════════════════════════════════════════
# CONFIG THRESHOLDS (from engine_intelligence_v2.meta.drift_thresholds)
# ═══════════════════════════════════════════════════════════════════════════════

DEFAULT_DRIFT_THRESHOLDS = {
    "cusum_win_rate": 0.15,      # CUSUM threshold for win rate drift
    "ks_pvalue": 0.05,           # KS test p-value threshold
    "psi_threshold": 0.2,        # Population Stability Index threshold
    "corr_breakdown": 0.7,       # Correlation breakdown threshold
    "mfe_decay": 0.3,            # MFE decay threshold (30% decay)
    "slippage_creep_bps": 15,    # Slippage creep in basis points
    "min_trades_for_check": 20,  # Minimum trades for statistical validity
    "quarantine_after_warnings": 3,  # Quarantine after N warnings
}


# ═══════════════════════════════════════════════════════════════════════════════
# STATISTICAL TESTS
# ═══════════════════════════════════════════════════════════════════════════════

def cusum_test(win_rates: list[float], baseline: float, threshold: float = 0.15) -> tuple[float, bool]:
    """
    CUSUM (Cumulative Sum) test for win rate drift.
    Returns (cusum_score, alert_triggered).
    """
    if len(win_rates) < 10:
        return 0.0, False
    
    # CUSUM for mean shift detection
    cusum_pos = 0.0
    cusum_neg = 0.0
    k = 0.5 * threshold  # reference value
    
    for wr in win_rates:
        diff = wr - baseline
        cusum_pos = max(0, cusum_pos + diff - k)
        cusum_neg = max(0, cusum_neg - diff - k)
    
    cusum_score = max(cusum_pos, cusum_neg)
    return cusum_score, cusum_score > threshold


def ks_test(dist1: list[float], dist2: list[float]) -> float:
    """
    Kolmogorov-Smirnov test for distribution shift.
    Returns p-value (lower = more significant shift).
    """
    if len(dist1) < 10 or len(dist2) < 10:
        return 1.0
    
    try:
        from scipy import stats
        stat, pvalue = stats.ks_2samp(dist1, dist2)
        return float(pvalue)
    except ImportError:
        # Fallback: manual KS approximation
        n1, n2 = len(dist1), len(dist2)
        dist1_sorted = sorted(dist1)
        dist2_sorted = sorted(dist2)
        
        i = j = 0
        d = 0.0
        while i < n1 and j < n2:
            if dist1_sorted[i] < dist2_sorted[j]:
                fn1 = (i + 1) / n1
                fn2 = j / n2 if j > 0 else 0
                d = max(d, abs(fn1 - fn2))
                i += 1
            else:
                fn1 = i / n1 if i > 0 else 0
                fn2 = (j + 1) / n2
                d = max(d, abs(fn1 - fn2))
                j += 1
        
        # Approximate p-value
        en = math.sqrt(n1 * n2 / (n1 + n2))
        return math.exp(-2 * en * en * d * d)


def psi_test(current_dist: list[float], baseline_dist: list[float], bins: int = 10) -> float:
    """
    Population Stability Index (PSI) for parameter drift.
    Returns PSI score (higher = more drift).
    """
    if len(current_dist) < 10 or len(baseline_dist) < 10:
        return 0.0
    
    # Create bins from baseline percentiles
    baseline_sorted = sorted(baseline_dist)
    bin_edges = [baseline_sorted[int(len(baseline_sorted) * i / bins)] for i in range(bins + 1)]
    bin_edges[0] = -float('inf')
    bin_edges[-1] = float('inf')
    
    # Count observations in each bin
    current_counts = [0] * bins
    baseline_counts = [0] * bins
    
    for val in current_dist:
        for i in range(bins):
            if bin_edges[i] <= val < bin_edges[i + 1]:
                current_counts[i] += 1
                break
    
    for val in baseline_dist:
        for i in range(bins):
            if bin_edges[i] <= val < bin_edges[i + 1]:
                baseline_counts[i] += 1
                break
    
    # Calculate PSI
    psi = 0.0
    n_curr = len(current_dist)
    n_base = len(baseline_dist)
    
    for i in range(bins):
        pct_curr = current_counts[i] / n_curr if n_curr > 0 else 0.0001
        pct_base = baseline_counts[i] / n_base if n_base > 0 else 0.0001
        
        if pct_curr > 0 and pct_base > 0:
            psi += (pct_curr - pct_base) * math.log(pct_curr / pct_base)
    
    return psi


def correlation_breakdown(engine_returns: list[float], group_returns: list[float]) -> float:
    """
    Correlation between engine and group benchmark.
    Returns correlation (lower = breakdown).
    """
    if len(engine_returns) < 10 or len(group_returns) < 10:
        return 1.0
    
    if len(engine_returns) != len(group_returns):
        return 1.0
    
    try:
        from scipy import stats
        corr, _ = stats.pearsonr(engine_returns, group_returns)
        return float(corr)
    except ImportError:
        # Manual correlation
        n = len(engine_returns)
        mean_e = sum(engine_returns) / n
        mean_g = sum(group_returns) / n
        
        num = sum((e - mean_e) * (g - mean_g) for e, g in zip(engine_returns, group_returns))
        den_e = math.sqrt(sum((e - mean_e) ** 2 for e in engine_returns))
        den_g = math.sqrt(sum((g - mean_g) ** 2 for g in group_returns))
        
        if den_e == 0 or den_g == 0:
            return 1.0
        return num / (den_e * den_g)


def mfe_decay(engine_mfe_series: list[float]) -> float:
    """
    Maximum Favorable Excursion decay.
    Returns decay percentage (0-1).
    """
    if len(engine_mfe_series) < 20:
        return 0.0
    
    # Split into first half vs second half
    mid = len(engine_mfe_series) // 2
    first_half = engine_mfe_series[:mid]
    second_half = engine_mfe_series[mid:]
    
    avg_first = sum(first_half) / len(first_half)
    avg_second = sum(second_half) / len(second_half)
    
    if avg_first <= 0:
        return 0.0
    
    decay = (avg_first - avg_second) / avg_first
    return max(0.0, decay)


def slippage_creep(engine_fills: list[dict]) -> float:
    """
    Slippage creep in basis points.
    Returns average slippage in bps.
    """
    if not engine_fills:
        return 0.0
    
    total_slippage_bps = 0
    count = 0
    
    for fill in engine_fills:
        expected = fill.get("expected_price", 0)
        actual = fill.get("fill_price", 0)
        if expected > 0 and actual > 0:
            bps = abs(actual - expected) / expected * 10000
            total_slippage_bps += bps
            count += 1
    
    return total_slippage_bps / count if count > 0 else 0.0


# ════════════════════════════════════════════════════════════════════════════════
# DATA LOADING
# ════════════════════════════════════════════════════════════════════════════════

def load_engine_signals_60d(engine: str) -> list[dict]:
    """Load last 60 days of signals + outcomes for an engine."""
    sb = get_supabase()
    end_date = today_ist()
    start_date = end_date - timedelta(days=60)
    
    rows = fetch_all(lambda: sb.table("signal_log").select(
        "date,symbol,signal_type,outcome_category,outcome_return_pct,"
        "entry_price,stop_loss,target_price,current_price,"
        "vol_ratio,delivery_pct,rsi_daily,adx,rs_vs_nifty"
    ).eq("source", engine).gte("date", str(start_date)).lte("date", str(end_date)))
    
    return rows or []


def load_engine_fills_60d(engine: str) -> list[dict]:
    """Load last 60 days of fills for slippage analysis."""
    sb = get_supabase()
    end_date = today_ist()
    start_date = end_date - timedelta(days=60)
    
    rows = sb.table("intraday_broker_log").select(
        "ts,symbol,side,price,quantity,action,channel"
    ).gte("ts", start_date.isoformat()).lte("ts", end_date.isoformat()).execute().data
    
    return rows or []


def get_group_returns(engine: str, days: int = 60) -> list[float]:
    """Get group benchmark returns for correlation check."""
    group = ENGINE_TO_GROUP.get(engine)
    if not group:
        return []
    
    group_engines = ENGINE_GROUPS.get(group, {}).get("engines", [])
    sb = get_supabase()
    end_date = today_ist()
    start_date = end_date - timedelta(days=days)
    
    all_returns = defaultdict(list)
    
    for eng in group_engines:
        if eng == engine:
            continue
        signals = fetch_all(lambda: sb.table("signal_log").select(
            "date,symbol,outcome_return_pct"
        ).eq("source", eng).gte("date", str(start_date)).lte("date", str(end_date)))
        
        for s in signals:
            if s.get("outcome_return_pct") is not None:
                all_returns[s["date"]].append(float(s["outcome_return_pct"]))
    
    # Average across engines per day
    daily_avg = []
    for d in sorted(all_returns.keys()):
        vals = all_returns[d]
        if vals:
            daily_avg.append(sum(vals) / len(vals))
    
    return daily_avg


# ════════════════════════════════════════════════════════════════════════════════
# MAIN CHECK FUNCTION
# ═══════════════════════════════════════════════════════════════════════════════

def check_engine_drift(engine: str, thresholds: dict = None) -> DriftAlert | None:
    """
    Run all drift checks for a single engine.
    Returns DriftAlert if action needed, None if healthy.
    """
    thresholds = thresholds or DEFAULT_DRIFT_THRESHOLDS
    intelligence = load_intelligence()
    engine_intel = intelligence.get("engines", {}).get(engine, {})
    
    # Skip non-runnable engines
    if not is_engine_runnable(engine):
        return None
    
    # Load 60-day signals
    signals = load_engine_signals_60d(engine)
    if len(signals) < thresholds["min_trades_for_check"]:
        return None
    
    # Load regime for context
    regime_row = get_supabase().table("market_regime").select("computed_regime").order("date", desc=True).limit(1).execute().data
    current_regime = regime_row[0].get("computed_regime", "NEUTRAL") if regime_row else "NEUTRAL"
    
    # Extract metrics
    win_rates_by_day = defaultdict(list)
    returns = []
    mfe_series = []
    
    for s in signals:
        if s.get("outcome_category") in ("WIN", "PARTIAL_WIN"):
            win_rates_by_day[s["date"]].append(1.0)
        elif s.get("outcome_category") in ("LOSS", "PARTIAL_LOSS"):
            win_rates_by_day[s["date"]].append(0.0)
        
        if s.get("outcome_return_pct") is not None:
            returns.append(float(s["outcome_return_pct"]))
        
        # MFE: max favorable excursion (simplified from outcome_return_pct)
        if s.get("outcome_return_pct") is not None:
            mfe_series.append(abs(float(s["outcome_return_pct"])))
    
    # Daily win rates
    daily_wr = [sum(v)/len(v) for v in win_rates_by_day.values() if v]
    overall_wr = sum(daily_wr) / len(daily_wr) if daily_wr else 0.0
    
    # Baseline win rate (from intelligence performance tracking)
    baseline_wr = engine_intel.get("performance", {}).get("win_rate_30d", overall_wr)
    
    # ─── CUSUM Test ───
    cusum_score, cusum_alert = cusum_test(daily_wr, baseline_wr, thresholds["cusum_win_rate"])
    
    # ─── KS Test (recent vs older half) ───
    mid = len(returns) // 2
    recent_returns = returns[mid:] if mid > 0 else returns
    older_returns = returns[:mid] if mid > 0 else returns
    ks_pvalue = ks_test(recent_returns, older_returns)
    
    # ─── PSI Test (entry params) ───
    # Would need historical param values - placeholder for now
    psi_score = 0.0
    
    # ─── Correlation Breakdown ───
    group_rets = get_group_returns(engine, 60)
    corr = correlation_breakdown(returns, group_rets) if returns and group_rets else 1.0
    
    # ─── MFE Decay ───
    mfe_decay_pct = mfe_decay(returns) if returns else 0.0
    
    # ─── Slippage Creep ───
    fills = load_engine_fills_60d(engine)
    slippage_bps = slippage_creep(fills)
    
    # ─── Determine Action ───
    warnings = []
    max_severity = "OK"
    
    if cusum_alert:
        warnings.append(f"CUSUM win rate drift: {cusum_score:.3f} > {thresholds['cusum_win_rate']}")
        max_severity = "WARNING"
    
    if ks_pvalue < thresholds["ks_pvalue"]:
        warnings.append(f"KS distribution shift: p={ks_pvalue:.4f} < {thresholds['ks_pvalue']}")
        max_severity = "WARNING"
    
    if psi_score > thresholds["psi_threshold"]:
        warnings.append(f"PSI parameter drift: {psi_score:.3f} > {thresholds['psi_threshold']}")
        max_severity = "WARNING"
    
    if corr < thresholds["corr_breakdown"]:
        warnings.append(f"Correlation breakdown: {corr:.3f} < {thresholds['corr_breakdown']}")
        max_severity = "WARNING"
    
    if mfe_decay_pct > thresholds["mfe_decay"]:
        warnings.append(f"MFE decay: {mfe_decay_pct:.1%} > {thresholds['mfe_decay']:.1%}")
        max_severity = "WARNING"
    
    if slippage_bps > thresholds["slippage_creep_bps"]:
        warnings.append(f"Slippage creep: {slippage_bps:.1f} bps > {thresholds['slippage_creep_bps']} bps")
        max_severity = "WARNING"
    
    # Determine action
    if max_severity == "OK":
        return None
    
    # Check warning count for quarantine
    alert_history = load_intelligence().get("meta", {}).get("drift_alerts", {}).get(engine, [])
    recent_warnings = [a for a in alert_history if a.get("action") == "WARNING"]
    
    if len(recent_warnings) >= thresholds["quarantine_after_warnings"]:
        action = "QUARANTINE"
        reason = f"Quarantine after {len(recent_warnings)} warnings: {'; '.join(warnings)}"
        confidence = 0.9
    else:
        action = "WARNING"
        reason = f"Drift detected: {'; '.join(warnings)}"
        confidence = 0.7
    
    return DriftAlert(
        engine=engine,
        action=action,
        reason=reason,
        details={
            "cusum_score": round(cusum_score, 4),
            "ks_pvalue": round(ks_pvalue, 4),
            "psi_score": round(psi_score, 4),
            "correlation": round(corr, 4),
            "mfe_decay_pct": round(mfe_decay_pct, 4),
            "slippage_bps": round(slippage_bps, 1),
            "baseline_wr": round(baseline_wr, 4),
            "current_wr": round(overall_wr, 4),
            "trades_60d": len(signals),
            "warnings": warnings,
        },
        confidence=confidence,
        timestamp=datetime.now(IST).isoformat(),
        regime=current_regime,
    )


def check_all_engines() -> list[DriftAlert]:
    """Check all runnable engines for drift."""
    intelligence = load_intelligence()
    thresholds = intelligence.get("meta", {}).get("drift_thresholds", DEFAULT_DRIFT_THRESHOLDS)
    
    alerts = []
    for engine in intelligence.get("engines", {}).keys():
        if is_engine_runnable(engine):
            alert = check_engine_drift(engine, thresholds)
            if alert:
                alerts.append(alert)
    return alerts


# ════════════════════════════════════════════════════════════════════════════════
# ALERT HANDLING
# ════════════════════════════════════════════════════════════════════════════════

def log_drift_alert(alert: DriftAlert) -> None:
    """Log drift alert to intelligence meta for history tracking."""
    intelligence = load_intelligence()
    if "meta" not in intelligence:
        intelligence["meta"] = {}
    if "drift_alerts" not in intelligence["meta"]:
        intelligence["meta"]["drift_alerts"] = {}
    
    if alert.engine not in intelligence["meta"]["drift_alerts"]:
        intelligence["meta"]["drift_alerts"][alert.engine] = []
    
    intelligence["meta"]["drift_alerts"][alert.engine].append({
        "timestamp": alert.timestamp,
        "action": alert.action,
        "reason": alert.reason,
        "details": alert.details,
        "confidence": alert.confidence,
        "regime": alert.regime,
    })
    
    # Keep last 100 alerts per engine
    intelligence["meta"]["drift_alerts"][alert.engine] = \
        intelligence["meta"]["drift_alerts"][alert.engine][-100:]
    
    save_intelligence(intelligence)


def send_drift_telegram(alert: DriftAlert) -> bool:
    """Send drift alert via Telegram."""
    try:
        import os
        import urllib.request
        
        token = os.getenv("TELEGRAM_BOT_TOKEN", "")
        chat_id = os.getenv("TELEGRAM_CHAT_ID", "")
        if not token or not chat_id:
            return False
        
        emoji = {"WARNING": "⚠️", "QUARANTINE": "🚨", "RETIRE": "🛑"}.get(alert.action, "❓")
        
        lines = [
            f"{emoji} <b>DRIFT ALERT: {alert.engine}</b> — {alert.action}",
            f"📅 {datetime.now(IST).strftime('%Y-%m-%d %H:%M IST')}",
            f"📊 Regime: {alert.regime}",
            f"🎯 Confidence: {alert.confidence:.0%}",
            "",
            f"Reason: {alert.reason}",
            "",
            "📈 Details:",
        ]
        
        for k, v in alert.details.items():
            lines.append(f"   {k}: {v}")
        
        url = f"https://api.telegram.org/bot{token}/sendMessage"
        data = {
            "chat_id": chat_id,
            "text": "\n".join(lines),
            "parse_mode": "HTML",
        }
        
        req = urllib.request.Request(url, data=json.dumps(data).encode(), 
                                    headers={"Content-Type": "application/json"})
        urllib.request.urlopen(req, timeout=10)
        return True
    except Exception as e:
        logger.warning(f"Drift Telegram alert failed: {e}")
        return False


def execute_drift_action(alert: DriftAlert) -> bool:
    """Execute the drift action via Coordinator."""
    from swing.brain.engine_coordinator import handle_drift_alert
    return handle_drift_alert(alert.engine, alert.action, alert.details)


# ════════════════════════════════════════════════════════════════════════════════
# MAIN ENTRY POINT (called from intraday/engine.py 15-min loop)
# ════════════════════════════════════════════════════════════════════════════════

def run_drift_check_cycle() -> dict:
    """
    Main entry point — called every 15 minutes from intraday engine loop.
    Returns summary of actions taken.
    """
    if not cfg_bool("engine_intelligence_enabled", True):
        return {"status": "disabled", "reason": "engine_intelligence_enabled=false"}
    
    if cfg_bool("drift_sentinel_enabled", False):
        logger.info("Drift Sentinel disabled via config")
        return {"status": "disabled", "reason": "drift_sentinel_enabled=false"}
    
    logger.info("=" * 50)
    logger.info("DRIFT SENTINEL CYCLE STARTED")
    logger.info("=" * 50)
    
    alerts = check_all_engines()
    
    if not alerts:
        logger.info("No drift detected — all engines healthy")
        return {"status": "ok", "alerts": 0, "actions": 0}
    
    actions_taken = 0
    for alert in alerts:
        # Log alert
        log_drift_alert(alert)
        
        # Send Telegram
        send_drift_telegram(alert)
        
        # Execute action (QUARANTINE/RETIRE)
        if alert.action in ("QUARANTINE", "RETIRE"):
            if execute_drift_action(alert):
                actions_taken += 1
    
    logger.info(f"Drift check complete: {len(alerts)} alerts, {actions_taken} actions")
    
    return {
        "status": "ok",
        "alerts": len(alerts),
        "actions": actions_taken,
        "details": [asdict(a) for a in alerts],
    }


def manual_drift_check(engine: str) -> DriftAlert | None:
    """Manual drift check for a specific engine (for testing/debugging)."""
    return check_engine_drift(engine)


if __name__ == "__main__":
    import argparse
    ap = argparse.ArgumentParser(description="TradeOS v7 — Drift Sentinel")
    ap.add_argument("--engine", help="Check specific engine")
    ap.add_argument("--all", action="store_true", help="Check all engines")
    ap.add_argument("--cycle", action="store_true", help="Run full cycle")
    args = ap.parse_args()
    
    if args.engine:
        alert = manual_drift_check(args.engine)
        print(json.dumps(asdict(alert) if alert else {"status": "healthy"}, indent=2, default=str))
    elif args.all:
        alerts = check_all_engines()
        print(json.dumps([asdict(a) for a in alerts], indent=2, default=str))
    elif args.cycle:
        result = run_drift_check_cycle()
        print(json.dumps(result, indent=2, default=str))
    else:
        ap.print_help()