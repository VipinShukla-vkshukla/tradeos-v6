"""
TradeOS v7 — Observability & Audit Trail
=========================================
Centralized observability for Engine Intelligence System.

Provides:
1. Telegram alerts for auto-applied changes
2. ai_context persistence for dashboard/history
3. Audit trail via brain_proposals with rollback_value
4. Paper/Live parity logging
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
from config import get_supabase, cfg, cfg_bool, today_ist, IST
from swing.signals.engine_registry import load_intelligence, save_intelligence

# ════════════════════════════════════════════════════════════════════════════════
# DATA STRUCTURES
# ═══════════════════════════════════════════════════════════════════════════════

@dataclass
class ObservabilityEvent:
    """Single observability event for logging/alerting."""
    timestamp: str
    event_type: str          # ENGINE_APPLIED | ENGINE_QUARANTINED | DRIFT_ALERT | OPTIMIZATION_CYCLE | ROLLBACK
    engine: str | None
    action: str              # APPLIED | REJECTED | QUARANTINED | RETIRED | ROLLED_BACK
    reason: str
    details: dict
    paper_mode: bool
    live_mode: bool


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
            logger.debug("Telegram not configured — skipping alert")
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


def format_engine_applied_alert(engine: str, proposal: dict, backtest: dict) -> str:
    """Format alert for engine param auto-apply."""
    emoji = "✅"
    changes = []
    for param, new_val in proposal.get("new_params", {}).items():
        old_val = proposal.get("old_params", {}).get(param)
        if old_val != new_val:
            changes.append(f"{param}: {old_val} → {new_val}")
    
    lines = [
        f"{emoji} <b>ENGINE PARAMS AUTO-APPLIED: {engine}</b>",
        f"📈 Net R improvement: {proposal.get('net_r_improvement', 0):+.4f}",
        f"🎯 Validation net R: {backtest.get('net_r_val', 0):+.4f}",
        f"🔒 Holdout net R: {backtest.get('net_r_holdout', 0):+.4f}",
        f"📊 Confidence: {proposal.get('confidence', 0):.0%}",
        "",
        "🔧 Changes:",
    ]
    
    for change in changes[:5]:
        lines.append(f"   {change}")
    if len(changes) > 5:
        lines.append(f"   ... and {len(changes) - 5} more")
    
    return "\n".join(lines)


def format_drift_alert(alert: dict) -> str:
    """Format drift alert for Telegram."""
    action_emoji = {"WARNING": "⚠️", "QUARANTINE": "🚨", "RETIRE": "🛑"}.get(alert.get("action", ""), "❓")
    
    lines = [
        f"{action_emoji} <b>DRIFT ALERT: {alert.get('engine', '?')}</b> — {alert.get('action', '?')}",
        f"📅 {datetime.now().strftime('%Y-%m-%d %H:%M IST')}",
        f"📊 Regime: {alert.get('regime', '?')}",
        f"🎯 Confidence: {alert.get('confidence', 0):.0%}",
        "",
        f"Reason: {alert.get('reason', '?')}",
        "",
        "📈 Details:",
    ]
    
    for k, v in alert.get("details", {}).items():
        lines.append(f"   {k}: {v}")
    
    return "\n".join(lines)


def format_optimization_summary(summary: dict) -> str:
    """Format weekly optimization summary for Telegram."""
    lines = [
        f"🧠 <b>WEEKLY OPTIMIZATION COMPLETE</b> — {date.today()}",
        f"📊 <b>Summary:</b> {summary.get('gates_passed', 0)}/{summary.get('optimized', 0)} engines passed gates",
        f"📈 <b>Total Net R Improvement:</b> {summary.get('total_net_r_improvement', 0):+.4f}",
        f"🎯 <b>Avg Confidence:</b> {summary.get('avg_confidence', 0):.0%}",
        "",
    ]
    
    for engine, details in summary.get("proposals", {}).items():
        if isinstance(details, dict) and details.get("gates_passed"):
            emoji = "✅"
            lines.append(
                f"{emoji} <b>{engine}</b>: Net R {details.get('net_r_improvement', 0):+.4f} "
                f"(val: {details.get('val_net_r', 0):+.4f}, holdout: {details.get('holdout_net_r', 0):+.4f}) "
                f"| Conf: {details.get('confidence', 0):.0%}"
            )
            changes = []
            for param, new_val in details.get("new_params", {}).items():
                old_val = details.get("old_params", {}).get(param)
                if old_val != new_val:
                    changes.append(f"{param}: {old_val} → {new_val}")
            if changes:
                lines.append(f"   Changes: {', '.join(changes[:3])}{'...' if len(changes) > 3 else ''}")
    
    return "\n".join(lines)


# ── Continuous-agent status summaries (daemon log + Telegram) ───────────────
#
# A bare "❌ kelly_sizing: dormant" is actively misleading: dormant is the
# designed state until Phase 5 preconditions are met, not a failure. And a
# bare "✅ data_quality: success" says nothing about what it checked. These
# helpers give every agent one line with its real outcome, shared by the
# coordinator alert and the daemon's agent threads so the two cannot drift.

_AGENT_STATUS_EMOJI = {
    "success": "✅",
    "executed": "✅",
    "dormant": "⏸️",
    "disabled": "⏸️",
    "insufficient_data": "⏸️",
    "no_positions": "ℹ️",
    "no_proposals": "ℹ️",
    "no_opportunity": "ℹ️",
    "error": "❌",
    "failed": "❌",
}

# Already in the line, or too large for a one-line summary: per-engine
# detail, every Kelly fraction, the full recycle plan.
_AGENT_DETAIL_SKIP = {"status", "details", "kelly_fractions", "recycle", "timestamp"}


def agent_status_emoji(status: str) -> str:
    """✅ success · ⏸️ dormant/disabled/no data · ℹ️ nothing to do · ❌ error."""
    return _AGENT_STATUS_EMOJI.get((status or "").lower(), "❔")


def format_agent_result(result: dict, max_items: int = 6,
                        max_chars: int = 240) -> str:
    """Compact 'what it actually reported' text for logs and Telegram.

    Keeps counts, verdicts and gap labels; drops the bulky nested payloads
    listed in _AGENT_DETAIL_SKIP and caps the output so one agent cannot
    push a Telegram alert past its length limit.
    """
    parts: list[str] = []
    for key, value in (result or {}).items():
        if key in _AGENT_DETAIL_SKIP or key == "status":
            continue
        if value is None or value == "" or value == [] or value == {}:
            continue
        if isinstance(value, dict):
            shown = list(value.items())[:4]
            text = ", ".join(f"{k}={v}" for k, v in shown)
            if len(value) > len(shown):
                text += f", …(+{len(value) - len(shown)})"
        elif isinstance(value, (list, tuple)):
            text = ", ".join(str(v) for v in value[:3])
            if len(value) > 3:
                text += f", …(+{len(value) - 3})"
        else:
            text = str(value)
        parts.append(f"{key}={text}")
        if len(parts) >= max_items:
            parts.append("…")
            break
    out = " | ".join(parts)
    return out if len(out) <= max_chars else out[:max_chars - 1] + "…"


# Heartbeat status is the base agent's own vocabulary (healthy/degraded/
# unhealthy), not a run result's (success/dormant/error) -- mapped separately
# rather than forced through agent_status_emoji, which would render all three
# as ❔.
_HEARTBEAT_EMOJI = {"healthy": "✅", "degraded": "⚠️", "unhealthy": "❌"}


def format_agent_heartbeat(row: dict) -> str:
    """One line for an agent_heartbeats row: status, runs, failures, age.

    This is the cumulative view the per-cycle result cannot give: an agent
    that returned 'success' once but has failed four times in a row is
    visible here, and so is one that has not run for two days.
    """
    status = (row.get("status") or "unknown").lower()
    emoji = _HEARTBEAT_EMOJI.get(status, "❔")
    bits = [status]
    runs = row.get("total_runs")
    ok = row.get("total_successes")
    if runs is not None:
        bits.append(f"runs {ok if ok is not None else '?'}/{runs}")
    fails = row.get("consecutive_failures") or 0
    if fails:
        bits.append(f"fails {fails}")
    last = row.get("last_run")
    if last:
        bits.append(f"last {str(last)[:16].replace('T', ' ')}")
    err = row.get("last_error")
    if err:
        bits.append(f"err={str(err)[:60]}")
    return f"{emoji} {row.get('agent_name') or '?'}: " + " · ".join(bits)


def load_agent_heartbeats(sb=None, limit: int = 40) -> list[dict]:
    """Read every agent's persisted health, newest activity first.

    Failure is non-fatal: the coordinator's alert is still worth sending
    without this section, so an unavailable table degrades to [] with a
    warning rather than aborting the cycle.
    """
    try:
        sb = sb or get_supabase()
        return (sb.table("agent_heartbeats")
                  .select("agent_name,status,last_run,last_success,"
                          "consecutive_failures,total_runs,total_successes,"
                          "avg_duration_ms,last_error")
                  .order("agent_name").limit(limit).execute().data or [])
    except Exception as e:
        logger.warning(f"agent heartbeats unavailable: {e}")
        return []



# ════════════════════════════════════════════════════════════════════════════════
# AI_CONTEXT PERSISTENCE
# ════════════════════════════════════════════════════════════════════════════════

def write_engine_intelligence_context(intelligence: dict, decisions: list) -> bool:
    """Write ENGINE_INTELLIGENCE summary to ai_context for dashboard/history."""
    try:
        sb = get_supabase()
        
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
                    "engine": d.engine if hasattr(d, 'engine') else d.get("engine"),
                    "action": d.action if hasattr(d, 'action') else d.get("action"),
                    "reason": d.reason if hasattr(d, 'reason') else d.get("reason"),
                    "applied_at": d.applied_at if hasattr(d, 'applied_at') else d.get("applied_at"),
                    "net_r_improvement": d.proposal.net_r_improvement if hasattr(d, 'proposal') and d.proposal else (d.get("proposal", {}).get("net_r_improvement", 0) if d.get("proposal") else 0),
                    "confidence": d.proposal.confidence if hasattr(d, 'proposal') and d.proposal else (d.get("proposal", {}).get("confidence", 0) if d.get("proposal") else 0),
                }
                for d in decisions
            ],
        }
        
        today = str(date.today())
        sb = get_supabase()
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


def write_optimization_audit(decisions: list, summary: dict) -> bool:
    """Write optimization audit to ai_context for audit trail."""
    try:
        sb = get_supabase()
        today = str(date.today())
        
        audit = {
            "date": str(date.today()),
            "summary": summary,
            "decisions": [
                {
                    "engine": d.get("engine"),
                    "action": d.get("action"),
                    "reason": d.get("reason"),
                    "proposal": d.get("proposal"),
                    "confidence": d.get("proposal", {}).get("confidence", 0) if d.get("proposal") else 0,
                }
                for d in decisions
            ],
        }
        
        sb.table("ai_context").upsert({
            "date": str(date.today()),
            "symbol": "__OPTIMIZATION_AUDIT__",
            "conviction_reason": json.dumps(audit),
            "ai_note": f"Weekly optimization audit: {len(decisions)} decisions",
            "updated_at": datetime.now(IST).isoformat(),
        }).execute()
        return True
    except Exception as e:
        logger.error(f"Optimization audit write failed: {e}")
        return False


# ═════════════════════════════════════════════════════════════════════════════════
# AUDIT TRAIL (brain_proposals with rollback_value)
# ════════════════════════════════════════════════════════════════════════════════

def log_optimization_proposal(
    engine: str,
    old_params: dict,
    new_params: dict,
    backtest_result: dict,
    gate_results: dict,
    confidence: float,
    status: str,  # PENDING | APPLIED | REJECTED | DEFERRED
    high_impact: bool = False,
) -> int | None:
    """Log optimization proposal to brain_proposals with full rollback_value."""
    try:
        sb = get_supabase()
        row = {
            "analysis_run_id": f"engine_opt_{date.today()}",
            "proposal_type": "ENGINE_PARAMETERS",
            "target_key": f"engine_intelligence_v2.engines.{engine}.entry_params",
            "current_value": json.dumps(old_params),
            "proposed_value": json.dumps(new_params),
            "rationale": f"Auto-optimization: net R improvement {backtest_result.get('net_r_val', 0):+.4f}",
            "evidence": json.dumps(backtest_result),
            "backtest_result": json.dumps(backtest_result),
            "gate_results": json.dumps(gate_results),
            "confidence": confidence,
            "status": status,
            "source": "engine_optimizer",
            "priority": 1 if high_impact else 5,
            "high_impact": high_impact,
            "rollback_value": json.dumps(old_params),  # CRITICAL: full rollback snapshot
        }
        
        result = sb.table("brain_proposals").insert(row).execute()
        if result.data:
            return result.data[0]["id"]
    except Exception as e:
        logger.error(f"brain_proposals log failed: {e}")
    return None


def log_drift_action(engine: str, action: str, details: dict) -> int | None:
    """Log drift sentinel action to brain_proposals."""
    try:
        sb = get_supabase()
        intelligence = load_intelligence()
        old_lifecycle = intelligence.get("engines", {}).get(engine, {}).get("lifecycle", "ACTIVE")
        new_lifecycle = action.upper()  # QUARANTINE, RETIRE
        
        row = {
            "analysis_run_id": f"drift_{date.today()}",
            "proposal_type": "ENGINE_LIFECYCLE",
            "target_key": f"engine_intelligence_v2.engines.{engine}.lifecycle",
            "current_value": json.dumps({"lifecycle": "ACTIVE"}),
            "proposed_value": json.dumps({"lifecycle": new_lifecycle}),
            "rationale": f"Drift sentinel: {details.get('reason', '')}",
            "evidence": json.dumps(details),
            "backtest_result": json.dumps(details),
            "gate_results": json.dumps({"drift_action": action}),
            "confidence": 0.9,
            "status": "APPLIED",
            "source": "drift_sentinel",
            "priority": 1,
            "high_impact": True,
            "rollback_value": json.dumps({"lifecycle": old_lifecycle}),
        }
        
        result = sb.table("brain_proposals").insert(row).execute()
        if result.data:
            return result.data[0]["id"]
    except Exception as e:
        logger.error(f"drift action log failed: {e}")
    return None


def rollback_proposal(proposal_id: int, reviewer: str = "manual") -> bool:
    """Rollback a previously applied proposal using its rollback_value."""
    try:
        sb = get_supabase()
        rows = sb.table("brain_proposals").select("*").eq("id", proposal_id).execute().data
        if not rows:
            logger.error(f"Proposal {proposal_id} not found")
            return False
        
        p = rows[0]
        rollback_value = json.loads(p.get("rollback_value") or "{}")
        target_key = p.get("target_key")
        
        if "engine_intelligence_v2.engines" in target_key:
            engine = target_key.split(".")[3]
            intelligence = load_intelligence()
            if engine in intelligence.get("engines", {}):
                if "entry_params" in target_key:
                    intelligence["engines"][engine]["entry_params"] = rollback_value
                elif "lifecycle" in target_key:
                    intelligence["engines"][engine]["lifecycle"] = rollback_value.get("lifecycle", "ACTIVE")
                
                if save_intelligence(intelligence):
                    sb.table("brain_proposals").update({
                        "status": "ROLLED_BACK",
                        "reviewed_at": datetime.now(IST).isoformat(),
                        "reviewed_by": reviewer,
                    }).eq("id", proposal_id).execute()
                    logger.success(f"Rolled back proposal {proposal_id}: {target_key}")
                    return True
        
        logger.error(f"Rollback failed for {proposal_id}")
        return False
    except Exception as e:
        logger.error(f"Rollback failed: {e}")
        return False


# ═════════════════════════════════════════════════════════════════════════════════
# PAPER/LIVE PARITY LOGGING
# ════════════════════════════════════════════════════════════════════════════════

def log_paper_live_parity(event: str, paper_result: dict, live_result: dict = None) -> None:
    """Log paper/live parity comparison for audit."""
    parity = {
        "timestamp": datetime.now(IST).isoformat(),
        "event": event,
        "paper": paper_result,
        "live": live_result,
        "match": live_result is not None and paper_result == live_result,
    }
    
    # Log to ai_context for dashboard
    try:
        sb = get_supabase()
        today = str(date.today())
        sb.table("ai_context").upsert({
            "date": str(date.today()),
            "symbol": "__PAPER_LIVE_PARITY__",
            "conviction_reason": json.dumps(parity),
            "ai_note": f"Parity check: {event} — {'MATCH' if parity['match'] else 'MISMATCH'}",
            "updated_at": datetime.now(IST).isoformat(),
        }).execute()
    except Exception as e:
        logger.debug(f"Parity log failed: {e}")


def check_paper_live_parity() -> dict:
    """Compare paper vs live state for key metrics."""
    # Placeholder for when live is enabled
    return {
        "timestamp": datetime.now(IST).isoformat(),
        "mode": "paper_only",
        "note": "Live mode not active — parity check skipped",
        "checks": {},
    }


# ═════════════════════════════════════════════════════════════════════════════════
# MAIN ENTRY POINTS
# ═══════════════════════════════════════════════════════════════════════════════

def send_optimization_alert(decisions: list, summary: dict) -> bool:
    """Send Telegram alert for optimization cycle results."""
    lines = [format_optimization_summary(summary)]
    message = "\n".join(lines)
    return send_telegram_alert(message)


def send_drift_telegram(alert: dict) -> bool:
    """Send drift alert via Telegram."""
    message = format_drift_alert(alert)
    return send_telegram_alert(message)


def send_engine_applied_alert(engine: str, proposal: dict, backtest: dict) -> bool:
    """Send Telegram alert for engine param auto-apply."""
    message = format_engine_applied_alert(engine, proposal, backtest)
    return send_telegram_alert(message)


def log_optimization_cycle(decisions: list, summary: dict) -> bool:
    """Log complete optimization cycle to audit trail."""
    write_engine_intelligence_context(load_intelligence(), decisions)
    write_optimization_audit(decisions, summary)
    send_optimization_alert(decisions, summary)
    return True


# ════════════════════════════════════════════════════════════════════════════════
# MAIN ENTRY
# ═══════════════════════════════════════════════════════════════════════════════

def main() -> dict:
    """Test observability functions."""
    print("Testing observability...")
    
    # Test Telegram formatting
    proposal = {
        "old_params": {"gap_min_pct": 0.5, "range_max_pct": 3.0},
        "new_params": {"gap_min_pct": 0.7, "range_max_pct": 2.5},
        "net_r_improvement": 0.15,
        "confidence": 0.85,
    }
    backtest = {"net_r_val": 0.25, "net_r_holdout": 0.18}
    
    alert = format_engine_applied_alert("ORB", proposal, backtest)
    print("Engine Applied Alert:")
    print(alert)
    
    # Test drift alert
    drift_alert = {
        "engine": "ORB",
        "action": "QUARANTINE",
        "reason": "CUSUM win rate drift: 0.18 > 0.15",
        "confidence": 0.9,
        "regime": "RISK_ON",
        "details": {
            "cusum_score": 0.18,
            "ks_pvalue": 0.03,
            "correlation": 0.65,
            "mfe_decay_pct": 0.35,
        }
    }
    drift_msg = format_drift_alert(drift_alert)
    print("\nDrift Alert:")
    print(drift_msg)
    
    return {"status": "ok"}


if __name__ == "__main__":
    main()