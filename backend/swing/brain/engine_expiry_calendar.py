"""
TradeOS v7 — F&O Expiry Calendar Agent (Phase 5 Readiness §4.2)
===================================================================
Daily agent that maintains exact F&O expiry dates from NSE calendar.

Phase 4's day-type flag (expiry vs non-expiry) is a heuristic with known 
1–3 session error on the monthly flag. Phase 5's per-regime conditioning
and per-day-type priors need exact expiry dates.

This agent:
1. Fetches official F&O expiry calendar from NSE or computes from rules
2. Stores exact expiry dates in Supabase (expiry_calendar table)
3. Updates regime embeddings with days_to_expiry feature
4. Provides exact expiry proximity for per-day-type priors
"""

from __future__ import annotations

import json
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any, Dict, List, Optional

import sys
sys.path.insert(0, str(Path(__file__).parent.parent.parent))

from loguru import logger
from config import get_supabase, cfg_bool, cfg_int

from swing.brain.engine_agent_base import EngineAgentBase


class EngineExpiryCalendarAgent(EngineAgentBase):
    """
    F&O Expiry Calendar Agent.
    
    Maintains exact NSE F&O expiry dates (weekly + monthly) with adjustments
    for holidays. NSE F&O expiries are the last Thursday of each month for
    monthly expiries, and every Thursday for weekly expiries (unless holiday).
    
    Outputs: exact expiry dates in Supabase, days_to_expiry in regime embeddings.
    """
    
    AGENT_NAME = "engine_expiry_calendar"
    SCHEDULE_SECONDS = 86400  # Daily (run once after market close)
    REQUIRES_INTELLIGENCE_ENABLED = True
    
    def _execute(self) -> dict:
        """Main execution: compute expiries, store in Supabase, update embeddings."""
        if not cfg_bool("expiry_calendar_enabled", True):
            return {"status": "disabled", "reason": "expiry_calendar_enabled=false"}
        
        try:
            # 1. Compute expiries for next 3 months
            expiries = self._compute_expiries(months_ahead=3)
            
            # 2. Store in Supabase
            stored = self._store_expiries(expiries)
            
            # 3. Update regime embeddings with days_to_expiry
            embeddings_updated = self._update_expiry_features(expiries)
            
            # 4. Update intelligence
            intel_updated = self._update_intelligence(expiries)
            
            return {
                "status": "success",
                "expiries_computed": len(expiries),
                "expiries_stored": stored,
                "embeddings_updated": embeddings_updated,
                "intelligence_updated": intel_updated,
                "next_expiry": expiries[0]["date"] if expiries else None,
                "timestamp": datetime.now().isoformat(),
            }
            
        except Exception as e:
            logger.error(f"Expiry calendar agent failed: {e}")
            return {"status": "error", "error": str(e)}
    
    def _compute_expiries(self, months_ahead: int = 3) -> List[Dict]:
        """Compute F&O expiry dates for next N months."""
        from config import today_ist
        
        today = today_ist()
        expiries = []
        
        # Get NSE holidays for adjustments
        holidays = self._fetch_nse_holidays()
        holiday_set = set(holidays)
        
        for month_offset in range(months_ahead + 1):
            # Compute first day of target month
            target_year = today.year + ((today.month + month_offset - 1) // 12)
            target_month = ((today.month + month_offset - 1) % 12) + 1
            
            # Monthly expiry: Last Thursday of the month
            monthly_expiry = self._get_last_thursday(target_year, target_month, holiday_set)
            if monthly_expiry and monthly_expiry >= today:
                expiries.append({
                    "date": monthly_expiry.isoformat(),
                    "type": "MONTHLY",
                    "year": target_year,
                    "month": target_month,
                    "days_to_expiry": (monthly_expiry - today).days,
                })
            
            # Weekly expiries: Every Thursday (adjusted for holidays)
            weeklies = self._get_weekly_expiries(target_year, target_month, holiday_set, today)
            for w in weeklies:
                if w >= today:
                    expiries.append({
                        "date": w.isoformat(),
                        "type": "WEEKLY",
                        "year": target_year,
                        "month": target_month,
                        "days_to_expiry": (w - today).days,
                    })
        
        # Sort by date
        expiries.sort(key=lambda x: x["date"])
        return expiries
    
    def _get_last_thursday(self, year: int, month: int, holidays: set) -> Optional[date]:
        """Get last Thursday of month, adjusted for holidays."""
        # Find first day of next month, subtract 1 day to get last day of target month
        if month == 12:
            next_month_first = date(year + 1, 1, 1)
        else:
            next_month_first = date(year, month + 1, 1)
        
        last_day = next_month_first - timedelta(days=1)
        
        # Find last Thursday
        # weekday(): Monday=0, Thursday=3
        days_back = (last_day.weekday() - 3) % 7
        last_thursday = last_day - timedelta(days=days_back)
        
        # Adjust for holidays (move to previous trading day)
        while last_thursday in holidays or last_thursday.weekday() >= 5:
            last_thursday -= timedelta(days=1)
        
        return last_thursday
    
    def _get_weekly_expiries(self, year: int, month: int, holidays: set, start_date: date) -> List[date]:
        """Get all weekly (Thursday) expiries in a month."""
        weeklies = []
        
        # First day of month
        first_day = date(year, month, 1)
        
        # Find first Thursday
        days_to_thursday = (3 - first_day.weekday()) % 7
        first_thursday = first_day + timedelta(days=days_to_thursday)
        
        # Iterate Thursdays in month
        current = first_thursday
        while current.month == month:
            # Adjust for holidays
            expiry_date = current
            while expiry_date in holidays or expiry_date.weekday() >= 5:
                expiry_date -= timedelta(days=1)
            
            if expiry_date >= start_date:
                weeklies.append(expiry_date)
            
            current += timedelta(days=7)
        
        return weeklies
    
    def _fetch_nse_holidays(self) -> List[date]:
        """Fetch NSE trading holidays from nse_holidays table."""
        try:
            sb = get_supabase()
            rows = sb.table("nse_holidays").select("date").execute().data or []
            holidays = []
            for r in rows:
                try:
                    d = r.get("date")
                    if d:
                        holidays.append(date.fromisoformat(d))
                except Exception:
                    pass
            return holidays
        except Exception as e:
            logger.warning(f"Failed to fetch NSE holidays: {e}")
            return []
    
    def _store_expiries(self, expiries: List[Dict]) -> int:
        """Store expiry dates in Supabase expiry_calendar table."""
        try:
            sb = get_supabase()
            stored = 0
            
            for exp in expiries:
                result = sb.table("expiry_calendar").upsert({
                    "date": exp["date"],
                    "type": exp["type"],
                    "year": exp["year"],
                    "month": exp["month"],
                    "days_to_expiry": exp["days_to_expiry"],
                    "created_at": datetime.now().isoformat(),
                }, on_conflict="date,type").execute()
                
                if result.data:
                    stored += 1
            
            return stored
            
        except Exception as e:
            logger.error(f"Failed to store expiries: {e}")
            return 0
    
    def _update_expiry_features(self, expiries: List[Dict]) -> int:
        """Update regime embeddings with days_to_expiry feature."""
        try:
            sb = get_supabase()
            
            # For each engine, update regime_embedding with days_to_next_expiry
            # This is used by the allocator and regime embedding agent
            
            # Find nearest monthly and weekly expiries
            today = date.today()
            monthly_expiries = [e for e in expiries if e["type"] == "MONTHLY" and date.fromisoformat(e["date"]) >= today]
            weekly_expiries = [e for e in expiries if e["type"] == "WEEKLY" and date.fromisoformat(e["date"]) >= today]
            
            next_monthly = monthly_expiries[0] if monthly_expiries else None
            next_weekly = weekly_expiries[0] if weekly_expiries else None
            
            # Update intraday_market_context with expiry proximity
            context_data = {
                "days_to_monthly_expiry": next_monthly["days_to_expiry"] if next_monthly else 999,
                "days_to_weekly_expiry": next_weekly["days_to_expiry"] if next_weekly else 999,
                "is_expiry_week": next_weekly["days_to_expiry"] <= 5 if next_weekly else False,
                "is_monthly_expiry_week": next_monthly["days_to_expiry"] <= 5 if next_monthly else False,
            }

            # `timestamp` is deliberately NOT written. The table's schema
            # makes it a GENERATED column, so any non-DEFAULT value is
            # rejected (428C9: "cannot insert a non-DEFAULT value into column
            # timestamp") and the whole upsert fails. The earlier comment
            # here claimed it was merely DEFAULT NOW() and wrote it anyway;
            # that is why this errored twice on 2026-12-10. Postgres fills it
            # itself.
            
            sb.table("intraday_market_context").upsert(context_data).execute()
            
            return 1
            
        except Exception as e:
            logger.warning(f"Failed to update expiry features: {e}")
            return 0
    
    def _update_intelligence(self, expiries: List[Dict]) -> bool:
        """Update ENGINE_INTELLIGENCE_v2 with expiry calendar data."""
        try:
            intel = self._load_intelligence()
            
            if "meta" not in intel:
                intel["meta"] = {}
            
            intel["meta"]["expiry_calendar"] = {
                "expiries": expiries[:10],  # Next 10 expiries
                "next_monthly_expiry": next((e for e in expiries if e["type"] == "MONTHLY"), None),
                "next_weekly_expiry": next((e for e in expiries if e["type"] == "WEEKLY"), None),
                "total_expiries_tracked": len(expiries),
                "last_updated": datetime.now().isoformat(),
            }
            
            return self._save_intelligence(intel)
            
        except Exception as e:
            logger.error(f"Failed to update intelligence with expiries: {e}")
            return False


# ════════════════════════════════════════════════════════════════════════════════
# ENTRY POINT
# ════════════════════════════════════════════════════════════════════════════════

def main():
    import argparse
    parser = argparse.ArgumentParser(description="F&O Expiry Calendar Agent")
    parser.add_argument("--once", action="store_true", help="Run once and exit")
    args = parser.parse_args()
    
    agent = EngineExpiryCalendarAgent()
    
    if args.once:
        result = agent.run_once()
        print(f"Result: {result}")
    else:
        agent.run_continuous()


if __name__ == "__main__":
    main()