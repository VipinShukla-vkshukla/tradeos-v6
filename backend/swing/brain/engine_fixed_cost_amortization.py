"""
TradeOS v7 — Fixed Cost Amortization Agent (Phase 5 Readiness §4.1)
=====================================================================
Hourly agent that models the ₹500/month API subscription as a first-class 
input to the allocator's hurdle rate and engine sizing.

The ₹500/month fixed cost is ~30%/year drag at ₹20K capital, ~1.2%/year at ₹5L.
This agent converts the fixed cost into an R-multiple drag per trade and
updates the allocator's hurdle floor accordingly.

Outputs: cost_r_drag_per_trade, updated hurdle floor, monthly cost % of capital.
"""

from __future__ import annotations

import json
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Dict

import sys
sys.path.insert(0, str(Path(__file__).parent.parent.parent))

from loguru import logger
from config import get_supabase, cfg_bool, cfg_float, cfg_int, cfg

from swing.brain.engine_agent_base import EngineAgentBase


class EngineFixedCostAmortizationAgent(EngineAgentBase):
    """
    Fixed Cost Amortization Agent.
    
    Converts the ₹500/month fixed API subscription into:
    1. Monthly cost as % of capital
    2. Per-trade R-multiple drag (cost_R)
    3. Updates allocator hurdle floor with the cost drag
    4. Stores in ENGINE_INTELLIGENCE_v2.meta.fixed_cost_amortization
    
    Runs hourly to capture capital changes.
    """
    
    AGENT_NAME = "engine_fixed_cost_amortization"
    SCHEDULE_SECONDS = 3600  # 1 hour
    REQUIRES_INTELLIGENCE_ENABLED = True
    
    # Fixed costs (operator-editable via system_config)
    DEFAULT_MONTHLY_API_COST = 500  # ₹
    DEFAULT_TRADING_DAYS_PER_MONTH = 20
    DEFAULT_TRADES_PER_DAY = 10  # Estimated total trades across both books
    DEFAULT_AVG_RISK_PCT = 1.0  # Average risk per trade as % of capital
    
    def _execute(self) -> dict:
        """Main execution: compute cost drag and update allocator config."""
        if not cfg_bool("fixed_cost_amortization_enabled", True):
            return {"status": "disabled", "reason": "fixed_cost_amortization_enabled=false"}
        
        try:
            # 1. Load configuration (with operator overrides)
            monthly_api_cost = cfg_float("fixed_cost_monthly_api", self.DEFAULT_MONTHLY_API_COST)
            trades_per_day = cfg_int("fixed_cost_trades_per_day", self.DEFAULT_TRADES_PER_DAY)
            trading_days = cfg_int("fixed_cost_trading_days_per_month", self.DEFAULT_TRADING_DAYS_PER_MONTH)
            avg_risk_pct = cfg_float("fixed_cost_avg_risk_pct", self.DEFAULT_AVG_RISK_PCT)
            
            # 2. Get current capital allocation
            capital = self._get_current_capital()
            
            # 3. Compute cost metrics
            monthly_cost_pct = (monthly_api_cost / capital) * 100 if capital > 0 else 0
            daily_cost_pct = monthly_cost_pct / trading_days if trading_days > 0 else 0
            
            trades_per_month = trades_per_day * trading_days
            cost_per_trade_pct = monthly_cost_pct / trades_per_month if trades_per_month > 0 else 0
            
            # Convert to R-multiple drag per trade
            # cost_R = (cost per trade as % of capital) / (risk per trade as % of capital)
            cost_r_drag = cost_per_trade_pct / avg_risk_pct if avg_risk_pct > 0 else 0
            
            # 4. Update allocator hurdle floor
            hurdle_updated = self._update_hurdle_floor(cost_r_drag)
            
            # 5. Update ENGINE_INTELLIGENCE_v2
            intel_updated = self._update_intelligence(
                capital=capital,
                monthly_api_cost=monthly_api_cost,
                monthly_cost_pct=monthly_cost_pct,
                daily_cost_pct=daily_cost_pct,
                trades_per_month=trades_per_month,
                cost_per_trade_pct=cost_per_trade_pct,
                cost_r_drag=cost_r_drag,
                hurdle_floor_updated=hurdle_updated
            )
            
            return {
                "status": "success",
                "capital": capital,
                "monthly_api_cost": monthly_api_cost,
                "monthly_cost_pct": round(monthly_cost_pct, 4),
                "daily_cost_pct": round(daily_cost_pct, 4),
                "trades_per_month": trades_per_month,
                "cost_per_trade_pct": round(cost_per_trade_pct, 4),
                "cost_r_drag_per_trade": round(cost_r_drag, 6),
                "hurdle_floor_updated": hurdle_updated,
                "intelligence_updated": intel_updated,
                "timestamp": datetime.now().isoformat(),
            }
            
        except Exception as e:
            logger.error(f"Fixed cost amortization agent failed: {e}")
            return {"status": "error", "error": str(e)}
    
    def _get_current_capital(self) -> float:
        """Get total capital from config (swing + intraday sleeves)."""
        try:
            swing_cap = cfg_float("swing_capital", 0)
            intraday_cap = cfg_float("intraday_capital", 0)
            total = swing_cap + intraday_cap
            return total if total > 0 else cfg_float("TOTAL_CAPITAL", 20000)
        except Exception:
            return cfg_float("TOTAL_CAPITAL", 20000)
    
    def _update_hurdle_floor(self, cost_r_drag: float) -> bool:
        """
        Update allocator's absolute edge floor with the fixed cost drag.
        
        The allocator's `alloc_edge_absolute_floor` should be at least the 
        fixed cost drag per trade, so no trade with expected edge below the
        fixed cost can clear the hurdle.
        """
        try:
            sb = get_supabase()
            
            # Get current floor
            current_floor = cfg_float("alloc_edge_absolute_floor", 0.0)
            
            # New floor = max(current, cost_r_drag)
            # This ensures no trade with edge < fixed cost can be taken
            new_floor = max(current_floor, cost_r_drag)
            
            if new_floor > current_floor:
                # Update system_config
                sb.table("system_config").upsert({
                    "key": "alloc_edge_absolute_floor",
                    "value": str(round(new_floor, 6)),
                    "updated_at": datetime.now().isoformat()
                }).execute()
                
                logger.info(f"Fixed cost amortization: Updated alloc_edge_absolute_floor from {current_floor:.6f} to {new_floor:.6f} (cost_r_drag={cost_r_drag:.6f})")
                return True
            
            return False
            
        except Exception as e:
            logger.warning(f"Failed to update hurdle floor: {e}")
            return False
    
    def _update_intelligence(
        self, 
        capital: float,
        monthly_api_cost: float,
        monthly_cost_pct: float,
        daily_cost_pct: float,
        trades_per_month: int,
        cost_per_trade_pct: float,
        cost_r_drag: float,
        hurdle_floor_updated: bool
    ) -> bool:
        """Update ENGINE_INTELLIGENCE_v2 with fixed cost amortization data."""
        try:
            intel = self._load_intelligence()
            
            if "meta" not in intel:
                intel["meta"] = {}
            
            intel["meta"]["fixed_cost_amortization"] = {
                "capital": capital,
                "monthly_api_cost": monthly_api_cost,
                "monthly_cost_pct": round(monthly_cost_pct, 4),
                "daily_cost_pct": round(daily_cost_pct, 4),
                "trades_per_month": trades_per_month,
                "cost_per_trade_pct": round(cost_per_trade_pct, 6),
                "cost_r_drag_per_trade": round(cost_r_drag, 6),
                "hurdle_floor_updated": hurdle_floor_updated,
                "alloc_edge_absolute_floor": cfg_float("alloc_edge_absolute_floor", 0.0),
                "last_updated": datetime.now().isoformat(),
                "config": {
                    "monthly_api_cost": monthly_api_cost,
                    "trades_per_day": cfg_int("fixed_cost_trades_per_day", self.DEFAULT_TRADING_DAYS_PER_MONTH),
                    "trading_days_per_month": cfg_int("fixed_cost_trading_days_per_month", self.DEFAULT_TRADING_DAYS_PER_MONTH),
                    "avg_risk_pct": cfg_float("fixed_cost_avg_risk_pct", self.DEFAULT_AVG_RISK_PCT),
                }
            }
            
            return self._save_intelligence(intel)
            
        except Exception as e:
            logger.error(f"Failed to update intelligence: {e}")
            return False


# ════════════════════════════════════════════════════════════════════════════════
# ENTRY POINT
# ════════════════════════════════════════════════════════════════════════════════

def main():
    import argparse
    parser = argparse.ArgumentParser(description="Fixed Cost Amortization Agent")
    parser.add_argument("--once", action="store_true", help="Run once and exit")
    args = parser.parse_args()
    
    agent = EngineFixedCostAmortizationAgent()
    
    if args.once:
        result = agent.run_once()
        print(f"Result: {result}")
    else:
        agent.run_continuous()


if __name__ == "__main__":
    main()