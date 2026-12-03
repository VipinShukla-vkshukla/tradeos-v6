"""
TradeOS v7 — Engine Coordinator Agent
======================================
Orchestrates the engine intelligence system: receives proposals from Optimizer,
alerts from Drift Sentinel, ideas from Research Agent; cross-validates gates;
makes final APPLY/REJECT/DEFER decisions; writes ENGINE_INTELLIGENCE_v2;
sends Telegram alerts; logs to brain_proposals with rollback_value.

AUTO-APPLY: No human in loop. Coordinator applies if ALL gates pass.
"""

from __future__ import annotations

import sys
import json
import logging
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any
from dataclasses import dataclass, asdict

sys.path.insert(0, str(Path(__file__).parent.parent.parent))

from loguru import logger
from config import get_supabase, cfg, today_ist, IST, cfg_bool
from swing.signals.engine_registry import (
    load_intelligence, save_intelligence, get_engine_intelligence,
    ENGINE_GROUPS, ENGINE_TO_GROUP,
)
from swing.brain.engine_optimizer import (
    run_weekly_optimization, EngineProposal, BacktestResult,
)

# ═══════════════════════════════════════════════════════════════════════════════
# DATA STRUCTURES
# ═══════════════════════════════════════════════════════════════════════════════

@dataclass
class CoordinatorDecision:
    engine: str
    action: str  # APPLY | REJECT | DEFER | QUARANTINE | ROLLBACK
    reason: str
    proposal: EngineProposal | None = None
    rollback_value: dict | None = None
    applied_at: str | None = None
    alerts_sent: bool = False


# ═══════════════════════════════════════════════════════════════════════════════
# TELEGRAM ALERTS
# ═══════════════════════════════════════════════════════════════════════════════

def send_telegram_alert(message: str, urgency: str = "INFO") -> bool:
    """Send alert via Telegram bot."""
    try:
        import os
        import urllib.request
        
        token = os.getenv("TELEGRAM_BOT_TOKEN", "")
        chat_id = os.getenv("TELEGRAM_CHAT_ID", "")
        if not token or not chat_id:
            return False
        
        url = f"https://api.telegram.org/bot{token}/sendMessage"
        data = {
            "chat_id": chat_id,
            "text": message,
            "parse_mode": "HTML",
        }
        
        req = urllib.request.Request(url, data=json.dumps(data).encode(), 
                                    headers={"Content-Type": "application/json"})
        urllib.request.urlopen(req, timeout=10)
        return True
    except Exception as e:
        logger.warning(f"Telegram alert failed: {e}")
        return False


def format_optimization_alert(decisions: list, summary: dict) -> str:
    """Format optimization results for Telegram."""
    lines = [
        f"🧠 <b>ENGINE OPTIMIZATION COMPLETE</b> — {date.today()}",
        f"📊 <b>Summary:</b> {summary['gates_passed']}/{summary['optimized']} engines passed gates",
        f"📈 <b>Total Net R Improvement:</b> {summary['total_net_r_improvement']:+.4f}",
        f"🎯 <b>Avg Confidence:</b> {summary['avg_confidence']:.0%}",
        "",
    ]
    
    for d in decisions:
        engine = d.engine
        action_emoji = {
            "APPLY": "✅", "REJECT": "❌", "DEFER": "⏸️", 
            "QUARANTINE": "🚨", "ROLLBACK": "🔄"
        }.get(d.action, "❓")
        
        lines.append(f"{action_emoji} <b>{engine}</b> — {d.action}: {d.reason}")
        
        if d.proposal:
            p = d.proposal
            lines.append(f"   Net R: {p.backtest_results[0].net_r_val:+.4f} (val) → {p.backtest_results[0].net_r_holdout:+.4f} (holdout)")
            lines.append(f"   Max DD: {p.backtest_results[0].max_dd_val:.2f} | Confidence: {p.confidence:.0%}")
            
            # Show param changes
            changes = []
            for param, new_val in p.new_params.items():
                old_val = p.old_params.get(param)
                if old_val != new_val:
                    changes.append(f"{param}: {old_val}→{new_val}")
            if changes:
                lines.append(f"   Changes: {', '.join(changes[:5])}{'...' if len(changes) > 5 else ''}")
        
        lines.append("")
    
    return "\n".join(lines)


def format_drift_alert(engine: str, action: str, details: dict) -> str:
    """Format drift alert for Telegram."""
    emoji = {"QUARANTINE": "🚨", "WARNING": "⚠️", "RETIRE": "🛑"}.get(action, "❓")
    
    lines = [
        f"{emoji} <b>DRIFT ALERT: {engine}</b> — {action}",
        f"📅 {datetime.now(IST).strftime('%Y-%m-%d %H:%M IST')}",
        "",
    ]
    
    for key, val in details.items():
        lines.append(f"   {key}: {val}")
    
    return "\n".join(lines)


