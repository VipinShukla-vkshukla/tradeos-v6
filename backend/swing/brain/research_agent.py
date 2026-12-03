"""
TradeOS v7 — Research Agent
============================
Monthly autonomous research for new engine hypotheses.

SOURCES MONITORED:
- Academic papers (SSRN, arXiv, Quant Finance journals)
- NSE/SEBI circulars (new products, rule changes)
- Global factor research (AQR, MSCI, FactorResearch.com)
- Failed engine post-mortems (why did VWR fail in June?)
- Successful pattern deep-dives (why did ORB win in trending?)

OUTPUT:
- Hypothesis: "Intraday momentum in PSU banks post-budget"
- Engine design: entry/exit/sizing params + regime mapping
- Backtest plan: walk-forward + stress tests
- Risk assessment: capacity, correlation, regulatory

RUNS: Monthly (first Saturday) + triggered by Coordinator on quarantine
"""

from __future__ import annotations

import sys
import json
import logging
import re
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any
from dataclasses import dataclass, asdict
from typing import Optional

sys.path.insert(0, str(Path(__file__).parent.parent.parent))

from loguru import logger
from config import get_supabase, cfg, cfg_bool, today_ist, IST
from swing.signals.engine_registry import load_intelligence, save_intelligence

# ════════════════════════════════════════════════════════════════════════════════
# DATA STRUCTURES
# ═══════════════════════════════════════════════════════════════════════════════

@dataclass
class Hypothesis:
    """A research hypothesis with validation plan."""
    id: str
    title: str
    description: str
    engine_type: str  # NEW_ENGINE | ENHANCEMENT | PARAM_TUNE
    target_engines: list[str]
    regime_focus: list[str]
    expected_edge: str
    validation_plan: dict
    risk_assessment: dict
    priority: int  # 1-5
    created_at: str
    status: str  # PROPOSED | BACKTESTING | VALIDATED | REJECTED | DEPLOYED
    evidence: list[str]


@dataclass
class ResearchReport:
    """Monthly research report."""
    date: str
    hypotheses: list[Hypothesis]
    failed_postmortems: list[dict]
    successful_patterns: list[dict]
    regulatory_updates: list[dict]
    summary: str


# ═══════════════════════════════════════════════════════════════════════════════
# SOURCE MONITORS
# ════════════════════════════════════════════════════════════════════════════════

# Academic sources (RSS/arXiv/SSRN)
ACADEMIC_SOURCES = {
    "arxiv_qfin": "https://arxiv.org/rss/q-fin",
    "ssrn_fin": "https://papers.ssrn.com/sol3/rss_rn.cfm?net=fin",
    "quant_finance": "https://www.quantfinance.org/rss",
}

# Regulatory sources
REGULATORY_SOURCES = {
    "nse_circulars": "https://www.nseindia.com/resources/exchange-communication-circulars",
    "sebi_circulars": "https://www.sebi.gov.in/sebiweb/home/HomeAction.do?doListingAll=yes&sid=1&sname=Circulars",
    "rbi_circulars": "https://rbi.org.in/Scripts/NotificationUser.aspx?Mode=0&Id=1185",
}

# Factor research sources
FACTOR_SOURCES = {
    "aqr": "https://www.aqr.com/Insights/Research",
    "factorresearch": "https://www.factorresearch.com/research",
    "msci": "https://www.msci.com/research-and-insights",
}


# ════════════════════════════════════════════════════════════════════════════════
# POST-MORTEM ANALYSIS
# ════════════════════════════════════════════════════════════════════════════════

