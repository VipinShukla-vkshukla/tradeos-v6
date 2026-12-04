"""
Diagnose database schema and data state.
Run: python diagnose_schema.py
"""
import sys
import os
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from config import get_supabase

sb = get_supabase()

def safe_select(table, columns="*", limit=5, order_col=None, desc=False):
    try:
        query = sb.table(table).select(columns)
        if order_col:
            query = query.order(order_col, desc=desc)
        result = query.limit(limit).execute()
        return result.data or []
    except Exception as e:
        return f"ERROR: {e}"

print("=" * 60)
print("DATABASE SCHEMA DIAGNOSIS")
print("=" * 60)

# Check all tables
tables = ['signal_log', 'closed_positions', 'allocation_decisions', 'market_news', 
          'market_regime', 'fii_dii', 'open_positions', 'nse_holidays', 'intraday_setups']

for table in tables:
    print(f"\n--- {table} ---")
    result = safe_select(table, "*", limit=3)
    if isinstance(result, str):
        print(f"  {result}")
    elif result:
        print(f"  Rows: {len(result)}, Columns: {list(result[0].keys())}")
        for r in result[:2]:
            print(f"  {r}")
    else:
        print("  Empty")

print("\n" + "=" * 60)
print("DATE STALENESS CHECK")
print("=" * 60)

# Check market_regime latest date
result = sb.table('market_regime').select('date, computed_regime, india_vix').order('date', desc=True).limit(5).execute()
if result.data:
    print("market_regime latest dates:")
    for r in result.data:
        print(f"  {r.get('date')} | regime={r.get('computed_regime')} | vix={r.get('india_vix')}")
else:
    print("market_regime: empty")

# Check closed_positions latest exit_date
result = sb.table('closed_positions').select('exit_date').order('exit_date', desc=True).limit(5).execute()
if result.data:
    print("\nclosed_positions latest exit_dates:")
    for r in result.data:
        print(f"  {r.get('exit_date')}")
else:
    print("closed_positions: empty")

# Check signal_log latest date
result = sb.table('signal_log').select('date').order('date', desc=True).limit(5).execute()
if result.data:
    print("\nsignal_log latest dates:")
    for r in result.data:
        print(f"  {r.get('date')}")
else:
    print("signal_log: empty")

print("\n" + "=" * 60)
print("AGENT HEARTBEATS")
print("=" * 60)
result = sb.table('agent_heartbeats').select('agent_name, status, last_run, consecutive_failures, total_runs').order('last_run', desc=True).limit(20).execute()
if result.data:
    for r in result.data:
        print(f"  {r.get('agent_name'):<30} | {r.get('status'):<10} | {r.get('last_run')} | runs={r.get('total_runs')} | fails={r.get('consecutive_failures')}")
else:
    print("agent_heartbeats: empty - no agents have run yet")