#!/usr/bin/env python3
"""
TradeOS — OpenRouter Key Usage Checker
Usage: python -m tools.openrouter_usage
       or: tradeos openrouter-usage  (if added to entry points)
"""
import sys
import os
from pathlib import Path

# Ensure backend is on path
sys.path.insert(0, str(Path(__file__).parent.parent))

import requests
from config import AI_KEYS


def main() -> int:
    api_key = (AI_KEYS.get("openrouter") or os.getenv("OPENROUTER_API_KEY", "")).strip()
    if not api_key:
        print("❌ OPENROUTER_API_KEY not configured in system_config")
        return 1

    try:
        resp = requests.get(
            "https://openrouter.ai/api/v1/key",
            headers={"Authorization": f"Bearer {api_key}"},
            timeout=10,
        )
        resp.raise_for_status()
        data = resp.json().get("data", {})
    except Exception as e:
        print(f"❌ Failed to fetch key info: {e}")
        return 1

    # Extract fields
    label = data.get("label", "unknown")
    limit = data.get("limit")
    limit_remaining = data.get("limit_remaining")
    usage = data.get("usage", 0)
    usage_daily = data.get("usage_daily", 0)
    usage_weekly = data.get("usage_weekly", 0)
    usage_monthly = data.get("usage_monthly", 0)
    is_free_tier = data.get("is_free_tier", True)
    free_req = data.get("free_model_daily_requests", {})
    free_limit = free_req.get("limit", 0)
    free_used = free_req.get("used", 0)
    free_remaining = free_req.get("remaining", 0)

    # Output
    print(f"\n{'='*55}")
    print(f"  OpenRouter Key Usage — {label}")
    print(f"{'='*55}")
    print(f"  Free-tier status : {'YES' if is_free_tier else 'NO (paid tier active)'}")
    print(f"")
    print(f"  📊 Free-model daily quota")
    print(f"     Limit     : {free_limit:>6}")
    print(f"     Used      : {free_used:>6}")
    print(f"     Remaining : {free_remaining:>6}")
    print(f"     Usage     : {free_used/free_limit*100:>5.1f}%" if free_limit else "     Usage     : N/A")
    print(f"")
    print(f"  💰 Paid spend (USD)")
    print(f"     All-time  : ${usage:.4f}")
    print(f"     Monthly   : ${usage_monthly:.4f}")
    print(f"     Weekly    : ${usage_weekly:.4f}")
    print(f"     Daily     : ${usage_daily:.4f}")
    if limit is not None:
        print(f"     Key cap   : ${limit:.2f} ({'monthly' if data.get('limit_reset') == 'monthly' else data.get('limit_reset', '?')})")
        print(f"     Remaining : ${limit_remaining:.2f}")
    else:
        print(f"     Key cap   : unlimited")
    print(f"{'='*55}\n")

    # Quick health hint
    if free_remaining < 50:
        print("  ⚠️  Free quota running low — consider raising key cap or reducing calls")
    elif free_remaining < 200:
        print("  ℹ️  Free quota below 200 — monitor if running intensive pipelines")
    else:
        print("  ✅ Free quota healthy")

    return 0


if __name__ == "__main__":
    sys.exit(main())