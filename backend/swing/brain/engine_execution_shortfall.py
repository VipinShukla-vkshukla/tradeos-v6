"""
TradeOS v7 — Execution Shortfall Agent (Phase 5 Readiness §4.3)
==================================================================
5-minute agent that measures execution shortfall (decision price vs fill price)
and applies haircuts to priors for honest counterfactual evaluation.

The allocator's counterfactual fills are meant to be haircut by measured 
decision-price-versus-fill, and until that exists every counterfactual 
comparison flatters whichever policy defers more — which is the allocator.

This agent:
1. Loads recent fills with their decision prices from allocation_decisions
2. Computes shortfall per fill (slippage + market impact)
3. Aggregates by engine, regime, direction
4. Applies haircuts to engine priors: prior.edge *= (1 - avg_shortfall_r)
5. Stores shortfall distributions in ENGINE_INTELLIGENCE_v2
"""

from __future__ import annotations

import json
from collections import defaultdict
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Dict, List, Optional

import numpy as np

import sys
sys.path.insert(0, str(Path(__file__).parent.parent.parent))

from loguru import logger
from config import get_supabase, cfg_bool, cfg_int, cfg_float

from swing.brain.engine_agent_base import EngineAgentBase


class EngineExecutionShortfallAgent(EngineAgentBase):
    """
    Execution Shortfall Measurement Agent.
    
    Measures the gap between decision price (when allocator scored the trade)
    and actual fill price (when order executed). This shortfall must be
    subtracted from counterfactual edges for honest evaluation.
    
    Shortfall in R = (fill_price - decision_price) / decision_price / risk_pct
    
    For LONG: positive shortfall = filled worse (higher price)
    For SHORT: positive shortfall = filled worse (lower price)
    """
    
    AGENT_NAME = "engine_execution_shortfall"
    SCHEDULE_SECONDS = 300  # 5 minutes
    REQUIRES_INTELLIGENCE_ENABLED = True
    
    # Minimum fills needed for statistical significance
    MIN_FILLS_PER_BUCKET = 10
    LOOKBACK_HOURS = 24  # Look back 24 hours for fills
    
    def _execute(self) -> dict:
        """Main execution: measure shortfall, apply haircuts to priors."""
        if not cfg_bool("execution_shortfall_enabled", True):
            return {"status": "disabled", "reason": "execution_shortfall_enabled=false"}
        
        try:
            # 1. Load recent fills with decision prices
            fills = self._load_recent_fills()
            
            if len(fills) < self.MIN_FILLS_PER_BUCKET:
                return {
                    "status": "insufficient_data",
                    "fills_found": len(fills),
                    "minimum_required": self.MIN_FILLS_PER_BUCKET
                }
            
            # 2. Compute shortfall per fill
            shortfalls = self._compute_shortfalls(fills)
            
            # 3. Aggregate by engine, regime, direction
            aggregated = self._aggregate_shortfalls(shortfalls)
            
            # 4. Apply haircuts to engine priors
            priors_updated = self._apply_shortfall_haircuts(aggregated)
            
            # 5. Store shortfall distributions in intelligence
            intel_updated = self._update_intelligence(aggregated)
            
            return {
                "status": "success",
                "fills_analyzed": len(fills),
                "shortfalls_computed": len(shortfalls),
                "buckets_with_data": len(aggregated),
                "priors_updated": priors_updated,
                "intelligence_updated": intel_updated,
                "avg_shortfall_r": round(np.mean([s["shortfall_r"] for s in shortfalls]), 6) if shortfalls else 0,
                "timestamp": datetime.now().isoformat(),
            }
            
        except Exception as e:
            logger.error(f"Execution shortfall agent failed: {e}")
            return {"status": "error", "error": str(e)}
    
    def _load_recent_fills(self) -> List[Dict]:
        """Load recent fills with decision prices from allocation_decisions."""
        sb = get_supabase()
        since = (datetime.now() - timedelta(hours=self.LOOKBACK_HOURS)).isoformat()
        
        # Query fills from allocation_decisions that have fills
        # These are the ones where verdict was TAKE and order was placed
        rows = sb.table("allocation_decisions").select(
            "id, symbol, framework, source, direction, entry_price, "
            "decision_price, fill_price, fill_qty, risk_per_share, "
            "verdict, decided_at, regime_bucket, regime_at_decision"
        ).eq("verdict", "TAKE")\
         .not_.is_("fill_price", "null")\
         .gte("decided_at", since)\
         .order("decided_at", desc=True)\
         .limit(500)\
         .execute().data or []
        
        return rows
    
    def _compute_shortfalls(self, fills: List[Dict]) -> List[Dict]:
        """Compute shortfall per fill in R-multiple terms."""
        shortfalls = []
        
        for fill in fills:
            try:
                decision_px = fill.get("decision_price")
                fill_px = fill.get("fill_price")
                direction = fill.get("direction", "LONG")
                risk_per_share = fill.get("risk_per_share")
                
                if not decision_px or not fill_px or not risk_per_share or risk_per_share <= 0:
                    continue
                
                decision_px = float(decision_px)
                fill_px = float(fill_px)
                risk_per_share = float(risk_per_share)
                
                # Compute price shortfall
                if direction == "LONG":
                    # LONG: filled at higher price = worse
                    price_shortfall = fill_px - decision_px
                else:
                    # SHORT: filled at lower price = worse
                    price_shortfall = decision_px - fill_px
                
                # Convert to R-multiple shortfall
                # shortfall_r = (price_shortfall / decision_px) / risk_pct
                # risk_pct = risk_per_share / decision_px
                risk_pct = risk_per_share / decision_px
                if risk_pct <= 0:
                    continue
                    
                shortfall_r = (price_shortfall / decision_px) / risk_pct
                
                shortfalls.append({
                    "id": fill["id"],
                    "symbol": fill.get("symbol"),
                    "engine": fill.get("source"),
                    "framework": fill.get("framework"),
                    "direction": direction,
                    "regime_bucket": fill.get("regime_bucket"),
                    "decision_price": decision_px,
                    "fill_price": fill_px,
                    "price_shortfall_pct": round((price_shortfall / decision_px) * 100, 4),
                    "shortfall_r": round(shortfall_r, 6),
                    "risk_per_share": risk_per_share,
                    "fill_qty": fill.get("fill_qty"),
                    "timestamp": fill.get("decided_at"),
                })
                
            except Exception as e:
                logger.debug(f"Failed to compute shortfall for fill {fill.get('id')}: {e}")
                continue
        
        return shortfalls
    
    def _aggregate_shortfalls(self, shortfalls: List[Dict]) -> Dict[str, Dict]:
        """Aggregate shortfalls by engine, framework, regime, direction."""
        buckets = defaultdict(list)
        
        for s in shortfalls:
            # Primary key: framework/source/regime/direction
            key = f"{s['framework']}/{s['source']}/{s['regime_bucket']}/{s['direction']}"
            buckets[key].append(s)
        
        aggregated = {}
        for key, items in buckets.items():
            if len(items) < 3:  # Minimum for meaningful stats
                continue
            
            shortfalls_r = [s["shortfall_r"] for s in items]
            price_shortfalls = [s["price_shortfall_pct"] for s in items]
            
            aggregated[key] = {
                "framework": items[0]["framework"],
                "source": items[0]["source"],
                "regime_bucket": items[0]["regime_bucket"],
                "direction": items[0]["direction"],
                "count": len(items),
                "avg_shortfall_r": round(float(np.mean(shortfalls_r)), 6),
                "median_shortfall_r": round(float(np.median(shortfalls_r)), 6),
                "std_shortfall_r": round(float(np.std(shortfalls_r)), 6),
                "p95_shortfall_r": round(float(np.percentile(shortfalls_r, 95)), 6),
                "avg_price_shortfall_pct": round(float(np.mean(price_shortfalls)), 4),
                "max_shortfall_r": round(float(np.max(shortfalls_r)), 6),
                "symbols": list(set(s["symbol"] for s in items))[:20],
            }
        
        return aggregated
    
    def _apply_shortfall_haircuts(self, aggregated: Dict[str, Dict]) -> int:
        """Apply shortfall haircuts to engine priors in ENGINE_INTELLIGENCE_v2."""
        intel = self._load_intelligence()
        updated = 0
        
        for key, stats in aggregated.items():
            engine = stats["engine"]
            framework = stats["framework"]
            
            # Haircut factor = 1 - avg_shortfall_r (capped at 0.5 max haircut)
            avg_sf = stats["avg_shortfall_r"]
            haircut = min(max(avg_sf, 0), 0.5)  # Cap at 50% haircut
            haircut_factor = 1 - haircut
            
            # Apply to engine's prior edge
            if "engines" in intel and engine in intel["engines"]:
                engine_data = intel["engines"][engine]
                
                # Apply haircut to priors if they exist
                if "priors" in engine_data:
                    for prior_key, prior in engine_data["priors"].items():
                        if isinstance(prior, dict) and "edge" in prior:
                            old_edge = prior["edge"]
                            new_edge = old_edge * haircut_factor
                            prior["edge"] = round(new_edge, 6)
                            prior["shortfall_haircut"] = round(haircut, 6)
                            prior["shortfall_haircut_factor"] = round(haircut_factor, 6)
                            updated += 1
                
                # Also store shortfall stats in engine
                if "execution_shortfall" not in engine_data:
                    engine_data["execution_shortfall"] = {}
                engine_data["execution_shortfall"][key] = {
                    "avg_shortfall_r": stats["avg_shortfall_r"],
                    "median_shortfall_r": stats["median_shortfall_r"],
                    "p95_shortfall_r": stats["p95_shortfall_r"],
                    "count": stats["count"],
                    "haircut_factor": round(haircut_factor, 6),
                    "last_updated": datetime.now().isoformat(),
                }
        
        if updated > 0:
            self._save_intelligence(intel)
        
        return updated
    
    def _update_intelligence(self, aggregated: Dict[str, Dict]) -> bool:
        """Store shortfall distributions in ENGINE_INTELLIGENCE_v2.meta."""
        try:
            intel = self._load_intelligence()
            
            if "meta" not in intel:
                intel["meta"] = {}
            
            # Store aggregated shortfall stats
            intel["meta"]["execution_shortfall"] = {
                "by_bucket": {
                    k: {
                        "framework": v["framework"],
                        "engine": v["engine"],
                        "regime_bucket": v["regime_bucket"],
                        "direction": v["direction"],
                        "count": v["count"],
                        "avg_shortfall_r": v["avg_shortfall_r"],
                        "median_shortfall_r": v["median_shortfall_r"],
                        "std_shortfall_r": v["std_shortfall_r"],
                        "p95_shortfall_r": v["p95_shortfall_r"],
                        "avg_price_shortfall_pct": v["avg_price_shortfall_pct"],
                    }
                    for k, v in aggregated.items()
                },
                "overall_avg_shortfall_r": round(
                    float(np.mean([v["avg_shortfall_r"] for v in aggregated.values()])), 6
                ) if aggregated else 0,
                "total_fills_analyzed": sum(v["count"] for v in aggregated.values()),
                "last_updated": datetime.now().isoformat(),
            }
            
            return self._save_intelligence(intel)
            
        except Exception as e:
            logger.error(f"Failed to update intelligence with shortfall data: {e}")
            return False


# ════════════════════════════════════════════════════════════════════════════════
# ENTRY POINT
# ════════════════════════════════════════════════════════════════════════════════

def main():
    import argparse
    parser = argparse.ArgumentParser(description="Execution Shortfall Agent")
    parser.add_argument("--once", action="store_true", help="Run once and exit")
    args = parser.parse_args()
    
    agent = EngineExecutionShortfallAgent()
    
    if args.once:
        result = agent.run_once()
        print(f"Result: {result}")
    else:
        agent.run_continuous()


if __name__ == "__main__":
    main()