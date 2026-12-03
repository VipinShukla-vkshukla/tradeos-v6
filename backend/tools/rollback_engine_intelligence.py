"""
TradeOS v7 — Engine Intelligence Rollback Tool
===============================================
One-click rollback of ENGINE_INTELLIGENCE_v2 changes.

Usage:
    python -m tools.rollback_engine_intelligence --to-previous
    python -m tools.rollback_engine_intelligence --to-version 2026-12-03
    python -m tools.rollback_engine_intelligence --engine ORB --to-previous
    python -m tools.rollback_engine_intelligence --list-history
    python -m tools.rollback_engine_intelligence --diff 2026-12-03 2026-12-04
"""

from __future__ import annotations

import sys
import json
import argparse
from datetime import date, datetime, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent))

from loguru import logger
from config import get_supabase
from swing.signals.engine_registry import load_intelligence, save_intelligence

# ═══════════════════════════════════════════════════════════════════════════════
# ROLLBACK LOGIC
# ═══════════════════════════════════════════════════════════════════════════════

def get_rollback_history(engine: str | None = None, days: int = 30) -> list[dict]:
    """Get rollback history from brain_proposals."""
    sb = get_supabase()
    cutoff = str(date.today() - timedelta(days=days))
    
    query = sb.table("brain_proposals").select(
        "id,proposal_type,target_key,current_value,proposed_value,rollback_value,"
        "status,applied_at,engine,high_impact"
    ).gte("created_at", cutoff).order("created_at", desc=True)
    
    if engine:
        # Filter by engine in target_key or rationale
        query = query.ilike("target_key", f"%{engine}%")
    
    rows = query.execute().data
    return rows or []


def list_rollback_history(engine: str | None = None, days: int = 30) -> None:
    """Print rollback history."""
    history = get_rollback_history(engine, days)
    
    if not history:
        print("No rollback history found")
        return
    
    print(f"\n{'='*100}")
    print(f"ROLLBACK HISTORY (last {days} days" + (f" for {engine}" if engine else "") + ")")
    print(f"{'='*100}")
    
    for h in history:
        status_emoji = {"APPLIED": "✅", "REJECTED": "❌", "ROLLED_BACK": "🔄", "PENDING": "⏳"}.get(h.get("status", ""), "❓")
        impact = " 🔥" if h.get("high_impact") else ""
        print(f"\n{status_emoji} ID:{h['id']} | {h.get('proposal_type','?')} | {h.get('status','?')}{impact}")
        print(f"   Target: {h.get('target_key','?')}")
        print(f"   Applied: {h.get('applied_at','?')}")
        
        # Show what changed
        try:
            old = json.loads(h.get("current_value") or "{}")
            new = json.loads(h.get("proposed_value") or "{}")
            changes = []
            for k, v in new.items():
                if old.get(k) != v:
                    changes.append(f"{k}: {old.get(k)} → {v}")
            if changes:
                print(f"   Changes: {', '.join(changes[:5])}{'...' if len(changes) > 5 else ''}")
        except:
            pass


def rollback_to_previous(engine: str | None = None) -> bool:
    """
    Rollback to the most recent previous version.
    If engine specified, rollback only that engine's params.
    """
    sb = get_supabase()
    
    # Find the most recent APPLIED proposal
    query = sb.table("brain_proposals").select("*").eq("status", "APPLIED").order("applied_at", desc=True).limit(1)
    
    if engine:
        query = query.ilike("target_key", f"%{engine}%")
    
    rows = query.execute().data
    if not rows:
        logger.error("No previous APPLIED proposal found to rollback")
        return False
    
    latest = rows[0]
    rollback_value = json.loads(latest.get("rollback_value") or "{}")
    target_key = latest.get("target_key", "")
    proposal_type = latest.get("proposal_type", "")
    
    logger.info(f"Rolling back {target_key} from {latest.get('applied_at')}")
    logger.info(f"Rollback value: {json.dumps(rollback_value, indent=2)}")
    
    # Apply rollback based on proposal type
    if proposal_type == "ENGINE_PARAMETERS":
        return rollback_engine_params(engine or extract_engine_from_key(target_key), rollback_value)
    elif proposal_type == "ENGINE_LIFECYCLE":
        return rollback_engine_lifecycle(extract_engine_from_key(target_key), rollback_value)
    elif proposal_type == "ENGINE_INTELLIGENCE_FULL":
        return rollback_full_intelligence(rollback_value)
    
    logger.error(f"Unknown proposal type: {proposal_type}")
    return False


def extract_engine_from_key(target_key: str) -> str | None:
    """Extract engine name from target_key like 'engine_intelligence_v2.engines.ORB.entry_params'"""
    parts = target_key.split(".")
    for i, part in enumerate(parts):
        if part == "engines" and i + 1 < len(parts):
            return parts[i + 1]
    return None


def rollback_engine_params(engine: str, rollback_value: dict) -> bool:
    """Rollback a single engine's entry_params."""
    try:
        intelligence = load_intelligence()
        if engine in intelligence.get("engines", {}):
            intelligence["engines"][engine]["entry_params"] = rollback_value
            intelligence["meta"]["last_optimized"] = str(date.today())
            
            if save_intelligence(intelligence):
                logger.success(f"Rolled back {engine} entry_params")
                
                # Log rollback to brain_proposals
                sb = get_supabase()
                sb.table("brain_proposals").insert({
                    "analysis_run_id": f"rollback_{date.today()}",
                    "proposal_type": "ENGINE_PARAMETERS_ROLLBACK",
                    "target_key": f"engine_intelligence_v2.engines.{engine}.entry_params",
                    "current_value": json.dumps(intelligence["engines"][engine].get("entry_params", {})),
                    "proposed_value": json.dumps(rollback_value),
                    "rationale": f"Manual rollback of {engine} params",
                    "status": "ROLLED_BACK",
                    "source": "rollback_tool",
                    "priority": 1,
                    "high_impact": True,
                }).execute()
                
                return True
        return False
    except Exception as e:
        logger.error(f"Rollback failed: {e}")
        return False