def analyze_failed_engines(lookback_days: int = 90) -> list[dict]:
    """
    Analyze engines that were quarantined/retired in lookback period.
    Returns list of post-mortem findings.
    """
    sb = get_supabase()
    cutoff = str(date.today() - timedelta(days=lookback_days))
    
    # Get drift alerts with QUARANTINE/RETIRE actions
    alerts = sb.table("brain_proposals").select("*").ilike("proposal_type", "%DRIFT%").gte("created_at", cutoff).execute().data
    
    postmortems = []
    for alert in alerts:
        if alert.get("status") in ("APPLIED", "ROLLED_BACK"):
            details = alert.get("evidence", {})
            if isinstance(details, str):
                try:
                    details = json.loads(details)
                except:
                    details = {}
            
            postmortems.append({
                "engine": alert.get("target_key", "").split(".")[2] if alert.get("target_key") else "UNKNOWN",
                "action": "QUARANTINE" if "QUARANTINE" in str(details) else "RETIRE",
                "reason": alert.get("rationale", ""),
                "drift_details": details,
                "date": alert.get("applied_at") or alert.get("created_at"),
            })
    
    return postmortems


def analyze_successful_patterns(lookback_days: int = 90) -> list[dict]:
    """Analyze engines with sustained positive performance."""
    intelligence = load_intelligence()
    patterns = []
    
    for engine, intel in intelligence.get("engines", {}).items():
        perf = intel.get("performance", {})
        net_r = perf.get("net_r_30d", 0)
        win_rate = perf.get("win_rate_30d", 0)
        trades = perf.get("trades_30d", 0)
        
        if trades >= 20 and net_r > 0.3 and win_rate > 0.55:
            patterns.append({
                "engine": engine,
                "net_r_30d": net_r,
                "win_rate_30d": win_rate,
                "trades_30d": trades,
                "regime_weights": intel.get("regime_weights", {}),
                "entry_params": intel.get("entry_params", {}),
                "exit_policy": intel.get("exit_policy", {}),
            })
    
    return patterns


# ════════════════════════════════════════════════════════════════════════════════
# HYPOTHESIS GENERATION
# ═══════════════════════════════════════════════════════════════════════════════

def generate_hypotheses_from_postmortems(postmortems: list[dict]) -> list[Hypothesis]:
    """Generate hypotheses from failed engine post-mortems."""
    hypotheses = []
    
    for pm in postmortems:
        engine = pm.get("engine", "")
        reason = pm.get("reason", "")
        details = pm.get("drift_details", {})
        
        # Pattern: MFE decay → need wider trail / earlier partial
        if details.get("mfe_decay_pct", 0) > 0.3:
            hypotheses.append(Hypothesis(
                id=f"HYP_MFE_{engine}_{date.today()}",
                title=f"{engine}: MFE decay fix — wider trail / earlier partial",
                description=f"{engine} showed {details.get('mfe_decay_pct', 0):.1%} MFE decay. Winners giving back profits before trail engages.",
                engine_type="ENHANCEMENT",
                target_engines=[engine],
                regime_focus=["TRENDING", "RISK_ON"],
                expected_edge="Capture more MFE by widening trail or booking partial earlier",
                validation_plan={
                    "backtest_params": {"trail_r": [1.0, 1.5, 2.0], "partial_book_r": [0.5, 1.0, 1.5]},
                    "walk_forward_months": {"train": 6, "validate": 3, "holdout": 3},
                    "stress_scenarios": ["2020_crash", "2022_bear"],
                },
                risk_assessment={"overfitting": "medium", "capacity": "high", "correlation": "low"},
                priority=2,
                created_at=str(date.today()),
                status="PROPOSED",
                evidence=[f"MFE decay {details.get('mfe_decay_pct', 0):.1%} in {engine}"],
            ))
        
        # Pattern: Correlation breakdown → need regime filter
        if details.get("correlation", 1.0) < 0.7:
            hypotheses.append(Hypothesis(
                id=f"HYP_CORR_{engine}_{date.today()}",
                title=f"{engine}: Correlation breakdown fix — regime filter",
                description=f"{engine} correlation to group benchmark dropped to {details.get('correlation', 1.0):.2f}. Engine underperforms in current regime.",
                engine_type="ENHANCEMENT",
                target_engines=[engine],
                regime_focus=["RECOVERING", "RISK_OFF"],
                expected_edge="Disable engine in regimes where correlation breaks down",
                validation_plan={
                    "backtest_params": {"regime_filter": ["TRENDING", "RISK_ON", "NEUTRAL", "RECOVERING", "RISK_OFF"]},
                    "walk_forward_months": {"train": 6, "validate": 3, "holdout": 3},
                },
                risk_assessment={"overfitting": "low", "capacity": "high", "correlation": "medium"},
                priority=3,
                created_at=str(date.today()),
                status="PROPOSED",
                evidence=[f"Correlation breakdown to {details.get('correlation', 1.0):.2f}"],
            ))
    
    return hypotheses


