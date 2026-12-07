"""
VWAP reclaim — the one thing that works in the midday drift.

WHY VWAP AND NOT A MOVING AVERAGE
---------------------------------
VWAP is the volume-weighted average price since the open, so it is literally
the average price paid by everyone trading today. Institutional desks are
measured against it. That gives it a property no moving average has: it is a
level people are obliged to care about, which is why price returns to it and
why reclaiming it after losing it marks a genuine change of control.

THE SETUP
---------
Price opens strong, fades below VWAP during the drift, then reclaims it and
holds. The fade shakes out weak longs; the reclaim says the sellers who pushed
it under have been absorbed. Entry is on the reclaim, stop below the swing low
that formed under VWAP, target back toward the day's high.

WHY IT IS THE DRIFT STRATEGY
----------------------------
Between 11:00 and 13:30 volume decays and ranges compress. Breakout systems
generate their worst signals here because there is no flow behind a break. Mean
reversion to a level everyone watches is the behaviour that survives thin
conditions — the same thinness that makes breaks fail makes reversion reliable.

WHAT IT REFUSES
---------------
A reclaim inside a downtrend is a bounce, not a change of control. Requires the
stock to be positive on the day and holding above the previous close, so the
trade is "strong stock that dipped", not "weak stock that paused".
"""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent.parent))

from config import cfg_float, cfg_int
from swing.signals.engine_params import get_param
from intraday.session import DRIFT, PRIME, AFTERNOON
from intraday.strategies.base import (Setup, SymbolContext, confirmation_pct,
                                      risk_from_structure)


