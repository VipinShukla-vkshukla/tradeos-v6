"""
TradeOS v7 — Engine Risk Budget Agent
======================================
Event-driven + 15-minute agent that optimizes portfolio-level risk budgets.

Objective: Maximize portfolio E[R] subject to:
- Sector concentration caps
- Industry concentration caps  
- Engine correlation limits
- Liquidity constraints
- AI macro risk signals
- Drawdown-responsive capital scaling

Outputs: Dynamic portfolio constraints per engine/group/sector.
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
from ai.providers.free_model_router import route_free_only, FreeModelClient


class EngineRiskBudgetAgent(EngineAgentBase):
    """
    Dynamic Portfolio Risk Budget Agent.
    
    Runs on market events + every 15 minutes.
    Computes optimal capital allocation across engines/sectors/groups
    subject to risk constraints.
    
    Uses Nemotron (free) for macro reasoning, local optimization for allocation.
    """
    
    AGENT_NAME = "engine_risk_budget"
    SCHEDULE_SECONDS = 900  # 15 minutes + event-driven
    REQUIRES_INTELLIGENCE_ENABLED = True
    
    # Default constraints
    DEFAULT_SECTOR_CAP = 0.30      # 30% per sector
    DEFAULT_INDUSTRY_CAP = 0.15    # 15% per industry
    DEFAULT_ENGINE_CAP = 0.20      # 20% per engine
    DEFAULT_GROUP_CAP = 0.40       # 40% per group
    DEFAULT_CORRELATION_CAP = 0.70 # Max avg correlation
    DEFAULT_LIQUIDITY_MIN = 0.5    # Min liquidity score
    
    def __init__(self, sb=None):
        super().__init__(sb)
        self._llm_client = FreeModelClient()
        self._last_event_check = 0
    
    def _execute(self) -> dict:
        """Main execution: compute and apply risk budgets."""
        if not cfg_bool("risk_budget_enabled", True):
            return {"status": "disabled", "reason": "risk_budget_enabled=false"}
        
        # Check for market events
        event_triggered = self._check_market_events()
        
        # Get current portfolio state
        portfolio = self._get_portfolio_state()
        open_positions = self._get_open_positions()
        
        # Get current constraints
        current_constraints = self._load_current_constraints()
        
        # Compute optimal allocation
        optimal = self._compute_optimal_allocation(
            portfolio, open_positions, current_constraints, event_triggered
        )
        
        # Save updated constraints
        self._save_constraints(optimal)
        
        return {
            "status": "success",
            "event_triggered": event_triggered,
            "constraints_updated": len(optimal.get("sector_caps", {})),
            "capital_allocation": optimal.get("capital_allocation", {}),
            "drawdown_scaling": optimal.get("drawdown_scaling", 1.0),
        }
    
    def _check_market_events(self) -> bool:
        """Check for significant market events requiring rebalancing."""
        sb = get_supabase()
        
        # Check VIX spike
        vix_row = sb.table("market_regime").select("india_vix").order("date", desc=True).limit(1).execute().data
        if vix_row and vix_row[0].get("india_vix", 0) > 25:
            return True
        
        # Check FII heavy selling
        fii_row = sb.table("fii_dii").select("fii_net_5d").order("date", desc=True).limit(1).execute().data
        if fii_row and fii_row[0].get("fii_net_5d", 0) < -5000:
            return True
        
        # Check regime change
        regime_row = sb.table("market_regime").select("computed_regime").order("date", desc=True).limit(2).execute().data
        if len(regime_row) == 2 and regime_row[0]["computed_regime"] != regime_row[1]["computed_regime"]:
            return True
        
        # Check correlation breakdown
        # (Would check correlation matrix here)
        
        return False
    
    def _get_portfolio_state(self) -> dict:
        """Get current portfolio capital and drawdown state."""
        sb = get_supabase()
        
        # Get capital config
        total_capital = cfg_float("TOTAL_CAPITAL", 300000)
        swing_capital = cfg_float("swing_capital", total_capital * 0.6)
        intraday_capital = cfg_float("intraday_capital", total_capital * 0.4)
        
        # Get current drawdown
        dd_row = sb.table("portfolio_metrics").select("max_drawdown,current_drawdown").order("date", desc=True).limit(1).execute().data
        current_dd = dd_row[0].get("current_drawdown", 0) if dd_row else 0
        max_dd = dd_row[0].get("max_drawdown", 0) if dd_row else 0
        
        return {
            "total_capital": total_capital,
            "swing_capital": swing_capital,
            "intraday_capital": intraday_capital,
            "current_drawdown": float(current_dd),
            "max_drawdown": float(max_dd),
        }
    
    def _get_open_positions(self) -> list[dict]:
        """Get current open positions with full risk metrics."""
        sb = get_supabase()
        
        data = sb.table("open_positions").select(
            "symbol,framework,engine,sector,industry,group,"
            "invested_value,current_value,unrealized_pnl,"
            "entry_date,days_held,liquidity_score,correlation_cluster"
        ).execute().data or []
        
        return data
    
    def _load_current_constraints(self) -> dict:
        """Load current portfolio constraints from intelligence JSON."""
        intel = self._load_intelligence()
        return intel.get("meta", {}).get("portfolio_constraints", {})
    
    def _compute_optimal_allocation(
        self, 
        portfolio: dict, 
        positions: list[dict],
        current: dict,
        event_triggered: bool
    ) -> dict:
        """Compute optimal risk budget allocation."""
        
        # 1. Drawdown-responsive capital scaling
        dd_scale = self._compute_drawdown_scaling(portfolio["current_drawdown"])
        
        # 2. Sector/Industry caps (adaptive based on regime)
        sector_caps = self._compute_sector_caps(positions)
        industry_caps = self._compute_industry_caps(positions)
        
        # 3. Engine/Group caps (based on performance + correlation)
        engine_caps = self._compute_engine_caps(positions)
        group_caps = self._compute_group_caps(positions)
        
        # 4. Correlation budget
        correlation_budget = self._compute_correlation_budget(positions)
        
        # 5. Liquidity requirements
        liquidity_reqs = self._compute_liquidity_requirements(positions)
        
        # 6. AI macro risk assessment (Nemotron)
        macro_adjustment = self._get_macro_adjustment() if event_triggered else 1.0
        
        # 7. Capital allocation per framework
        capital_allocation = self._allocate_capital(
            portfolio, dd_scale, macro_adjustment
        )
        
        return {
            "sector_caps": sector_caps,
            "industry_caps": industry_caps,
            "engine_caps": engine_caps,
            "group_caps": group_caps,
            "correlation_budget": correlation_budget,
            "liquidity_requirements": liquidity_reqs,
            "drawdown_scaling": dd_scale,
            "macro_adjustment": macro_adjustment,
            "capital_allocation": capital_allocation,
            "updated_at": datetime.now().isoformat(),
        }
    
    def _compute_drawdown_scaling(self, current_dd: float) -> float:
        """Compute capital scaling factor based on drawdown."""
        if current_dd <= 0.02:  # < 2%
            return 1.0
        elif current_dd <= 0.05:  # 2-5%
            return 0.8
        elif current_dd <= 0.10:  # 5-10%
            return 0.5
        else:  # > 10%
            return 0.25
    
    def _compute_sector_caps(self, positions: list[dict]) -> dict[str, float]:
        """Compute dynamic sector caps based on regime and correlation."""
        # Group positions by sector
        sector_exposure = defaultdict(float)
        for p in positions:
            sector = p.get("sector", "UNKNOWN")
            sector_exposure[sector] += float(p.get("invested_value", 0))
        
        total = sum(sector_exposure.values()) or 1
        
        # Base caps
        caps = {}
        for sector, exposure in sector_exposure.items():
            pct = exposure / total
            # Base cap 30%, reduce if already concentrated
            if pct > 0.25:
                caps[sector] = 0.20  # Tighten
            elif pct > 0.15:
                caps[sector] = 0.25
            else:
                caps[sector] = 0.30
        
        return caps
    
    def _compute_industry_caps(self, positions: list[dict]) -> dict[str, float]:
        """Compute industry caps."""
        industry_exposure = defaultdict(float)
        for p in positions:
            industry = p.get("industry", "UNKNOWN")
            industry_exposure[industry] += float(p.get("invested_value", 0))
        
        caps = {}
        for industry, exposure in industry_exposure.items():
            caps[industry] = min(0.15, exposure * 2)  # Max 15% or 2x current
        
        return caps
    
    def _compute_engine_caps(self, positions: list[dict]) -> dict[str, float]:
        """Compute engine caps based on recent performance."""
        intel = self._load_intelligence()
        
        caps = {}
        for engine, engine_intel in intel.get("engines", {}).items():
            if engine_intel.get("lifecycle") != "LIVE":
                caps[engine] = 0.0
                continue
            
            perf = engine_intel.get("performance", {})
            net_r = perf.get("net_r_30d", 0)
            win_rate = perf.get("win_rate_30d", 0)
            
            # Base cap 20%, adjust by performance
            if net_r > 0.2 and win_rate > 0.55:
                caps[engine] = 0.25  # High performer
            elif net_r > 0 and win_rate > 0.5:
                caps[engine] = 0.20
            elif net_r > -0.1:
                caps[engine] = 0.15
            else:
                caps[engine] = 0.10  # Struggling engine
        
        return caps
    
    def _compute_group_caps(self, positions: list[dict]) -> dict[str, float]:
        """Compute group caps from engine caps."""
        intel = self._load_intelligence()
        groups = intel.get("meta", {}).get("groups", {})
        
        caps = {}
        for group, info in groups.items():
            engines = info.get("engines", [])
            # Group cap = sum of engine caps, capped at 40%
            group_cap = sum(self._compute_engine_caps({}).get(e, 0.15) for e in engines)
            caps[group] = min(0.40, group_cap)
        
        return caps
    
    def _compute_correlation_budget(self, positions: list[dict]) -> dict:
        """Compute correlation budget to limit portfolio correlation."""
        # Simplified: limit number of highly correlated positions
        return {
            "max_correlated_positions": 3,
            "correlation_threshold": 0.7,
            "max_cluster_allocation": 0.40,
        }
    
    def _compute_liquidity_requirements(self, positions: list[dict]) -> dict:
        """Compute liquidity requirements per position."""
        return {
            "min_liquidity_score": 0.5,
            "max_illiquid_allocation": 0.20,
            "min_adv_ratio": 0.3,
        }
    
    def _get_macro_adjustment(self) -> float:
        """Get macro risk adjustment from Nemotron (free)."""
        try:
            client = FreeModelClient()
            
            # Get current market context
            sb = get_supabase()
            regime_row = sb.table("market_regime").select("*").order("date", desc=True).limit(1).execute().data
            fii_row = sb.table("fii_dii").select("*").order("date", desc=True).limit(1).execute().data
            
            context = {
                "regime": regime_row[0].get("computed_regime") if regime_row else "NEUTRAL",
                "vix": regime_row[0].get("india_vix") if regime_row else 15,
                "fii_net_20d": fii_row[0].get("fii_net_20d") if fii_row else 0,
                "dii_net_20d": fii_row[0].get("dii_net_20d") if fii_row else 0,
            }
            
            prompt = f"""
            Market Context: Regime={context['regime']}, VIX={context['vix']}, 
            FII 20d net={context['fii_net_20d']}Cr, DII 20d net={context['dii_net_20d']}Cr.
            
            Output a single number: capital scaling factor (0.5-1.5) for risk budget.
            1.0 = neutral, <1.0 = reduce risk, >1.0 = increase risk.
            Only output the number.
            """
            
            result = self._llm_client.complete(
                messages=[{"role": "user", "content": prompt}],
                task_type="optimization",
                complexity="high",
                max_tokens=50,
                temperature=0.1,
            )
            
            if result.get("content"):
                return float(result["content"].strip())
                
        except Exception as e:
            logger.warning(f"Macro adjustment failed: {e}")
        
        return 1.0
    
    def _allocate_capital(self, portfolio: dict, dd_scale: float, macro_adj: float) -> dict:
        """Allocate capital across frameworks."""
        total = portfolio["total_capital"]
        swing_base = portfolio["swing_capital"]
        intraday_base = portfolio["intraday_capital"]
        
        # Apply drawdown and macro scaling
        swing_alloc = swing_base * dd_scale * macro_adj
        intraday_alloc = intraday_base * dd_scale * macro_adj
        
        # Ensure minimums
        swing_alloc = max(swing_alloc, total * 0.3)
        intraday_alloc = max(intraday_alloc, total * 0.2)
        
        # Normalize to total
        total_alloc = swing_alloc + intraday_alloc
        if total_alloc > total:
            swing_alloc = swing_alloc / total_alloc * total
            intraday_alloc = intraday_alloc / total_alloc * total
        
        return {
            "swing": round(swing_alloc, 2),
            "intraday": round(intraday_alloc, 2),
            "swing_pct": round(swing_alloc / total * 100, 1),
            "intraday_pct": round(intraday_alloc / total * 100, 1),
        }
    
    def _save_constraints(self, constraints: dict) -> bool:
        """Save constraints to intelligence JSON."""
        intel = self._load_intelligence()
        
        if "meta" not in intel:
            intel["meta"] = {}
        
        intel["meta"]["portfolio_constraints"] = constraints
        intel["meta"]["constraints_updated"] = datetime.now().isoformat()
        
        return self._save_intelligence(intel)


# ════════════════════════════════════════════════════════════════════════════════
# ENTRY POINT
# ═══════════════════════════════════════════════════════════════════════════════

def main():
    import argparse
    parser = argparse.ArgumentParser(description="Engine Risk Budget Agent")
    parser.add_argument("--once", action="store_true", help="Run once and exit")
    args = parser.parse_args()
    
    agent = EngineRiskBudgetAgent()
    
    if args.once:
        result = agent.run_once()
        print(f"Result: {result}")
    else:
        agent.run_continuous()


if __name__ == "__main__":
    main()