def generate_hypotheses_from_success(patterns: list[dict]) -> list[Hypothesis]:
    """Generate hypotheses from successful engine patterns."""
    hypotheses = []
    
    for p in patterns:
        engine = p["engine"]
        
        # Pattern: Strong in RECOVERING → test in other mean-rev engines
        weights = p.get("regime_weights", {})
        if weights.get("RECOVERING", 0) > 1.2:
            hypotheses.append(Hypothesis(
                id=f"HYP_PORT_{engine}_{date.today()}",
                title=f"Portfolio: Apply {engine}'s RECOVERING regime logic to peer engines",
                description=f"{engine} has {weights.get('RECOVERING', 0):.1f}x weight in RECOVERING with {p.get('net_r_30d', 0):.2f} net R. Test similar regime tilt for peer mean-rev engines.",
                engine_type="PARAM_TUNE",
                target_engines=["SDN", "VWR", "PULLBACK", "RANGE_FADE", "TPO", "RVS"],
                regime_focus=["RECOVERING"],
                expected_edge="Consistent regime-aware weighting across mean-rev engines",
                validation_plan={
                    "backtest_params": {"regime_weight_RECOVERING": [1.0, 1.1, 1.2, 1.3]},
                    "walk_forward_months": {"train": 6, "validate": 3, "holdout": 3},
                },
                risk_assessment={"overfitting": "low", "capacity": "high", "correlation": "high"},
                priority=3,
                created_at=str(date.today()),
                status="PROPOSED",
                evidence=[f"{engine} RECOVERING weight: {weights.get('RECOVERING', 0):.1f}"],
            ))
    
    return hypotheses


def generate_hypotheses_from_regulatory(regulatory_updates: list[dict]) -> list[Hypothesis]:
    """Generate hypotheses from regulatory changes."""
    hypotheses = []
    
    for update in regulatory_updates:
        category = update.get("category", "")
        impact = update.get("impact", "")
        
        if "F&O" in category or "margin" in impact.lower():
            hypotheses.append(Hypothesis(
                id=f"HYP_REG_FO_{date.today()}",
                title="F&O margin change — new intraday engine for margin-efficient setups",
                description=f"Regulatory update: {update.get('summary', '')}. Need engine optimized for new margin rules.",
                engine_type="NEW_ENGINE",
                target_engines=["NEW_MARGIN_ENGINE"],
                regime_focus=["TRENDING", "RISK_ON", "NEUTRAL"],
                expected_edge="First-mover advantage on new margin-efficient setups",
                validation_plan={
                    "backtest_params": {"margin_threshold": [0.5, 0.7, 1.0]},
                    "walk_forward_months": {"train": 3, "validate": 2, "holdout": 1},
                },
                risk_assessment={"regulatory": "high", "capacity": "medium", "correlation": "low"},
                priority=1,
                created_at=str(date.today()),
                status="PROPOSED",
                evidence=[update.get("summary", "")],
            ))
    
    return hypotheses


# ════════════════════════════════════════════════════════════════════════════════
# REPORT GENERATION
# ════════════════════════════════════════════════════════════════════════════════