class VwapReclaim:
    name = "VWR"
    phases = (PRIME, DRIFT, AFTERNOON)

    def evaluate(self, ctx: SymbolContext, phase: str) -> Setup | None:
        if phase not in self.phases:
            return None
        if not (ctx.vwap and ctx.ltp and ctx.bars):
            return None

        lookback = get_param("VWR", "vwr_lookback_bars", 12)
        recent = ctx.bars[-lookback:]
        if len(recent) < 4:
            return None

        # The shape: price must have spent time BELOW vwap recently and be above
        # it now. Without the "spent time below" the trade is just "price is
        # above average", which is not a setup, it is a description.
        below = [b for b in recent if b.close < ctx.vwap]
        min_below = get_param("VWR", "vwr_min_bars_below", 3)
        if len(below) < min_below:
            return None
        if ctx.ltp <= ctx.vwap:
            return None

        # The reclaim must be recent, not something that happened several
        # bars back. Current bar must be above and the PRIOR bar below — the
        # crossing itself.
        #
        # FIXED 10-Aug-2026 (engine_scorecard: n=34, gross -0.059R, "NO EDGE —
        # signal problem"). The previous version of this check was strictly
        # looser than its own comment claimed: whenever the compound OR fired
        # for any reason OTHER than the last bar still being below VWAP, it
        # fell through to `any(b.close < ctx.vwap for b in recent[-4:-1])` —
        # true whenever ANY of the three bars before the last one was below
        # VWAP, which is almost always true given min_below already requires
        # 3+ below-VWAP bars in the wider 12-bar lookback. Traced by hand: a
        # bar sequence [98, 98, 99, 101, 102, 103] (VWAP=100) — a reclaim that
        # happened THREE bars ago — passed this gate every time, which is
        # exactly "chasing an established move", the failure mode the
        # docstring already names. A strict single-bar crossing is the only
        # check that matches what the comment has always said it does.
        if not (recent[-1].close > ctx.vwap and recent[-2].close < ctx.vwap):
            return None

        reclaim_pct = (ctx.ltp - ctx.vwap) / ctx.vwap * 100.0
        if reclaim_pct > get_param("VWR", "vwr_max_extension_pct", 0.45):
            return None                    # already extended past the level

        # ── AND A LOWER BOUND — 12-Aug-2026 ──────────────────────────────
        # Same one-sided-bound defect ORB, VCE and GAP all had: the reclaim
        # was capped from above and unbounded from below, so an entry one
        # paise over VWAP qualified. VWAP is also this setup's own
        # invalidation level, so such an entry opens INSIDE the band that
        # closes it — `_invalidated` cuts at vwap*(1-buffer), which would sit
        # above the entry. There is no structure width to scale against here
        # (VWAP is a line, not a range), so the floor is the invalidation
        # buffer itself — the one number that makes entry and exit agree.
        # See base.confirmation_pct().
        if reclaim_pct < confirmation_pct(0.0, 0.0):
            return None                    # touching VWAP, not reclaiming it

        # Context filter: only reclaim in a stock that is actually strong today.
        if ctx.prev_close and ctx.ltp < ctx.prev_close:
            return None
        if ctx.rs_vs_index_pct is not None and ctx.rs_vs_index_pct < 0:
            return None

        # Stop under the low made while below VWAP — that low is where the
        # sellers were, and losing it means they were not absorbed after all.
        swing_low = min(b.low for b in below) if below else min(b.low for b in recent)
        # The stop is STRUCTURAL and stays structural. When it is wider than
        # this engine can afford the setup is REFUSED, not re-priced onto a
        # level the structure never named -- base.risk_from_structure has the
        # measurement (pinned -0.5348R vs structural +0.0154R, n=1766).
        frame = risk_from_structure(
            ctx.ltp, swing_low * (1 - get_param("VWR", "vwr_stop_buffer_pct", 0.08) / 100.0),
            "LONG", max_risk_pct=get_param("VWR", "vwr_max_risk_pct", 0.90))
        if frame is None:
            return None
        stop, risk = frame.stop, frame.risk

        # Target the day's high — the level the stock already proved it can
        # reach — rather than an abstract multiple, falling back to R when the
        # high is too close to be worth the trip.
        #
        # FIXED 10-Aug-2026 (same engine_scorecard finding as the freshness
        # check above). This used to take whichever of the two was LARGER —
        # so on the common shape here, a reclaim as the SECOND, smaller leg
        # off a high already made earlier in the session, by_r (2R past the
        # current price) exceeds day_high and silently became the target: a
        # level the stock had never actually traded at, past a genuinely
        # proven one. exit_policy.py's `use_setup_target` rule exits AT this
        # field when reached — target it never touches is a trade that rides
        # the give-back guard down instead of banking the move it actually
        # had, which is this project's own recurring finding this session
        # ("profits are very small even for paper intraday"). Now day_high is
        # the target whenever it clears a minimum worthwhile distance; only
        # when the stock is already at/through its high — nothing proven left
        # to reach for — does the R-multiple stand in.
        by_r = ctx.ltp + risk * get_param("VWR", "vwr_target_r", 2.0)
        min_worthwhile = ctx.ltp + risk * get_param("VWR", "vwr_min_target_r", 1.0)
        if ctx.day_high and ctx.day_high * 1.001 >= min_worthwhile:
            target = ctx.day_high * 1.001
        else:
            target = by_r

        conf = 0.45
        vr = ctx.volume_ratio()
        if vr and vr > 1.0:
            conf += min(0.2, (vr - 1.0) * 0.2)
        if ctx.rs_vs_index_pct:
            conf += min(0.2, ctx.rs_vs_index_pct * 0.06)
        # ── "A QUICK FLUSH, NOT AN EXTENDED ONE" — 09-Sep-2026, was backwards.
        #
        # This bonus used to reward `len(below) >= min_below + 2` as "a
        # proper flush, not a one-bar dip". Decomposed against every TAKEN,
        # resolved VWR row (127 with a bars_below value): bars_below==3 (the
        # minimum this engine allows) wins 64.3% (n=14), 4 wins 40.0%
        # (n=10), then a clean, strong, roughly monotonic decay — 5:25.0%,
        # 7:16.7%, 8:22.2%, 9:9.1%, 11:18.2% (n=55, the largest single
        # bucket). The OLD condition paid its bonus to exactly the
        # population that performs worst. An extended stay below VWAP is
        # not conviction, it is a stock that has genuinely been weak for
        # longer — the reclaim is more often a dead-cat bounce than a real
        # change of control. (volume_ratio's own decomposition, by
        # contrast, showed a non-monotonic, thinner shape — moderate volume
        # winning, both low AND high volume worse — not safe to encode into
        # a directional bonus yet; left unchanged. See docs/FINDINGS.md,
        # 09-Sep-2026, for both decompositions in full.)
        if len(below) <= min_below + 1:
            conf += 0.08                   # a quick flush, not an extended one
        conf = round(min(0.92, conf), 2)

        return Setup(
            symbol=ctx.symbol, strategy=self.name, direction="LONG",
            entry=round(ctx.ltp, 2), stop=round(stop, 2), target=round(target, 2),
            confidence=conf,
            rationale=(f"Reclaimed VWAP {ctx.vwap:.2f} after {len(below)} bars below it; "
                       f"holding {reclaim_pct:.2f}% above"
                       + (f", volume {vr:.1f}×" if vr else "")),
            invalidation=(f"a close back under VWAP {ctx.vwap:.2f} — the reclaim failing "
                          f"means the sellers were not absorbed, and that is knowable "
                          f"before the stop at {stop:.2f}"),
            valid_phases=self.phases,
            meta={**frame.meta(), "vwap": round(ctx.vwap, 2), "bars_below": len(below),
                  "swing_low": round(swing_low, 2), "volume_ratio": vr,
                  # Instrument first, calibrate second (ORB's own
                  # retest_confirmed/measured_move_used precedent) — this
                  # confidence formula reads ctx.rs_vs_index_pct but never
                  # stored it, which is why bars_below could be decomposed
                  # against real outcomes 09-Sep-2026 and this could not.
                  "rs_vs_index_pct": ctx.rs_vs_index_pct},
        )
