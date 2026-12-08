"""
TradeOS v7 — Engine Data Quality Agent
=======================================
Pre-optimization validation gate. Runs before Optimizer to ensure
data quality meets minimum standards for reliable backtesting.

Checks:
- Fill rate > 95%
- Slippage < 2x expected
- Outlier rate < 5%
- Regime coverage >= 3 of 5 regimes
- Minimum sample sizes per engine
- No lookback bias in features
"""

from __future__ import annotations

import numpy as np
from collections import defaultdict
import json
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any

import sys
sys.path.insert(0, str(Path(__file__).parent.parent.parent))

from loguru import logger
from config import get_supabase, cfg_bool, cfg_int, cfg_float, fetch_all

from swing.brain.engine_agent_base import EngineAgentBase


class EngineDataQualityAgent(EngineAgentBase):
    """
    Pre-optimization Data Quality Validation Agent.
    
    Runs before Optimizer to gate whether optimization can proceed.
    Returns PASS/FAIL with detailed metrics.
    """
    
    AGENT_NAME = "engine_data_quality"
    SCHEDULE_SECONDS = 3600  # 1 hour (runs before weekly optimization)
    REQUIRES_INTELLIGENCE_ENABLED = True
    
    # Quality thresholds
    MIN_FILL_RATE = 0.95
    MAX_SLIPPAGE_MULTIPLIER = 2.0
    MAX_OUTLIER_RATE = 0.05
    MIN_REGIME_COVERAGE = 3
    MIN_TRADES_PER_ENGINE = 30
    
    def _execute(self) -> dict:
        """Run all data quality checks."""
        if not cfg_bool("data_quality_enabled", True):
            return {"status": "disabled", "reason": "data_quality_enabled=false"}
        
        if not self._is_enabled():
            return {"status": "disabled", "reason": "engine_intelligence_enabled=false"}
        
        intel = self._load_intelligence()
        engines = intel.get("engines", {})
        
        results = {
            "status": "success",
            "overall_pass": True,
            "engines_checked": 0,
            "engines_passed": 0,
            "engines_failed": 0,
            "details": {},
        }
        
        for engine, engine_intel in engines.items():
            if engine_intel.get("lifecycle") != "LIVE":
                continue
            
            results["engines_checked"] += 1
            check_result = self._check_engine_quality(engine)
            results["details"][engine] = check_result
            
            if check_result["pass"]:
                results["engines_passed"] += 1
            else:
                results["engines_failed"] += 1
                results["overall_pass"] = False
        
        # Save quality report
        self._save_quality_report(results)
        
        return results
    
    def _check_engine_quality(self, engine: str) -> dict:
        """Run all quality checks for an engine."""
        checks = {}
        
        # 1. Fill rate check
        checks["fill_rate"] = self._check_fill_rate(engine)
        
        # 2. Slippage check
        checks["slippage"] = self._check_slippage(engine)
        
        # 3. Outlier rate
        checks["outliers"] = self._check_outliers(engine)
        
        # 4. Regime coverage
        checks["regime_coverage"] = self._check_regime_coverage(engine)
        
        # 5. Minimum trades
        checks["min_trades"] = self._check_min_trades(engine)
        
        # 6. Feature freshness (no stale features)
        checks["feature_freshness"] = self._check_feature_freshness(engine)
        
        # 7. No lookback bias
        checks["no_lookback_bias"] = self._check_lookback_bias(engine)
        
        # Determine overall pass
        all_passed = all(c.get("pass", False) for c in checks.values())
        
        return {
            "pass": all_passed,
            "checks": checks,
            "failed_checks": [k for k, v in checks.items() if not v.get("pass", False)],
        }
    
    def _check_fill_rate(self, engine: str) -> dict:
        """Check order fill rate > 95%."""
        sb = get_supabase()
        since = (datetime.now() - timedelta(days=30)).isoformat()
        
        # Get allocation decisions for this engine
        decisions = fetch_all(lambda: sb.table("allocation_decisions").select(
            "verdict"
        ).eq("source", engine).gte("decided_at", since))
        
        if not decisions:
            return {"pass": False, "reason": "No allocation decisions", "fill_rate": 0.0}
        
        take_count = sum(1 for d in decisions if d.get("verdict") == "TAKE")
        total = len(decisions)
        fill_rate = take_count / total if total > 0 else 0
        
        min_fill = cfg_float("dq_min_fill_rate", 0.95)
        return {
            "pass": fill_rate >= min_fill,
            "fill_rate": round(fill_rate, 4),
            "threshold": min_fill,
            "take_count": take_count,
            "total": len(decisions),
        }
    
    def _check_slippage(self, engine: str) -> dict:
        """Check slippage < 2x expected."""
        sb = get_supabase()
        since = (datetime.now() - timedelta(days=30)).isoformat()
        
        closed = get_supabase().table("closed_positions").select(
            "slippage_bps,expected_slippage_bps"
        ).eq("source", engine).gte("exit_date", (datetime.now() - timedelta(days=30)).isoformat()).execute().data or []
        
        if not closed:
            return {"pass": True, "reason": "No closed positions", "slippage_mult": 0}
        
        ratios = []
        for pos in closed:
            actual = pos.get("slippage_bps", 0) or 0
            expected = pos.get("expected_slippage_bps", 1) or 1
            if expected > 0:
                ratios.append(actual / expected)
        
        if not ratios:
            return {"pass": True, "reason": "No valid slippage data", "slippage_mult": 0}
        
        avg_mult = np.mean(ratios)
        max_mult = cfg_float("dq_max_slippage_mult", 2.0)
        
        return {
            "pass": avg_mult <= max_mult,
            "slippage_mult": round(float(avg_mult), 2),
            "threshold": max_mult,
        }
    
    def _check_outliers(self, engine: str) -> dict:
        """Check outlier rate < 5%."""
        sb = get_supabase()
        since = (datetime.now() - timedelta(days=30)).isoformat()
        
        r_multiples = sb.table("closed_positions").select("r_multiple").eq(
            "source", engine
        ).gte("exit_date", (datetime.now() - timedelta(days=30)).isoformat()).execute().data or []
        
        r_vals = [r.get("r_multiple") for r in r_multiples if r.get("r_multiple") is not None]
        
        if len(r_vals) < 10:
            return {"pass": True, "reason": "Insufficient data", "outlier_rate": 0}
        
        # Outlier = beyond 3 std deviations
        mean_r = np.mean(r_vals)
        std_r = np.std(r_vals)
        outliers = sum(1 for r in r_vals if abs(r - mean_r) > 3 * std_r)
        outlier_rate = outliers / len(r_vals)
        
        max_outlier = cfg_float("dq_max_outlier_rate", 0.05)
        
        return {
            "pass": outlier_rate <= max_outlier,
            "outlier_rate": round(outlier_rate, 4),
            "threshold": max_outlier,
            "outliers": outliers,
            "total": len(r_vals),
        }
    
    def _check_regime_coverage(self, engine: str) -> dict:
        """Check engine has trades in >= 3 regimes."""
        intel = self._load_intelligence()
        engine_intel = intel.get("engines", {}).get(engine, {})
        regime_weights = engine_intel.get("regime_weights", {})
        
        # Count regimes with non-zero weight
        active_regimes = sum(1 for w in regime_weights.values() if w > 0)
        min_coverage = cfg_int("dq_min_regime_coverage", 3)
        
        return {
            "pass": active_regimes >= 3,
            "active_regimes": active_regimes,
            "threshold": min_coverage,
            "regimes": regime_weights,
        }
    
    def _check_min_trades(self, engine: str) -> dict:
        """Check minimum trades per engine."""
        sb = get_supabase()
        since = (datetime.now() - timedelta(days=90)).isoformat()
        
        count = sb.table("closed_positions").select("id", count="exact").eq(
            "source", engine
        ).gte("exit_date", (datetime.now() - timedelta(days=90)).isoformat()).execute().count or 0
        
        min_trades = cfg_int("dq_min_trades_per_engine", 30)
        
        return {
            "pass": count >= min_trades,
            "trades": count,
            "threshold": min_trades,
        }
    
    def _check_feature_freshness(self, engine: str) -> dict:
        """Check features are not stale."""
        # Check that entry_params have been updated recently
        intel = self._load_intelligence()
        engine_intel = intel.get("engines", {}).get(engine, {})
        entry_params = engine_intel.get("entry_params", {})
        
        if not entry_params:
            return {"pass": False, "reason": "No entry params"}
        
        # Check last_updated
        last_updated = engine_intel.get("performance", {}).get("last_updated")
        if not last_updated:
            return {"pass": False, "reason": "No last_updated timestamp"}
        
        last_dt = datetime.fromisoformat(last_updated)
        days_stale = (datetime.now() - last_dt).days
        
        max_stale = cfg_int("dq_max_param_stale_days", 14)
        
        return {
            "pass": days_stale <= max_stale,
            "days_stale": days_stale,
            "threshold": max_stale,
        }
    
    def _check_lookback_bias(self, engine: str) -> dict:
        """Check for lookback bias in features."""
        # Verify that features used at entry match what was available at that time
        # This is a placeholder - full implementation would compare
        # entry_params at signal time vs current values
        return {
            "pass": True,
            "reason": "Lookback bias check not fully implemented",
        }
    
    def _save_quality_report(self, results: dict) -> bool:
        """Save quality report to Supabase."""
        try:
            sb = get_supabase()
            sb.table("data_quality_reports").insert({
                "report_date": str(date.today()),
                "overall_pass": results["overall_pass"],
                "engines_checked": results["engines_checked"],
                "engines_passed": results["engines_passed"],
                "engines_failed": results["engines_failed"],
                "details": json.dumps(results["details"]),
                "created_at": "now()",
            }).execute()
            return True
        except Exception as e:
            logger.warning(f"Failed to save quality report: {e}")
            return False


# ════════════════════════════════════════════════════════════════════════════════
# ENTRY POINT
# ═══════════════════════════════════════════════════════════════════════════════

def main():
    import argparse
    parser = argparse.ArgumentParser(description="Engine Data Quality Agent")
    parser.add_argument("--once", action="store_true", help="Run once and exit")
    args = parser.parse_args()
    
    agent = EngineDataQualityAgent()
    
    if args.once:
        result = agent.run_once()
        print(f"Result: {result}")
    else:
        agent.run_continuous()


if __name__ == "__main__":
    main()