def rollback_engine_lifecycle(engine: str, rollback_value: dict) -> bool:
    """Rollback engine lifecycle state."""
    try:
        intelligence = load_intelligence()
        if engine in intelligence.get("engines", {}):
            old_lifecycle = intelligence["engines"][engine].get("lifecycle")
            intelligence["engines"][engine]["lifecycle"] = rollback_value.get("lifecycle", "ACTIVE")
            intelligence["meta"]["last_optimized"] = str(date.today())
            
            if save_intelligence(intelligence):
                logger.success(f"Rolled back {engine} lifecycle: {old_lifecycle} → {intelligence['engines'][engine]['lifecycle']}")
                return True
        return False
    except Exception as e:
        logger.error(f"Lifecycle rollback failed: {e}")
        return False


def rollback_full_intelligence(rollback_value: dict) -> bool:
    """Rollback entire ENGINE_INTELLIGENCE_v2."""
    try:
        if save_intelligence(rollback_value):
            logger.success("Full ENGINE_INTELLIGENCE_v2 rollback complete")
            return True
        return False
    except Exception as e:
        logger.error(f"Full rollback failed: {e}")
        return False


def rollback_to_version(target_date: str, engine: str | None = None) -> bool:
    """Rollback to state as of target_date."""
    sb = get_supabase()
    
    # Find proposal applied on or before target_date
    query = sb.table("brain_proposals").select("*").eq("status", "APPLIED").lte("applied_at", target_date).order("applied_at", desc=True).limit(1)
    
    if engine:
        query = query.ilike("target_key", f"%{engine}%")
    
    rows = query.execute().data
    if not rows:
        logger.error(f"No applied proposal found on or before {target_date}")
        return False
    
    latest = rows[0]
    rollback_value = json.loads(latest.get("rollback_value") or "{}")
    target_key = latest.get("target_key", "")
    proposal_type = latest.get("proposal_type", "")
    
    logger.info(f"Rolling back to {target_date}: {target_key} from {latest.get('applied_at')}")
    
    if proposal_type == "ENGINE_PARAMETERS":
        return rollback_engine_params(engine or extract_engine_from_key(target_key), json.loads(latest.get("rollback_value") or "{}"))
    elif proposal_type == "ENGINE_LIFECYCLE":
        return rollback_engine_lifecycle(extract_engine_from_key(target_key), json.loads(latest.get("rollback_value") or "{}"))
    
    return False


def diff_versions(date1: str, date2: str, engine: str | None = None) -> None:
    """Show diff between two dates."""
    sb = get_supabase()
    
    # Get state as of date1
    q1 = sb.table("brain_proposals").select("*").eq("status", "APPLIED").lte("applied_at", date1).order("applied_at", desc=True).limit(1)
    # Get state as of date2
    q2 = sb.table("brain_proposals").select("*").eq("status", "APPLIED").lte("applied_at", date2).order("applied_at", desc=True).limit(1)
    
    if engine:
        q1 = q1.ilike("target_key", f"%{engine}%")
        q2 = q2.ilike("target_key", f"%{engine}%")
    
    r1 = q1.execute().data
    r2 = q2.execute().data
    
    if not r1 or not r2:
        print("Could not find both versions")
        return
    
    v1 = json.loads(r1[0].get("proposed_value") or "{}")
    v2 = json.loads(r2[0].get("proposed_value") or "{}")
    
    print(f"\nDIFF: {date1} → {date2}")
    print(f"{'='*60}")
    
    all_keys = set(v1.keys()) | set(v2.keys())
    for k in sorted(all_keys):
        if v1.get(k) != v2.get(k):
            print(f"  {k}: {v1.get(k)} → {v2.get(k)}")


# ═══════════════════════════════════════════════════════════════════════════════
# CLI
# ═══════════════════════════════════════════════════════════════════════════════

def main():
    parser = argparse.ArgumentParser(description="Engine Intelligence Rollback Tool")
    parser.add_argument("--to-previous", action="store_true", help="Rollback to previous version")
    parser.add_argument("--to-version", type=str, help="Rollback to specific date (YYYY-MM-DD)")
    parser.add_argument("--engine", type=str, help="Specific engine to rollback (e.g., ORB)")
    parser.add_argument("--list-history", action="store_true", help="List rollback history")
    parser.add_argument("--days", type=int, default=30, help="Days of history to show")
    parser.add_argument("--diff", nargs=2, metavar=("DATE1", "DATE2"), help="Diff between two dates")
    
    args = parser.parse_args()
    
    if args.list_history:
        list_rollback_history(args.engine, args.days)
    elif args.diff:
        diff_versions(args.diff[0], args.diff[1], args.engine)
    elif args.to_version:
        rollback_to_version(args.to_version, args.engine)
    elif args.to_previous:
        rollback_to_previous(args.engine)
    else:
        parser.print_help()


if __name__ == "__main__":
    main()