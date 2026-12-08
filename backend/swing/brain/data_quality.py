"""
TradeOS v7 — Data Quality Gates
================================
Pre-optimization validation gates for engine signals.

Prevents optimizer from running on corrupted/incomplete data.
Runs before every weekly optimization cycle.
"""

from __future__ import annotations

import sys
import json
from datetime import date, timedelta
from pathlib import Path
from typing import Any
from dataclasses import dataclass, asdict

sys.path.insert(0, str(Path(__file__).parent.parent.parent))

from loguru import logger
from config import get_supabase, cfg_bool
from swing.signals.engine_registry import load_intelligence, ALL_ENGINES


# ════════════════════════════════════════════════════════════════════════════════
# DATA STRUCTURES
# ═══════════════════════════════════════════════════════════════════════════════

@dataclass
class QualityGate:
    name: str
    passed: bool
    message: str
    severity: str  # INFO | WARNING | CRITICAL
    details: dict


# ════════════════════════════════════════════════════════════════════════════════
# QUALITY GATES
# ═══════════════════════════════════════════════════════════════════════════════

def check_signal_completeness(engine: str, days: int = 60) -> QualityGate:
    """Check if engine has sufficient signal coverage."""
    from config import get_supabase, fetch_all
    sb = get_supabase()
    end_date = date.today()
    start_date = end_date - timedelta(days=days)
    
    rows = fetch_all(lambda: sb.table("signal_log").select("date")
                              .eq("source", engine).gte("date", str(start_date))
                              .lte("date", str(end_date)))
    
    if not rows:
        return QualityGate("signal_completeness", False, f"No signals for {engine} in {days}d", "CRITICAL", {"signals": 0})
    
    # Count unique trading days
    unique_days = set(r["date"] for r in rows)
    expected_days = min(days, 45)  # ~45 trading days in 60 calendar days
    
    if len(unique_days) < expected_days * 0.8:
        return QualityGate("signal_completeness", False, f"Sparse signals: {len(unique_days)}/{expected_days} days", "WARNING", {"days_covered": len(unique_days), "expected": expected_days})
    
    return QualityGate("signal_completeness", True, f"{len(unique_days)} days covered", "INFO", {"days_covered": len(unique_days)})


def check_outcome_completeness(engine: str, days: int = 60) -> QualityGate:
    """Check if signals have outcome data."""
    from config import get_supabase, fetch_all
    sb = get_supabase()
    end_date = date.today()
    start_date = date.today() - timedelta(days=days)
    
    rows = fetch_all(lambda: sb.table("signal_log").select("outcome_category")
                              .eq("source", engine).gte("date", str(start_date))
                              .lte("date", str(end_date)))
    
    if not rows:
        return QualityGate("outcome_completeness", False, "No signals to check", "CRITICAL", {"signals": 0})
    
    total = len(rows)
    with_outcome = sum(1 for r in rows if r.get("outcome_category"))
    pct = with_outcome / total * 100
    
    if pct < 80:
        return QualityGate("outcome_completeness", False, f"Only {pct:.1f}% signals have outcomes", "WARNING", {"with_outcome": with_outcome, "total": total, "pct": pct})
    
    return QualityGate("outcome_completeness", True, f"{pct:.1f}% outcomes present", "INFO", {"pct": pct})


def check_param_stability(engine: str, days: int = 30) -> QualityGate:
    """Check if engine params have been stable (no excessive changes)."""
    from config import get_supabase, fetch_all
    sb = get_supabase()
    cutoff = str(date.today() - timedelta(days=days))
    
    # Check brain_proposals for ENGINE_PARAMETERS changes
    rows = sb.table("brain_proposals").select("created_at,proposed_value").eq("proposal_type", "ENGINE_PARAMETERS").ilike("target_key", f"%{engine}%").gte("created_at", cutoff).execute().data
    
    change_count = len([r for r in rows if r.get("status") == "APPLIED"])
    
    if change_count > 5:
        return QualityGate("param_stability", False, f"{change_count} param changes in {days}d — possible instability", "WARNING", {"changes": change_count})
    
    return QualityGate("param_stability", True, f"{change_count} changes in {days}d", "INFO", {"changes": change_count})


def check_regime_coverage(engine: str, days: int = 60) -> QualityGate:
    """Check if engine has signals across multiple regimes."""
    from config import get_supabase, fetch_all
    sb = get_supabase()
    end_date = date.today()
    start_date = end_date - timedelta(days=days)
    
    rows = fetch_all(lambda: sb.table("signal_log").select("computed_regime")
                              .eq("source", engine).gte("date", str(start_date))
                              .lte("date", str(end_date)))
    
    if not rows:
        return QualityGate("regime_coverage", False, "No signals", "CRITICAL", {"regimes": 0})
    
    regimes = set(r.get("computed_regime") for r in rows if r.get("computed_regime"))
    major_regimes = {"TRENDING", "RISK_ON", "NEUTRAL", "RECOVERING", "RISK_OFF"}
    covered = regimes & major_regimes
    
    if len(covered) < 3:
        return QualityGate("regime_coverage", False, f"Only {len(covered)} regimes covered: {covered}", "WARNING", {"regimes": list(covered)})
    
    return QualityGate("regime_coverage", True, f"{len(covered)} regimes covered", "INFO", {"regimes": list(covered)})


