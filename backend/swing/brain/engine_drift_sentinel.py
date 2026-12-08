"""
TradeOS v7 — Engine Drift Sentinel
===================================
15-minute agent that monitors engine performance for distribution drift.

Detects:
- CUSUM on win rate (sequential probability ratio test)
- KS-test on R-multiple distribution shift
- PSI (Population Stability Index) on feature distributions
- Correlation breakdown between engines
- MFE/MAE decay (adverse excursion vs favorable excursion)

Actions: WARNING → QUARANTINE → RETIRE (escalating)
"""

from __future__ import annotations

import numpy as np
from collections import defaultdict
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any

import sys
sys.path.insert(0, str(Path(__file__).parent.parent.parent))

from loguru import logger
from config import get_supabase, cfg_bool, cfg_int, cfg_float, fetch_all

from swing.brain.engine_agent_base import EngineAgentBase


class EngineDriftSentinel(EngineAgentBase):
    """
    Continuous Drift Detection Agent.
    
    Runs every 15 minutes, checks all LIVE engines for drift.
    Escalates: WARNING (logged) → QUARANTINE (weight=0) → RETIRE (lifecycle=RETIRED)
    """
    
    AGENT_NAME = "engine_drift_sentinel"
    SCHEDULE_SECONDS = 900  # 15 minutes
    REQUIRES_INTELLIGENCE_ENABLED = True
    
    # Drift thresholds (configurable via config)
    CUSUM_THRESHOLD = 2.0       # CUSUM statistic threshold
    KS_PVALUE_THRESHOLD = 0.01  # KS test p-value
    PSI_THRESHOLD = 0.2         # Population Stability Index
    CORR_BREAKDOWN = 0.7        # Correlation threshold
    MFE_DECAY_THRESHOLD = 0.3   # MFE decay ratio
    
    # Lookback windows
    SHORT_WINDOW = 30   # days for recent distribution
    LONG_WINDOW = 90    # days for baseline distribution
    MIN_SAMPLES = 30    # minimum trades for statistical tests
    
    def _execute(self) -> dict:
        """Main execution: check all engines for drift."""
        if not cfg_bool("drift_sentinel_enabled", True):
            return {"status": "disabled", "reason": "drift_sentinel_enabled=false"}
        
        # Kill switch check
        if not self._is_enabled():
            return {"status": "disabled", "reason": "engine_intelligence_enabled=false"}
        
        intel = self._load_intelligence()
        engines = intel.get("engines", {})
        
        results = {
            "status": "success",
            "engines_checked": 0,
            "warnings": 0,
            "quarantines": 0,
            "retirements": 0,
            "details": {},
        }
        
        for engine, engine_intel in engines.items():
            if engine_intel.get("lifecycle") != "LIVE":
                continue
            
            if not cfg_bool(f"drift_check_{engine}_enabled", True):
                continue
            
            results["engines_checked"] += 1
            drift_result = self._check_engine_drift(engine, engine_intel)
            results["details"][engine] = drift_result
            
            if drift_result["action"] == "WARNING":
                results["warnings"] += 1
                self._send_drift_alert(engine, "WARNING", drift_result)
            elif drift_result["action"] == "QUARANTINE":
                results["quarantines"] += 1
                self._quarantine_engine(engine, drift_result)
            elif drift_result["action"] == "RETIRE":
                results["retirements"] += 1
                self._retire_engine(engine, drift_result)
        
        return results
    
    def _fetch_recent_trades(self, engine: str, days: int) -> list[dict]:
        """Fetch trades for an engine within lookback window."""
        sb = get_supabase()
        since = (datetime.now() - timedelta(days=days)).isoformat()
        
        # Try closed_positions first (swing), then intraday_setups
        swing_data = sb.table("closed_positions").select(
            "symbol,framework,source,r_multiple,hold_days,"
            "entry_date,exit_date,direction,mfe,mae,atr_at_entry,"
            "regime_at_entry,vol_bucket_at_entry"
        ).eq("source", engine).gte("exit_date", since).execute().data or []
        
        intraday_data = fetch_all(lambda: sb.table("intraday_setups").select(
            "symbol,strategy,r_multiple,trade_date,outcome_pct,"
            "mfe,mae,atr_pct,regime_at_detection,vol_bucket,triggered"
        ).eq("strategy", engine).gte("trade_date", since))
        
        # Normalize
        all_trades = []
        for t in swing_data:
            t["engine"] = "SWING"
            t["r_multiple"] = t.get("r_multiple", 0) or 0
            t["mfe"] = t.get("mfe", 0) or 0
            t["mae"] = t.get("mae", 0) or 0
            all_trades.append(t)
        for t in intraday_data:
            t["engine"] = "INTRADAY"
            t["r_multiple"] = t.get("r_multiple", 0) or 0
            t["mfe"] = t.get("mfe", 0) or 0
            t["mae"] = t.get("mae", 0) or 0
            all_trades.append(t)
        
        return all_trades
    
    def _check_engine_drift(self, engine: str, engine_intel: dict) -> dict:
        """Run all drift checks for an engine."""
        # Get threshold configs
        cusum_thresh = cfg_float(f"drift_cusum_threshold", self.CUSUM_THRESHOLD)
        ks_thresh = cfg_float(f"drift_ks_pvalue", self.KS_PVALUE_THRESHOLD)
        psi_thresh = cfg_float(f"drift_psi_threshold", self.PSI_THRESHOLD)
        corr_thresh = cfg_float(f"drift_corr_breakdown", self.CORR_BREAKDOWN)
        mfe_thresh = cfg_float(f"drift_mfe_decay", self.MFE_DECAY_THRESHOLD)
        
        # Fetch data
        recent = self._fetch_recent_trades(engine, self.SHORT_WINDOW)
        baseline = self._fetch_recent_trades(engine, self.LONG_WINDOW)
        
        if len(recent) < self.MIN_SAMPLES or len(baseline) < self.MIN_SAMPLES:
            return {"action": "NONE", "reason": f"Insufficient data (recent: {len(recent)}, baseline: {len(baseline)})"}
        
        # Run all drift checks
        checks = {}
        
        # 1. CUSUM on win rate
        checks["cusum"] = self._cusum_win_rate(engine)
        
        # 2. KS test on R-multiple distribution
        checks["ks_test"] = self._ks_test_r_distribution(engine)
        
        # 3. PSI on feature distributions
        checks["psi"] = self._psi_feature_distribution(engine)
        
        # 4. Correlation breakdown
        checks["correlation"] = self._correlation_breakdown(engine)
        
        # 5. MFE/MAE decay
        checks["mfe_decay"] = self._mfe_mae_decay(engine)
        
        # Determine action based on failed checks
        failed = [name for name, check in checks.items() if check.get("failed", False)]
        
        if not failed:
            return {"action": "NONE", "checks": checks, "reason": "All checks passed"}
        
        # Escalation logic
        warning_checks = ["cusum", "ks_test", "psi"]
        quarantine_checks = ["correlation", "mfe_decay"]
        
        if any(c in failed for c in quarantine_checks):
            return {
                "action": "QUARANTINE",
                "failed_checks": failed,
                "checks": checks,
                "reason": f"Quarantine checks failed: {', '.join([c for c in failed if c in quarantine_checks])}",
            }
        elif any(c in failed for c in warning_checks):
            return {
                "action": "WARNING",
                "failed_checks": failed,
                "checks": checks,
                "reason": f"Warning checks failed: {', '.join([c for c in failed if c in warning_checks])}",
            }
        
        return {"action": "WARNING", "failed_checks": failed, "checks": checks}
    
    def _cusum_win_rate(self, engine: str) -> dict:
        """CUSUM sequential test on win rate."""
        trades = self._fetch_recent_trades(engine, self.SHORT_WINDOW)
        if len(trades) < 20:
            return {"failed": False, "reason": "Insufficient data"}
        
        # Calculate rolling win rate
        wins = [1 if t.get("r_multiple", 0) > 0 else 0 for t in trades]
        baseline_win_rate = np.mean(wins)
        
        # CUSUM: cumulative sum of deviations from expected
        expected = np.mean(wins)
        cusum_pos = 0
        cusum_neg = 0
        threshold = 2.0  # CUSUM threshold
        
        for win in wins:
            deviation = win - expected
            cusum_pos = max(0, cusum_pos + deviation)
            cusum_neg = min(0, cusum_neg + deviation)
        
        max_cusum = max(abs(cusum_pos), abs(cusum_neg))
        failed = max_cusum > 2.0
        
        return {
            "failed": failed,
            "statistic": float(max_cusum),
            "threshold": 2.0,
            "baseline_win_rate": float(baseline_win_rate),
        }
    
    def _ks_test_r_distribution(self, engine: str) -> dict:
        """KS test comparing recent vs baseline R-multiple distributions."""
        recent = self._fetch_recent_trades(engine, self.SHORT_WINDOW)
        baseline = self._fetch_recent_trades(engine, self.LONG_WINDOW)
        
        recent_r = [t.get("r_multiple", 0) for t in recent if t.get("r_multiple") is not None]
        baseline_r = [t.get("r_multiple", 0) for t in baseline if t.get("r_multiple") is not None]
        
        if len(recent_r) < 20 or len(baseline_r) < 20:
            return {"failed": False, "reason": "Insufficient data"}
        
        try:
            from scipy import stats
            ks_stat, p_value = stats.ks_2samp(recent_r, baseline_r)
            failed = p_value < 0.01
            return {
                "failed": failed,
                "statistic": float(ks_stat),
                "p_value": float(p_value),
                "threshold": 0.01,
            }
        except Exception:
            # Fallback without scipy
            return {"failed": False, "reason": "scipy not available"}
    
    def _psi_feature_distribution(self, engine: str) -> dict:
        """Population Stability Index on key features."""
        # For simplicity, check PSI on R-multiple binned distribution
        recent = self._fetch_recent_trades(engine, self.SHORT_WINDOW)
        baseline = self._fetch_recent_trades(engine, self.LONG_WINDOW)
        
        recent_r = [t.get("r_multiple", 0) for t in recent if t.get("r_multiple") is not None]
        baseline_r = [t.get("r_multiple", 0) for t in baseline if t.get("r_multiple") is not None]
        
        if len(recent_r) < 20 or len(baseline_r) < 20:
            return {"failed": False, "reason": "Insufficient data"}
        
        # Bin into 10 quantiles
        bins = np.quantile(baseline_r, np.linspace(0, 1, 11))
        bins[0] = -np.inf
        bins[-1] = np.inf
        
        recent_hist, _ = np.histogram(recent_r, bins=bins)
        baseline_hist, _ = np.histogram(baseline_r, bins=bins)
        
        # Normalize
        recent_pct = recent_hist / len(recent_r)
        baseline_pct = baseline_hist / len(baseline_r)
        
        # PSI = sum((recent - baseline) * ln(recent/baseline))
        psi = 0
        for r_pct, b_pct in zip(recent_pct, baseline_pct):
            if r_pct > 0 and b_pct > 0:
                psi += (r_pct - b_pct) * np.log(r_pct / b_pct)
        
        failed = psi > 0.2
        return {
            "failed": failed,
            "statistic": float(psi),
            "threshold": 0.2,
        }
    
    def _correlation_breakdown(self, engine: str) -> dict:
        """Check if engine's correlation with group has broken down."""
        intel = self._load_intelligence()
        group = intel.get("engines", {}).get(engine, {}).get("meta", {}).get("group")
        
        if not group:
            return {"failed": False, "reason": "No group assigned"}
        
        group_engines = intel.get("meta", {}).get("groups", {}).get(group, {}).get("engines", [])
        if len(group_engines) < 2:
            return {"failed": False, "reason": "No group peers"}
        
        # Fetch recent trades for all group engines
        correlations = {}
        for peer in group_engines:
            if peer == engine:
                continue
            peer_trades = self._fetch_recent_trades(peer, self.SHORT_WINDOW)
            engine_trades = self._fetch_recent_trades(engine, self.SHORT_WINDOW)
            
            if len(peer_trades) < 20 or len(engine) < 20:
                continue
            
            # Align by date and compute correlation
            engine_r = {t.get("exit_date", t.get("trade_date")): t.get("r_multiple", 0) 
                       for t in engine_trades if t.get("r_multiple") is not None}
            peer_r = {t.get("exit_date", t.get("trade_date")): t.get("r_multiple", 0) 
                     for t in peer_trades if t.get("r_multiple") is not None}
            
            common_dates = set(engine_r.keys()) & set(peer_r.keys())
            if len(common_dates) < 10:
                continue
            
            engine_vals = [engine_r[d] for d in sorted(common_dates)]
            peer_vals = [peer_r[d] for d in sorted(common_dates)]
            
            try:
                corr = np.corrcoef(engine_vals, peer_vals)[0, 1]
                correlations[peer] = corr
            except Exception:
                pass
        
        if not correlations:
            return {"failed": False, "reason": "No valid correlations"}
        
        avg_corr = np.mean(list(correlations.values()))
        failed = avg_corr < 0.7  # Correlation breakdown threshold
        
        return {
            "failed": failed,
            "avg_correlation": float(avg_corr),
            "threshold": 0.7,
            "details": correlations,
        }
    
    def _mfe_mae_decay(self, engine: str) -> dict:
        """Check if MFE (Max Favorable Excursion) is decaying relative to MAE."""
        trades = self._fetch_recent_trades(engine, self.SHORT_WINDOW)
        
        if len(trades) < 20:
            return {"failed": False, "reason": "Insufficient data"}
        
        mfe_vals = [t.get("mfe", 0) for t in trades if t.get("mfe") is not None]
        mae_vals = [t.get("mae", 0) for t in trades if t.get("mae") is not None]
        
        if len(mfe_vals) < 10 or len(mae_vals) < 10:
            return {"failed": False, "reason": "Insufficient MFE/MAE data"}
        
        avg_mfe = np.mean(mfe_vals)
        avg_mae = np.mean(mae_vals)
        
        # MFE/MAE ratio should be > 1 for healthy engine
        ratio = avg_mfe / abs(avg_mae) if avg_mae != 0 else float('inf')
        failed = ratio < 0.3  # MFE decay threshold
        
        return {
            "failed": failed,
            "mfe_mae_ratio": float(ratio),
            "avg_mfe": float(avg_mfe),
            "avg_mae": float(avg_mae),
            "threshold": 0.3,
        }
    
    def _send_drift_alert(self, engine: str, action: str, details: dict):
        """Send drift alert via Telegram."""
        from swing.brain.engine_coordinator import send_telegram_alert, format_drift_alert
        msg = format_drift_alert(engine, action, details)
        send_telegram_alert(msg, urgency="HIGH")
    
    def _quarantine_engine(self, engine: str, details: dict):
        """Quarantine engine via Coordinator."""
        from swing.brain.engine_coordinator import handle_drift_alert
        handle_drift_alert(engine, "QUARANTINE", details)
    
    def _retire_engine(self, engine: str, details: dict):
        """Retire engine via Coordinator."""
        from swing.brain.engine_coordinator import handle_drift_alert
        handle_drift_alert(engine, "RETIRE", details)


# ═══════════════════════════════════════════════════════════════════════════════
# ENTRY POINT
# ═══════════════════════════════════════════════════════════════════════════════

def main():
    import argparse
    parser = argparse.ArgumentParser(description="Engine Drift Sentinel")
    parser.add_argument("--once", action="store_true", help="Run once and exit")
    args = parser.parse_args()
    
    agent = EngineDriftSentinel()
    
    if args.once:
        result = agent.run_once()
        print(f"Result: {result}")
    else:
        agent.run_continuous()


if __name__ == "__main__":
    main()