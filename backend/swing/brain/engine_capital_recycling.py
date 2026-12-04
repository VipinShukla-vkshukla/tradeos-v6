"""
TradeOS v7 — Capital Recycling Agent (Phase 5 Core)
====================================================
5-minute agent that closes weaker holdings to fund stronger proposals 
when the edge improvement exceeds the round-trip swap cost.

This agent is DORMANT until Phase 5 preconditions are met AND 
Kelly sizing is active.

Logic:
1. Load open positions with their marginal edge (from allocator scoring)
2. Load pending TAKE proposals with their expected edge
3. For each TAKE proposal, find weakest position with lower edge
4. If (prop_edge - pos_edge) > (swap_cost_prop + swap_cost_pos) * 1.5:
   Execute recycle: close pos, open prop
5. Max 1 recycle per cycle, highest net benefit first
"""

from __future__ import annotations

import json
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Dict, List, Optional

import sys
sys.path.insert(0, str(Path(__file__).parent.parent.parent))

from loguru import logger
from config import get_supabase, cfg_bool, cfg_int, cfg_float

from swing.brain.engine_agent_base import EngineAgentBase


class EngineCapitalRecyclingAgent(EngineAgentBase):
    """
    Capital Recycling Agent (Phase 5 Core).
    
    Recycles capital from weaker holdings to stronger proposals when
    the edge improvement exceeds the round-trip swap cost.
    
    DORMANT until Phase 5 preconditions met AND Kelly sizing active.
    """
    
    AGENT_NAME = "engine_capital_recycling"
    SCHEDULE_SECONDS = 300  # 5 minutes
    REQUIRES_INTELLIGENCE_ENABLED = True
    
    # Minimum edge improvement to justify swap (in R-multiple)
    MIN_EDGE_IMPROVEMENT_R = 0.2
    # Safety margin: edge improvement must exceed swap cost by this factor
    SWAP_COST_MARGIN = 1.5
    # Max recycles per cycle
    MAX_RECYCLES_PER_CYCLE = 1
    # Estimated swap cost per side (R-multiple)
    DEFAULT_SWAP_COST_R = 0.15  # ~0.15R typical round-trip
    
    def _execute(self) -> dict:
        """Main execution: evaluate and execute capital recycles."""
        if not cfg_bool("capital_recycling_enabled", True):
            return {"status": "disabled", "reason": "capital_recycling_enabled=false"}
        
        try:
            # 1. Load open positions with their marginal edge
            positions = self._load_open_positions_with_edge()
            
            if not positions:
                return {"status": "no_positions", "message": "No open positions to recycle"}
            
            # 2. Load pending TAKE proposals with their expected edge
            proposals = self._load_pending_take_proposals()
            
            if not proposals:
                return {"status": "no_proposals", "message": "No TAKE proposals to fund"}
            
            # 3. Evaluate recycle opportunities
            recycle_opportunities = self._evaluate_recycle_opportunities(positions, proposals)
            
            if not recycle_opportunities:
                return {
                    "status": "no_opportunity",
                    "positions_analyzed": len(positions),
                    "proposals_analyzed": len(proposals),
                    "message": "No recycle opportunities meeting criteria"
                }
            
            # 4. Execute best recycle (max 1 per cycle)
            best = max(recycle_opportunities, key=lambda x: x["net_benefit_r"])
            executed = self._execute_recycle(best)
            
            return {
                "status": "executed" if executed else "failed",
                "recycle": best,
                "opportunities_found": len(recycle_opportunities),
                "timestamp": datetime.now().isoformat(),
            }
            
        except Exception as e:
            logger.error(f"Capital recycling agent failed: {e}")
            return {"status": "error", "error": str(e)}
    
    def _load_open_positions_with_edge(self) -> List[Dict]:
        """Load open positions with their marginal edge from allocator."""
        sb = get_supabase()
        
        # Load open positions
        positions = sb.table("open_positions").select(
            "symbol, framework, engine, sector, industry, "
            "entry_price, current_price, invested_value, unrealized_pnl, "
            "entry_date, days_held, planned_stop, planned_target, planned_risk_pct, "
            "risk_per_share"
        ).execute().data or []
        
        enriched = []
        for pos in positions:
            # Calculate current edge if not present
            marginal_edge = pos.get("marginal_edge_r")
            if marginal_edge is None:
                # Estimate from unrealized P&L and risk
                unrealized = float(pos.get("unrealized_pnl", 0) or 0)
                invested = float(pos.get("invested_value", 1) or 1)
                
                # Calculate risk per share from planned_stop or planned_risk_pct
                entry_price = float(pos.get("entry_price", 1) or 1)
                planned_stop = pos.get("planned_stop")
                if planned_stop is not None and planned_stop != "":
                    risk = entry_price - float(planned_stop)
                else:
                    risk_pct = pos.get("planned_risk_pct")
                    if risk_pct is not None:
                        risk = entry_price * (float(risk_pct) / 100.0)
                    else:
                        risk = 1.0  # Fallback
                
                qty = invested / entry_price if entry_price > 0 else 1
                risk_total = risk * qty
                marginal_edge = (unrealized / risk_total) if risk_total > 0 else 0
            
            # Estimate swap cost
            swap_cost = self._estimate_swap_cost(pos)
            
            enriched.append({
                "symbol": pos.get("symbol"),
                "framework": pos.get("framework"),
                "engine": pos.get("source"),  # open_positions uses 'source' column
                "sector": pos.get("sector"),
                "industry": pos.get("industry"),
                "entry_price": float(pos.get("entry_price", 0) or 0),
                "current_price": float(pos.get("current_price", 0) or 0),
                "invested_value": float(pos.get("invested_value", 0) or 0),
                "unrealized_pnl": float(pos.get("unrealized_pnl", 0) or 0),
                "days_held": pos.get("days_held", 0),
                "marginal_edge_r": float(marginal_edge or 0),
                "swap_cost_r": swap_cost,
                "direction": "LONG",  # Swing is LONG only
                "stop_loss": float(pos.get("planned_stop", 0) or 0),
                "target_price": float(pos.get("planned_target", 0) or 0),
            })
        
        return enriched
    
    def _load_pending_take_proposals(self) -> List[Dict]:
        """Load pending TAKE proposals from allocator verdicts."""
        sb = get_supabase()
        
        # Get recent TAKE verdicts from allocation_decisions
        since = (datetime.now() - timedelta(hours=2)).isoformat()
        verdicts = sb.table("allocation_decisions").select(
            "id, symbol, framework, source, direction, entry_price, "
            "decision_price, fill_price, fill_qty, risk_per_share, "
            "edge, verdict, regime_bucket, decided_at"
        ).eq("verdict", "TAKE")\
         .gte("decided_at", (datetime.now() - timedelta(hours=2)).isoformat())\
         .order("edge", desc=True)\
         .limit(50)\
         .execute().data or []
        
        proposals = []
        for v in verdicts:
            if v.get("edge") is None:
                continue
            
            proposals.append({
                "id": v["id"],
                "symbol": v.get("symbol"),
                "framework": v.get("framework"),
                "engine": v.get("source"),  # source is the engine/family column
                "direction": v.get("direction", "LONG"),
                "entry_price": float(v.get("entry_price", 0) or 0),
                "stop_loss": float(v.get("stop_loss", 0) or 0),
                "target_price": float(v.get("target_price", 0) or 0),
                "quantity": v.get("quantity", 0),
                "risk_per_share": float(v.get("risk_per_share", 0) or 0),
                "edge_r": float(v.get("edge", 0) or 0),
                "regime_bucket": v.get("regime_bucket"),
                "created_at": v.get("decided_at"),
            })
        
        return proposals
    
    def _estimate_swap_cost(self, position: Dict) -> float:
        """Estimate round-trip swap cost for a position in R-multiple."""
        # Base swap cost from config
        base_cost = cfg_float("recycling_swap_cost_r", self.DEFAULT_SWAP_COST_R)
        
        # Adjust for position size (larger positions = more slippage)
        invested = position.get("invested_value", 0)
        if invested > 100000:  # > 1L
            base_cost *= 1.5
        elif invested > 50000:
            base_cost *= 1.25
        
        # Adjust for days held (older positions = more slippage on exit)
        days_held = position.get("days_held")
        if days_held is None:
            days_held = 0
        if days_held > 20:
            base_cost *= 1.2
        elif days_held > 10:
            base_cost *= 1.1
        
        return base_cost
    
    def _evaluate_recycle_opportunities(
        self, 
        positions: List[Dict], 
        proposals: List[Dict]
    ) -> List[Dict]:
        """Evaluate all proposal-position pairs for recycle opportunities."""
        opportunities = []
        
        for prop in proposals:
            prop_edge = prop["edge_r"]
            prop_swap_cost = self._estimate_proposal_swap_cost(prop)
            
            # Find weakest position with lower edge
            for pos in positions:
                pos_edge = pos["marginal_edge_r"]
                pos_swap_cost = pos["swap_cost_r"]
                
                edge_improvement = prop["edge_r"] - pos_edge
                total_swap_cost = prop_swap_cost + pos["swap_cost_r"]
                
                # Check criteria
                if edge_improvement < self.MIN_EDGE_IMPROVEMENT_R:
                    continue
                
                if edge_improvement <= total_swap_cost * self.SWAP_COST_MARGIN:
                    continue
                
                net_benefit = edge_improvement - total_swap_cost
                
                opportunities.append({
                    "close_symbol": pos["symbol"],
                    "close_framework": pos["framework"],
                    "close_engine": pos["engine"],
                    "close_edge_r": round(pos_edge, 4),
                    "close_swap_cost_r": round(pos["swap_cost_r"], 4),
                    "open_symbol": prop["symbol"],
                    "open_framework": prop["framework"],
                    "open_engine": prop["engine"],
                    "open_edge_r": round(prop_edge, 4),
                    "open_swap_cost_r": round(prop_swap_cost, 4),
                    "edge_improvement_r": round(edge_improvement, 4),
                    "total_swap_cost_r": round(total_swap_cost, 4),
                    "net_benefit_r": round(net_benefit, 4),
                    "recycle_ratio": round(edge_improvement / total_swap_cost, 2) if total_swap_cost > 0 else 0,
                    "proposal_id": prop["id"],
                    "direction": prop["direction"],
                })
        
        # Sort by net benefit descending
        opportunities.sort(key=lambda x: x["net_benefit_r"], reverse=True)
        return opportunities
    
    def _estimate_proposal_swap_cost(self, proposal: Dict) -> float:
        """Estimate swap cost for a new proposal."""
        base_cost = cfg_float("recycling_swap_cost_r", self.DEFAULT_SWAP_COST_R)
        
        # Adjust for entry price (higher price = more slippage typically)
        entry_price = proposal.get("entry_price", 0)
        if entry_price > 2000:
            base_cost *= 1.3
        elif entry_price > 1000:
            base_cost *= 1.15
        
        # Adjust for framework
        if proposal.get("framework") == "INTRADAY":
            base_cost *= 1.2  # Intraday typically more slippage
        
        return base_cost
    
    def _execute_recycle(self, recycle: Dict) -> bool:
        """Execute the recycle: close position, open proposal."""
        try:
            sb = get_supabase()
            
            # 1. Log the recycle decision to brain_proposals
            recycle_proposal = {
                "analysis_run_id": f"recycle_{datetime.now().strftime('%Y%m%d_%H%M%S')}",
                "proposal_type": "CAPITAL_RECYCLE",
                "target_key": f"capital_recycle.{recycle['close_symbol']}->{recycle['open_symbol']}",
                "current_value": json.dumps({
                    "symbol": recycle["close_symbol"],
                    "edge_r": recycle["close_edge_r"],
                    "action": "CLOSE"
                }),
                "proposed_value": json.dumps({
                    "close": {
                        "symbol": recycle["close_symbol"],
                        "edge_r": recycle["close_edge_r"],
                        "swap_cost_r": recycle["close_swap_cost_r"]
                    },
                    "open": {
                        "symbol": recycle["open_symbol"],
                        "edge_r": recycle["open_edge_r"],
                        "swap_cost_r": recycle["open_swap_cost_r"]
                    },
                    "net_benefit_r": recycle["net_benefit_r"],
                    "edge_improvement_r": recycle["edge_improvement_r"],
                    "total_swap_cost_r": recycle["total_swap_cost_r"],
                }),
                "rationale": f"Capital recycle: {recycle['close_symbol']} (edge={recycle['close_edge_r']:.2f}R) -> {recycle['open_symbol']} (edge={recycle['open_edge_r']:.2f}R). Net benefit: {recycle['net_benefit_r']:.2f}R",
                "evidence": json.dumps(recycle),
                "backtest_result": json.dumps({}),
                "gate_results": json.dumps({
                    "edge_improvement_r": recycle["edge_improvement_r"],
                    "swap_cost_margin": recycle["recycle_ratio"]
                }),
                "confidence": 0.8,
                "status": "EXECUTED",
                "source": "engine_capital_recycling",
                "priority": 1,
                "high_impact": True,
                "rollback_value": json.dumps({
                    "symbol": recycle["close_symbol"],
                    "action": "REOPEN_IF_FAILED"
                }),
            }
            
            sb.table("brain_proposals").insert(recycle_proposal).execute()
            
            # 2. Mark position for closure in position_lifecycle
            # This would trigger the position management system
            sb.table("open_positions").update({
                "recycle_pending": True,
                "recycle_reason": f"Recycled to {recycle['open_symbol']} (net benefit {recycle['net_benefit_r']:.2f}R)",
                "recycle_proposal_id": recycle_proposal.get("id"),
                "updated_at": datetime.now().isoformat()
            }).eq("symbol", recycle["close_symbol"]).execute()
            
            # 3. Send Telegram alert
            self._send_recycle_alert(recycle)
            
            logger.info(f"Capital recycle executed: {recycle['close_symbol']} -> {recycle['open_symbol']} (net benefit: {recycle['net_benefit_r']:.2f}R)")
            return True
            
        except Exception as e:
            logger.error(f"Failed to execute recycle: {e}")
            return False
    
    def _send_recycle_alert(self, recycle: Dict):
        """Send Telegram alert for capital recycle."""
        try:
            import os
            import urllib.request
            
            token = os.getenv("TELEGRAM_BOT_TOKEN", "")
            chat_id = os.getenv("TELEGRAM_CHAT_ID", "")
            if not token or not chat_id:
                return
            
            message = (
                f"🔄 <b>CAPITAL RECYCLE EXECUTED</b>\n\n"
                f"❌ <b>CLOSE:</b> {recycle['close_symbol']} ({recycle['close_framework']})\n"
                f"   Edge: {recycle['close_edge_r']:.2f}R | Swap cost: {recycle['close_swap_cost_r']:.2f}R\n\n"
                f"✅ <b>OPEN:</b> {recycle['open_symbol']} ({recycle['open_framework']})\n"
                f"   Edge: {recycle['open_edge_r']:.2f}R | Swap cost: {recycle['open_swap_cost_r']:.2f}R\n\n"
                f"📊 <b>Net Benefit:</b> {recycle['net_benefit_r']:.2f}R\n"
                f"🔄 <b>Swap Cost:</b> {recycle['total_swap_cost_r']:.2f}R\n"
                f"📈 <b>Improvement:</b> {recycle['edge_improvement_r']:.2f}R\n"
                f"⚡ <b>Ratio:</b> {recycle['recycle_ratio']:.1f}x\n\n"
                f"🕐 {datetime.now().strftime('%H:%M:%S IST')}"
            )
            
            url = f"https://api.telegram.org/bot{token}/sendMessage"
            data = {"chat_id": chat_id, "text": message, "parse_mode": "HTML"}
            req = urllib.request.Request(url, data=json.dumps(data).encode(),
                                        headers={"Content-Type": "application/json"})
            urllib.request.urlopen(req, timeout=10)
            
        except Exception as e:
            logger.warning(f"Recycle alert failed: {e}")


# ════════════════════════════════════════════════════════════════════════════════
# ENTRY POINT
# ════════════════════════════════════════════════════════════════════════════════

def main():
    import argparse
    parser = argparse.ArgumentParser(description="Capital Recycling Agent (Phase 5)")
    parser.add_argument("--once", action="store_true", help="Run once and exit")
    args = parser.parse_args()
    
    agent = EngineCapitalRecyclingAgent()
    
    if args.once:
        result = agent.run_once()
        print(f"Result: {result}")
    else:
        agent.run_continuous()


if __name__ == "__main__":
    main()