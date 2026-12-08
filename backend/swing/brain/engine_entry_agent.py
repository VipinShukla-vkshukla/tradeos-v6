"""
TradeOS v7 — Engine Entry Agent
================================
15-minute agent that optimizes entry zones and trigger probabilities
using contextual bandit on real-time setup outcomes.

Objective: Maximize P(trigger) × E[R|trigger] by optimizing entry zone offsets
and dynamic trigger thresholds per engine × regime × volatility.

Outputs: entry zone offsets, p_trigger adjustments, dynamic thresholds per engine.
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
from config import get_supabase, cfg_bool, cfg_int, fetch_all

from swing.brain.engine_agent_base import EngineAgentBase


class EngineEntryAgent(EngineAgentBase):
    """
    Entry Zone & Trigger Optimization Agent.
    
    Uses contextual bandit to optimize:
    - Entry zone offset (tighten/widen from evening pipeline levels)
    - Dynamic p_trigger threshold for allocator
    - Aggression multiplier per engine × regime × vol
    
    Bandit state persisted in ENGINE_INTELLIGENCE_v2 per engine.
    """
    
    AGENT_NAME = "engine_entry_agent"
    SCHEDULE_SECONDS = 900  # 15 minutes
    REQUIRES_INTELLIGENCE_ENABLED = True
    
    # Bandit parameters
    ALPHA = 1.0  # Prior successes
    BETA = 1.0   # Prior failures
    EXPLORATION_RATE = 0.1
    MIN_OBSERVATIONS = 20
    
    def _execute(self) -> dict:
        """Main execution: update entry bandits for all engines."""
        if not cfg_bool("entry_agent_enabled", True):
            return {"status": "disabled", "reason": "entry_agent_enabled=false"}
        
        lookback_days = cfg_int("entry_agent_lookback_days", 30)
        
        # Load setups with outcomes
        setups = self._fetch_setups_with_outcomes(lookback_days)
        if len(setups) < 50:
            return {"status": "insufficient_data", "setups": len(setups)}
        
        # Update bandits per engine
        updated = 0
        results = {}
        
        for engine, engine_setups in self._group_by_engine(setups).items():
            if len(engine_setups) < self.MIN_OBSERVATIONS:
                continue
            
            result = self._update_engine_bandit(engine, engine_setups)
            if result:
                updated += 1
                results[engine] = result
        
        return {
            "status": "success",
            "total_setups": len(setups),
            "engines_updated": updated,
            "details": results,
        }
    
    def _fetch_setups_with_outcomes(self, lookback_days: int) -> list[dict]:
        """Fetch intraday setups with trigger/outcome data."""
        sb = get_supabase()
        since = (datetime.now() - timedelta(days=lookback_days)).isoformat()
        
        # Fetch intraday_setups with trigger outcomes
        data = fetch_all(lambda: sb.table("intraday_setups").select(
            "symbol,strategy,engine,trade_date,triggered,entry_price,"
            "zone_high,zone_low,outcome_pct,r_multiple,p_trigger,"
            "regime_at_detection,vol_bucket,atr_pct,confidence"
        ).gte("trade_date", since))
        
        return data
    
    def _group_by_engine(self, setups: list[dict]) -> dict[str, list[dict]]:
        """Group setups by engine."""
        grouped = defaultdict(list)
        for s in setups:
            engine = s.get("engine") or s.get("strategy")
            grouped[engine].append(s)
        return grouped
    
    def _update_engine_bandit(self, engine: str, setups: list[dict]) -> dict | None:
        """Update contextual bandit for an engine."""
        # Load existing bandit state
        intel = self._load_intelligence()
        engine_intel = intel.get("engines", {}).get(engine, {})
        bandit_state = engine_intel.get("entry_bandit", {})
        
        # Initialize arms if not exist
        # Arms: zone_offset_tight, zone_offset_normal, zone_offset_wide, 
        #       p_trigger_low, p_trigger_medium, p_trigger_high
        arms = bandit_state.get("arms", {
            "zone_tight": {"alpha": 1.0, "beta": 1.0, "pulls": 0, "reward_sum": 0.0},
            "zone_normal": {"alpha": 1.0, "beta": 1.0, "pulls": 0, "reward_sum": 0.0},
            "zone_wide": {"alpha": 1.0, "beta": 1.0, "pulls": 0, "reward_sum": 0.0},
            "p_trigger_low": {"alpha": 1.0, "beta": 1.0, "pulls": 0, "reward_sum": 0.0},
            "p_trigger_medium": {"alpha": 1.0, "beta": 1.0, "pulls": 0, "reward_sum": 0.0},
            "p_trigger_high": {"alpha": 1.0, "beta": 1.0, "pulls": 0, "reward_sum": 0.0},
        })
        
        # Process each setup as bandit feedback
        for s in setups:
            # Determine which arm was "pulled" based on setup characteristics
            arm = self._determine_arm(s)
            if arm not in arms:
                continue
            
            # Calculate reward: triggered * (R if triggered else 0)
            triggered = s.get("triggered", False)
            r_mult = s.get("r_multiple", 0) or 0
            
            # Reward: positive R if triggered, small negative if not (opportunity cost)
            reward = r_mult if triggered else -0.05
            
            # Update Beta-Bernoulli posterior
            arm_state = arms[arm]
            arm_state["pulls"] += 1
            arm_state["reward_sum"] += reward
            
            # Beta-Bernoulli update (using reward as success probability)
            success_prob = max(0, min(1, (reward + 1) / 2))  # Map [-1,1] to [0,1]
            arm_state["alpha"] += success_prob
            arm_state["beta"] += (1 - success_prob)
        
        # Compute Thompson sampling probabilities for each arm
        arm_probs = {}
        for name, state in arms.items():
            if state["pulls"] > 0:
                # Sample from Beta(alpha, beta)
                sample = np.random.beta(state["alpha"], state["beta"])
                arm_probs[name] = float(sample)
            else:
                arm_probs[name] = 0.0
        
        # Select best arms for zone and p_trigger
        zone_arms = {k: v for k, v in arm_probs.items() if k.startswith("zone_")}
        ptrigger_arms = {k: v for k, v in arm_probs.items() if k.startswith("p_trigger_")}
        
        best_zone = max(zone_arms, key=zone_arms.get) if zone_arms else "zone_normal"
        best_ptrigger = max(ptrigger_arms, key=ptrigger_arms.get) if ptrigger_arms else "p_trigger_medium"
        
        # Map to actual parameter values
        zone_offset_map = {
            "zone_tight": -0.15,   # Tighten zone by 15%
            "zone_normal": 0.0,    # Use evening pipeline zone as-is
            "zone_wide": 0.15,     # Widen zone by 15%
        }
        
        ptrigger_map = {
            "p_trigger_low": 0.3,
            "p_trigger_medium": 0.5,
            "p_trigger_high": 0.7,
        }
        
        # Save updated bandit state
        engine_intel = intel.setdefault("engines", {}).setdefault(engine, {})
        engine_intel.setdefault("entry_bandit", {})["arms"] = arms
        engine_intel["entry_bandit"]["last_updated"] = datetime.now().isoformat()
        engine_intel["entry_bandit"]["total_pulls"] = sum(s["pulls"] for s in arms.values())
        
        # Compute recommended parameters
        recommended = {
            "zone_offset_pct": zone_offset_map.get(best_zone, 0.0),
            "p_trigger_threshold": ptrigger_map.get(best_ptrigger, 0.5),
            "confidence": float(np.max(list(arm_probs.values()))),
            "exploration_rate": self.EXPLORATION_RATE,
            "arms": {k: {"alpha": v["alpha"], "beta": v["beta"], "pulls": v["pulls"]} 
                     for k, v in arms.items()},
            "updated_at": datetime.now().isoformat(),
        }
        
        # Save to intelligence
        self._update_engine_entry_params(engine, recommended)
        
        return {
            "recommended": recommended,
            "arm_stats": {k: {"pulls": v["pulls"], "avg_reward": v.get("reward_sum", 0.0)/max(1,v["pulls"])} 
                          for k, v in arms.items()},
        }
    
    def _determine_arm(self, setup: dict) -> str:
        """Determine which bandit arm this setup corresponds to."""
        # Zone arm based on zone width relative to ATR
        zone_high = setup.get("zone_high") or 0
        zone_low = setup.get("zone_low") or 0
        zone_width = zone_high - zone_low
        atr_pct = setup.get("atr_pct") or 1.0
        zone_atr_ratio = zone_width / atr_pct if atr_pct > 0 else 1.0
        
        if zone_atr_ratio < 0.8:
            zone_arm = "zone_tight"
        elif zone_atr_ratio > 1.3:
            zone_arm = "zone_wide"
        else:
            zone_arm = "zone_normal"
        
        # p_trigger arm based on confidence
        confidence = setup.get("confidence") or 0.5
        if confidence < 0.4:
            ptrigger_arm = "p_trigger_low"
        elif confidence > 0.7:
            ptrigger_arm = "p_trigger_high"
        else:
            ptrigger_arm = "p_trigger_medium"
        
        # For simplicity, return combined arm (in practice, use separate bandits)
        return f"{zone_arm}|{ptrigger_arm}"
    
    def _update_engine_entry_params(self, engine: str, params: dict) -> bool:
        """Update engine's entry parameters in intelligence JSON."""
        intel = self._load_intelligence()
        
        if "engines" not in intel:
            intel["engines"] = {}
        if engine not in intel["engines"]:
            intel["engines"][engine] = {}
        
        engine_intel = intel["engines"][engine]
        engine_intel.setdefault("entry_params", {})
        
        # Update with bandit recommendations
        for key, value in params.items():
            if key in ("zone_offset_pct", "p_trigger_threshold"):
                engine_intel["entry_params"][key] = value
            elif key == "arms":
                engine_intel.setdefault("entry_bandit", {})["arms"] = value
            else:
                engine_intel["entry_params"][key] = value
        
        engine_intel["entry_params"]["last_optimized"] = datetime.now().isoformat()
        
        return self._save_intelligence(intel)


# ═══════════════════════════════════════════════════════════════════════════════
# ENTRY POINT
# ═══════════════════════════════════════════════════════════════════════════════

def main():
    import argparse
    parser = argparse.ArgumentParser(description="Engine Entry Agent")
    parser.add_argument("--once", action="store_true", help="Run once and exit")
    args = parser.parse_args()
    
    agent = EngineEntryAgent()
    
    if args.once:
        result = agent.run_once()
        print(f"Result: {result}")
    else:
        agent.run_continuous()


if __name__ == "__main__":
    main()