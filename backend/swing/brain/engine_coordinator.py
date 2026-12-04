"""
TradeOS v7 — Engine Coordinator Agent (v2.1)
==============================================
Orchestrates the engine intelligence system:
- Receives proposals from Optimizer, alerts from Drift Sentinel,
  continuous updates from Exit/Entry/Param Adapter/Regime Embedding agents
- Cross-validates 11 validation gates
- Makes final APPLY/REJECT/DEFER decisions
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
from config import get_supabase, cfg, today_ist, IST, cfg_bool, cfg_int
from swing.signals.engine_registry import (
    load_intelligence, save_intelligence, get_engine_intelligence,
    ENGINE_GROUPS, ENGINE_TO_GROUP,
)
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
from swing.brain.engine_global_macro_agent import EngineGlobalMacroAgent
from swing.brain.engine_discovery_agent import EngineDiscoveryAgent
from swing.brain.engine_news_sentiment_agent import EngineNewsSentimentAgent
from swing.brain.observability import write_engine_intelligence_context

# ═════════════════════════════════════════════════════════════════════════════════════════
# DATA STRUCTURES
# ══════════════════════════════════════════════════════════════════════════════════

@dataclass
class CoordinatorDecision:
    engine: str
    action: str  # APPLY | REJECT | DEFER | QUARANTINE | ROLLBACK
    reason: str
    proposal: object = None
    rollback_value: dict | None = None
    applied_at: str | None = None
    alerts_sent: bool = False


# ═════════════════════════════════════════════════════════════════════════════════
# TELEGRAM ALERTS
# ═════════════════════════════════════════════════════════════════════════════════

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
        f"📊 <b>Summary:</b> {summary.get('gates_passed', 0)}/{summary.get('optimized', 0)} engines passed gates",
        f"📈 <b>Total Net R Improvement:</b> {summary.get('total_net_r_improvement', 0):+.4f}",
        f"🎯 <b>Avg Conviction:</b> {summary.get('avg_confidence', 0):.0%}",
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
            lines.append(f"   Max DD: {p.backtest_results[0].max_dd_val:.2f} | Conviction: {p.confidence:.0%}")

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


# ═════════════════════════════════════════════════════════════════════════════════
# 11 VALIDATION GATES (Auto-apply gating)
# ════════════════════════════════════════════════════════════════════════════════

def validate_proposal_gates(proposal: EngineProposal, intelligence: dict) -> dict:
    """
    Run all 11 validation gates on a proposal.
    Returns dict with 'passed': bool, 'failures': list[str], 'details': dict
    """
    gates_config = intelligence.get("meta", {}).get("auto_apply_gates", {})

    failures = []
    details = {}

    # Gate 1: Minimum trades in training
    min_train = gates_config.get("min_trades_train", 30)
    train_trades = proposal.gate_details.get("train_trades", 0)
    if train_trades < min_train:
        failures.append(f"min_trades_train: {train_trades} < {min_train}")
    details["train_trades"] = train_trades

    # Gate 2: Minimum trades in validation
    min_val = gates_config.get("min_trades_val", 15)
    val_trades = proposal.gate_details.get("val_trades", 0)
    if val_trades < min_val:
        failures.append(f"min_trades_val: {val_trades} < {min_val}")
    details["val_trades"] = val_trades

    # Gate 3: Minimum trades in holdout
    min_holdout = gates_config.get("min_trades_holdout", 10)
    holdout_trades = proposal.gate_details.get("holdout_trades", 0)
    if holdout_trades < min_holdout:
        failures.append(f"min_trades_holdout: {holdout_trades} < {min_holdout}")
    details["holdout_trades"] = holdout_trades

    # Gate 4: Minimum net R improvement
    min_improvement = gates_config.get("min_net_r_improvement", 0.15)
    net_r_improvement = proposal.net_r_improvement
    if net_r_improvement < min_improvement:
        failures.append(f"min_net_r_improvement: {net_r_improvement:+.4f} < {min_improvement}")
    details["net_r_improvement"] = net_r_improvement

    # Gate 5: Holdout confirmation (holdout must be profitable)
    holdout_confirm = gates_config.get("holdout_confirm", True)
    if holdout_confirm:
        holdout_net_r = proposal.backtest_results[0].net_r_holdout if proposal.backtest_results else 0
        if holdout_net_r <= 0:
            failures.append(f"holdout_confirm: holdout net R {holdout_net_r:+.4f} <= 0")
        details["holdout_net_r"] = holdout_net_r

    # Gate 6: Max drawdown in validation
    max_dd_val = gates_config.get("max_dd_val", 4.0)
    max_dd_val_actual = proposal.gate_details.get("max_dd_val", 0)
    if max_dd_val_actual > max_dd_val:
        failures.append(f"max_dd_val: {max_dd_val_actual:.2f} > {max_dd_val}")
    details["max_dd_val"] = max_dd_val_actual

    # Gate 7: Max drawdown in holdout
    max_dd_holdout = gates_config.get("max_dd_holdout", 5.0)
    max_dd_holdout_actual = proposal.gate_details.get("max_dd_holdout", 0)
    if max_dd_holdout_actual > max_dd_holdout:
        failures.append(f"max_dd_holdout: {max_dd_holdout_actual:.2f} > {max_dd_holdout}")
    details["max_dd_holdout"] = max_dd_holdout_actual

    # Gate 8: Group coherence (engine's group must improve)
    group_coherence = gates_config.get("group_coherence", True)
    if group_coherence:
        group_passed = proposal.gate_details.get("group_coherence_passed", False)
        if not group_passed:
            failures.append("group_coherence: group net R did not improve")
        details["group_coherence_passed"] = group_passed

    # Gate 9: Regime coverage (works in >= 3 of 5 regimes)
    regime_coverage_min = gates_config.get("regime_coverage_min", 3)
    regime_coverage = proposal.gate_details.get("regime_coverage", 0)
    if regime_coverage < regime_coverage_min:
        failures.append(f"regime_coverage: {regime_coverage} < {regime_coverage_min}")
    details["regime_coverage"] = regime_coverage

    # Gate 10: Cost awareness (net R after all costs)
    cost_aware = gates_config.get("cost_aware", True)
    if cost_aware:
        net_r_after_cost = proposal.gate_details.get("net_r_after_cost", 0)
        if net_r_after_cost <= 0:
            failures.append(f"cost_aware: net R after costs {net_r_after_cost:+.4f} <= 0")
        details["net_r_after_cost"] = net_r_after_cost

    # Gate 11: Stress test all passed
    stress_all = gates_config.get("stress_all_passed", True)
    if stress_all:
        stress_passed = proposal.gate_details.get("stress_all_passed", False)
        if not stress_passed:
            failures.append("stress_all_passed: one or more stress scenarios failed")
        details["stress_all_passed"] = stress_passed

    return {
        "passed": len(failures) == 0,
        "failures": failures,
        "details": details,
    }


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
        backtest_results = proposal.backtest_results or []
        net_r_val = backtest_results[0].net_r_val if backtest_results else 0.0
        net_r_holdout = backtest_results[0].net_r_holdout if backtest_results else 0.0
        return CoordinatorDecision(
            engine=engine,
            action="APPLY",
            reason=f"All 11 gates passed. Net R improvement: {proposal.net_r_improvement:+.4f}, "
                   f"Confidence: {proposal.confidence:.0%}, "
                   f"Val: {net_r_val:+.4f}, "
                   f"Holdout: {net_r_holdout:+.4f}",
            proposal=proposal,
            rollback_value=proposal.old_params,
        )
    else:
        # Gates failed — REJECT with specific failures
        failures = gate_results["failures"]
        backtest_results = proposal.backtest_results or []
        net_r_val = backtest_results[0].net_r_val if backtest_results else 0.0
        net_r_holdout = backtest_results[0].net_r_holdout if backtest_results else 0.0
        return CoordinatorDecision(
            engine=engine,
            action="REJECT",
            reason=f"Gates failed ({len(failures)}): {', '.join(failures)}. "
                   f"Net R val: {net_r_val:+.4f}, "
                   f"Holdout: {net_r_holdout:+.4f}",
            proposal=proposal,
        )


def run_continuous_agents(intelligence: dict) -> dict:
    """
    Run all continuous agents and collect their updates.
    Returns dict of agent results.
    """
    results = {}

    # Initialize agents
    agents = {
        "exit_agent": EngineExitAgent(),
        "entry_agent": EngineEntryAgent(),
        "param_adapter": EngineParamAdapter(),
        "regime_embedding": EngineRegimeEmbeddingAgent(),
        "risk_budget": EngineRiskBudgetAgent(),
        "drift_sentinel": EngineDriftSentinel(),
        "data_quality": EngineDataQualityAgent(),
        "portfolio_constraints": EnginePortfolioConstraintsAgent(),
        "global_macro": EngineGlobalMacroAgent(),
        "discovery": EngineDiscoveryAgent(),
        "news_sentiment": EngineNewsSentimentAgent(),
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


def run_coordinator_cycle(run_optimization: bool = None) -> dict:
    """
    Main coordinator cycle:
    1. Run continuous agents (Week 1 + Week 2)
    2. Run data quality checks (pre-optimization gate)
    3. Run weekly optimization (gets all proposals) - ONLY on optimization day
    4. Evaluate each proposal with 11 validation gates
    5. Apply APPROVED proposals
    6. Save updated intelligence
    7. Write ai_context
    8. Send Telegram alert
    
    Args:
        run_optimization: Force run optimization (True/False). 
                         If None, auto-detects based on day of week (Saturday by default).
    """
    # KILL SWITCH — master control for entire Engine Intelligence System
    if not cfg_bool("engine_intelligence_enabled", True):
        logger.info("Engine Intelligence System DISABLED via config (engine_intelligence_enabled=false)")
        return {"status": "disabled", "reason": "engine_intelligence_enabled=false"}

    # Auto-detect optimization day (default: Saturday = 5)
    if run_optimization is None:
        from config import today_ist
        optimization_day = cfg_int("coordinator_optimization_day", 5)  # 0=Mon, 5=Sat, 6=Sun
        run_optimization = (today_ist().weekday() == optimization_day)
        logger.info(f"Coordinator: optimization_day={optimization_day}, today={today_ist().weekday()}, run_optimization={run_optimization}")

    logger.info("=" * 60)
    logger.info("ENGINE COORDINATOR CYCLE STARTED")
    logger.info("=" * 60)

    # Load current intelligence
    intelligence = load_intelligence()

    # ── PHASE 1: Run continuous agents ────────────────────────────────────────
    logger.info("Phase 1: Running continuous agents...")
    agent_results = run_continuous_agents(intelligence)
    integrate_agent_results(intelligence, agent_results)

    # Reload intelligence after agent updates
    intelligence = load_intelligence()

    # ── PHASE 2: Run data quality checks (pre-optimization gate) ─────────────
    logger.info("Phase 2: Running data quality checks...")
    dq_agent = EngineDataQualityAgent()
    dq_result = dq_agent.run_once()
    if dq_result.get("status") == "success" and not dq_result.get("overall_pass", True):
        logger.warning(f"Data quality checks failed: {dq_result.get('engines_failed', 0)} engines failed")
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

    proposals = {}
    summary = {"total_net_r_improvement": 0, "optimized": 0, "gates_passed": 0, "avg_confidence": 0}

    # ── PHASE 4: Run weekly optimization (only on optimization day) ────────────
    if run_optimization:
        logger.info("Phase 4: Running weekly optimization...")
        opt_result = run_weekly_optimization()
        proposals = opt_result["proposals"]
        summary = opt_result["summary"]
    else:
        logger.info("Phase 4: Skipping weekly optimization (not optimization day)")

    # ── PHASE 5: Evaluate proposals with 11 validation gates ──────────────────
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
        f"📈 Total Net R Improvement: {summary.get('total_net_r_improvement', 0):+.4f}",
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


def log_agent_update(
    agent_name: str,
    engine: str,
    action: str,
    changes: dict,
    details: dict,
    status: str = "APPLIED",
) -> int | None:
    """Log agent update to brain_proposals."""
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


def integrate_agent_results(intelligence: dict, agent_results: dict) -> int:
    """
    Integrate agent results into intelligence JSON.
    Returns number of changes applied.
    """
    changes_applied = 0

    for name, result in agent_results.items():
        if result.get("status") == "success" and result.get("details"):
            changes_applied += len(result["details"])

    return changes_applied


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
    status: str = "APPLIED",
    high_impact: bool = False,
) -> int | None:
    """Log proposal to brain_proposals table with rollback_value."""
    try:
        sb = get_supabase()
        row = {
            "analysis_run_id": f"{date.today()}-{engine}",
            "proposal_type": proposal_type,
            "target_key": target_key,
            "current_value": json.dumps(old_value),
            "proposed_value": json.dumps(new_value),
            "rationale": rationale[:1000],
            "evidence": json.dumps(backtest_result),
            "backtest_result": json.dumps(backtest_result),
            "confidence": confidence,
            "status": status,
            "source": f"engine_{engine}",
            "priority": 1 if high_impact else 5,
            "high_impact": high_impact,
            "rollback_value": json.dumps(old_value),
        }

        result = sb.table("brain_proposals").insert(row).execute()
        if result.data:
            return result.data[0]["id"]
    except Exception as e:
        logger.error(f"brain_proposals log failed: {e}")
    return None