def generate_monthly_report() -> ResearchReport:
    """Generate comprehensive monthly research report."""
    postmortems = analyze_failed_engines(90)
    patterns = analyze_successful_patterns(90)
    regulatory = fetch_regulatory_updates()
    
    # Generate hypotheses from all sources
    hypotheses = []
    hypotheses.extend(generate_hypotheses_from_postmortems(postmortems))
    hypotheses.extend(generate_hypotheses_from_success(patterns))
    hypotheses.extend(generate_hypotheses_from_regulatory(regulatory))
    
    # Save hypotheses to brain_proposals
    save_hypotheses(hypotheses)
    
    report = ResearchReport(
        date=str(date.today()),
        hypotheses=hypotheses,
        failed_postmortems=postmortems,
        successful_patterns=patterns,
        regulatory_updates=regulatory,
        summary=generate_summary(postmortems, patterns, hypotheses),
    )
    
    return report


def generate_summary(postmortems: list[dict], patterns: list[dict], hypotheses: list[Hypothesis]) -> str:
    """Generate human-readable summary."""
    lines = [
        f"📊 RESEARCH REPORT — {date.today()}",
        "",
        f"🔴 FAILED ENGINES (90d): {len(postmortems)}",
        f"   Quarantined: {sum(1 for p in postmortems if 'QUARANTINE' in str(p.get('action','')))}",
        f"   Retired: {sum(1 for p in postmortems if 'RETIRE' in str(p.get('action','')))}",
        "",
        f"🟢 SUCCESSFUL PATTERNS (90d): {len(patterns)}",
        f"   Top: {', '.join([p['engine'] for p in sorted(patterns, key=lambda x: x['net_r_30d'], reverse=True)[:3]])}",
        "",
        f"💡 NEW HYPOTHESES: {len(hypotheses)}",
        f"   New Engines: {sum(1 for h in hypotheses if h.engine_type == 'NEW_ENGINE')}",
        f"   Enhancements: {sum(1 for h in hypotheses if h.engine_type == 'ENHANCEMENT')}",
        f"   Param Tunes: {sum(1 for h in hypotheses if h.engine_type == 'PARAM_TUNE')}",
        "",
        "📋 TOP HYPOTHESES:",
    ]
    
    for h in sorted(hypotheses, key=lambda x: x.priority)[:5]:
        lines.append(f"   {h.priority}️⃣ {h.title} ({h.engine_type})")
    
    return "\n".join(lines)


# ════════════════════════════════════════════════════════════════════════════════
# REGULATORY FETCHING (placeholder - would use RSS/web scraping in production)
# ════════════════════════════════════════════════════════════════════════════════

def fetch_regulatory_updates() -> list[dict]:
    """Fetch recent regulatory updates. Placeholder for RSS/web scraping."""
    # In production: fetch from NSE/SEBI RSS feeds
    # For now, return empty - would be populated by scheduled scraper
    return []


# ════════════════════════════════════════════════════════════════════════════════
# PERSISTENCE
# ════════════════════════════════════════════════════════════════════════════════

def save_hypotheses(hypotheses: list[Hypothesis]) -> int:
    """Save hypotheses to brain_proposals table."""
    sb = get_supabase()
    saved = 0
    
    for h in hypotheses:
        try:
            row = {
                "analysis_run_id": f"research_{date.today()}",
                "proposal_type": "RESEARCH_HYPOTHESIS",
                "target_key": f"hypothesis.{h.id}",
                "current_value": json.dumps({"status": "PROPOSED"}),
                "proposed_value": json.dumps(asdict(h)),
                "rationale": h.description[:1000],
                "evidence": json.dumps({"evidence": h.evidence, "validation_plan": h.validation_plan, "risk_assessment": h.risk_assessment}),
                "backtest_result": json.dumps(h.validation_plan),
                "confidence": 0.5,  # Initial confidence
                "status": "PENDING",
                "source": "research_agent",
                "priority": h.priority,
                "high_impact": h.priority <= 2,
            }
            sb.table("brain_proposals").insert(row).execute()
            saved += 1
        except Exception as e:
            logger.warning(f"Hypothesis save failed: {e}")
    
    return saved


