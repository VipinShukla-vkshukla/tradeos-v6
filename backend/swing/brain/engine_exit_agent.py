"""
TradeOS v7 — Engine Exit Agent
===============================
15-minute agent that optimizes per-engine exit policies using quantile regression
on realized trade outcomes.

Objective: Maximize E[R] by optimizing trail distance, partial book %, fast-fail thresholds
per engine × regime × volatility regime.

Runs every 15 minutes, reads closed_positions, writes optimized exit_policy to ENGINE_INTELLIGENCE_v2.
"""

from __future__ import annotations

import numpy as np
from collections import defaultdict
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import sys
sys.path.insert(0, str(Path(__file__).parent.parent.parent))

from loguru import logger
from config import get_supabase, cfg_bool, cfg_int, cfg_float

from swing.brain.engine_agent_base import EngineAgentBase


class EngineExitAgent(EngineAgentBase):
    """
    Exit Policy Optimization Agent.
    
    Mathematical Objective:
    Maximize E[R] = E[max(R, trail_exit)] - cost
    
    Where trail_exit = entry + trail_distance * (peak - entry)
    Optimizes: trail_distance, partial_book_pct, fastfail_thresholds
    per engine × regime × volatility bucket.
    """
    
    AGENT_NAME = "engine_exit_agent"
    SCHEDULE_SECONDS = 900  # 15 minutes
    REQUIRES_INTELLIGENCE_ENABLED = True
    
    # Minimum samples needed per engine×regime×vol_bucket
    MIN_SAMPLES = 30
    MIN_TRADES_PER_BUCKET = 10
    
    # Volatility buckets (ATR %)
    VOL_BUCKETS = [
        (0, 1.5, "low"),
        (1.5, 3.0, "medium"),
        (3.0, 5.0, "high"),
        (5.0, float('inf'), "extreme"),
    ]
    
    def _execute(self) -> dict:
        """Main execution: optimize exit policies for all engines."""
        if not cfg_bool("exit_agent_enabled", True):
            return {"status": "disabled", "reason": "exit_agent_enabled=false"}
        
        lookback_days = cfg_int("exit_agent_lookback_days", 60)
        min_samples = cfg_int("exit_agent_min_samples", self.MIN_SAMPLES)
        
        # Load closed positions
        closed = self._fetch_closed_positions(lookback_days)
        if len(closed) < 100:
            return {"status": "insufficient_data", "trades": len(closed)}
        
        # Group by engine, regime, volatility
        grouped = self._group_by_engine_regime_vol(closed)
        
        # Optimize per group
        updated = 0
        results = {}
        
        for (engine, regime, vol_bucket), trades in grouped.items():
            if len(trades) < self.MIN_TRADES_PER_BUCKET:
                continue
            
            optimal = self._optimize_exit_params(trades)
            if optimal:
                success = self._update_engine_exit_policy(engine, regime, vol_bucket, optimal)
                if success:
                    updated += 1
                    results[f"{engine}|{regime}|{vol_bucket}"] = optimal
        
        return {
            "status": "success",
            "total_trades": len(closed),
            "groups_analyzed": len(grouped),
            "policies_updated": updated,
            "details": results,
        }
    
    def _fetch_closed_positions(self, lookback_days: int) -> list[dict]:
        """Fetch closed positions with full exit data."""
        sb = get_supabase()
        since = (datetime.now() - timedelta(days=lookback_days)).isoformat()
        
        # Fetch closed positions with all exit data
        data = sb.table("closed_positions").select(
            "symbol,framework,source,engine,r_multiple,hold_days,"
            "entry_price,exit_price,actual_qty,realized_pnl,"
            "entry_date,exit_date,direction,trail_distance,"
            "partial_exits,fastfail_triggered,mfe,mae,atr_at_entry,"
            "regime_at_entry,vol_bucket_at_entry"
        ).gte("exit_date", since).execute().data or []
        
        return data
    
    def _group_by_engine_regime_vol(self, trades: list[dict]) -> dict:
        """Group trades by engine, regime, volatility bucket."""
        grouped = defaultdict(list)
        
        for t in trades:
            engine = t.get("engine") or t.get("source")
            regime = t.get("regime_at_entry") or "NEUTRAL"
            atr_pct = t.get("atr_at_entry") or 0
            
            # Determine vol bucket
            vol_bucket = "medium"
            for low, high, label in self.VOL_BUCKETS:
                if atr_pct is not None and low <= atr_pct < high:
                    vol_bucket = label
                    break
            
            key = (engine, regime, vol_bucket)
            grouped[key].append(t)
        
        return grouped
    
    def _optimize_exit_params(self, trades: list[dict]) -> dict | None:
        """
        Optimize exit parameters using quantile regression on realized outcomes.
        
        For each parameter, find value that maximizes the 75th percentile of R.
        """
        if len(trades) < 10:
            return None
        
        # Extract features and outcomes
        trail_distances = []
        partial_pcts = []
        fastfail_thresholds = []
        r_multiples = []
        
        for t in trades:
            r = t.get("r_multiple")
            if r is None:
                continue
            r_multiples.append(float(r))
            
            # Extract what was actually used
            td = t.get("trail_distance")
            if td is not None:
                trail_distances.append(float(td))
            
            pp = t.get("partial_exits")
            if pp:
                # partial_exits might be list of pcts
                if isinstance(pp, list) and pp:
                    partial_pcts.append(float(pp[0]))
                elif isinstance(pp, (int, float)):
                    partial_pcts.append(float(pp))
            
            ff = t.get("fastfail_triggered")
            if ff is not None:
                fastfail_thresholds.append(float(ff))
        
        if len(r_multiples) < 10:
            return None
        
        # Optimize trail distance: find value maximizing 75th percentile of R
        # Use quantile regression approach: for each candidate param, compute conditional R
        optimal = {}
        
        # Trail distance optimization
        if trail_distances:
            optimal["trail_distance"] = self._optimize_continuous_param(
                trail_distances, r_multiples, 
                search_range=(0.3, 3.0), step=0.1,
                quantile=0.75
            )
        
        # Partial book % optimization
        if partial_pcts:
            optimal["partial_book_pct"] = self._optimize_continuous_param(
                partial_pcts, r_multiples,
                search_range=(20, 60), step=5,
                quantile=0.75
            )
        
        # Fast-fail threshold optimization
        if fastfail_thresholds:
            optimal["fastfail_threshold"] = self._optimize_continuous_param(
                fastfail_thresholds, r_multiples,
                search_range=(-1.0, 0.5), step=0.1,
                quantile=0.75
            )
        
        # Add metadata
        optimal["sample_size"] = len(r_multiples)
        optimal["median_r"] = float(np.median(r_multiples))
        optimal["win_rate"] = float(np.mean([r > 0 for r in r_multiples]))
        optimal["optimized_at"] = datetime.now().isoformat()
        
        return optimal
    
    def _optimize_continuous_param(
        self, 
        param_values: list[float], 
        r_values: list[float],
        search_range: tuple[float, float],
        step: float,
        quantile: float = 0.75
    ) -> float:
        """
        Find param value that maximizes conditional quantile of R.
        Uses simple grid search with smoothing.
        """
        param_arr = np.array(param_values)
        r_arr = np.array(r_values)
        
        best_param = search_range[0]
        best_quantile = -float('inf')
        
        # Grid search
        candidates = np.arange(search_range[0], search_range[1] + step, step)
        
        for candidate in candidates:
            # Find trades near this param value (within half step)
            mask = np.abs(param_arr - candidate) <= step / 2
            if np.sum(mask) < 5:
                continue
            
            conditional_r = r_arr[mask]
            q = np.quantile(conditional_r, quantile)
            
            if q > best_quantile:
                best_quantile = q
                best_param = candidate
        
        return round(best_param, 2)
    
    def _update_engine_exit_policy(
        self, 
        engine: str, 
        regime: str, 
        vol_bucket: str,
        optimal: dict
    ) -> bool:
        """Update engine's exit policy in intelligence JSON."""
        intel = self._load_intelligence()
        
        if "engines" not in intel:
            intel["engines"] = {}
        if engine not in intel["engines"]:
            intel["engines"][engine] = {}
        
        engine_intel = intel["engines"][engine]
        
        # Initialize exit_policy if not exists
        if "exit_policy" not in engine_intel:
            engine_intel["exit_policy"] = {}
        
        # Initialize regime-specific policies
        if "by_regime" not in engine_intel["exit_policy"]:
            engine_intel["exit_policy"]["by_regime"] = {}
        
        regime_key = f"{regime}|{vol_bucket}"
        if regime_key not in engine_intel["exit_policy"]["by_regime"]:
            engine_intel["exit_policy"]["by_regime"][regime_key] = {}
        
        # Update with optimized params
        for param, value in optimal.items():
            if param in ("sample_size", "median_r", "win_rate", "optimized_at"):
                engine_intel["exit_policy"]["by_regime"][regime_key][param] = value
            else:
                engine_intel["exit_policy"][param] = value
        
        engine_intel["exit_policy"]["by_regime"][regime_key]["last_optimized"] = datetime.now().isoformat()
        
        return self._save_intelligence(intel)


# ═══════════════════════════════════════════════════════════════════════════════
# ENTRY POINT
# ═══════════════════════════════════════════════════════════════════════════════

def main():
    """CLI entry point."""
    import argparse
    parser = argparse.ArgumentParser(description="Engine Exit Agent")
    parser.add_argument("--once", action="store_true", help="Run once and exit")
    args = parser.parse_args()
    
    agent = EngineExitAgent()
    
    if args.once:
        result = agent.run_once()
        print(f"Result: {result}")
    else:
        agent.run_continuous()


if __name__ == "__main__":
    main()