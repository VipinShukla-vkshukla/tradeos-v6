"""
Same-day re-entry policy after a close.

DISTINCT FROM TWO THINGS IT IS OFTEN CONFUSED WITH
--------------------------------------------------
* `reentry_mode` / REENTRY_SETUP in the swing signal pipeline is a SETUP
  QUALITY label (pulled back from a 30-day high, trend intact). It says
  nothing about whether the book already traded the name today.
* MULTI_LEG in closed_positions is bookkeeping: two round trips on one day
  merged into one outcome row.

This module answers the operational question: after a name closed today,
may the book put risk back into it, and at what size?

WHY NOT JUST BLOCK EVERYTHING
----------------------------
Measured on 954 closed rows (11-Dec-2026), same-framework same-day pairs are
rare (6 cases) and mixed: the second leg averaged +0.50R against -0.08R for
the first. A blanket block throws away genuine second attempts; a blanket
allow keeps revenge entries. The split that survives the evidence:
  - after a STOP, require time, a reclaim and a fresh edge, and take half size;
  - after a TARGET or a normal close, it is a new trade, not a retry;
  - always cap the day's realised loss in that name.

Swing is different by horizon: a multi-day thesis that is stopped the same
day was wrong on its own timeframe, so swing blocks same-day re-entry after
a stop outright (`swing_block_reentry_after_stop`).
"""

from __future__ import annotations

from datetime import datetime

from config import IST

# Exit reasons that mean the idea was stopped/defeated, rather than closed on
# a target, time or a regime trim.
STOP_LIKE = ("STOP", "INVALID", "TRAIL", "FAST_FAIL", "NEVER_WORKED")


def is_stop_like(row: dict) -> bool:
    """Did this closed leg end because the thesis was stopped/defeated?"""
    reason = str((row or {}).get("exit_reason") or "").upper()
    if any(k in reason for k in STOP_LIKE):
        return True
    try:
        return float((row or {}).get("r_multiple")
                     or (row or {}).get("realized_pnl") or 0) < 0
    except (TypeError, ValueError):
        return False


def minutes_since(ts, now: datetime | None = None) -> float | None:
    """Minutes since an ISO timestamp, or None when it cannot be read.

    None is deliberately NOT zero: a caller that cannot prove the elapsed
    time must not treat it as "long enough".
    """
    if not ts:
        return None
    try:
        dt = datetime.fromisoformat(str(ts).replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=IST)
    now = now or datetime.now(IST)
    return max(0.0, (now - dt.astimezone(IST)).total_seconds() / 60.0)


def reentry_verdict(rows: list[dict], ltp: float, direction: str = "LONG", *,
                    min_minutes: float = 30, max_retries: int = 1,
                    max_day_loss_r: float = 1.5, require_reclaim: bool = True,
                    size_mult: float = 0.5,
                    now: datetime | None = None) -> tuple[bool, str, float]:
    """May a name that closed today be re-entered, and at what size?

    `rows` are today's closed legs for ONE symbol, any order. Returns
    (allowed, reason, size_multiplier).

    Rules, in order:
      1. the day's realised R is already at/over -max_day_loss_r -> no;
      2. the last leg was not a stop -> yes at full size (a new trade);
      3. more stop legs than max_retries -> no;
      4. too soon since the stop -> no;
      5. price has not reclaimed the stopped level -> no;
      otherwise yes at `size_mult`.
    """
    rows = sorted(rows or [],
                  key=lambda r: str(r.get("closed_at") or r.get("exit_date") or ""))
    if not rows:
        return True, "no prior leg today", 1.0

    try:
        day_r = sum(float(r.get("r_multiple") or 0) for r in rows)
    except (TypeError, ValueError):
        day_r = 0.0
    if max_day_loss_r and day_r <= -abs(max_day_loss_r):
        return (False, f"day loss {day_r:+.2f}R at/over the "
                       f"{abs(max_day_loss_r):.2f}R cap", 0.0)

    last = rows[-1]
    if not is_stop_like(last):
        return True, "last close was not a stop", 1.0

    stops = [r for r in rows if is_stop_like(r)]
    retries_used = max(0, len(stops) - 1)
    if retries_used >= max(0, max_retries):
        return False, f"already retried {retries_used}x today", 0.0

    mins = minutes_since(last.get("closed_at") or last.get("exit_date"), now)
    if mins is None or mins < min_minutes:
        shown = "?" if mins is None else f"{mins:.0f}"
        return False, f"only {shown} min since the stop (need {min_minutes:.0f})", 0.0

    if require_reclaim:
        try:
            px = float(last.get("exit_price"))
        except (TypeError, ValueError):
            px = None
        if px is None:
            return False, "stop price unknown, cannot confirm a reclaim", 0.0
        if str(direction or "LONG").upper() == "SHORT":
            if float(ltp) > px:
                return False, f"{ltp} has not reclaimed the stop {px} (short)", 0.0
        elif float(ltp) < px:
            return False, f"{ltp} has not reclaimed the stop {px}", 0.0

    return (True, f"retry after {mins:.0f} min, stop reclaimed, "
                  f"day {day_r:+.2f}R", size_mult)