# ═══════════════════════════════════════════════════════════════════════════════
# BRAIN PROPOSALS LOGGING
# ═══════════════════════════════════════════════════════════════════════════════

def log_brain_proposal(
    engine: str,
    proposal_type: str,
    target_key: str,
    old_value: dict,
    new_value: dict,
    rationale: str,
    backtest_result: dict,
    gate_results: dict,
    confidence: float,
    status: str,  # PENDING, APPLIED, REJECTED, DEFERRED
    high_impact: bool = False,
) -> int | None:
    """Log proposal to brain_proposals table with rollback_value."""
    try:
        sb = get_supabase()
        row = {
            "analysis_run_id": f"engine_opt_{date.today()}",
            "proposal_type": proposal_type,
            "target_key": target_key,
            "current_value": json.dumps(old_value),
            "proposed_value": json.dumps(new_value),
            "rationale": rationale[:1000],
            "evidence": json.dumps(backtest_result),
            "backtest_result": json.dumps(backtest_result),
            "confidence": confidence,
            "status": status,
            "source": "engine_optimizer",
            "priority": 1 if high_impact else 5,
            "high_impact": high_impact,
            "rollback_value": json.dumps(old_value),  # Full rollback snapshot
        }
        
        result = sb.table("brain_proposals").insert(row).execute()
        if result.data:
            return result.data[0]["id"]
    except Exception as e:
        logger.error(f"brain_proposals log failed: {e}")
    return None


# ═══════════════════════════════════════════════════════════════════════════════
# AI_CONTEXT WRITES
# ═══════════════════════════════════════════════════════════════════════════════

def write_engine_intelligence_context(intelligence: dict, decisions: list) -> bool:
    """Write ENGINE_INTELLIGENCE summary to ai_context for alerts/dashboard."""
    try:
        sb = get_supabase()
        
        # Build summary for ai_context
        engine_summaries = {}
        for engine, intel in intelligence.get("engines", {}).items():
            engine_summaries[engine] = {
                "lifecycle": intel.get("lifecycle"),
                "regime_weights": intel.get("regime_weights"),
                "net_r_30d": intel.get("performance", {}).get("net_r_30d"),
                "win_rate_30d": intel.get("performance", {}).get("win_rate_30d"),
                "max_dd_30d": intel.get("performance", {}).get("max_dd_30d"),
                "trades_30d": intel.get("performance", {}).get("trades_30d"),
                "last_updated": intel.get("performance", {}).get("last_updated"),
            }
        
        context = {
            "version": intelligence.get("meta", {}).get("version", 2),
            "last_optimized": intelligence.get("meta", {}).get("last_optimized"),
            "engines": engine_summaries,
            "recent_decisions": [
                {
                    "engine": d.engine,
                    "action": d.action,
                    "reason": d.reason,
                    "applied_at": d.applied_at,
                    "net_r_improvement": d.proposal.net_r_improvement if d.proposal else 0,
                    "confidence": d.proposal.confidence if d.proposal else 0,
                }
                for d in decisions
            ],
        }
        
        today = str(date.today())
        sb.table("ai_context").upsert({
            "date": today,
            "symbol": "__ENGINE_INTELLIGENCE__",
            "conviction_reason": json.dumps(context),
            "ai_note": f"Engine optimization cycle: {len(decisions)} decisions",
            "updated_at": datetime.now(IST).isoformat(),
        }).execute()
        return True
    except Exception as e:
        logger.error(f"ai_context write failed: {e}")
        return False


# ═══════════════════════════════════════════════════════════════════════════════
# MAIN COORDINATOR LOGIC
# ═══════════════════════════════════════════════════════════════════════════════

def evaluate_proposal(proposal: EngineProposal, intelligence: dict) -> CoordinatorDecision:
    """
    Evaluate a single engine proposal and make decision.
    """
    engine = proposal.engine
    gate_results = proposal.gate_details
    
    # Decision logic
    if proposal.gates_passed:
        # All gates passed — APPLY
        return CoordinatorDecision(
            engine=engine,
            action="APPLY",
            reason=f"All gates passed. Net R improvement: {proposal.net_r_improvement:+.4f}, "
                   f"Confidence: {proposal.confidence:.0%}, "
                   f"Val: {proposal.backtest_results[0].net_r_val:+.4f}, "
                   f"Holdout: {proposal.backtest_results[0].net_r_holdout:+.4f}",
            proposal=proposal,
            rollback_value=proposal.old_params,  # Store old params for rollback
        )
    else:
        # Gates failed — REJECT with specific failures
        failures = gate_results.get("failures", [])
        return CoordinatorDecision(
            engine=engine,
            action="REJECT",
            reason=f"Gates failed: {', '.join(failures)}. "
                   f"Net R val: {proposal.backtest_results[0].net_r_val:+.4f}, "
                   f"Holdout: {proposal.backtest_results[0].net_r_holdout:+.4f}",
            proposal=proposal,
        )


