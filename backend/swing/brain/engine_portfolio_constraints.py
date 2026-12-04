"""
TradeOS v7 — Engine Portfolio Constraints Agent
================================================
Computes and enforces dynamic portfolio constraints:
- Sector/Industry concentration caps
- Engine/Group correlation limits
- Liquidity requirements
- Drawdown-responsive capital scaling
- AI macro risk adjustments

Outputs: Dynamic constraints consumed by Allocator and Position Lifecycle.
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
from config import get_supabase, cfg_bool, cfg_int, cfg_float

from swing.brain.engine_agent_base import EngineAgentBase
from ai.providers.free_model_router import route_free_only, FreeModelClient


class EnginePortfolioConstraintsAgent(EngineAgentBase):
    """
    Dynamic Portfolio Constraints Agent.
    
    Computes optimal portfolio constraints for Allocator and Position Lifecycle.
    Runs on events + every 15 minutes.
    """
    
    AGENT_NAME = "engine_portfolio_constraints"
    SCHEDULE_SECONDS = 900  # 15 minutes + event-driven
    REQUIRES_INTELLIGENCE_ENABLED = True
    
    def __init__(self, sb=None):
        super().__init__(sb)
        self._llm_client = FreeModelClient()
    
    def _execute(self) -> dict:
        """Compute and apply portfolio constraints."""
        if not cfg_bool("portfolio_constraints_enabled", True):
            return {"status": "disabled", "reason": "portfolio_constraints_enabled=false"}
        
        if not self._is_enabled():
            return {"status": "disabled", "reason": "engine_intelligence_enabled=false"}
        
        # Check for market events requiring rebalancing
        event_triggered = self._check_market_events()
        
        # Get current portfolio state
        portfolio = self._get_portfolio_state()
        open_positions = self._get_open_positions()
        
        # Compute constraints
        constraints = self._compute_constraints(portfolio, open_positions, event_triggered)
        
        # Save to intelligence JSON
        self._save_constraints(constraints)
        
        return {
            "status": "success",
            "event_triggered": event_triggered,
            "constraints": constraints,
        }
    
    def _check_market_events(self) -> bool:
        """Check for market events requiring constraint update."""
        sb = get_supabase()
        
        # VIX spike
        vix_row = sb.table("market_regime").select("india_vix").order("date", desc=True).limit(1).execute().data
        if vix_row and vix_row[0].get("india_vix", 0) > 25:
            return True
        
        # FII heavy selling
        fii_row = sb.table("fii_dii").select("fii_net_5d").order("date", desc=True).limit(1).execute().data
        if fii_row and fii_row[0].get("fii_net_5d", 0) < -5000:
            return True
        
        # Regime change
        regime_row = sb.table("market_regime").select("computed_regime").order("date", desc=True).limit(2).execute().data
        if len(regime_row) == 2 and regime_row[0]["computed_regime"] != regime_row[1]["computed_regime"]:
            return True
        
        return False
    
    def _get_portfolio_state(self) -> dict:
        """Get current portfolio capital and drawdown."""
        total_capital = cfg_float("TOTAL_CAPITAL", 300000)
        swing_capital = cfg_float("swing_capital", total_capital * 0.6)
        intraday_capital = cfg_float("intraday_capital", total_capital * 0.4)
        
        dd_row = sb = get_supabase().table("portfolio_metrics").select(
            "max_drawdown,current_drawdown"
        ).order("date", desc=True).limit(1).execute().data
        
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
        """Get open positions with risk metrics."""
        sb = get_supabase()
        data = sb.table("open_positions").select(
            "symbol,framework,engine,sector,industry,group,"
            "invested_value,current_value,unrealized_pnl,"
            "entry_date,days_held,liquidity_score"
        ).execute().data or []
        return data
    
    def _compute_constraints(self, portfolio: dict, positions: list[dict], event_triggered: bool) -> dict:
        """Compute all portfolio constraints."""
        
        # 1. Drawdown scaling
        dd_scale = self._compute_dd_scaling(portfolio["current_drawdown"])
        
        # 2. Sector caps
        sector_caps = self._compute_sector_caps(positions)
        
        # 3. Industry caps
        industry_caps = self._compute_industry_caps(positions)
        
        # 4. Engine caps
        engine_caps = self._compute_engine_caps(positions)
        
        # 5. Group caps
        group_caps = self._compute_group_caps(positions)
        
        # 6. Correlation budget
        corr_budget = self._compute_correlation_budget(positions)
        
        # 7. Liquidity requirements
        liquidity = self._compute_liquidity(positions)
        
        # 8. AI macro adjustment
        macro_adj = self._get_macro_adjustment() if event_triggered else 1.0
        
        # 9. Capital allocation
        capital_alloc = self._allocate_capital(portfolio, dd_scale, macro_adj)
        
        return {
            "sector_caps": sector_caps,
            "industry_caps": industry_caps,
            "engine_caps": engine_caps,
            "group_caps": group_caps,
            "correlation_budget": corr_budget,
            "liquidity": liquidity,
            "drawdown_scaling": dd_scale,
            "macro_adjustment": macro_adj,
            "capital_allocation": capital_alloc,
            "updated_at": datetime.now().isoformat(),
        }
    
    def _compute_dd_scaling(self, current_dd: float) -> float:
        """Capital scaling based on drawdown."""
        if current_dd <= 0.02:
            return 1.0
        elif current_dd <= 0.05:
            return 0.8
        elif current_dd <= 0.10:
            return 0.5
        else:
            return 0.25
    
    def _compute_sector_caps(self, positions: list[dict]) -> dict:
        """Dynamic sector concentration caps."""
        sector_exposure = defaultdict(float)
        for p in positions:
            sector = p.get("sector", "UNKNOWN")
            sector_exposure[sector] += float(p.get("invested_value", 0))
        
        total = sum(sector_exposure.values()) or 1
        caps = {}
        for sector, exposure in sector_exposure.items():
            pct = exposure / total
            if pct > 0.25:
                caps[sector] = 0.20  # Tighten
            elif pct > 0.15:
                caps[sector] = 0.25
            else:
                caps[sector] = 0.30
        return caps
    
    def _compute_industry_caps(self, positions: list[dict]) -> dict:
        industry_exposure = defaultdict(float)
        for p in positions:
            industry = p.get("industry", "UNKNOWN")
            industry_exposure[industry] += float(p.get("invested_value", 0))
        
        caps = {}
        for industry, exposure in industry_exposure.items():
            caps[industry] = min(0.15, exposure * 2)
        return caps
    
    def _compute_engine_caps(self, positions: list[dict]) -> dict:
        """Engine caps based on recent performance."""
        intel = self._load_intelligence()
        caps = {}
        for engine, engine_intel in intel.get("engines", {}).items():
            if engine_intel.get("lifecycle") != "LIVE":
                caps[engine] = 0.0
                continue
            perf = engine_intel.get("performance", {})
            net_r = perf.get("net_r_30d", 0)
            win_rate = perf.get("win_rate_30d", 0)
            
            if net_r > 0.2 and win_rate > 0.55:
                caps[engine] = 0.25
            elif net_r > 0 and win_rate > 0.5:
                caps[engine] = 0.20
            elif net_r > -0.1:
                caps[engine] = 0.15
            else:
                caps[engine] = 0.10
        return caps
    
    def _compute_group_caps(self, positions: list[dict]) -> dict:
        intel = self._load_intelligence()
        groups = intel.get("meta", {}).get("groups", {})
        caps = {}
        for group, info in groups.items():
            engines = info.get("engines", [])
            group_cap = sum(self._compute_engine_caps({}).get(e, 0.15) for e in engines)
            caps[group] = min(0.40, group_cap)
        return caps
    
    def _compute_correlation_budget(self, positions: list[dict]) -> dict:
        return {
            "max_correlated_positions": 3,
            "correlation_threshold": 0.7,
            "max_cluster_allocation": 0.40,
        }
    
    def _compute_liquidity(self, positions: list[dict]) -> dict:
        return {
            "min_liquidity_score": 0.5,
            "max_illiquid_allocation": 0.20,
            "min_adv_ratio": 0.3,
        }
    
    def _get_macro_adjustment(self) -> float:
        """Get macro adjustment from free LLM."""
        try:
            client = FreeModelClient()
            sb = get_supabase()
            regime_row = sb.table("market_regime").select("*").order("date", desc=True).limit(1).execute().data
            fii_row = sb.table("fii_dii").select("*").order("date", desc=True).limit(1).execute().data
            
            context = {
                "regime": regime_row[0].get("computed_regime") if regime_row else "NEUTRAL",
                "vix": regime_row[0].get("india_vix") if regime_row else 15,
                "fii_net_20d": fii_row[0].get("fii_net_20d") if fii_row else 0,
            }
            
            prompt = f"Regime={context['regime']}, VIX={context['vix']}, FII 20d={context['fii_net_20d']}Cr. Capital scaling factor (0.5-1.5)? Only output number."
            
            result = FreeModelClient().complete(
                messages=[{"role": "user", "content": prompt}],
                task_type="optimization",
                complexity="high",
                max_tokens=20,
                temperature=0.1,
            )
            if result.get("content"):
                return float(result["content"].strip())
        except Exception:
            pass
        return 1.0
    
    def _allocate_capital(self, portfolio: dict, dd_scale: float, macro_adj: float) -> dict:
        total = portfolio["total_capital"]
        swing = portfolio["swing_capital"] * dd_scale * macro_adj
        intraday = portfolio["intraday_capital"] * dd_scale * macro_adj
        
        swing = max(swing, total * 0.3)
        intraday = max(intraday, total * 0.2)
        
        total_alloc = swing + intraday
        if total_alloc > portfolio["total_capital"]:
            swing = swing / total_alloc * portfolio["total_capital"]
            intraday = intraday / total_alloc * portfolio["total_capital"]
        
        return {
            "swing": round(swing, 2),
            "intraday": round(intraday, 2),
            "swing_pct": round(swing / total * 100, 1),
            "intraday_pct": round(intraday / total * 100, 1),
        }
    
    def _save_constraints(self, constraints: dict) -> bool:
        intel = self._load_intelligence()
        if "meta" not in intel:
            intel["meta"] = {}
        intel["meta"]["portfolio_constraints"] = constraints
        intel["meta"]["constraints_updated"] = datetime.now().isoformat()
        return self._save_intelligence(intel)


def main():
    import argparse
    parser = argparse.ArgumentParser(description="Engine Portfolio Constraints Agent")
    parser.add_argument("--once", action="store_true", help="Run once and exit")
    args = parser.parse_args()
    
    agent = EnginePortfolioConstraintsAgent()
    if args.once:
        result = agent.run_once()
        print(f"Result: {result}")
    else:
        agent.run_continuous()


if __name__ == "__main__":
    main()