"""
TradeOS v7 — Engine Param Adapter
==================================
5-minute agent that fine-tunes engine entry parameters using Thompson Sampling
on Bayesian posterior over parameter space.

Objective: Continuously fine-tune entry parameters (gap thresholds, volume multipliers,
RSI levels, etc.) per engine by treating each parameter as a multi-armed bandit
with Gaussian reward distribution.

Runs every 5 minutes, reads recent outcomes, updates parameter posteriors.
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
from config import get_supabase, cfg_bool, cfg_int, cfg_float, fetch_all

from swing.brain.engine_agent_base import EngineAgentBase


class EngineParamAdapter(EngineAgentBase):
    """
    Parameter Fine-Tuning Agent using Thompson Sampling.
    
    Each tunable parameter is treated as a continuous bandit with Gaussian reward.
    Maintains posterior N(mu, sigma^2) for each parameter value.
    Samples from posterior, applies best sample, observes reward, updates posterior.
    """
    
    AGENT_NAME = "engine_param_adapter"
    SCHEDULE_SECONDS = 300  # 5 minutes
    REQUIRES_INTELLIGENCE_ENABLED = True
    
    # Minimum observations before adapting
    MIN_OBSERVATIONS = 10
    
    # Exploration parameters
    PRIOR_MU = 0.0
    PRIOR_SIGMA = 1.0
    REWARD_SIGMA = 0.5  # Assumed reward noise
    
    # Parameter bounds per engine type (from ENGINE_PARAM_SPACES)
    PARAM_BOUNDS = {
        # ORB
        "ORB": {
            "gap_min_pct": (0.3, 2.0),
            "range_max_pct": (1.0, 5.0),
            "orb_target_r": (1.5, 4.0),
            "vol_mult": (1.0, 2.5),
            "min_minutes_since_open": (15, 90),
            "adx_min": (10, 25),
        },
        # SDN
        "SDN": {
            "vol_mult": (1.0, 2.5),
            "dist_sma20_max": (-5, 5),
            "rsi_max": (55, 75),
            "adx_min": (8, 20),
            "retrace_min_pct": (0.3, 0.8),
        },
        # CTL
        "CTL": {
            "max_sector_rank": (4, 12),
            "min_monthly_rsi": (55, 70),
            "min_weekly_rsi": (55, 70),
            "min_6m_return": (-10, 20),
            "max_atr_pct": (3, 7),
            "min_market_cap": (200, 1000),
        },
        # Add more engines as needed
    }
    
    def _execute(self) -> dict:
        """Main execution: update parameter posteriors for all engines."""
        if not cfg_bool("param_adapter_enabled", True):
            return {"status": "disabled", "reason": "param_adapter_enabled=false"}
        
        lookback_days = cfg_int("param_adapter_lookback_days", 14)
        
        # Fetch recent trades with parameter values
        trades = self._fetch_recent_trades(lookback_days)
        if len(trades) < 50:
            return {"status": "insufficient_data", "trades": len(trades)}
        
        updated = 0
        results = {}
        
        # Process each engine
        for engine, engine_trades in self._group_by_engine(trades).items():
            if len(engine_trades) < self.MIN_OBSERVATIONS:
                continue
            
            result = self._update_engine_params(engine, engine_trades)
            if result:
                updated += 1
                results[engine] = result
        
        return {
            "status": "success",
            "total_trades": len(trades),
            "engines_updated": updated,
            "details": results,
        }
    
    def _fetch_recent_trades(self, lookback_days: int) -> list[dict]:
        """Fetch recent trades with parameter values and outcomes."""
        sb = get_supabase()
        since = (datetime.now() - timedelta(days=lookback_days)).isoformat()
        
        # Fetch from closed_positions (swing) and intraday_setups (intraday)
        # Both have parameter values at entry
        swing_data = sb.table("closed_positions").select(
            "symbol,framework,source,engine,r_multiple,hold_days,"
            "entry_params,regime_at_entry,vol_bucket_at_entry"
        ).gte("exit_date", (datetime.now() - timedelta(days=lookback_days)).isoformat()).execute().data or []
        
        intraday_data = fetch_all(lambda: sb.table("intraday_setups").select(
            "symbol,strategy,engine,r_multiple,entry_params,"
            "regime_at_detection,vol_bucket,triggered"
        ).gte("trade_date", (datetime.now() - timedelta(days=lookback_days)).isoformat()))
        
        # Normalize
        all_trades = []
        for t in swing_data:
            t["engine"] = t.get("engine") or t.get("source")
            t["framework"] = "SWING"
            all_trades.append(t)
        for t in intraday_data:
            t["engine"] = t.get("engine") or t.get("strategy")
            t["framework"] = "INTRADAY"
            all_trades.append(t)
        
        return all_trades
    
    def _group_by_engine(self, trades: list[dict]) -> dict[str, list[dict]]:
        grouped = defaultdict(list)
        for t in trades:
            engine = t.get("engine") or t.get("source")
            grouped[engine].append(t)
        return grouped
    
    def _update_engine_params(self, engine: str, trades: list[dict]) -> dict | None:
        """Update parameter posteriors for an engine using Thompson Sampling."""
        
        # Load current posteriors
        intel = self._load_intelligence()
        engine_intel = intel.get("engines", {}).get(engine, {})
        param_posteriors = engine_intel.get("param_posteriors", {})
        
        # Get bounds for this engine
        bounds = self.PARAM_BOUNDS.get(engine, {})
        if not bounds:
            # Use defaults
            bounds = {}
        
        # Initialize posteriors for each parameter
        for param_name, (low, high) in bounds.items():
            if param_name not in param_posteriors:
                param_posteriors[param_name] = {
                    "mu": (low + high) / 2,
                    "sigma": (high - low) / 4,  # Reasonable prior uncertainty
                    "n_obs": 0,
                    "bounds": [low, high],
                }
        
        # Process each trade
        for t in trades:
            entry_params = t.get("entry_params", {})
            r_multiple = t.get("r_multiple", 0) or 0
            
            # Only process if we have entry params and outcome
            if not entry_params or r_multiple is None:
                continue
            
            # Update posterior for each parameter that was used
            for param_name, param_value in entry_params.items():
                if param_name not in param_posteriors:
                    continue
                
                posterior = param_posteriors[param_name]
                
                # Bayesian update for Gaussian with known variance
                # Prior: N(mu, sigma^2)
                # Likelihood: reward ~ N(param_value * scale, REWARD_SIGMA^2)
                # This is a simplified update - in practice would use conjugate prior
                
                # Simple update: move mu toward param_value if reward positive
                reward_signal = 1.0 if r_multiple > 0 else -1.0
                learning_rate = 0.1 / (1 + posterior["n_obs"] * 0.1)  # Decaying LR
                
                # Direction: if reward positive, move toward this param value
                direction = 1 if reward_signal > 0 else -1
                step = learning_rate * direction * (param_value - posterior["mu"])
                
                # Update mu with bounds checking
                new_mu = posterior["mu"] + step
                low, high = posterior["bounds"]
                posterior["mu"] = max(low, min(high, new_mu))
                
                # Reduce sigma (increase confidence)
                posterior["sigma"] = posterior["sigma"] * 0.995
                posterior["n_obs"] += 1
        
        # Thompson Sampling: sample from each posterior, pick best
        recommended_params = {}
        for param_name, posterior in param_posteriors.items():
            if posterior["n_obs"] < 3:
                # Not enough data, use prior mean
                recommended_params[param_name] = posterior["mu"]
            else:
                # Sample from posterior
                sample = np.random.normal(posterior["mu"], posterior["sigma"])
                # Clip to bounds
                low, high = posterior["bounds"]
                recommended_params[param_name] = max(low, min(high, sample))
        
        # Save updated posteriors
        self._save_engine_param_posteriors(engine, param_posteriors)
        
        return {
            "engine": engine,
            "parameters_updated": len(recommended_params),
            "recommended": {k: round(v, 4) for k, v in recommended_params.items()},
            "posteriors": {
                k: {"mu": round(v["mu"], 4), "sigma": round(v["sigma"], 4), "n": v["n_obs"]}
                for k, v in param_posteriors.items()
            },
        }
    
    def _save_engine_param_posteriors(self, engine: str, posteriors: dict) -> bool:
        """Save parameter posteriors to intelligence JSON."""
        intel = self._load_intelligence()
        
        if "engines" not in intel:
            intel["engines"] = {}
        if engine not in intel["engines"]:
            intel["engines"][engine] = {}
        
        engine_intel = intel["engines"][engine]
        engine_intel["param_posteriors"] = posteriors
        engine_intel["param_posteriors_updated"] = datetime.now().isoformat()
        
        return self._save_intelligence(intel)


# ════════════════════════════════════════════════════════════════════════════════
# ENTRY POINT
# ═══════════════════════════════════════════════════════════════════════════════

def main():
    import argparse
    parser = argparse.ArgumentParser(description="Engine Param Adapter")
    parser.add_argument("--once", action="store_true", help="Run once and exit")
    args = parser.parse_args()
    
    agent = EngineParamAdapter()
    
    if args.once:
        result = agent.run_once()
        print(f"Result: {result}")
    else:
        agent.run_continuous()


if __name__ == "__main__":
    main()