def apply_decision(decision: CoordinatorDecision, intelligence: dict) -> bool:
    """Apply a CoordinatorDecision to the intelligence JSON."""
    if decision.action != "APPLY" or not decision.proposal:
        return False
    
    engine = decision.engine
    new_params = decision.proposal.new_params
    
    # Update engine_intelligence
    if "engines" not in intelligence:
        intelligence["engines"] = {}
    if engine not in intelligence["engines"]:
        intelligence["engines"][engine] = {}
    
    # Update entry_params with new values
    if "entry_params" not in intelligence["engines"][engine]:
        intelligence["engines"][engine]["entry_params"] = {}
    
    for param, value in new_params.items():
        if param in intelligence["engines"][engine]["entry_params"]:
            intelligence["engines"][engine]["entry_params"][param]["value"] = value
        else:
            # New param not previously tracked
            intelligence["engines"][engine]["entry_params"][param] = {
                "value": value,
                "bounds": [0, 0],  # Unknown bounds
                "step": 0,
                "type": "float",
                "description": "Auto-discovered",
            }
    
    # Update performance timestamp
    intelligence["engines"][engine]["performance"]["last_updated"] = str(date.today())
    
    # Update meta
    intelligence["meta"]["last_optimized"] = str(date.today())
    
    return True


def run_coordinator_cycle() -> dict:
    """
    Main coordinator cycle:
    1. Run weekly optimization (gets all proposals)
    2. Evaluate each proposal
    3. Apply APPROVED proposals
    4. Save updated intelligence
    5. Log to brain_proposals
    6. Write ai_context
    7. Send Telegram alert
    """
    # KILL SWITCH — master control for entire Engine Intelligence System
    if not cfg_bool("engine_intelligence_enabled", True):
        logger.info("Engine Intelligence System DISABLED via config (engine_intelligence_enabled=false)")
        return {"status": "disabled", "reason": "engine_intelligence_enabled=false"}
    
    logger.info("=" * 60)
    logger.info("ENGINE COORDINATOR CYCLE STARTED")
    logger.info("=" * 60)
    
    # Load current intelligence
    intelligence = load_intelligence()
    
    # Run optimization
    opt_result = run_weekly_optimization()
    proposals = opt_result["proposals"]
    summary = opt_result["summary"]
    
    # Evaluate each proposal
    decisions = []
    applied_count = 0
    rejected_count = 0
    deferred_count = 0
    
    for engine, proposal in proposals.items():
        if isinstance(proposal, EngineProposal):
            decision = evaluate_proposal(proposal, intelligence)
            decisions.append(decision)
            
            if decision.action == "APPLY":
                if apply_decision(decision, intelligence):
                    applied_count += 1
                    decision.applied_at = datetime.now(IST).isoformat()
                    
                    # Log to brain_proposals
                    log_brain_proposal(
                        engine=engine,
                        proposal_type="ENGINE_PARAMETERS",
                        target_key=f"engine_intelligence_v2.engines.{engine}.entry_params",
                        old_value=decision.proposal.old_params,
                        new_value=decision.proposal.new_params,
                        rationale=decision.reason,
                        backtest_result=decision.proposal.gate_details,
                        gate_results=decision.proposal.gate_details,
                        confidence=decision.proposal.confidence,
                        status="APPLIED",
                        high_impact=decision.proposal.net_r_improvement > 0.2,
                    )
                else:
                    logger.error(f"Failed to apply decision for {engine}")
            
            elif decision.action == "REJECT":
                rejected_count += 1
                log_brain_proposal(
                    engine=engine,
                    proposal_type="ENGINE_PARAMETERS",
                    target_key=f"engine_intelligence_v2.engines.{engine}.entry_params",
                    old_value=decision.proposal.old_params,
                    new_value=decision.proposal.new_params,
                    rationale=decision.reason,
                    backtest_result=decision.proposal.gate_details,
                    gate_results=decision.proposal.gate_details,
                    confidence=decision.proposal.confidence,
                    status="REJECTED",
                )
            
            else:
                deferred_count += 1
    
    # Save updated intelligence
    if applied_count > 0:
        if save_intelligence(intelligence):
            logger.success(f"Saved updated ENGINE_INTELLIGENCE_v2 with {applied_count} changes")
        else:
            logger.error("Failed to save intelligence")
    
    # Write ai_context
    write_engine_intelligence_context(intelligence, decisions)
    
    # Send Telegram alert
    alert_lines = [
        f"🧠 <b>ENGINE COORDINATOR CYCLE COMPLETE</b> — {date.today()}",
        f"✅ Applied: {applied_count} | ❌ Rejected: {rejected_count} | ⏸️ Deferred: {deferred_count}",
        f"📈 Total Net R Improvement: {summary['total_net_r_improvement']:+.4f}",
        "",
    ]
    
    for d in decisions:
        if d.action == "APPLY" and d.proposal:
            p = d.proposal
            changes = []
            for param, new_val in p.new_params.items():
                old_val = p.old_params.get(param)
                if old_val != new_val:
                    changes.append(f"{param}: {old_val}→{new_val}")
            
            alert_lines.append(
                f"✅ <b>{d.engine}</b>: Net R {p.net_r_improvement:+.4f} "
                f"(val: {p.backtest_results[0].net_r_val:+.4f}, "
                f"holdout: {p.backtest_results[0].net_r_holdout:+.4f}) "
                f"| Conf: {p.confidence:.0%}"
            )
            if changes:
                alert_lines.append(f"   Changes: {', '.join(changes[:3])}")
    
    send_telegram_alert("\n".join(alert_lines))
    
    logger.info(f"Coordinator cycle complete: {applied_count} applied, {rejected_count} rejected")
    
    return {
        "decisions": [asdict(d) for d in decisions],
        "summary": summary,
        "applied": applied_count,
        "rejected": rejected_count,
        "deferred": deferred_count,
    }