def check_outcome_distribution(engine: str, days: int = 60) -> QualityGate:
    """Check outcome distribution isn't degenerate (all wins or all losses)."""
    from config import get_supabase, fetch_all
    sb = get_supabase()
    end_date = date.today()
    start_date = end_date - timedelta(days=days)
    
    rows = fetch_all(lambda: sb.table("signal_log").select("outcome_category")
                              .eq("source", engine).gte("date", str(start_date))
                              .lte("date", str(end_date)))
    
    if not rows:
        return QualityGate("outcome_distribution", False, "No signals", "CRITICAL", {})
    
    outcomes = [r.get("outcome_category") for r in rows if r.get("outcome_category")]
    if not outcomes:
        return QualityGate("outcome_distribution", False, "No outcomes", "CRITICAL", {})
    
    wins = sum(1 for o in outcomes if o in ("WIN", "PARTIAL_WIN"))
    losses = sum(1 for o in outcomes if o in ("LOSS", "PARTIAL_LOSS"))
    total = len(outcomes)
    win_rate = wins / total
    
    if win_rate == 1.0 or win_rate == 0.0:
        return QualityGate("outcome_distribution", False, f"Degenerate outcomes: {win_rate:.0%} win rate", "CRITICAL", {"win_rate": win_rate})
    
    if win_rate > 0.9 or win_rate < 0.1:
        return QualityGate("outcome_distribution", False, f"Suspicious win rate: {win_rate:.1%}", "WARNING", {"win_rate": win_rate})
    
    return QualityGate("outcome_distribution", True, f"Win rate: {win_rate:.1%}", "INFO", {"win_rate": win_rate})


def check_data_freshness(engine: str, max_age_days: int = 3) -> QualityGate:
    """Check if latest signal data is fresh."""
    from config import get_supabase, fetch_all
    sb = get_supabase()
    
    row = sb.table("signal_log").select("date").eq("source", engine).order("date", desc=True).limit(1).execute().data
    
    if not row:
        return QualityGate("data_freshness", False, "No data", "CRITICAL", {})
    
    latest = row[0]["date"]
    age = (date.today() - date.fromisoformat(latest)).days
    
    if age > max_age_days:
        return QualityGate("data_freshness", False, f"Stale data: {age}d old", "WARNING", {"age_days": age, "latest": latest})
    
    return QualityGate("data_freshness", True, f"Fresh: {age}d old", "INFO", {"age_days": age})


# ════════════════════════════════════════════════════════════════════════════════
# MAIN VALIDATION
# ═══════════════════════════════════════════════════════════════════════════════

def run_quality_gates(engine: str = None) -> dict:
    """Run all quality gates for one engine or all engines."""
    engines = [engine] if engine else ALL_ENGINES
    results = {}
    
    for eng in engines:
        gates = [
            check_data_freshness(eng),
            check_signal_completeness(eng),
            check_outcome_completeness(eng),
            check_outcome_distribution(eng),
            check_regime_coverage(eng),
            check_param_stability(eng),
        ]
        
        critical = [g for g in gates if g.severity == "CRITICAL" and not g.passed]
        warnings = [g for g in gates if g.severity == "WARNING" and not g.passed]
        passed = [g for g in gates if g.passed]
        
        overall = "PASS" if not critical else "FAIL"
        
        results[eng] = {
            "overall": overall,
            "gates": [asdict(g) for g in gates],
            "critical_failures": len(critical),
            "warnings": len(warnings),
            "passed": len(passed),
        }
    
    return results


def validate_before_optimization() -> tuple[bool, list[str]]:
    """
    Run all quality gates before weekly optimization.
    Returns (can_proceed, blocking_reasons).
    """
    results = run_quality_gates()
    
    blocking = []
    for engine, result in results.items():
        if result["overall"] == "FAIL":
            failures = [g["name"] for g in result["gates"] if g["severity"] == "CRITICAL" and not g["passed"]]
            blocking.append(f"{engine}: {', '.join(failures)}")
    
    return len(blocking) == 0, blocking


if __name__ == "__main__":
    import argparse
    ap = argparse.ArgumentParser(description="TradeOS v7 — Data Quality Gates")
    ap.add_argument("--engine", help="Check specific engine")
    ap.add_argument("--all", action="store_true", help="Check all engines")
    ap.add_argument("--validate-opt", action="store_true", help="Run pre-optimization validation")
    args = ap.parse_args()
    
    if args.validate_opt:
        ok, blocks = validate_before_optimization()
        print(f"Optimization allowed: {ok}")
        if blocks:
            print("Blocking:", blocks)
    elif args.engine:
        result = run_quality_gates(args.engine)
        print(json.dumps(result, indent=2, default=str))
    elif args.all:
        results = run_quality_gates()
        print(json.dumps(results, indent=2, default=str))
    else:
        ap.print_help()