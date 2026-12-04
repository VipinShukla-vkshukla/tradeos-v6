"""
TradeOS v7 — Engine Coordinator Agent (v2.1)
==============================================
Orchestrates the engine intelligence system: 
- Receives proposals from Optimizer, alerts from Drift Sentinel, 
  continuous updates from Exit/Entry/Param/Regime/Risk agents
- Cross-validates 11 gates
- Makes final APPLY/REJECT/DEFER/QUARANTINE/ROLLBACK decisions
- Writes ENGINE_INTELLIGENCE_v2 atomically
- Sends Telegram alerts; logs to brain_proposals with rollback_value
- Single kill switch: engine_intelligence_enabled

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

# Import new agents
from swing.brain.engine_optimizer import (
    run_weekly_optimization, EngineProposal, BacktestResult,
)
from swing.brain.engine_exit_agent import EngineExitAgent
from swing.brain.engine_entry_agent import EngineEntryAgent
from swing.brain.engine_param_adapter import EngineParamAdapter
from swing.brain.engine_regime_embedding import EngineRegimeEmbeddingAgent
from swing.brain.engine_risk_budget import EngineRiskBudgetAgent
from swing.brain.engine_drift_sentinel import EngineDriftSentinel
from swing.brain.engine_data_quality import EngineDataQualityAgent
from swing.brain.engine_portfolio_constraints import EnginePortfolioConstraintsAgent


# ════════════════════════════════════════════════════════════════════════════════
# DATA STRUCTURES
# ════════════════════════════════════════════════════════════════════════════════

@dataclass
class CoordinatorDecision:
    engine: str
    action: str  # APPLY | REJECT | DEFER | QUARANTINE | ROLLBACK
    reason: str
    proposal: Any = None
    rollback_value: dict | None = None
    applied_at: str | None = None
    alerts_sent: bool = False


# ════════════════════════════════════════════════════════════════════════════════
# TELEGRAM ALERTS
# ════════════════════════════════════════════════════════════════════════════════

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


def format_agent_alert(agent_name: str, engine: str, action: str, details: dict) -> str:
    """Format continuous agent alert for Telegram."""
    emoji_map = {
        "exit_agent": "🚪",
        "entry_agent": "🎯", 
        "param_adapter": "⚙️",
        "regime_embedding": "🌊",
        "risk_budget": "💰",
    }
    emoji = emoji_map.get(agent_name, "🤖")
    
    lines = [
        f"{emoji} <b>{agent_name.upper()}: {engine}</b> — {action}",
        f"📅 {datetime.now(IST).strftime('%Y-%m-%d %H:%M IST')}",
    ]
    
    for key, val in details.items():
        if key not in ("arms", "posteriors"):  # Skip verbose internals
            lines.append(f"   {key}: {val}")
    
    return "\n".join(lines)


# ═════════════════════════════════════════════════════════════════════════════════
# BRAIN PROPOSALS LOGGING
# ══════════════════════════════════════════════════════════════════════════════════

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
            "source": "engine_coordinator",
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


def log_agent_update(
    agent_name: str,
    engine: str,
    action: str,
    changes: dict,
    details: dict,
    status: str = "APPLIED",
) -> int | None:
    """Log continuous agent update to brain_proposals."""
    try:
        sb = get_supabase()
        row = {
            "analysis_run_id": f"{agent_name}_{date.today()}",
            "proposal_type": f"AGENT_UPDATE_{agent_name.upper()}",
            "target_key": f"engine_intelligence_v2.engines.{engine}",
            "current_value": json.dumps({"note": "continuous_update"}),
            "proposed_value": json.dumps(changes),
            "rationale": f"{agent_name}: {action}",
            "evidence": json.dumps(details),
            "backtest_result": json.dumps(details),
            "confidence": 0.8,
            "status": status,
            "source": f"engine_{agent_name}",
            "priority": 3,
            "high_impact": False,
            "rollback_value": json.dumps({"note": "continuous_update"}),
        }
        
        result = sb.table("brain_proposals").insert(row).execute()
        if result.data:
            return result.data[0]["id"]
    except Exception as e:
        logger.error(f"agent_update log failed: {e}")
    return None


# ═════════════════════════════════════════════════════════════════════════════════
# AI_CONTEXT WRITES
# ══════════════════════════════════════════════════════════════════════════════════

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
                "exit_policy": intel.get("exit_policy"),
                "entry_params": intel.get("entry_params"),
                "sizing_rules": intel.get("sizing_rules"),
                "performance": intel.get("performance"),
                "param_posteriors": intel.get("param_posteriors"),
                "entry_bandit": intel.get("entry_bandit"),
                "regime_embedding_active": intel.get("regime_embedding_active"),
            }
        
        context = {
            "version": intelligence.get("meta", {}).get("version", 2),
            "last_optimized": intelligence.get("meta", {}).get("last_optimized"),
            "portfolio_constraints": intelligence.get("meta", {}).get("portfolio_constraints"),
            "regime_embedding_weights": intelligence.get("meta", {}).get("regime_embedding_weights"),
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
            "agent_health": intelligence.get("meta", {}).get("agent_health", {}),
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


# ═══════════════════════════════════════════════════════════════════════════════════
# MAIN COORDINATOR LOGIC
# ═════════════════════════════════════════════════════════════════════════════════════

def evaluate_proposal(proposal: EngineProposal, intelligence: dict) -> CoordinatorDecision:
    """
    Evaluate a single engine proposal and make decision.
    Runs all 11 validation gates.
    """
    engine = proposal.engine
    
    # Run 11 validation gates
    gate_results = validate_proposal_gates(proposal, intelligence)
    proposal.gate_details = gate_results["details"]  # Update with gate details
    proposal.gates_passed = gate_results["passed"]
    
    # Decision logic
    if gate_results["passed"]:
        # All gates passed — APPLY
        return CoordinatorDecision(
            engine=engine,
            action="APPLY",
            reason=f"All 11 gates passed. Net R improvement: {proposal.net_r_improvement:+.4f}, "
                   f"Confidence: {proposal.confidence:.0%}, "
                   f"Val: {proposal.backtest_results[0].net_r_val:+.4f}, "
                   f"Holdout: {proposal.backtest_results[0].net_r_holdout:+.4f}",
            proposal=proposal,
            rollback_value=proposal.old_params,
        )
    else:
        # Gates failed — REJECT with specific failures
        failures = gate_results["failures"]
        return CoordinatorDecision(
            engine=engine,
            action="REJECT",
            reason=f"Gates failed ({len(failures)}): {', '.join(failures)}. "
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
                "bounds": [0, 0],
                "step": 0,
                "type": "float",
                "description": "Auto-discovered",
            }
    
    # Update performance timestamp
    intelligence["engines"][engine]["performance"]["last_updated"] = str(date.today())
    
    # Update meta
    intelligence["meta"]["last_optimized"] = str(date.today())
    
    return True


# ═════════════════════════════════════════════════════════════════════════════════════════
# CONTINUOUS AGENT INTEGRATION
# ═════════════════════════════════════════════════════════════════════════════════════════════════

def run_continuous_agents(intelligence: dict) -> dict:
    """
    Run all continuous agents and collect their updates.
    Returns dict of agent results.
    """
    results = {}
    
    # Initialize agents - Week 1 + Week 2 agents
    agents = {
        # Week 1 agents
        "exit_agent": EngineExitAgent(),
        "entry_agent": EngineEntryAgent(),
        "param_adapter": EngineParamAdapter(),
        "regime_embedding": EngineRegimeEmbeddingAgent(),
        "risk_budget": EngineRiskBudgetAgent(),
        # Week 2 agents
        "drift_sentinel": EngineDriftSentinel(),
        "data_quality": EngineDataQualityAgent(),
        "portfolio_constraints": EnginePortfolioConstraintsAgent(),
    }
    
    agent_results = {}
    
    for name, agent in agents.items():
        if not cfg_bool(f"{agent.AGENT_NAME}_enabled", True):
            logger.debug(f"{agent.AGENT_NAME}: disabled via config")
            continue
        
        try:
            result = agent.run_once()
            agent_results[name] = result
            
            # Log agent update if it produced changes
            if result.get("status") == "success" and result.get("details"):
                for engine, details in result.get("details", {}).items():
                    log_agent_update(
                        agent_name=name,
                        engine=engine,
                        action="UPDATE",
                        changes=details,
                        details=details,
                    )
                    
        except Exception as e:
            logger.error(f"{agent.AGENT_NAME} failed: {e}")
            agent_results[name] = {"status": "error", "error": str(e)}
    
    return agent_results


def integrate_agent_results(intelligence: dict, agent_results: dict) -> int:
    """
    Integrate agent results into intelligence JSON.
    Returns number of changes applied.
    """
    changes_applied = 0
    
    # Agent results are already written to intelligence by the agents themselves
    # via their _update_engine_* methods. 
    # We just need to refresh the intelligence and save if anything changed.
    
    # Check if any agent made changes
    for name, result in agent_results.items():
        if result.get("status") == "success" and result.get("details"):
            changes_applied = len(result["details"])
            if changes_applied > 0:
                logger.info(f"Agent {name} applied {changes_applied} changes")
    
    return changes_applied


# ══════════════════════════════════════════════════════════════════════════════════════════════════
# MAIN COORDINATOR CYCLE
# ════════════════════════════════════════════════════════════════════════════════════════════════════

def run_coordinator_cycle() -> dict:
    """
    Main coordinator cycle (Week 2):
    1. Run continuous agents (Exit, Entry, Param, Regime, Risk, Drift, Data Quality, Portfolio Constraints)
    2. Run data quality checks (pre-optimization gate)
    3. Run weekly optimization (gets all proposals)
    4. Evaluate each proposal with 11 validation gates
    5. Apply APPROVED proposals
    6. Save updated intelligence
    7. Write ai_context
    8. Send Telegram alert
    """
    # KILL SWITCH — master control for entire Engine Intelligence System
    if not cfg_bool("engine_intelligence_enabled", True):
        logger.info("Engine Intelligence System DISABLED via config (engine_intelligence_enabled=false)")
        return {"status": "disabled", "reason": "engine_intelligence_enabled=false"}
    
    # Week 2 config flags (default to safe values)
    use_intelligence_exit = cfg_bool("use_intelligence_exit", False)
    use_intelligence_sizing = cfg_bool("use_intelligence_sizing", False)
    use_intelligence_regime = cfg_bool("use_intelligence_regime", False)
    use_intelligence_all = cfg_bool("use_intelligence_all", False)
    
    logger.info("=" * 60)
    logger.info("ENGINE COORDINATOR CYCLE STARTED (Week 2)")
    logger.info("=" * 60)
    logger.info(f"Config flags: exit={use_intelligence_exit}, sizing={use_intelligence_sizing}, "
                f"regime={use_intelligence_regime}, all={use_intelligence_all}")
    
    # Load current intelligence
    intelligence = load_intelligence()
    
    # ── PHASE 1: Run continuous agents ────────────────────────────────────────
    logger.info("Phase 1: Running continuous agents (Week 1 + Week 2)...")
    agent_results = run_continuous_agents(intelligence)
    integrate_agent_results(intelligence, agent_results)
    
    # Reload intelligence after agent updates
    intelligence = load_intelligence()
    
    # ── PHASE 2: Data Quality Gate (pre-optimization) ─────────────────────────
    logger.info("Phase 2: Running data quality checks...")
    dq_agent = EngineDataQualityAgent()
    dq_result = dq_agent.run_once()
    if dq_result.get("status") == "success" and not dq_result.get("overall_pass", True):
        logger.warning(f"Data quality checks failed: {dq_result.get('engines_failed', 0)} engines failed")
        # In Week 2, we log but don't block (configurable)
        if cfg_bool("data_quality_block_on_fail", False):
            logger.error("Data quality gate BLOCKED optimization")
            return {"status": "blocked", "reason": "data_quality_gate_failed", "details": dq_result}
    agent_results["data_quality"] = dq_result
    
    # ── PHASE 3: Drift Sentinel Check ─────────────────────────────────────────
    logger.info("Phase 3: Running drift sentinel...")
    drift_agent = EngineDriftSentinel()
    drift_result = drift_agent.run_once()
    if drift_result.get("status") == "success":
        if drift_result.get("quarantines", 0) > 0:
            logger.warning(f"Drift Sentinel quarantined {drift_result['quarantines']} engines")
        if drift_result.get("retirements", 0) > 0:
            logger.warning(f"Drift Sentinel retired {drift_result['retirements']} engines")
    agent_results["drift_sentinel"] = drift_result
    
    # Reload intelligence after agent updates
    intelligence = load_intelligence()
    
    # ── PHASE 4: Run weekly optimization ──────────────────────────────────────
    logger.info("Phase 4: Running weekly optimization...")
    opt_result = run_weekly_optimization()
    proposals = opt_result["proposals"]
    summary = opt_result["summary"]
    
    # ── PHASE 5: Evaluate proposals with 11 gates ─────────────────────────────
    logger.info("Phase 5: Evaluating proposals with 11 validation gates...")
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
    
    # ── PHASE 6: Save updated intelligence ────────────────────────────────────
    if applied_count > 0:
        if save_intelligence(intelligence):
            logger.success(f"Saved updated ENGINE_INTELLIGENCE_v2 with {applied_count} changes")
        else:
            logger.error("Failed to save intelligence")
    
    # ── PHASE 7: Write ai_context ─────────────────────────────────────────────
    write_engine_intelligence_context(intelligence, decisions)
    
    # ── PHASE 8: Send Telegram alert ──────────────────────────────────────────
    alert_lines = [
        f"🧠 <b>ENGINE COORDINATOR CYCLE COMPLETE (Week 2)</b> — {date.today()}",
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
    
    # Add agent status summary
    alert_lines.append("")
    alert_lines.append("🤖 <b>CONTINUOUS AGENTS STATUS (Week 1 + Week 2)</b>")
    for name, result in agent_results.items():
        status_emoji = "✅" if result.get("status") == "success" else "❌"
        alert_lines.append(f"  {status_emoji} {name}: {result.get('status', 'unknown')}")
    
    send_telegram_alert("\n".join(alert_lines))
    
    logger.info(f"Coordinator cycle complete: {applied_count} applied, {rejected_count} rejected")
    
    return {
        "decisions": [asdict(d) for d in decisions],
        "summary": summary,
        "applied": applied_count,
        "rejected": rejected_count,
        "deferred": deferred_count,
        "agent_results": agent_results,
    }


# ═══════════════════════════════════════════════════════════════════════════════════════════════════
# DRIFT RESPONSE (called by Drift Sentinel)
# ══════════════════════════════════════════════════════════════════════════════════════════════════════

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


# ═════════════════════════════════════════════════════════════════════════════════════════════════════
# AGENT ALERT HANDLERS
# ════════════════════════════════════════════════════════════════════════════════════════════════════════

def handle_agent_alert(agent_name: str, engine: str, action: str, details: dict):
    """Handle alert from continuous agent."""
    alert_msg = format_agent_alert(agent_name, engine, action, details)
    send_telegram_alert(alert_msg, urgency="INFO")
    
    # Log to brain_proposals
    log_agent_update(
        agent_name=agent_name,
        engine=engine,
        action=action,
        changes=details,
        details=details,
    )


# ════════════════════════════════════════════════════════════════════════════════════════════════════════
# MAIN ENTRY POINT
# ═══════════════════════════════════════════════════════════════════════════════════════════════════════

def main() -> dict:
    """Main entry point for coordinator."""
    return run_coordinator_cycle()


if __name__ == "__main__":
    main()