# ═══════════════════════════════════════════════════════════════════════════════
# DRIFT RESPONSE (called by Drift Sentinel)
# ═══════════════════════════════════════════════════════════════════════════════

def handle_drift_alert(engine: str, action: str, details: dict) -> CoordinatorDecision:
    """
    Handle drift alert from Drift Sentinel.
    QUARANTINE: Set lifecycle=QUARANTINED, weight=0
    RETIRE: Set lifecycle=RETIRED
    """
    intelligence = load_intelligence()
    
    if engine not in intelligence.get("engines", {}):
        return CoordinatorDecision(engine=engine, action="IGNORE", reason="Engine not found")
    
    old_lifecycle = intelligence["engines"][engine].get("lifecycle", "ACTIVE")
    
    if action == "QUARANTINE":
        intelligence["engines"][engine]["lifecycle"] = "QUARANTINED"
        intelligence["engines"][engine]["regime_weights"] = {k: 0.0 for k in intelligence["engines"][engine].get("regime_weights", {})}
        reason = f"Drift quarantine: {details}"
        new_lifecycle = "QUARANTINED"
    elif action == "RETIRE":
        intelligence["engines"][engine]["lifecycle"] = "RETIRED"
        reason = f"Drift retirement: {details}"
        new_lifecycle = "RETIRED"
    else:
        return CoordinatorDecision(engine=engine, action="IGNORE", reason=f"Unknown action: {action}")
    
    intelligence["meta"]["last_optimized"] = str(date.today())
    
    if save_intelligence(intelligence):
        # Log to brain_proposals
        log_brain_proposal(
            engine=engine,
            proposal_type="ENGINE_LIFECYCLE",
            target_key=f"engine_intelligence_v2.engines.{engine}.lifecycle",
            old_value={"lifecycle": old_lifecycle},
            new_value={"lifecycle": new_lifecycle},
            rationale=reason,
            backtest_result=details,
            gate_results={"drift_action": action},
            confidence=0.9,
            status="APPLIED",
            high_impact=True,
        )
        
        # Alert
        send_telegram_alert(format_drift_alert(engine, action, details))
        
        return CoordinatorDecision(engine=engine, action=action, reason=reason)
    
    return CoordinatorDecision(engine=engine, action="FAILED", reason="Save failed")


# ═══════════════════════════════════════════════════════════════════════════════
# MAIN ENTRY POINT
# ═══════════════════════════════════════════════════════════════════════════════

def main() -> dict:
    """Main entry point for coordinator."""
    return run_coordinator_cycle()


if __name__ == "__main__":
    result = main()
    print(json.dumps(result, default=str, indent=2))