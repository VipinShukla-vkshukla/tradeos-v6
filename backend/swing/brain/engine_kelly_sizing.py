"""
TradeOS v7 — Fractional Kelly Sizing Agent (Phase 5 Core)
==========================================================
5-minute agent that computes fractional Kelly bet sizes from measured 
win probability, payoff ratio, and confidence intervals.

This agent is DORMANT until Phase 5 preconditions are met:
- ≥200 scored allocation decisions
- ≥100 closed positions with rank/R/excursion
- Allocator live + beating greedy for 1 quarter
- Capital ≥ ₹5L

When active, computes: kelly_fraction = max(0, 0.25 * (p_low - q/b))
where p_low = Wilson CI lower bound on win rate, b = avg_win/avg_loss.
"""

from __future__ import annotations

import json
import math
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Dict, List, Optional

import numpy as np

import sys
sys.path.insert(0, str(Path(__file__).parent.parent.parent))

from loguru import logger
from config import get_supabase, cfg_bool, cfg_int, cfg_float

from swing.brain.engine_agent_base import EngineAgentBase


class EngineKellySizingAgent(EngineAgentBase):
    """
    Fractional Kelly Sizing Agent (Phase 5 Core).
    
    Computes optimal bet sizes using fractional Kelly criterion from 
    measured win probabilities, payoff ratios, and confidence intervals.
    
    Formula: f* = max(0, 0.25 * (p_low - q/b))
    - p_low = Wilson CI lower bound on win rate (conservative)
    - q = 1 - p
    - b = avg_win_r / avg_loss_r (payoff ratio)
    - 0.25 = fractional Kelly factor (25% of full Kelly)
    
    DORMANT until Phase 5 preconditions met.
    """
    
    AGENT_NAME = "engine_kelly_sizing"
    SCHEDULE_SECONDS = 300  # 5 minutes
    REQUIRES_INTELLIGENCE_ENABLED = True
    
    # Minimum samples for statistical significance
    MIN_SAMPLES = 30
    MIN_WIN_RATE = 0.0
    FRACTIONAL_KELLY = 0.25  # 25% of full Kelly
    WILSON_Z = 1.96  # 95% CI
    
    def _execute(self) -> dict:
        """Main execution: compute Kelly fractions for all engines."""
        # Check if Phase 5 preconditions are met
        preconditions = self._check_phase5_preconditions()
        if not preconditions["ready"]:
            return {
                "status": "dormant",
                "reason": "Phase 5 preconditions not met",
                "gaps": preconditions["gaps"]
            }
        
        if not cfg_bool("kelly_sizing_enabled", True):
            return {"status": "disabled", "reason": "kelly_sizing_enabled=false"}
        
        try:
            # 1. Load per-engine priors with win prob, payoff ratio, CI
            priors = self._load_engine_priors()
            
            # 2. Compute Kelly fraction for each engine
            kelly_sizes = {}
            for engine, prior in priors.items():
                kelly = self._compute_fractional_kelly(prior)
                kelly_sizes[engine] = kelly
            
            # 3. Update ENGINE_INTELLIGENCE_v2 with kelly fractions
            updated = self._update_intelligence(kelly_sizes)
            
            # 4. Log summary
            active_kelly = sum(1 for k in kelly_sizes.values() if k.get("kelly_fraction", 0) > 0)
            
            return {
                "status": "success",
                "engines_processed": len(kelly_sizes),
                "engines_with_kelly": active_kelly,
                "kelly_fractions": {k: v.get("kelly_fraction", 0) for k, v in kelly_sizes.items()},
                "intelligence_updated": updated,
                "timestamp": datetime.now().isoformat(),
            }
            
        except Exception as e:
            logger.error(f"Kelly sizing agent failed: {e}")
            return {"status": "error", "error": str(e)}
    
    def _check_phase5_preconditions(self) -> Dict:
        """Check if Phase 5 preconditions are met."""
        sb = get_supabase()
        
        # 1. Scored allocation decisions
        alloc_count = sb.table("allocation_decisions").select("id", count="exact").execute().count or 0
        
        # 2. Closed positions with rank/R/excursion
        closed_count = sb.table("closed_positions").select("id", count="exact")\
            .not_.is_("entry_rank", "null").not_.is_("r_multiple", "null")\
            .not_.is_("mfe", "null").not_.is_("mae", "null").execute().count or 0
        
        # 3. Allocator live + beating greedy
        allocator_live = cfg_bool("alloc_live_swing", False) or cfg_bool("alloc_live_intraday", False)
        greedy_beat = self._check_allocator_beats_greedy()
        
        # 4. Capital
        capital = cfg_float("swing_capital", 0) + cfg_float("intraday_capital", 0)
        min_capital = cfg_int("phase5_min_capital", 500000)
        
        ready = (
            alloc_count >= 200 and
            closed_count >= 100 and
            allocator_live and greedy_beat and
            capital >= min_capital
        )
        
        return {
            "ready": ready,
            "gaps": {
                "allocation_decisions": f"{alloc_count}/200",
                "closed_positions": f"{closed_count}/100",
                "allocator_live_beating_greedy": allocator_live and greedy_beat,
                "capital": f"₹{capital:,.0f}/₹{min_capital:,}"
            }
        }
    
    def _check_allocator_beats_greedy(self) -> bool:
        """Check if allocator is beating greedy baseline."""
        try:
            sb = get_supabase()
            # Compare allocator vs greedy on last 90 days
            since = (datetime.now() - timedelta(days=90)).isoformat()
            rows = sb.table("allocation_decisions").select(
                "verdict, edge, greedy_edge"
            ).gte("created_at", since).execute().data or []
            
            if not rows:
                return False
            
            allocator_edges = [r["edge"] for r in rows if r.get("verdict") == "TAKE" and r.get("edge") is not None]
            greedy_edges = [r["greedy_edge"] for r in rows if r.get("greedy_edge") is not None]
            
            if not allocator_edges or not greedy_edges:
                return False
            
            return float(np.mean(allocator_edges)) > float(np.mean(greedy_edges))
        except Exception:
            return False
    
    def _load_engine_priors(self) -> Dict[str, Dict]:
        """Load per-engine priors with win prob, payoff ratio, sample size."""
        sb = get_supabase()
        
        # Load from engine_intelligence_v2
        intel = self._load_intelligence()
        priors = {}
        
        for engine, data in intel.get("engines", {}).items():
            if data.get("lifecycle") != "ACTIVE":
                continue
            
            perf = data.get("performance", {})
            n = perf.get("trades_30d", 0)
            if n < self.MIN_SAMPLES:
                continue
            
            win_rate = perf.get("win_rate_30d", 0)
            avg_win = perf.get("avg_win_r", 1.0)
            avg_loss = abs(perf.get("avg_loss_r", 1.0))  # Ensure positive
            
            if avg_loss <= 0:
                avg_loss = 1.0
            
            # Wilson CI lower bound
            p_low = self._wilson_ci_low(win_rate, n)
            
            priors[engine] = {
                "engine": engine,
                "n": n,
                "win_rate": win_rate,
                "p_low": p_low,
                "avg_win_r": avg_win,
                "avg_loss_r": avg_loss,
                "payoff_ratio": avg_win / avg_loss if avg_loss > 0 else 1.0,
                "max_position_pct": data.get("sizing_rules", {}).get("max_position_pct", 20.0),
            }
        
        return priors
    
    def _wilson_ci_low(self, p: float, n: int, z: float = 1.96) -> float:
        """Wilson score interval lower bound for binomial proportion."""
        if n == 0:
            return 0.0
        denominator = 1 + z**2 / n
        center = p + z**2 / (2 * n)
        adjustment = z * math.sqrt(p * (1 - p) / n + z**2 / (4 * n**2))
        return (center - adjustment) / denominator
    
    def _compute_fractional_kelly(self, prior: Dict) -> Dict:
        """
        Compute fractional Kelly bet size.
        
        Kelly: f* = p - q/b where q = 1-p, b = payoff ratio
        Fractional: f = FRACTIONAL_KELLY * max(0, p_low - q/b)
        """
        n = prior["n"]
        p = prior["win_rate"]
        p_low = prior["p_low"]
        b = prior["payoff_ratio"]
        
        if n < self.MIN_SAMPLES or b <= 0:
            return {
                "kelly_fraction": 0.0,
                "full_kelly": 0.0,
                "conservative_kelly": 0.0,
                "win_rate": p,
                "ci_low": p_low,
                "payoff_ratio": b,
                "sample_size": n,
                "capped": False,
                "reason": "insufficient_data_or_invalid_payoff"
            }
        
        q = 1 - p_low  # Use conservative win rate
        full_kelly = p_low - q / b
        conservative_kelly = max(0.0, full_kelly)
        fractional_kelly = self.FRACTIONAL_KELLY * conservative_kelly
        
        # Cap at engine's max_position_pct
        max_pct = prior.get("max_position_pct", 20.0) / 100.0
        final_fraction = min(fractional_kelly, max_pct)
        capped = final_fraction >= max_pct
        
        return {
            "kelly_fraction": round(final_fraction, 6),
            "full_kelly": round(full_kelly, 6),
            "conservative_kelly": round(conservative_kelly, 6),
            "win_rate": round(p, 4),
            "ci_low": round(p_low, 4),
            "payoff_ratio": round(b, 2),
            "sample_size": n,
            "capped": capped,
            "max_position_pct": prior.get("max_position_pct", 20.0),
        }
    
    def _update_intelligence(self, kelly_sizes: Dict[str, Dict]) -> bool:
        """Update ENGINE_INTELLIGENCE_v2 with Kelly fractions."""
        try:
            intel = self._load_intelligence()
            
            if "engines" not in intel:
                intel["engines"] = {}
            
            for engine, kelly in kelly_sizes.items():
                if engine not in intel["engines"]:
                    intel["engines"][engine] = {}
                
                # Update sizing rules with Kelly fraction
                if "sizing_rules" not in intel["engines"][engine]:
                    intel["engines"][engine]["sizing_rules"] = {}
                
                intel["engines"][engine]["sizing_rules"]["kelly_fraction"] = kelly["kelly_fraction"]
                intel["engines"][engine]["sizing_rules"]["kelly_full"] = kelly["full_kelly"]
                intel["engines"][engine]["sizing_rules"]["kelly_conservative"] = kelly["conservative_kelly"]
                intel["engines"][engine]["sizing_rules"]["kelly_capped"] = kelly["capped"]
                intel["engines"][engine]["sizing_rules"]["kelly_win_rate"] = kelly["win_rate"]
                intel["engines"][engine]["sizing_rules"]["kelly_ci_low"] = kelly["ci_low"]
                intel["engines"][engine]["sizing_rules"]["kelly_payoff_ratio"] = kelly["payoff_ratio"]
                intel["engines"][engine]["sizing_rules"]["kelly_sample_size"] = kelly["sample_size"]
                intel["engines"][engine]["sizing_rules"]["kelly_updated"] = datetime.now().isoformat()
            
            # Meta
            if "meta" not in intel:
                intel["meta"] = {}
            intel["meta"]["kelly_sizing"] = {
                "last_computed": datetime.now().isoformat(),
                "fractional_kelly": self.FRACTIONAL_KELLY,
                "min_samples": self.MIN_SAMPLES,
                "wilson_z": self.WILSON_Z,
                "engines_with_positive_kelly": sum(1 for k in kelly_sizes.values() if k.get("kelly_fraction", 0) > 0),
            }
            
            return self._save_intelligence(intel)
            
        except Exception as e:
            logger.error(f"Failed to update intelligence with Kelly sizes: {e}")
            return False


# ════════════════════════════════════════════════════════════════════════════════
# ENTRY POINT
# ════════════════════════════════════════════════════════════════════════════════

def main():
    import argparse
    parser = argparse.ArgumentParser(description="Fractional Kelly Sizing Agent (Phase 5)")
    parser.add_argument("--once", action="store_true", help="Run once and exit")
    args = parser.parse_args()
    
    agent = EngineKellySizingAgent()
    
    if args.once:
        result = agent.run_once()
        print(f"Result: {result}")
    else:
        agent.run_continuous()


if __name__ == "__main__":
    main()