def save_research_report(report: ResearchReport) -> bool:
    """Save research report to ai_context."""
    try:
        sb = get_supabase()
        context = {
            "date": report.date,
            "hypotheses": [asdict(h) for h in report.hypotheses],
            "postmortems": report.failed_postmortems,
            "patterns": report.successful_patterns,
            "regulatory": report.regulatory_updates,
            "summary": report.summary,
        }
        
        today = str(date.today())
        sb.table("ai_context").upsert({
            "date": today,
            "symbol": "__RESEARCH_REPORT__",
            "conviction_reason": json.dumps(context),
            "ai_note": report.summary,
            "updated_at": datetime.now(IST).isoformat(),
        }).execute()
        return True
    except Exception as e:
        logger.error(f"Research report save failed: {e}")
        return False


# ═════════════════════════════════════════════════════════════════════════════════
# TELEGRAM REPORT
# ════════════════════════════════════════════════════════════════════════════════

def send_research_telegram(report: ResearchReport) -> bool:
    """Send research report via Telegram."""
    try:
        import os
        import urllib.request
        
        token = os.getenv("TELEGRAM_BOT_TOKEN", "")
        chat_id = os.getenv("TELEGRAM_CHAT_ID", "")
        if not token or not chat_id:
            return False
        
        lines = [f"🧠 <b>MONTHLY RESEARCH REPORT</b> — {report.date}", "", report.summary[:2000]]
        
        url = f"https://api.telegram.org/bot{token}/sendMessage"
        data = {
            "chat_id": chat_id,
            "text": "\n".join(lines),
            "parse_mode": "HTML",
        }
        
        req = urllib.request.Request(url, data=json.dumps(data).encode(), 
                                    headers={"Content-Type": "application/json"})
        urllib.request.urlopen(req, timeout=10)
        return True
    except Exception as e:
        logger.warning(f"Research Telegram failed: {e}")
        return False


# ═════════════════════════════════════════════════════════════════════════════════
# MAIN ENTRY POINT
# ════════════════════════════════════════════════════════════════════════════════

def run_monthly_research() -> ResearchReport:
    """Main entry point — called monthly (first Saturday)."""
    if not cfg_bool("engine_intelligence_enabled", True):
        logger.info("Engine Intelligence disabled — skipping research")
        return ResearchReport(date=str(date.today()), hypotheses=[], 
                            failed_postmortems=[], successful_patterns=[], 
                            regulatory_updates=[], summary="System disabled")
    
    logger.info("=" * 50)
    logger.info("MONTHLY RESEARCH AGENT STARTED")
    logger.info("=" * 50)
    
    report = generate_monthly_report()
    
    # Save report
    save_research_report(report)
    
    # Send Telegram
    send_research_telegram(report)
    
    logger.info(f"Research complete: {len(report.hypotheses)} hypotheses generated")
    
    return report


def trigger_research_on_quarantine(engine: str) -> list[Hypothesis]:
    """Trigger targeted research when an engine is quarantined."""
    intelligence = load_intelligence()
    engine_intel = intelligence.get("engines", {}).get(engine, {})
    postmortems = [{
        "engine": engine,
        "action": "QUARANTINE",
        "reason": f"Auto-quarantined by Drift Sentinel",
        "drift_details": engine_intel.get("meta", {}).get("last_drift_alert", {}),
    }]
    
    hypotheses = generate_hypotheses_from_postmortems(postmortems)
    save_hypotheses(hypotheses)
    
    return hypotheses


if __name__ == "__main__":
    import argparse
    ap = argparse.ArgumentParser(description="TradeOS v7 — Research Agent")
    ap.add_argument("--run", action="store_true", help="Run monthly research")
    ap.add_argument("--quarantine", help="Trigger research for quarantined engine")
    args = ap.parse_args()
    
    if args.quarantine:
        hyps = trigger_research_on_quarantine(args.quarantine)
        print(json.dumps([asdict(h) for h in hyps], indent=2, default=str))
    else:
        report = run_monthly_research()
        print(json.dumps(asdict(report), indent=2, default=str))