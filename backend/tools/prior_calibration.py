"""
Do the priors mean what they say? Predicted mean R vs realized mean R, per engine.

READ-ONLY: no writes, no allocator state, no config changes.

WHY
---
Every allocation verdict is priced against a prior's mean_R. Nothing compares
that number with what the engine actually returned, so a prior can be
confidently wrong -- and a young sample over-represents fast winners (see
allocation.scoring._swing_bias_warning). This prints both sides, the sample
each rests on, and the gap, so a prior is trusted or not on evidence rather
than on its own stderr.

USAGE
    python -m tools.prior_calibration
    python -m tools.prior_calibration --days 90
"""
from __future__ import annotations

import argparse
import statistics
import sys
from collections import defaultdict
from datetime import timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent))

from loguru import logger
from config import get_supabase, today_ist, fetch_all

MIN_REALIZED = 5


def realized_r_by_engine(sb, days: int) -> dict[str, list[float]]:
    """Every closed trade's R, grouped by the same key the priors use."""
    since = (today_ist() - timedelta(days=days)).isoformat()
    rows = fetch_all(lambda: sb.table("closed_positions")
                     .select("framework,source,strategy,r_multiple,exit_date")
                     .gte("exit_date", since))
    out: dict[str, list[float]] = defaultdict(list)
    for r in rows:
        fw = (r.get("framework") or "SWING").upper()
        # `source` on this table is the broker label (paper / kite); the engine
        # that produced the trade is `strategy`. Preferring source here would
        # group every trade under "paper" and could never match a prior.
        src = r.get("strategy") or r.get("source")
        r_mult = r.get("r_multiple")
        if not src or r_mult is None:
            continue
        out[f"{fw}/{src}"].append(float(r_mult))
    return out


def main(days: int = 365) -> int:
    from allocation import scoring as S
    sb = get_supabase()
    priors = {**S.intraday_priors(sb), **S.swing_priors(sb)}
    realized = realized_r_by_engine(sb, days)

    print(f"\n  prior calibration · closed positions in the last {days} days")
    print(f"  {'engine':<36}{'n':>5}{'pred':>9}{'real':>9}{'err':>9}{'stderr':>9}")
    shown = 0
    for key in sorted(set(priors) | set(realized)):
        rr = realized.get(key) or []
        if len(rr) < MIN_REALIZED:
            continue
        p = priors.get(key)
        pred = p.mean_r if (p and p.usable) else None
        real = statistics.fmean(rr)
        se = (statistics.stdev(rr) / (len(rr) ** 0.5)) if len(rr) > 1 else float("nan")
        pred_s = f"{pred:+.3f}" if pred is not None else "-"
        err_s = f"{real - pred:+.3f}" if pred is not None else "no prior"
        print(f"  {key:<36}{len(rr):>5}{pred_s:>9}{real:>+9.3f}{err_s:>9}{se:>9.3f}")
        shown += 1

    if not shown:
        print(f"  nothing to compare yet — no engine has both a prior and "
              f">= {MIN_REALIZED} realized trades")
    print("\n  err = realized - predicted. A large |err| against a small stderr "
          "is a prior that does not describe its engine.\n")
    return 0


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--days", type=int, default=365)
    sys.exit(main(ap.parse_args().days))
