"""
The intraday decision loop.

Reuses the EXISTING decision logic rather than reimplementing it:

    control.position_lifecycle.evaluate_exit   exits, partials, trailing, time stop
    analysis.trade_decision.decide             entries, R:R, chase limits
    analysis.portfolio_constraints             sector caps and sizing

That reuse is the single most important design decision in this package. A
second copy of the exit rules would drift from the first — this project has
already been through exactly that, with three divergent copies of the R:R model
producing three different answers for the same stock on the same day. The
intraday loop must reach the SAME verdict as the evening pipeline given the same
inputs, or neither can be trusted.

What is genuinely new here is only: when to look, and what to do about it.
"""

from __future__ import annotations

import json
import sys
import threading
import time
from datetime import datetime, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent))

from loguru import logger

# The daemon and the batch path in control/position_lifecycle.py are two callers
# of one decision function; two hand-maintained whitelists is how they drifted.
# EXIT_SQUAREOFF is the only action genuinely intraday-only — the 15:15 forced
# flat has no swing equivalent.
from control.exit_rules import EXIT_ACTIONS_SELL

DAEMON_EXIT_ACTIONS = EXIT_ACTIONS_SELL + ("EXIT_SQUAREOFF",)
from config import (IST, get_supabase, cfg, cfg_bool, cfg_int, cfg_float,
                    today_ist, fetch_all, db_retry)
from swing.compute.swap_recommendations import (generate_swap_proposals,
                                                SwapProposalStore)
from swing.compute.portfolio_reoptimizer import reoptimize_portfolio
from swing.compute.swap_execution import execute_pending_swaps
from intraday.config import (is_market_open, gtt_enabled, orders_enabled,
                             autonomy_phase)
from intraday.notifier import Notifier, Action
from intraday import direction as D
from logs.intraday_formatter import log_refusal, record_refusal


def _mirror_intraday_regime(sb, state: str) -> None:
    """
    Publish the intraday index state for the dashboard's second regime badge.

    Observation-only: no trading code reads this key, and this function is
    called ONLY on a state transition — a handful of writes per session, not
    one per 15-second cycle. Uses an existing key/value table (no migration)
    and fails silently so a visibility nicety can never break an entry cycle.
    """
    try:
        sb.table("system_config").upsert({
            "key": "intraday_market_regime",
            "value": state,
            "updated_at": datetime.now(IST).isoformat(),
        }).execute()
    except Exception:
        pass


def _intraday_may_join_swing_holding(other: dict | None, direction: str) -> bool:
    """
    True if an INTRADAY setup may proceed despite the name being held elsewhere.

    Layered UNDER `one_framework_per_symbol`, which stays the master invariant
    and is unaffected by this: the SWING side of `_other_framework_holding`
    (evaluate_candidates, standing down when INTRADAY already holds a name)
    keeps refusing unconditionally, exactly as before. This only narrows the
    INTRADAY side of the same check — the one that used to refuse
    unconditionally whenever SWING got to a name first.

    A SHORT is refused regardless of the switch: shorting a name the swing
    book is long reintroduces the "two exit ladders that contradict each
    other" risk DESIGN_NOTES.md #1 warns about, and is not what
    `intraday_allow_swing_held_symbols` is for. Only a SWING holding is ever
    joinable — a name INTRADAY itself already holds is a different case
    (duplicate entry) this function has no opinion on.
    """
    if other is None:
        return True
    if (other.get("framework") or "SWING").upper() != "SWING":
        return False
    if D.is_short(direction):
        return False
    return cfg_bool("intraday_allow_swing_held_symbols", True)


def _legacy_rank_gate_blocks(here_total: float, field_totals: list[float],
                             keep: int, alloc_live_swing: bool) -> bool:
    """
    True if entry_ranking's own top-N gate should veto this swing candidate.

    Built 04-Aug-2026 as swing's ONLY ranking — "which of today's buyable
    plans deserves the day's limited entries" (entry_ranking.py's own
    docstring), reading final_score/AI-tier/timing/sector, over the day's
    full candidate field. `swing_assignment`'s reservation mechanism, wired
    live 07-Aug, now does the equivalent job over a DIFFERENT field (edge —
    engine-family + regime-bucket historical R, cost-netted) and nothing
    ties the two rankings' winners together.

    Confirmed against real data the day this was found: the allocator's
    edge-ranked TAKE winners (HEG, ACE, CHALET) were not in entry_ranking's
    top-6 by score that same day, and the one candidate that WAS rank-
    eligible (PIDILITIND) never had a high enough edge to win an allocator
    slot. Both gates individually correct; together, on 07-Aug, they
    admitted nothing — swing_max_new_per_day=3 logged "3 to take" from the
    allocator on nearly every cycle and still finished the session at 0/3
    entries used.

    So: once the allocator is the live veto, its own ranking already
    answered this question, and re-asking it here over an unrelated field is
    not a second opinion — it never engages. This gate is the fallback for
    whenever the allocator is off or still shadow-only, exactly the role it
    has always had.
    """
    if alloc_live_swing:
        return False
    if not keep:
        return False
    return here_total < field_totals[keep - 1]


def _research_mode() -> bool:
    from execution.gates import swing_research_mode
    return swing_research_mode()


def _rank_floor_blocks(here_total: float, floor: float) -> bool:
    """
    True if this plan's own composite score is below the absolute floor.

    F-43, 20-Aug-2026. Distinct from `_legacy_rank_gate_blocks` above on
    purpose: that gate is RELATIVE to today's field and is switched off
    once the allocator is live, because the allocator's edge is then the
    ranking that matters. This one is not relative to anything and does not
    defer to the allocator — edge answers "better than what else arrived
    this cycle", not "is this plan any good on its own terms", and nothing
    else asked the second question before an order could be placed.
    TRAVELFOOD entered 14-Aug at rank -16 through exactly this gap: it was
    outside the top swing_alert_top_n contenders, so act_on_candidates()
    sent it straight to the order path with no rank check of any kind.
    """
    return here_total < floor


def _zone_aware_slip_bps(ltp: float, zone_low, zone_high,
                         tight_bps: float, wide_bps: float) -> float:
    """
    Pure. Phase 3a of the swing framework evolution blueprint, 26-Aug-2026.

    A flat `swing_entry_slip_bps` pays the same premium whether `ltp` sits
    at the favourable edge of the plan's own entry zone (plenty of runway
    left, no reason to pay up) or right at the unfavourable edge next to
    `max_entry` (no room left to be patient — this IS the last defensible
    price). RKFORGE-shaped complaint: the chase re-quoted a fresh price
    every cycle regardless of where in the zone it stood.

    `zone_position` is 0.0 at `zone_low` (most favourable) and 1.0 at
    `zone_high` (least favourable, closest to `max_entry`), clamped so a
    price that has drifted outside the zone still returns a sane bound
    rather than an extrapolated one. A missing or degenerate zone
    (`zone_high <= zone_low`, or either absent) falls back to `wide_bps`
    unconditionally — today's flat behaviour is the safe default when the
    zone itself cannot be trusted, not a guess.
    """
    if not zone_low or not zone_high or zone_high <= zone_low:
        return wide_bps
    zone_position = (ltp - zone_low) / (zone_high - zone_low)
    zone_position = max(0.0, min(1.0, zone_position))
    return tight_bps + (wide_bps - tight_bps) * zone_position


def _swing_alert_kind(verdict: dict | None, room: bool) -> tuple[str, bool]:
    """
    What Action.kind a swing entry alert should carry, given this cycle's
    allocator verdict — 26-Aug-2026, extended 08-Sep-2026 for DEFER.

    RKFORGE, 26-Aug: DECLINE'd by the allocator every cycle all day (edge
    -0.016 vs hurdle 0.029) while act_on_candidates() kept sending "BUY — in
    zone" regardless, because the alert was built purely from decide()/
    entry_ranking and never consulted self._verdicts — the same dict
    _maybe_enter_swing's own allocator_permits() veto already reads a few
    dozen lines later in the same call chain. A DECLINE always wins over the
    room/swap question: there is nothing to swap toward on a trade the
    allocator has already refused this cycle, and no daily-capacity
    computation changes that. A distinct kind ("ENTRY_DECLINED") is
    returned rather than suppressing the alert outright — Action.state_key()
    is f"{symbol}:{kind}" (notifier.py), so this is a NEW dedup bucket: it
    fires once on the transition into DECLINE, does not fight the existing
    "ENTRY" bucket, and reverts immediately — as a fresh state — the moment
    the allocator flips back to TAKE.

    PETRONET, 08-Sep-2026: this closed only half of RKFORGE's gap. DEFER
    means the allocator's edge clears the bar but a slot is being HELD for a
    stronger same-cycle proposal (allocator.py's deferral queue) — a real
    "not now", and allocator_permits() refuses it exactly like a DECLINE a
    few lines later in the same call chain. But this function only ever
    checked for the literal string "DECLINE", so DEFER fell through to plain
    "ENTRY" — confirmed live: PETRONET alternated DECLINE/DEFER in
    allocation_decisions essentially all session while the operator kept
    receiving "PETRONET: BUY — in zone" every few minutes, the price ticking
    underneath an instruction the system itself had no intention of acting
    on. Given its own kind ("ENTRY_DEFERRED") rather than folded into
    ENTRY_DECLINED — a decline is "no", a defer is "not yet, something else
    is ahead of it in the queue" — collapsing the two would just be this same
    mislabeling bug at one remove. (`test_defer_verdict_is_not_treated_as_
    declined` documented DEFER as deliberately out of scope for the original,
    narrower fix; this is the follow-up with live evidence in hand.)

    Returns (kind, blocked) — blocked is True for DECLINE or DEFER, either of
    which allocator_permits() will refuse moments later; only a bare
    ENTRY/SWAP_CANDIDATE result may actually buy this cycle.
    """
    v = (verdict or {}).get("verdict")
    if v == "DECLINE":
        return "ENTRY_DECLINED", True
    if v == "DEFER":
        return "ENTRY_DEFERRED", True
    return ("ENTRY" if room else "SWAP_CANDIDATE"), False


def _runway_refusal_summary(runway_refused: list[str], out: list[dict]) -> str | None:
    """
    Pure. What to tell the operator when one or more shorts were refused on
    runway this cycle — and, in the same cycle, what WAS actionable instead.

    Runway refusals are about the clock, not the market: can_short()'s cover-
    deadline check says nothing about whether the tape is offering anything,
    but a run of "short refused — N min to the cover deadline" lines in the
    console reads exactly like a dead market. Pointing at the long setups the
    SAME cycle produced turns that into "here is what to look at instead"
    rather than a dead end — the entry-side twin of exit_policy.py's runway-
    tighten rung, which does the equivalent for a short already open.

    Returns None when there is nothing to say, so the caller can log
    unconditionally without an extra `if runway_refused:` at the call site.
    """
    if not runway_refused:
        return None
    longs_fired = sum(1 for s in out if not s["setup"].is_short)
    if longs_fired:
        return (f"      {len(runway_refused)} short(s) refused on runway this "
               f"cycle ({', '.join(runway_refused)}) — {longs_fired} long "
               f"setup(s) fired in the same cycle, unaffected by the cover deadline")
    return (f"      {len(runway_refused)} short(s) refused on runway this "
           f"cycle ({', '.join(runway_refused)}) — no long setups fired "
           f"either; the quiet stretch is not runway-specific")


def _parse_runway_refusals(rows: list[dict]) -> list[dict]:
    """
    Pure. Filters raw intraday_setups rows (cost_verdict=BLOCKED_SHORTABILITY)
    down to the ones refused specifically for RUNWAY — not circuit-band,
    squeeze or liquidity, which share the same verdict bucket but are about
    the STOCK, not the clock, and have no "try again tomorrow" story.

    Matches on the same "cover deadline" phrase _runway_refusal_summary()
    already keys on for the live per-cycle line, so the two cannot classify
    the same refusal differently.
    """
    out = []
    for r in rows:
        meta = r.get("meta")
        if isinstance(meta, str):
            try:
                meta = json.loads(meta)
            except Exception:
                meta = {}
        meta = meta or {}
        if "cover deadline" in (meta.get("shortability_reason") or ""):
            out.append(r)
    return out


def _gap_continuation_shorts(runway_rows: list[dict], y_closes: dict[str, float],
                             today_opens: dict[str, float]) -> list[str]:
    """
    Pure. Which of yesterday's runway-refused shorts gapped down again at
    today's open — the most conservative revalidation available: the tape is
    still confirming the thesis, not merely "detected yesterday and never
    disproven". Anything looser (re-running the engine cold, a bare
    reminder) is a different bet than this checks.

    y_closes / today_opens: symbol -> price. A symbol missing either price
    is skipped rather than guessed at — no data is not evidence either way.
    """
    out, seen = [], set()
    for row in runway_rows:
        sym = row.get("symbol")
        if not sym or sym in seen:
            continue
        seen.add(sym)
        yclose = y_closes.get(sym)
        opn = today_opens.get(sym)
        if not yclose or not opn:
            continue
        if opn < yclose:   # gapped down, continuing the weakness the short wanted
            out.append(sym)
    return out


def _fetched_snapshot(bars, vwap, prev_close) -> dict:
    """
    The day range as the NON-LIVE sources describe it, for parity logging.

    Pure and tiny, but it is a named function rather than a dict literal
    repeated three times because all three call sites must agree on what
    "fetched" means. They did not before: the parity logger read
    `ctx.day_high`, which `apply_live_quotes()` had already overwritten with
    the tick value, so the comparison was between the feed and itself.

    Recomputed wherever bars change, so a context that is never rebuilt (a
    bench-only one — refresh_contexts() only rebuilds the historical
    universe) does not freeze this at whatever its first five minutes of
    bars happened to say.
    """
    return {
        "day_open":   bars[0].open if bars else None,
        "day_high":   max(b.high for b in bars) if bars else None,
        "day_low":    min(b.low for b in bars) if bars else None,
        "vwap":       vwap,
        "prev_close": prev_close,
        "volume":     sum(b.volume for b in bars) if bars else None,
    }


def _merge_carried_bench(fresh: list, existing: list) -> list:
    """
    Pure. `fresh` is this cycle's static rescore (`scanner.universe()`);
    `existing` is `self._bench` as it stood a moment ago, which may hold
    live-requalified entries (`source != "bench"`) the static rescore has
    no way to reproduce. Keep any such entry `fresh` didn't already
    produce; anything with `source == "bench"` is the OLD static scan and
    is correctly superseded by `fresh`, not carried.

    15-Sep-2026 — see refresh_universe()'s own docstring for the bug this
    closes: an unconditional `self._bench = fresh` discarded every live
    admission on this exact 300s cadence, confirmed live via 2026-09-10's
    log (URBANCO re-admitted 69 times, ~287s apart).
    """
    fresh_symbols = {e.symbol for e in fresh}
    carried = [e for e in existing if e.symbol not in fresh_symbols and e.source != "bench"]
    return fresh + carried


def _merge_carried_contexts(built: dict, previous: dict, bench_symbols: set) -> dict:
    """
    Pure. `built` is this cycle's fresh historical-bar contexts
    (`context_symbols()` only — positions + the top intraday_max_universe).
    `previous` is `self._contexts` as it stood a moment ago, which may hold
    bench-only contexts `merge_live_bars()` built from ticks alone —
    `built` never covers those, by design (protecting the historical_data
    rate-limit budget). Carry forward any such entry `built` doesn't
    already cover, but ONLY while its symbol is still in the current
    bench — a symbol that has genuinely dropped off must not leak a
    context forever.

    15-Sep-2026 — see refresh_contexts()'s own docstring for the bug this
    closes: an unconditional `self._contexts = built` discarded every
    bench-only tick-built context on the same 300s cadence.
    """
    carried = {k: v for k, v in previous.items() if k not in built and k in bench_symbols}
    return {**carried, **built}


class IntradayEngine:
    def __init__(self, sb=None, notifier: Notifier | None = None):
        self.sb = sb or get_supabase()
        self.notifier = notifier or Notifier(self.sb)
        self.positions: list[dict] = []
        self.candidates: list[dict] = []
        self._policy = None
        # Per-engine, lazily populated -- {"" : <pooled policy>, "IGN": ...}.
        # "" is the pooled/no-override policy, same cache shape kept for
        # every engine that has no override of its own. See
        # exit_policy.load_intraday_policy()'s own docstring.
        self._intraday_policy: dict[str, dict] = {}
        # Live trend/deterioration evidence for held SWING positions — see
        # refresh_trend_context(). Kept separate from self._policy (the exit
        # RULES, loaded once) because this is EVIDENCE, refreshed on its own
        # cadence and merged into self._policy["_trend_ctx"] on every refresh.
        self._trend_ctx: dict = {}
        self._last_state: dict[str, str] = {}
        # Swap proposal store — holds PROPOSED/APPROVED/REJECTED swap
        # recommendations in memory for this session. Persistence (Supabase
        # table) is left to the operator; this module only holds proposals
        # during a cycle. Execution of any approved swap remains manual via
        # Telegram → execution_engine.place_order() / place_exit_order().
        self.swap_store = SwapProposalStore()
        # Bar history per symbol, assembled once per cycle and shared by all
        # seven engines — seven engines each fetching their own history would
        # multiply API calls sevenfold for identical data, and would let two
        # engines disagree about the same bar.
        self._contexts: dict = {}
        self._index_ctx = None
        # symbol -> latest stock_data_daily row, for the FULL bench (not just
        # context_symbols()'s 40) — refreshed alongside self._contexts in
        # refresh_contexts(). merge_live_bars() uses this to give a
        # tick-only, bench-only context its prev_close/prev_high/prev_low/
        # atr_pct/avg_volume_20d without spending a historical_data call.
        self._daily_ref: dict = {}
        # Kite-sourced daily history / trend-feature panels — 24-Sep-2026, built
        # lazily by _start_daily_history() on a background thread. Read only
        # through _daily_feats(): a dict lookup, no I/O on the 15s loop.
        self._daily_history = None
        # symbol -> {"upper_circuit", "lower_circuit", ...} — 08-Sep-2026,
        # built for IGN (intraday/strategies/ignition.py). Refreshed
        # alongside self._daily_ref in refresh_contexts(), on the SAME 300s
        # timer rather than a separate once-per-session cache: no file in
        # this repo confirms NSE circuit bands are fixed for the whole
        # session (they're computed off previous close, but an exchange-
        # ordered band revision after a halt is a real, if rare,
        # possibility this system has no way to rule out) — reusing the
        # existing cadence means a revision is picked up within one cycle
        # instead of silently going stale for the rest of the day.
        self._circuit_ref: dict = {}
        # Epoch-ish sentinel so the first cycle logs parity immediately rather
        # than waiting a full interval for the first sample.
        self._last_parity_at = datetime.fromtimestamp(0, IST)
        # STORAGE — 10-Sep-2026. (symbol, field, date) -> {"diff_pct",
        # "logged_at"} for quote_parity.should_log()'s write-time collapse.
        # Dated key so a multi-day-running process treats each new day's
        # first observation as fresh, not a duplicate of yesterday's last
        # value — matters most for prev_close, which is only static WITHIN
        # a day. Only read/written when quote_parity_write_collapse_enabled
        # is on; harmless dead weight otherwise.
        self._quote_parity_state: dict = {}
        # Throttles merge_live_bars()'s own summary line to the same 300s
        # cadence as the parity log above, for the same reason: it runs
        # every 15s cycle and logging on every one would be noise, not
        # visibility. See merge_live_bars().
        self._last_bars_log_at = datetime.fromtimestamp(0, IST)
        # Trading-session calendar, loaded once a day — see
        # _sessions_held(). Not a cache of convenience: it is what lets
        # the 15s loop use the pipeline's session clock without a
        # database read per position per cycle.
        self._session_cal: list[str] = []
        self._session_cal_day = None
        self._allocator = None
        # Observation-only snapshot of the intraday regime already computed
        # each cycle by market_context.from_context(). Never used in decisions.
        self._last_market_ctx = None
        # Last allocator edge-floor snapshot, for diagnostics only.
        self._last_edge_floor: dict | None = None
        # IGN's bounded lifetime bootstrap-override counter (10 lifetime
        # entries, migration 133) -- see _ign_bootstrap_used_count(). None,
        # not 0, is the "not yet fetched this process lifetime" sentinel,
        # mirroring self._allocator's own lazy-init pattern immediately
        # above.
        self._ign_bootstrap_used: int | None = None
        # WARM-START GUARD — first cycle after a restart rebuilds contexts
        # immediately instead of waiting up to one 300s refresh interval.
        # The daemon is "blind" between restart and first context refresh;
        # this flag makes that window one cycle instead of five minutes.
        self._warm_started: bool = False
        # The intraday universe, selected on its OWN criteria. Until this
        # existed the engines only saw swing shortlist names — stocks chosen for
        # a one-to-three-week thesis, which predicts almost nothing about
        # whether a name moves enough today to pay for a round trip.
        self._universe: list[str] = []
        # The wider LTP-only candidate pool self._universe is re-ranked from
        # every 15s cycle — see rerank_universe_live(). Rebuilt on the slow
        # timer alongside self._universe; a list of scanner.UniverseEntry,
        # not symbols, because live_rerank() needs each entry's avg_vol_20d.
        self._bench: list = []
        # symbol:strategy -> (entry, verdict) already recorded this session.
        # REHYDRATED FROM THE DATABASE, NOT STARTED EMPTY — see
        # _rehydrate_recorded(). A restart used to hand the day a blank map.
        self._recorded: dict[str, tuple[float, str]] = {}
        # Event awareness and AI advice, both refreshed on the SLOW timer.
        # The AI in particular can never sit in the fast loop: step 19's
        # DeepSeek call took 88.6s measured, and this loop runs every 15s.
        self._news = None
        self._advice: dict = {}
        self._pending_review: list = []
        # Structural overlays (analysis.overlays) — expiry day-type and VIX
        # exposure scaling. Both are BOOK-level, not per-symbol, and both are
        # slow-changing (the day type does not change intraday; VIX moves in
        # minutes, not seconds), so they are computed once on the SLOW timer
        # in refresh_advisory() rather than per-symbol inside the 15s loop,
        # which would multiply their DB reads by the watchlist size for a
        # value that has not moved.
        #
        # Two separate multipliers, not one: expiry-day sizedown is an
        # INTRADAY-only overlay (its rationale is cash-tape microstructure —
        # pinning, unwind flows — that condition opening-range/VWAP-reversion
        # archetypes specifically, not a 1-3 week thesis). VIX exposure
        # scaling applies to BOTH books' open risk.
        self._overlay_intraday_mult: float = 1.0   # expiry x VIX, intraday budget only
        self._overlay_vol_mult: float = 1.0         # VIX only, shared with swing sizing
        self._overlay_note: str = ""
        # Confidence of every intraday setup already alerted this session, for
        # the streaming top-N in _intraday_alert_worthy(). Session-scoped and in
        # memory on purpose: a restart SHOULD re-announce the current best,
        # since you have no way of knowing whether the earlier message was seen.
        self._alerted_conf: list = []
        # Swing entries taken by THIS process today. Guards the daily cap
        # against read-after-write lag on the broker log — see
        # _maybe_enter_swing().
        self._entries_taken = 0
        # Continuous agents manager (swing intelligence agents) — runs during
        # market hours (09:15-15:30 IST, Mon-Fri, excl. NSE holidays).
        # Started/stopped by slow timer based on market hours.
        self._agent_manager: AgentManager | None = None
        self._agents_running: bool = False
        # Session-level counters for new capabilities (P0 logging)
        self._session_scale_outs = 0
        self._session_scale_ins = 0
        self._session_mtf_blocks = 0
        self._session_mtf_reduces = 0
        # ── Dynamic swing position sizing session state (in-memory, reset daily) ──
        self._session_realized_pnl: float = 0.0
        self._session_win_count: int = 0
        self._session_loss_count: int = 0
        self._session_consecutive_wins: int = 0
        self._session_consecutive_losses: int = 0
        # symbol -> Kite order_id, for a BUY submitted but not yet confirmed
        # filled. In-memory guard against re-submitting the same entry on the
        # next 15s cycle; the DB row (status=PENDING_FILL, entry_order_id) is
        # the durable copy this rebuilds from on a restart — see
        # _maybe_enter_swing() and _resolve_pending_fills().
        self._pending_fills: dict[str, str] = {}
        # The same guard, for a Stage E7 scale-in ADD awaiting fill
        # confirmation. Kept separate from _pending_fills because a
        # scale-in never changes the row's own status (see
        # _execute_scale_in's own docstring) — symbol -> Kite order_id.
        self._pending_scale_ins: dict[str, str] = {}
        # Phase 3b, 26-Aug-2026 — the same guard, for a swing entry RESTING
        # at a favourable price (status=PENDING_ENTRY) rather than a
        # marketable chase already submitted. See _maybe_enter_swing()'s
        # resting branch and _resolve_pending_entries().
        self._pending_entries: dict[str, str] = {}
        # Phase 4, 26-Aug-2026 — today's not-yet-evening-listed candidates
        # from swing/signals/same_day_discovery.py, refreshed on the 300s
        # slow timer (see _refresh_same_day_candidates()). Merged into
        # evaluate_candidates()'s working set ONLY when
        # swing_same_day_discovery_enabled is on (Stage 2) — Stage 1
        # (shadow, default) writes to swing_same_day_candidates and never
        # reaches this dict's consumer at all.
        self._same_day_candidates: dict[str, dict] = {}
        # order_manager._today_totals()'s own (count, framework spend, all
        # spend) result, memoized for the CURRENT cycle only — 31-Aug-2026.
        # Reset to {} at the top of cycle() (see there); _today_totals_
        # cached() below fills it on first use within that cycle. Every
        # candidate walked in a cycle was independently re-issuing the same
        # unfiltered intraday_broker_log fetch (the query has no framework
        # filter — order_manager._today_totals() filters client-side, so
        # "SWING" and "INTRADAY" callers would hit the identical query
        # anyway): measured live, 21,214 of one session's 187,801 total API
        # requests were this query, repeated per candidate rather than
        # once per cycle.
        self._today_totals_cache: dict[str, tuple[int, float, float]] = {}
        
        # ── Drift Sentinel tracking ────────────────────────────────────────
        # Cycle counter for periodic drift sentinel checks (every 60 cycles = 15min)
        self._drift_sentinel_cycle: int = 0
        self._drift_sentinel_interval: int = 60  # 60 cycles * 15s = 15 minutes

    def _today_totals_cached(self, framework: str = "SWING") -> tuple[int, float, float]:
        """
        order_manager._today_totals(), memoized for this cycle only.

        Freshness matters here in a way it does not for the hurdle
        population (allocation/allocator.py's refresh_hurdle_populations) —
        this number gates a hard daily entry cap, not a slow statistical
        bar, so it is rebuilt every cycle (15s, eval_interval_s()) rather
        than stretched to the 300s slow timer. Within one cycle it cannot
        go stale relative to itself: nothing this process does between one
        candidate and the next changes how many orders were placed today
        except this process's OWN entries, and every caller already counts
        those separately (self._entries_taken / entry_reserved()'s
        in-process counter) specifically because a cross-process read like
        this one cannot be trusted to be instantaneous — see
        _maybe_enter_swing()'s own comment on why both counters are taken.
        """
        if framework not in self._today_totals_cache:
            from execution.order_manager import _today_totals
            self._today_totals_cache[framework] = _today_totals(self.sb, framework)
        return self._today_totals_cache[framework]

    # ── state ───────────────────────────────────────────────────────────────
    def _rehydrate_recorded(self) -> None:
        """
        Rebuild the setup-dedup map from today's already-persisted rows.

        WHY A RESTART USED TO MAKE THE ALLOCATOR'S BAR WORSE — 10-Aug-2026.

        `_setup_is_new` exists because the loop runs every 15 seconds and a
        setup valid at 11:00 is still valid at 11:00:15; without it CONCOR/PDL
        was written four times in two minutes. But the map it consults lived
        only in memory, so `systemd` restarting the daemon mid-session handed
        the day a blank one and every setup already recorded that morning
        counted as new again. Observed live on 10-Aug: the service restarted
        at 13:11:57 and the very next AI review went from 11 setups to 31.

        That is not merely duplicate rows. `intraday_setups` is the population
        `scoring.intraday_priors()` builds every engine's prior from, and
        `allocation_decisions` is the population `hurdle()` takes its
        percentile of — so a restart re-inflates both, and a re-inflated
        arrival population LOWERS the bar. A daemon restart was quietly making
        the allocator more permissive for the rest of the session.

        THE KEY IS THE ENGINE, THE COLUMN IS THE FAMILY. `_record_setup`
        deliberately writes `strategy = family` so the learning loop groups on
        the family (ORB's 30 detections become the family's 230), and keeps the
        engine that actually fired in `meta.sub_engine`. But `_setup_is_new`
        keys on `s.strategy`, the ENGINE. Rehydrating off the `strategy` column
        alone would therefore build keys like "PAYTM:ORB" (family) that the
        live dedup test — asking about "PAYTM:GAP" (engine) — never matches,
        and the rehydration would silently do nothing while reporting a count.
        So `meta.sub_engine` is preferred and the column is only the fallback.

        Reads only today's rows. Failure is non-fatal and LOUD: an empty map is
        the old behaviour, which is survivable, but it must not be reached
        silently.
        """
        try:
            # PAGED — a session now routinely exceeds the 1000-row PostgREST
            # cap (14-Aug-2026: 2289 detections). Capped, this map rehydrates
            # only the part of the morning that fitted, so a restart re-records
            # everything it could not see — which is the exact re-inflation of
            # the prior population and the allocator's arrival bar that this
            # function was written to prevent, arriving through a different
            # door and reporting a healthy-looking count on the way in.
            rows = fetch_all(lambda: self.sb.table("intraday_setups")
                             .select("symbol,strategy,entry,cost_verdict,meta")
                             .eq("trade_date", today_ist().isoformat()))
            for r in rows:
                sym = r.get("symbol")
                if not sym:
                    continue
                meta = r.get("meta")
                if isinstance(meta, str):
                    try:
                        meta = json.loads(meta)
                    except (ValueError, TypeError):
                        meta = {}
                engine = (meta or {}).get("sub_engine") or r.get("strategy")
                if not engine:
                    continue
                try:
                    entry = float(r.get("entry") or 0)
                except (TypeError, ValueError):
                    continue
                self._recorded[f"{sym}:{engine}"] = (entry, r.get("cost_verdict") or "")
            if rows:
                logger.info(f"  setup dedup: rehydrated {len(self._recorded)} "
                            f"symbol:engine key(s) from today's rows")
        except Exception as e:
            logger.warning(
                f"  setup dedup: could not rehydrate today's recorded setups "
                f"({str(e)[:90]}) — starting empty. Detections already written "
                f"this session may be recorded a second time, which inflates "
                f"both the prior population and the allocator's arrival bar.")

    def load_state(self) -> None:
        """Re-read positions and candidates. Cheap; called on a slow timer."""
        # status is 'ACTIVE', matching control/position_lifecycle. Filtering on
        # 'OPEN' returned zero rows without raising — a monitor watching nothing
        # while reporting success, which is the exact failure this whole
        # subsystem exists to prevent. So the filter is verified rather than
        # trusted: if it drops every row, say so loudly and fall back to
        # watching everything, because over-watching is recoverable and
        # silently watching nothing is not.
        all_rows = db_retry(
            lambda: self.sb.table("open_positions").select("*").execute().data or [],
            what="open positions")
        active = [r for r in all_rows if (r.get("status") or "").upper() == "ACTIVE"]
        if all_rows and not active:
            logger.error(
                f"  engine: {len(all_rows)} position row(s) exist but none have "
                f"status=ACTIVE (found: {sorted({r.get('status') for r in all_rows})}). "
                f"Watching all of them rather than silently monitoring nothing."
            )
            active = all_rows
        # A ZERO-QUANTITY ACTIVE ROW IS NOT AN OPEN POSITION.
        #
        # A partial exit that sells the last share used to leave status ACTIVE
        # with current_qty/actual_qty=0. load_state() then watched it like any
        # other holding, the exit ladder re-derived the same EXIT_STOP on every
        # guard cycle (every few seconds, all session), and _auto_exit refused
        # it because qty<=0 — so nothing could ever clear it. On 2026-12-10 one
        # session produced 9,754 EXIT_STOP lines for five such rows. Worse than
        # the noise: the row counts as "held", consumes a swing slot, and blocks
        # re-entry into that name. Excluded here so no reader sees it as open;
        # the row itself still needs closing (paper) or reconciling (live).
        flat = [r for r in active
                if int(r.get("current_qty") or r.get("actual_qty") or 0) <= 0]
        if flat:
            syms = sorted({r.get("symbol") for r in flat if r.get("symbol")})
            logger.error(
                f"  engine: {len(flat)} ACTIVE position(s) with ZERO quantity "
                f"({', '.join(syms)}) — excluded from the watch list. A flat row "
                f"left ACTIVE makes the exit ladder re-fire on it forever; close "
                f"it (paper) or reconcile it (live).")
            active = [r for r in active
                      if int(r.get("current_qty") or r.get("actual_qty") or 0) > 0]
        self.positions = active

        # Rebuild the pending-fill guard from the DB, not just from memory —
        # a restart between placing an entry order and confirming its fill
        # must not forget the entry was attempted, or the next cycle submits
        # a second one for the same symbol. all_rows is already unfiltered by
        # status, so this costs nothing extra.
        self._pending_fills = {
            r["symbol"]: r["entry_order_id"]
            for r in all_rows
            if (r.get("status") or "").upper() == "PENDING_FILL" and r.get("entry_order_id")
        }

        # Same rebuild, for a Stage E7 scale-in add awaiting confirmation.
        # scale_in_status is deliberately a SEPARATE column from the row's
        # own status (see _execute_scale_in), so this is not covered by
        # the dict above and needs its own pass over the same all_rows.
        self._pending_scale_ins = {
            r["symbol"]: r["scale_in_order_id"]
            for r in all_rows
            if (r.get("scale_in_status") or "").upper() == "PENDING_FILL"
            and r.get("scale_in_order_id")
        }

        # Phase 3b, 26-Aug-2026 — same rebuild again, for a resting swing
        # entry (status='PENDING_ENTRY', distinct from PENDING_FILL above:
        # that one is the seconds-scale submit-then-confirm gap, this is a
        # deliberate minutes-scale rest — see _resolve_pending_entries()).
        self._pending_entries = {
            r["symbol"]: r["entry_order_id"]
            for r in all_rows
            if (r.get("status") or "").upper() == "PENDING_ENTRY" and r.get("entry_order_id")
        }

        try:
            # CANDIDATES ARE EFFECTIVELY IMMUTABLE DURING A SESSION.
            #
            # This read runs on the 300 s slow timer and pulls today's
            # signal_output_daily twice each time: a date probe, then every
            # column of every plan. The plans are written by the evening
            # snapshot; nothing in the intraday process writes them. A bounded
            # TTL is the conservative form of that observation: another
            # process CAN update rows mid-session (outcomes, final_snapshot),
            # so the daemon re-reads at least every ttl seconds rather than
            # caching for the whole session. intraday_candidates_cache_ttl_s=0
            # restores the old read-every-tick behaviour exactly.
            ttl = cfg_int("intraday_candidates_cache_ttl_s", 1800)
            cached_at = getattr(self, "_candidates_cached_at", None)
            reuse = (cached_at is not None and ttl > 0
                     and time.monotonic() - cached_at < ttl)
            latest = None
            if not reuse:
                latest = db_retry(
                    lambda: (self.sb.table("signal_output_daily").select("date")
                                .order("date", desc=True).limit(1).execute().data or []),
                    what="swing candidates")
            if latest:
                rows = db_retry(
                    lambda: (self.sb.table("signal_output_daily").select("*")
                                .eq("date", latest[0]["date"]).execute().data or []),
                    what="swing candidates")
                # Filter on what the plan SAYS TO DO, not on an AI label.
                #
                # This used to keep only ai_tier in {TIER_1, TIER_2}. That set
                # does not match the vocabulary the model actually emits: of 84
                # plans, 75 came back WATCH_CLOSELY, 5 TIER_3, and only 4 were
                # TIER_1/TIER_2. So 6 of the day's 8 BUY_NOW plans were never
                # put on the price feed — including five whose tier is literally
                # named "watch closely".
                #
                # SKIP is dropped because a hard gate failed and no intraday
                # price will change that. Everything else is kept: a WAIT plan
                # is precisely the one worth watching, since the reason it says
                # wait is that it wants a better entry, and catching that is the
                # entire purpose of streaming swing candidates.
                from analysis.trade_decision import decide
                keep = []
                for r in rows:
                    try:
                        if decide(r, None).action != "SKIP":
                            keep.append(r)
                    except Exception:
                        keep.append(r)   # undecidable is not the same as unwanted
                cap = cfg_int("swing_watch_max", 150)
                if len(keep) > cap:
                    keep.sort(key=lambda p: -(p.get("final_score") or p.get("score") or 0))
                    logger.info(f"  engine: {len(keep)} live swing candidates, "
                                f"streaming the top {cap} by score")
                    keep = keep[:cap]
                self.candidates = keep
            if not reuse:
                self._candidates_cached_at = time.monotonic()
        except Exception as e:
            logger.warning(f"  engine: candidate load failed — {e}")
            self.candidates = []

        if self._policy is None:
            from control.position_lifecycle import (load_exit_policy,
                                                     load_live_exit_context)
            self._policy = load_exit_policy()
            # F-46 (stall calibration) + Track E Stage E3/E4 (current
            # regime, current sector state) — built once per daemon start,
            # same lifetime load_exit_policy() already has. Factored into
            # ONE shared function 24-Aug-2026 so tools.simulate reads the
            # identical context rather than a separate, incomplete inline
            # copy — see load_live_exit_context()'s own docstring for why
            # that gap existed and how it was found.
            self._policy.update(load_live_exit_context(self.sb, self._policy))
            # Fallback: if market_regime table is empty, read from system_config
            # (written by slow timer in intraday/run.py). This survives restarts.
            if not self._policy.get("_current_regime") or self._policy["_current_regime"] == "NEUTRAL":
                try:
                    rows = (self.sb.table("system_config").select("value")
                              .eq("key", "swing_market_regime").execute().data or [])
                    if rows and rows[0].get("value"):
                        self._policy["_current_regime"] = rows[0]["value"]
                        logger.info(f"  engine: recovered swing regime from system_config — {rows[0]['value']}")
                except Exception as e:
                    logger.debug(f"  system_config swing_market_regime read failed: {e}")
            if self._policy.get("stall_days_by_family"):
                logger.info(f"  engine: swing stall clock calibrated per "
                           f"family — {self._policy['stall_days_by_family']}"
                           f" (book default {self._policy['stall_days']})")
            logger.info(f"  engine: current swing regime — "
                       f"{self._policy.get('_current_regime')}")
            weak = [s for s, st in (self._policy.get("_sector_state") or {}).items()
                   if st == "WEAKENING"]
            if weak:
                logger.info(f"  engine: sectors reading WEAKENING today — "
                           f"{', '.join(weak)}")
            decayed = {s: r for s, r in
                      (self._policy.get("_participation_decay") or {}).items()
                      if r < 0.5}
            if decayed:
                logger.info(f"  engine: participation decayed vs. entry day "
                           f"— {decayed}")

    def _daily_feats(self, sym: str):
        """Kite-sourced feature panel for `sym`, or None. A dict lookup — the
        15s loop must never do I/O for this. getattr because several tests
        build an IntradayEngine via __new__ and set only what they need."""
        dh = getattr(self, "_daily_history", None)
        return dh.features(sym) if dh is not None else None

    def _daily_bars(self, sym: str):
        """Completed daily bars behind the panel, or None. Same contract as
        _daily_feats: a dict lookup, tolerant of engines built via __new__."""
        dh = getattr(self, "_daily_history", None)
        return dh.bars(sym) if dh is not None else None

    def _start_daily_history(self, kite, symbols, today) -> None:
        """Queue Kite daily history for every symbol not yet loaded today. Non-
        blocking (a background thread does the fetching) and never raises: a
        failure here must not take down context building."""
        try:
            if getattr(self, "_daily_history", None) is None:
                from intraday.daily_history import DailyHistory
                self._daily_history = DailyHistory()
            self._daily_history.ensure(kite, symbols, today, self._raw_closes)
        except Exception as e:
            logger.warning(f"  contexts: daily history unavailable — {e}")

    def _raw_closes(self, symbols) -> dict:
        """symbol -> {date: raw close} for the last ~2 weeks from
        stock_data_daily, used ONLY to cross-check Kite's daily candles (an
        integrity guard, not a decision input). Chunked because PostgREST
        silently caps a response at 1000 rows."""
        from datetime import date as _date
        out: dict = {}
        since = (today_ist() - timedelta(days=16)).isoformat()
        syms = list(symbols)
        for i in range(0, len(syms), 50):
            # The chunk size of 50 is what bounds this read — not an assumption
            # about the table: 50 symbols x ~12 sessions is at most ~600 rows.
            # paging-exempt: 50-symbol chunk x 16 calendar days, <= ~600 rows
            rows = (self.sb.table("stock_data_daily").select("symbol,date,close")
                    .in_("symbol", syms[i:i + 50]).gte("date", since)
                    .execute().data or [])
            for r in rows:
                try:
                    out.setdefault(r["symbol"], {})[
                        _date.fromisoformat(str(r["date"])[:10])] = float(r["close"])
                except (KeyError, TypeError, ValueError):
                    continue
        return out

    def refresh_contexts(self) -> int:
        """
        Assemble today's bars and reference levels for every watched symbol,
        plus the index.

        Called on the slow timer, not per cycle. Minute bars change once a
        minute, so re-fetching them every 15 seconds would triple the API load
        for data that has not moved — and the historical endpoint is rate
        limited far more tightly than quotes.

        Silently produces nothing when the broker is unavailable, which
        correctly disables the strategy engines rather than letting them run on
        a partial view: an ORB computed from four bars is not a conservative
        ORB, it is a wrong one.
        """
        from intraday.strategies.base import Bar, SymbolContext
        from intraday.market_context import INDEX_SYMBOL
        try:
            from kite import kite_client
            kite = kite_client.get_kite()
            if not kite:
                self._contexts, self._index_ctx = {}, None
                return 0
        except Exception:
            self._contexts, self._index_ctx = {}, None
            return 0

        # context_symbols(), not watch_symbols(): bars are the rate-limited
        # resource and only the engines and open positions consume them.
        symbols = self.context_symbols()
        if not symbols:
            return 0

        interval = cfg("intraday_bar_interval", "minute")
        today = today_ist()
        built: dict = {}

        try:
            tokens = kite.ltp([f"NSE:{s}" for s in symbols] + [f"NSE:{INDEX_SYMBOL}"])
        except Exception as e:
            logger.warning(f"  contexts: token lookup failed — {e}")
            return 0

        # Daily reference levels come from the table the swing pipeline already
        # maintains. Re-deriving prev_high/prev_low from the broker would be a
        # second source of truth for a number stock_data_daily already holds.
        #
        # WIDENED TO THE FULL BENCH, NOT JUST context_symbols() — 11-Aug-2026.
        # This is one Supabase select with a longer IN() list, not one call
        # per symbol like historical_data() — it is not the resource
        # intraday_max_universe exists to protect. merge_live_bars() reads
        # self._daily_ref to give a bench-only, tick-built context its
        # prev_close/prev_high/prev_low/atr_pct/avg_volume_20d without
        # spending a single extra historical_data call.
        ref_symbols = sorted(set(symbols) | {e.symbol for e in (self._bench or [])})

        # CIRCUIT LIMITS — 08-Sep-2026, built for IGN. A genuinely new fetch,
        # not an addition to an already-happening call: kite.ltp() a few
        # lines above returns only last_price/instrument_token, no circuit
        # fields. fetch_quotes() already returns lower_circuit/upper_circuit
        # (kite_client.py) and already chunks at 200 — negligible next to
        # the hundreds of per-symbol historical_data() calls this same
        # function makes every cycle. A failure here must never take down
        # context building; every reader treats a missing entry as None,
        # not as "no circuit exists" (see SymbolContext's own field comment).
        try:
            self._circuit_ref = kite_client.fetch_quotes(ref_symbols)
        except Exception as e:
            logger.debug(f"  contexts: circuit-limit fetch unavailable — {e}")
            self._circuit_ref = {}

        # Stage D2h, 24-Aug-2026 — a Population B/C name has no stock_data_
        # daily row (`prev` below stays empty for it), so ctx.value_cr was
        # permanently None, and analysis.overlays.liquidity_ok() (which
        # reads exactly that field) refused every one of them outright —
        # "no traded-value data — cannot confirm an exit is possible", found
        # while auditing this widened universe, not by design. Falls back to
        # the bench entry's OWN value_cr — for a live-requalified name that
        # is scanner.live_requalify()'s own admission-time turnover figure
        # (real, just a snapshot as of whenever it was admitted, not this
        # instant) — rather than leaving every B/C name permanently unsizeable.
        bench_by_symbol = {e.symbol: e for e in (self._bench or [])}
        prev: dict = {}
        try:
            hist = (self.sb.table("stock_data_daily")
                      .select("symbol,date,high,low,close,atr_pct,volume,"
                              "value_cr,sector,adx,delivery_pct,rs_vs_nifty,"
                              "dist_sma50,vol_ratio")
                      .in_("symbol", ref_symbols)
                      .order("date", desc=True).limit(len(ref_symbols) * 3)
                      .execute().data or [])
            for r in hist:
                if r["symbol"] not in prev and str(r["date"]) < today.isoformat():
                    prev[r["symbol"]] = r
        except Exception as e:
            logger.debug(f"  contexts: prev-day levels unavailable — {e}")
        self._daily_ref = prev
        self._start_daily_history(kite, ref_symbols, today)

        for key, meta in (tokens or {}).items():
            sym = key.split(":", 1)[1]
            try:
                raw = kite.historical_data(
                    meta["instrument_token"], today, today, interval) or []
            except Exception:
                continue
            if len(raw) < 5:
                continue

            bars = [Bar(b["date"], float(b["open"]), float(b["high"]),
                        float(b["low"]), float(b["close"]), float(b.get("volume") or 0))
                    for b in raw]

            # VWAP from today's own bars — the definition, not an approximation.
            tv = sum(((b.high + b.low + b.close) / 3.0) * b.volume for b in bars)
            vol = sum(b.volume for b in bars)
            vwap = (tv / vol) if vol else None
            if vwap is None and bars:
                # Indices report zero volume, so the weighted average is
                # undefined and came back None — which made "above VWAP" always
                # false and pinned the market gate at CAUTION forever. A gate
                # that can never say RISK_ON is not a gate. Fall back to the
                # UNWEIGHTED average of typical price, which is what an index
                # VWAP line effectively is anyway.
                vwap = sum((b.high + b.low + b.close) / 3.0 for b in bars) / len(bars)

            p = prev.get(sym, {})
            bench_entry = bench_by_symbol.get(sym)
            q = self._circuit_ref.get(sym) or {}
            ctx = SymbolContext(
                symbol=sym, ltp=float(meta.get("last_price") or bars[-1].close),
                bars=bars, vwap=vwap,
                day_open=bars[0].open,
                day_high=max(b.high for b in bars),
                day_low=min(b.low for b in bars),
                prev_close=float(p.get("close") or 0) or None,
                prev_high=float(p.get("high") or 0) or None,
                prev_low=float(p.get("low") or 0) or None,
                atr_pct_daily=float(p.get("atr_pct") or 0) or None,
                avg_volume_20d=float(p.get("volume") or 0) or None,
                value_cr=(float(p.get("value_cr") or 0) or
                         (bench_entry.value_cr if bench_entry and bench_entry.value_cr else None)),
                universe_population=bench_entry.source if bench_entry else "bench",
                # 08-Sep-2026, IGN. Same "or 0 or None" idiom as every other
                # optional float in this block — self._circuit_ref may not
                # have an entry for this symbol at all (fetch failed, or the
                # symbol wasn't in ref_symbols yet), or fetch_quotes() may
                # report 0 for a name with no configured band.
                upper_circuit=(float(q.get("upper_circuit") or 0) or None),
                lower_circuit=(float(q.get("lower_circuit") or 0) or None),
                # Stage D6, 24-Aug-2026 — same prior-day stock_data_daily
                # row as atr_pct_daily/avg_volume_20d above, read for
                # intraday/candidate_template.py. See SymbolContext's own
                # field comments for why each is named "_daily" and kept
                # distinct from a similarly-named live field.
                adx_daily=float(p.get("adx") or 0) or None,
                delivery_pct_daily=float(p.get("delivery_pct") or 0) or None,
                # Strict None-check here, not the "or 0 or None" shorthand
                # above: rs_vs_nifty/dist_sma50 are SIGNED, and a genuine
                # 0.0 (in line with NIFTY; sitting exactly at the 50MA) is
                # a real, plausible reading the shorthand would silently
                # collapse to "no data" — unlike adx/delivery_pct/vol_ratio,
                # where a true 0.0 is rare enough that this codebase's
                # existing fields already accept the same imprecision.
                rs_vs_nifty_daily=(float(p["rs_vs_nifty"])
                                   if p.get("rs_vs_nifty") is not None else None),
                dist_sma50_daily=(float(p["dist_sma50"])
                                  if p.get("dist_sma50") is not None else None),
                vol_ratio_daily=float(p.get("vol_ratio") or 0) or None,
                daily_feats=self._daily_feats(sym),
                daily_bars=self._daily_bars(sym),
                # Stamped so every consumer can ask how old this is. Contexts
                # are rebuilt on the 300 s timer and read on the 15 s one.
                as_of=datetime.now(IST),
                # The bar/database side, kept where the live overlay cannot
                # reach it — see SymbolContext.fetched.
                fetched=_fetched_snapshot(
                    bars, vwap, float(p.get("close") or 0) or None),
            )
            if sym == INDEX_SYMBOL:
                # The index is not in stock_data_daily — that table holds
                # stocks — so its prev_close came back None and the market gate
                # silently degraded to NEUTRAL on every cycle. A gate that is
                # always neutral is not a gate. Take the previous close from the
                # broker's own history instead, which is where it actually is.
                if not ctx.prev_close:
                    try:
                        y = kite.historical_data(
                            meta["instrument_token"],
                            today - timedelta(days=7), today - timedelta(days=1),
                            "day") or []
                        if y:
                            ctx.prev_close = float(y[-1]["close"])
                            ctx.prev_high = float(y[-1]["high"])
                            ctx.prev_low = float(y[-1]["low"])
                    except Exception as e:
                        logger.debug(f"  index prev close unavailable: {e}")
                self._index_ctx = ctx
            else:
                built[sym] = ctx

        # Relative strength against the index, computed once and identically for
        # every engine so "strong today" means one thing across the system.
        idx_chg = None
        if self._index_ctx and self._index_ctx.prev_close:
            idx_chg = ((self._index_ctx.ltp - self._index_ctx.prev_close)
                       / self._index_ctx.prev_close * 100.0)
        for ctx in built.values():
            if idx_chg is not None and ctx.prev_close:
                ctx.rs_vs_index_pct = round(
                    (ctx.ltp - ctx.prev_close) / ctx.prev_close * 100.0 - idx_chg, 2)

        # BENCH-ONLY, TICK-BUILT CONTEXTS ARE CARRIED FORWARD, NOT DISCARDED —
        # 15-Sep-2026. `built` only ever covers context_symbols() (positions
        # union self._universe, the top intraday_max_universe names) — it
        # never included a live-requalified, bench-only name, because that
        # is exactly the API-budget `context_symbols()`'s own docstring says
        # this split protects. Those names' ONLY context comes from
        # merge_live_bars()'s separate tick-built path, keyed into
        # self._contexts directly (see that method). `self._contexts = built`
        # here unconditionally erased them every 300s — silently, since nothing
        # about this line failing looks like a bug — leaving a symbol that
        # had just accumulated enough live bars to be evaluable with nothing
        # again until merge_live_bars() next ran AND self._bench still held
        # it (see refresh_universe()'s own fix note, same day, same root
        # cause: this project's standing shape of "a full replace where an
        # incremental structure was correct"). Carrying forward only entries
        # still present in self._bench avoids leaking a context for a name
        # that has genuinely dropped off the bench.
        bench_symbols = {e.symbol for e in (self._bench or [])}
        merged = _merge_carried_contexts(built, self._contexts or {}, bench_symbols)
        carried_n = len(merged) - len(built)
        self._contexts = merged
        logger.info(f"  contexts: {len(built)} symbols with bars"
                    + (f" (+{carried_n} carried bench-only)" if carried_n else "")
                    + (f", index {idx_chg:+.2f}%" if idx_chg is not None else ", no index"))
        return len(built)

    def apply_live_quotes(self, feed) -> int:
        """
        Overlay live day range, volume and prev_close onto the contexts. Per
        cycle. VWAP is a separate, independently-gated overlay — see below.

        WHY THIS EXISTS. refresh_contexts() runs on the 300-second timer because
        the historical endpoint is rate-limited; the decision loop runs every 15
        seconds. Between refreshes the day high, the day low and the session
        volume were simply wrong — a breakout at 10:47 was measured against a
        range that stopped at 10:45. The websocket already carries all three in
        QUOTE mode, at no extra API cost, so the fix is to prefer the live value
        and keep the fetched one as the fallback.

        FALLBACK IS PER FIELD, NOT PER SYMBOL. A tick that carries volume but no
        OHLC must update volume and leave the range alone. Treating a missing
        field as zero is how a live upgrade becomes a downgrade.

        THE INDEX FALLBACK IS PRESERVED DELIBERATELY. Indices report zero traded
        volume, so a volume-weighted average price is undefined for them, and
        refresh_contexts falls back to the unweighted average of typical price.
        An earlier version of that fallback was missing and the market gate sat
        pinned at CAUTION forever — a gate that can never say RISK_ON is not a
        gate. So a zero or absent VWAP from the tick stream never overwrites the
        computed one.

        TWO SWITCHES, BOTH DEFAULT ON — 08-Aug-2026, migration 056.
        `intraday_quote_mode_range` gates day_open/day_high/day_low/volume/
        prev_close; `intraday_quote_mode_vwap` gates vwap on its own. Both
        default to the same 'true' migration 043 already set for the single
        switch this replaces — this is a REGROUPING for independent control
        and ongoing verification, not a behaviour change from what has been
        live since Phase 4. tools/quote_parity.py's `check_quote_parity`
        (tools/health.py) now watches both continuously, so if either one
        ever does need turning off, that gets caught by the check run before
        every trading session rather than left to be noticed by hand.

        PREV_CLOSE'S PLACE IN THIS. It measured FAULT against refresh_contexts()
        (worst -4.18%), but the live side here is Kite's own broker-reported
        previous close, and the fetched side is `stock_data_daily` via a
        global, not per-symbol, row LIMIT that can silently resolve to a
        stale multi-day-old close for a thin symbol. The more likely
        direction is that the live tick is CORRECTING the fetched side's bug,
        not disagreeing with a correct one — so it stays in the overlay
        rather than being pulled out on an unconfirmed guess about which side
        is wrong. The stock_data_daily query itself is a separate, still-open
        bug, unrelated to whether this overlay runs.

        VWAP'S FAULT IS A DIFFERENT SHAPE — a formula difference (live tick
        VWAP vs refresh_contexts()'s bar-approximation), not a staleness gap,
        so some disagreement is structural and expected rather than a sign
        either side is simply wrong. Kept on to match current behaviour;
        `_vwap_engine_relevance`/`vwap_verdict` in tools/quote_parity.py are
        what would tell you if it starts moving a real engine decision.
        """
        from intraday.market_context import INDEX_SYMBOL
        # 07-Aug-2026: `now` was read at three points below (the parity-log
        # interval check, and as_of on both the per-symbol and index overlays)
        # and assigned at NONE of them — this function has never had a local
        # `now`. Every call with intraday_quote_parity_log on raised
        # NameError at the very first reference, before the intraday_quote_mode
        # branch below it was ever reached, and cycle()'s outer
        # `except Exception: logger.debug(...)` swallowed it below normal log
        # level. Both switches have read TRUE in system_config since 04-Aug;
        # the live overlay itself has run zero times since, which is why
        # intraday_quote_parity — logged from inside the very block this
        # crashed in — has zero rows despite three days of market sessions.
        now = datetime.now(IST)
        # Parity logging is independent of quote MODE being consumed: the whole
        # point is to compare the two BEFORE the live one is trusted, which means
        # it must run while quote mode is still off.
        #
        # RATE-LIMITED AND BATCHED, because this function runs every 15 seconds.
        # The first version wrote one synchronous insert per symbol per field per
        # cycle — roughly 95 x 4 x 240 = 91,000 round trips in a session, every
        # one of them inside the decision loop that is required to do no
        # synchronous writes at all. It would have delayed exit evaluation on
        # live positions behind a network call, which is the exact failure the
        # buffered-write rule exists to prevent.
        #
        # Once per slow-timer interval is also the right sampling rate: the
        # fetched side only changes when refresh_contexts runs, so comparing more
        # often just records the same fetched number against a moving live one.
        if feed is not None and cfg_bool("intraday_quote_parity_log", False):
            interval = cfg_float("intraday_context_refresh_s", 300.0)
            if (now - self._last_parity_at).total_seconds() >= interval:
                self._last_parity_at = now
                try:
                    from tools import quote_parity
                    # STORAGE — 10-Sep-2026, write-time collapse. Ships OFF;
                    # switch-off leaves this whole block byte-identical to
                    # before it existed — every comparison built gets logged,
                    # nothing is filtered. See quote_parity.should_log()'s
                    # own docstring for what each field's collapse rule is
                    # and the measured, real-data reduction it produced.
                    collapse_on = cfg_bool("quote_parity_write_collapse_enabled", False)
                    vwap_tol = cfg_float("quote_parity_vwap_collapse_tolerance", 0.04)
                    qp_heartbeat_s = cfg_float("quote_parity_heartbeat_s", 7200.0)
                    today_key = now.date().isoformat()

                    batch = []
                    no_snapshot = 0
                    for sym, ctx in (self._contexts or {}).items():
                        q = feed.quote(sym)
                        if not q:
                            continue
                        # A context built by a path that does not populate
                        # `fetched` logs NOTHING, and a parity table that
                        # quietly stops filling looks exactly like a feed that
                        # agrees. Counted and reported below rather than left
                        # to be inferred from a row count nobody watches.
                        if not ctx.fetched:
                            no_snapshot += 1
                            continue
                        # READ FROM ctx.fetched, NOT FROM ctx — 17-Aug-2026.
                        # These four attributes are overwritten in place by
                        # _overlay() below with the very tick values this loop
                        # compares them against, so from the second cycle
                        # onward every comparison was the feed against a copy
                        # of itself: prev_close differed on 0 of 38,683 rows
                        # and day_high on 4.5%, essentially all of them in the
                        # first two samples after a context was built. See
                        # SymbolContext.fetched. Bar-summed volume is in the
                        # snapshot too — quote_parity.py reports it unscored
                        # (see SCORED there) because the socket's cumulative
                        # session volume and a sum of completed bars are
                        # different quantities.
                        for field in quote_parity.LOGGED:
                            row = quote_parity.compare(
                                sym, field, q.get(field), ctx.fetched.get(field))
                            if not row:
                                continue
                            if collapse_on:
                                key = (sym, field, today_key)
                                state = self._quote_parity_state.get(key)
                                if not quote_parity.should_log(
                                        field, row["diff_pct"], state, now,
                                        vwap_tol, qp_heartbeat_s):
                                    continue
                                self._quote_parity_state[key] = {
                                    "diff_pct": row["diff_pct"], "logged_at": now}
                            batch.append(row)
                    quote_parity.record_many(self.sb, batch)
                    if no_snapshot:
                        logger.warning(
                            f"  parity: {no_snapshot} context(s) carry no fetched "
                            f"snapshot and were not compared — whatever built them "
                            f"does not set SymbolContext.fetched")
                except Exception as e:
                    logger.debug(f"  parity logging skipped: {e}")

        range_on = cfg_bool("intraday_quote_mode_range", False)
        vwap_on = cfg_bool("intraday_quote_mode_vwap", False)
        if not (range_on or vwap_on):
            return 0
        touched = 0

        def _overlay(ctx, q) -> list[str]:
            live = []
            if range_on:
                for field, key in (("day_high", "day_high"), ("day_low", "day_low"),
                                   ("day_open", "day_open"), ("prev_close", "prev_close")):
                    v = q.get(key)
                    if v:
                        setattr(ctx, field, float(v))
                        live.append(field)
                if q.get("volume"):
                    ctx.session_volume = float(q["volume"])
                    live.append("volume")
            # Never let a zero VWAP through — see the index note above.
            if vwap_on and q.get("vwap"):
                ctx.vwap = float(q["vwap"])
                live.append("vwap")
            return live

        for sym, ctx in (self._contexts or {}).items():
            q = feed.quote(sym) if feed else None
            if not q:
                continue
            live = _overlay(ctx, q)
            if live:
                ctx.as_of = q.get("at") or now
                ctx.live_fields = tuple(live)
                touched += 1

        # THE INDEX GETS THE SAME OVERLAY, FOR THE SAME REASON.
        #
        # self._index_ctx is not part of self._contexts — it is assembled and
        # stored separately in refresh_contexts() — so the loop above never
        # touched it, and this function's own docstring already anticipated
        # index-specific behaviour ("the index fallback is preserved
        # deliberately") for a case the code never actually reached. Day
        # high/low move slowly enough that a 300s-stale range is a small
        # error; see _refresh_index_ltp() for the more consequential half —
        # LTP, refreshed unconditionally, not gated behind quote mode.
        if feed is not None and self._index_ctx is not None:
            q = feed.quote(INDEX_SYMBOL)
            if q:
                live = _overlay(self._index_ctx, q)
                if live:
                    self._index_ctx.as_of = q.get("at") or now
                    self._index_ctx.live_fields = tuple(live)
                    touched += 1
        return touched

    def merge_live_bars(self, feed) -> int:
        """
        Extend today's bars for every BENCH name from the tick stream, not
        just the intraday_max_universe (40) that get historical_data() bars
        on the 300s timer. See bar_builder.py for the mechanism.

        THE CORE FIX — 11-Aug-2026. refresh_contexts() ties bar availability
        to intraday_max_universe because historical_data() is rate limited.
        feed.bars() is not — it is built from ticks the socket already
        carries, at zero incremental API cost — so it can cover the full
        bench (intraday_universe_bench_size, 120 by default) without
        touching that budget at all. This is what turns
        scanner.live_rerank() (10-Aug) from "reshuffle which 40 get to
        matter, on a 300s delay" into "every bench name is actually
        watchable within one 15s cycle of it starting to move" — the
        constraint the 11-Aug institutional review identified as binding
        selection quality more than engine logic did.

        TWO CASES, ONE LOOP:
          - a symbol already has a context (it is one of the 40 in
            context_symbols()) — append any live-built minute bars newer
            than what refresh_contexts() gave it. Scalar fields (day_high/
            day_low/vwap) are apply_live_quotes()'s job, not this one's;
            this touches only the bars LIST.
          - a symbol is bench-only (outside the top 40, so refresh_contexts()
            never built it a context at all) — build one from live bars plus
            the cheap daily-reference row already fetched for the whole
            bench in refresh_contexts() (self._daily_ref). Gated on
            intraday_min_live_bars_for_context (default 5) so a name that
            started ticking thirty seconds ago is correctly "not enough
            bars yet" — the same guard the historical side already applies
            (`len(raw) < 5: continue`).

        Every engine keeps reading ctx.bars exactly as before; nothing about
        the Setup contract changes. A symbol that never accumulates enough
        live bars (illiquid, or the session just started) simply keeps
        whatever refresh_contexts() gave it, or nothing — no engine runs on
        a partial view, same as today.
        """
        if feed is None or not cfg_bool("intraday_live_bars_enabled", True):
            return 0
        from intraday.strategies.base import SymbolContext

        min_bars = cfg_int("intraday_min_live_bars_for_context", 5)
        touched = 0
        bench_only_new = 0

        for entry in (self._bench or []):
            sym = entry.symbol
            live = feed.bars(sym)
            if not live:
                continue

            ctx = self._contexts.get(sym)
            if ctx is not None:
                # The daily-history worker finishes minutes after the first
                # 300s context build; without this a context built before it
                # landed would carry None until the NEXT rebuild.
                if ctx.daily_feats is None:
                    ctx.daily_feats = self._daily_feats(sym)
                if ctx.daily_bars is None:
                    ctx.daily_bars = self._daily_bars(sym)
                existing_ts = {b.ts for b in ctx.bars}
                new = [b for b in live if b.ts not in existing_ts]
                if new:
                    ctx.bars = sorted(ctx.bars + new, key=lambda b: b.ts)
                    # The bar side moved, so the number parity compares the
                    # tick stream against must move with it. Reuses whatever
                    # vwap/prev_close the last full build established — this
                    # function does not recompute either, and inventing a
                    # value here would put a third definition of vwap in the
                    # system.
                    ctx.fetched = _fetched_snapshot(
                        ctx.bars, ctx.fetched.get("vwap"),
                        ctx.fetched.get("prev_close"))
                    touched += 1
                continue

            # Bench-only: refresh_contexts() never built this symbol a
            # context (it is outside the top intraday_max_universe today).
            if len(live) < min_bars:
                continue
            ref = self._daily_ref.get(sym) or {}
            # getattr, not self._circuit_ref directly — several tests build
            # an IntradayEngine via IntradayEngine.__new__(IntradayEngine)
            # (test_bar_builder.py, bypassing __init__'s I/O) and set only
            # the attributes their scenario needs. A miss must degrade to
            # "no circuit data yet", not crash — same reasoning as
            # allocator.py's own getattr(self, "_hurdle_populations", ...).
            cq = (getattr(self, "_circuit_ref", None) or {}).get(sym) or {}
            ltp = feed.get(sym) or live[-1].close
            tv = sum(((b.high + b.low + b.close) / 3.0) * b.volume for b in live)
            vol = sum(b.volume for b in live)
            vwap = ((tv / vol) if vol else
                    sum((b.high + b.low + b.close) / 3.0 for b in live) / len(live))
            self._contexts[sym] = SymbolContext(
                symbol=sym, ltp=float(ltp), bars=live, vwap=vwap,
                day_open=live[0].open,
                day_high=max(b.high for b in live),
                day_low=min(b.low for b in live),
                prev_close=float(ref.get("close") or 0) or None,
                prev_high=float(ref.get("high") or 0) or None,
                prev_low=float(ref.get("low") or 0) or None,
                atr_pct_daily=float(ref.get("atr_pct") or 0) or None,
                avg_volume_20d=float(ref.get("volume") or 0) or None,
                value_cr=float(ref.get("value_cr") or 0) or None,
                sector=ref.get("sector") or "",
                # 08-Sep-2026, IGN — same self._circuit_ref cache
                # refresh_contexts() populates for ref_symbols, which
                # already covers the full bench (see that function's own
                # comment), so no separate fetch is needed for a bench-only,
                # tick-built context either.
                upper_circuit=(float(cq.get("upper_circuit") or 0) or None),
                lower_circuit=(float(cq.get("lower_circuit") or 0) or None),
                daily_feats=self._daily_feats(sym),
                daily_bars=self._daily_bars(sym),
                as_of=datetime.now(IST),
                live_fields=("bars",),
                fetched=_fetched_snapshot(
                    live, vwap, float(ref.get("close") or 0) or None),
            )
            touched += 1
            bench_only_new += 1

        # THROTTLED, NOT PER-CYCLE — this function runs every 15s and a line
        # every cycle would be noise. Logged UNCONDITIONALLY at the interval
        # (including when the count is 0) rather than only when something
        # happened: a check that only speaks when it has good news to report
        # is not distinguishable from a check that stopped running at all.
        now = datetime.now(IST)
        interval = cfg_float("intraday_context_refresh_s", 300.0)
        if (now - self._last_bars_log_at).total_seconds() >= interval:
            self._last_bars_log_at = now
            bench_only_live = sum(
                1 for c in self._contexts.values()
                if c.live_fields == ("bars",))
            logger.info(
                f"  live bars: {bench_only_live} bench-only context(s) built "
                f"from ticks alone (beyond the {cfg_int('intraday_max_universe', 40)} "
                f"historical_data names), {bench_only_new} new this cycle")
        return touched

    def apply_live_depth(self, feed) -> int:
        """
        Overlay live 5-level market depth (Kite FULL mode) onto contexts —
        Stage D4, 24-Aug-2026. Own switch (`intraday_depth_mode_enabled`),
        independent of the range/VWAP overlay in `apply_live_quotes()`
        above — CAPTURING depth and GATING on it are separate
        commitments, same "propose, never auto-apply" split this project
        draws everywhere else. `analysis.overlays.depth_ok()` is the
        consumer; this function only keeps `ctx.depth` current.

        Depth itself is only ever present for symbols `price_feed.py::
        set_depth_symbols()` has put in FULL mode (`IntradayEngine.
        context_symbols()`, called on the same slow timer resubscribe()
        already runs on) — a symbol outside that set simply has
        `ctx.depth` stay `None`, read by `depth_ok()` as "no data yet",
        never as "empty book".
        """
        if feed is None or not cfg_bool("intraday_depth_mode_enabled", False):
            return 0
        touched = 0
        for sym, ctx in (self._contexts or {}).items():
            d = feed.depth(sym)
            if d:
                ctx.depth = d
                touched += 1
        return touched

    def refresh_trend_context(self) -> int:
        """
        Live evidence for assess_trend()'s runner/deterioration checks on
        every held SWING position — refreshed on the slow timer, not once a
        day.

        UNTIL NOW. policy["_trend_ctx"] was populated only inside
        manage_open_positions(), which per its own comment is "only ever
        written once a day... at EOD" (see engine.py's apply_live_quotes
        docstring, which already pointed at that line). This class's live
        15s loop calls evaluate_exit() every cycle, all session, with a
        policy dict that never carried this key — grep confirms zero other
        references to `_trend_ctx` anywhere in this file before this method.
        So target_decision()'s runner conversion and deterioration_check()'s
        "thesis broke while in profit" exit were both blind for the entire
        trading day, every day.

        NEITHER FIRED INCORRECTLY. TrendQuality.has_evidence requires
        checks >= exit_runner_min_checks (default 3); zero live evidence
        means has_evidence is False, and target_decision() explicitly banks
        rather than runs when that is true ("no evidence is a reason to
        bank, not a reason to run"). So the gap was silent and safe, not
        dangerous — but it meant a position hitting 3R at 11am was ALWAYS
        banked, never run, no matter how strong the actual trend was,
        because the evidence to say otherwise only ever existed
        retroactively, after the position had usually already been closed.

        Reuses load_signal_context() verbatim — the same pure fetch
        manage_open_positions() already trusts — rather than a second
        implementation that could quietly disagree with it. Also attaches
        dist_vwap_live from the live tick VWAP already sitting in
        self._contexts (apply_live_quotes(), every 15s) — the one vote in
        assess_trend()'s list that is genuinely live rather than a
        faster-refreshed snapshot of last night's numbers.

        Behind its own switch, DEFAULT OFF. This changes which live SWING
        exits fire — a position can now legitimately convert to a runner,
        or exit early on deterioration, during market hours, neither of
        which could happen before. That is a money-moving behaviour change
        on the LIVE book, so it waits for an explicit flip like everything
        else in this class, not a default-on "fix".
        """
        if not cfg_bool("exit_live_trend_ctx", False):
            return 0

        symbols = sorted({p["symbol"] for p in self.positions
                          if (p.get("framework") or "SWING").upper() == "SWING"
                          and p.get("symbol")})
        if not symbols:
            self._trend_ctx = {}
            if self._policy is not None:
                self._policy["_trend_ctx"] = self._trend_ctx
            return 0

        try:
            from control.exit_rules import load_signal_context
            ctx = load_signal_context(self.sb, symbols)
        except Exception as e:
            logger.warning(f"  trend context unavailable ({e}) — runners and "
                           f"deterioration exits abstain this cycle")
            ctx = {}

        # The one live vote: today's price against today's session VWAP,
        # already flowing through self._contexts every 15s (apply_live_quotes).
        # Written onto the SAME dict assess_trend() reads, matching the
        # pattern load_signal_context() already uses for _structure_highs/lows.
        for sym, row in ctx.items():
            c = self._contexts.get(sym)
            if c and c.ltp and getattr(c, "vwap", None):
                row["dist_vwap_live"] = round((c.ltp - c.vwap) / c.vwap * 100.0, 3)

        self._trend_ctx = ctx
        if self._policy is not None:
            self._policy["_trend_ctx"] = ctx

        missing = [s for s in symbols if s not in ctx]
        if missing:
            logger.warning(f"  no live trend context for {len(missing)}/{len(symbols)} "
                           f"position(s): {', '.join(missing)} — runner/deterioration "
                           f"checks abstain for these this cycle")
        return len(ctx)

    def requeue_runway_refused_shorts(self) -> list[str]:
        """
        Once per session, in the OPENING phase (09:15-09:30, when a fresh
        short obviously clears the 75-minute runway requirement): pull
        yesterday's runway-refused shorts and re-seed the ones that gapped
        down again into TODAY's universe.

        RE-SEEDS THE UNIVERSE, NOT THE ORDER. This only adds symbols back to
        self._universe so evaluate_intraday_setups() looks at them again
        THROUGH THE FULL PIPELINE — structure, cost, AI, allocator, and
        can_short() itself, all unchanged. No entry path here bypasses the
        allocator (FR5, docs/1_PHASE4_ARCHITECTURE.md) — this only decides
        what gets LOOKED at again, never what gets taken.

        GAP-DOWN CONTINUATION ONLY — see _gap_continuation_shorts(). A
        refused-then-quiet name is not re-seeded; only one where the tape
        itself kept confirming the thesis overnight.

        Behind its own switch, DEFAULT OFF — unmeasured against this book's
        own outcomes yet, ships inert until an operator arms it, same
        posture as every other new consequential piece this session.
        """
        if not cfg_bool("intraday_requeue_runway_refused", False):
            return []
        from intraday.session import phase_at, OPENING
        from config import today_ist
        now = datetime.now(IST)
        if phase_at(now) != OPENING:
            return []
        today = today_ist().isoformat()
        if self._last_state.get("_runway_requeue_date") == today:
            return []  # already run once this session
        self._last_state["_runway_requeue_date"] = today

        yesterday = (today_ist() - timedelta(days=1)).isoformat()
        try:
            # paging-exempt: ONE day AND cost_verdict=BLOCKED_SHORTABILITY —
            # 15 rows for 14-Aug-2026, against 2289 detections that session.
            # The day filter alone would NOT be enough on this table.
            rows = (self.sb.table("intraday_setups").select("symbol,meta")
                      .eq("trade_date", yesterday)
                      .eq("cost_verdict", "BLOCKED_SHORTABILITY")
                      .execute().data or [])
        except Exception as e:
            logger.warning(f"  runway requeue: could not read yesterday's refusals ({e})")
            return []

        runway_rows = _parse_runway_refusals(rows)
        if not runway_rows:
            return []

        symbols = sorted({r["symbol"] for r in runway_rows if r.get("symbol")})
        try:
            y_rows = (self.sb.table("stock_data_daily").select("symbol,close")
                        .eq("date", yesterday).in_("symbol", symbols)
                        .execute().data or [])
            y_closes = {r["symbol"]: float(r["close"]) for r in y_rows if r.get("close")}
        except Exception as e:
            logger.warning(f"  runway requeue: could not read yesterday's closes ({e})")
            return []

        today_opens = {sym: c.day_open for sym, c in (self._contexts or {}).items()
                       if c.day_open}
        matched = _gap_continuation_shorts(runway_rows, y_closes, today_opens)
        if matched:
            self._universe = sorted(set(self._universe) | set(matched))
            logger.info(
                f"  runway requeue: {len(matched)} of {len(symbols)} yesterday's "
                f"runway-refused short(s) gapped down again at today's open — "
                f"back in today's universe, ample runway now: {', '.join(matched)}")
        elif symbols:
            logger.info(
                f"  runway requeue: {len(symbols)} runway-refused short(s) from "
                f"yesterday, none gapped down again — not re-seeded")
        return matched

    def _refresh_index_ltp(self, prices: dict[str, float]) -> None:
        """
        Freshen self._index_ctx.ltp from the live tick, unconditionally.

        WHY THIS EXISTS
        ----------------
        market_context.classify() gates the ENTIRE intraday book on the
        index's state, and until this was added the index was not on
        watch_symbols() at all — it never subscribed to the websocket, so it
        never ticked. Its price came only from the one-off REST call inside
        refresh_contexts(), the 300-second slow timer. Every fast-loop
        decision in between read a snapshot that could be up to five minutes
        old, silently — the same class of staleness the per-symbol
        stale_contexts() guard exists to catch, except this one path was
        exempt from that guard too, because self._index_ctx lives outside
        self._contexts, which is the only dict that guard inspects.

        UNCONDITIONAL, NOT GATED ON intraday_quote_mode. Every ordinary
        symbol's ltp is set the same way, unconditionally, in this function's
        per-symbol loop below — quote mode only gates the RANGE/VOLUME/VWAP
        overlay, never the price itself. The index should be held to the same
        standard: a live price does not require an opt-in switch.

        Mutates self._index_ctx in place rather than replacing it, so the
        existing prev_close/day_high/day_low/sector fields survive untouched
        and every OTHER reader of self._index_ctx this cycle sees the update.
        """
        if self._index_ctx is None:
            return
        from intraday.market_context import INDEX_SYMBOL
        px = prices.get(INDEX_SYMBOL)
        if px:
            self._index_ctx.ltp = float(px)

    def stale_contexts(self, max_age_s: float | None = None) -> dict[str, float | None]:
        """
        Which contexts are too old to decide on, and by how much.

        Only checks symbols that matter for trading decisions:
        - Open positions (must manage stops)
        - Today's intraday universe (top N actively evaluated)
        - Index (regime gate)

        Bench-only contexts are excluded — they are LTP-only, not decision-critical.
        A dead socket with a live cache is the failure this answers. Unknown age
        counts as stale — "we do not know when this was true" is not a reason to
        proceed.
        """
        limit = (max_age_s if max_age_s is not None
                 else cfg_float("intraday_context_max_age_s", 420.0))
        now = datetime.now(IST)

        # Symbols that actually need fresh contexts for decisions
        decision_symbols = set()
        decision_symbols.update(p["symbol"] for p in self.positions if p.get("symbol"))
        decision_symbols.update(self._universe)
        from intraday.market_context import INDEX_SYMBOL
        decision_symbols.add(INDEX_SYMBOL)

        return {
            s: c.age_seconds(now)
            for s, c in (self._contexts or {}).items()
            if s in decision_symbols and c.is_stale(limit, now)
        }

    def watch_symbols(self) -> list[str]:
        """
        Everything the TICK FEED must carry: open positions, every live swing
        candidate, and the intraday universe.

        Positions are non-negotiable — an unwatched position is an unmanaged
        stop. The other two are opportunity.

        This is deliberately WIDER than context_symbols(). A websocket
        subscription is nearly free (Kite allows 3000 instruments); a bar fetch
        is not. Conflating the two meant the expensive limit was applied to the
        cheap resource, and swing plans were dropped from the price feed to
        protect a budget they never spent — a swing candidate is evaluated by
        decide(symbol, ltp), which needs a price and no bars at all.

        THE INDEX IS INCLUDED, DELIBERATELY, FOR THE SAME REASON.
        market_context.classify() gates every intraday entry on the index's
        state — RISK_OFF blocks the whole 40-name book at once — yet the index
        was never on this list, so it never ticked. Its price was refreshed
        only on the 300s slow timer, meaning the single gate the whole book
        depends on could be running on a snapshot up to five minutes stale,
        silently, on every 15s cycle in between. See _refresh_index_ltp().

        THE BENCH IS INCLUDED TOO, NOT JUST self._universe — 10-Aug-2026. A
        websocket subscription is nearly free (Kite allows 3000 instruments);
        without it, a bench name outside today's static top 40 would never
        tick at all, and rerank_universe_live() would have nothing live to
        promote it on. This is the one line that turns the daily universe
        from "yesterday's list, replayed" into something that can actually
        notice a name moving today.
        """
        from intraday.market_context import INDEX_SYMBOL
        return sorted({p["symbol"] for p in self.positions if p.get("symbol")} |
                      {c["symbol"] for c in self.candidates if c.get("symbol")} |
                      set(self._universe) |
                      {e.symbol for e in self._bench} | {INDEX_SYMBOL})

    def _log_swing_state(self, prices: dict) -> None:
        """One line per cycle: what swing is eligible for, and why not more."""
        from analysis.trade_decision import decide, regime_min_rr
        from analysis.entry_ranking import rank
        from config import capital_for
        from execution.gates import is_paper
        if not self.candidates:
            return
        mx = cfg_int("swing_max_new_per_day", 2)
        keep = max(1, mx * 2)
        field = rank(self.candidates)[:keep]
        elig = {r.symbol: r for r in field}

        buyable, ready = 0, []
        for c in self.candidates:
            sym = c.get("symbol")
            ltp = prices.get(sym)
            if not sym or not ltp:
                continue
            try:
                # Same regime-aware min_rr as evaluate_candidates() — this is
                # a preview line and must not disagree with the real gate.
                d = decide(c, float(ltp), total_capital=capital_for("SWING"),
                           open_positions=self._swing_positions(),
                           min_rr=regime_min_rr(c.get("regime")),
                           vol_mult=self._overlay_vol_mult
                           * (self._swing_exposure().size_mult or 1.0))
            except Exception:
                continue
            if d.action not in ("BUY_NOW", "CHASE_LIMIT"):
                continue
            buyable += 1
            if sym in elig:
                ready.append(sym)

        try:
            taken, _m, _a = self._today_totals_cached("SWING")
        except Exception:
            taken = 0
        taken = max(taken, self._entries_taken)
        left = max(0, mx - taken)

        held = sum(1 for p in self.positions
                   if (p.get("framework") or "SWING").upper() == "SWING")
        logger.info(f"  swing: {held} held · {len(self.candidates)} watched · "
                    f"{buyable} buyable now · eligible today "
                    f"[{', '.join(elig) or 'none'}] · {taken}/{mx} entries used")

        # WRITTEN, NOT JUST LOGGED — 28-Aug-2026. Same numbers, one more
        # place they go: the dashboard's signal funnel used to reconstruct
        # "watched"/"scored" from master_shortlist and a recent-first
        # allocation_decisions window, neither of which is this function's
        # own count, and the operator caught the two disagreeing with this
        # log line. swing_heartbeat mirrors intraday_heartbeat's pattern —
        # one row, overwritten — so the dashboard reads exactly what this
        # line prints instead of approximating it from elsewhere.
        #
        # THROTTLED, NOT EVERY CYCLE — 28-Aug-2026. This function runs every
        # ~15s; writing to Supabase on every call would be 60x the rate
        # notifier.heartbeat() already uses for intraday_heartbeat (900s,
        # run.py's own `last_beat` gate) — flagged by the operator while
        # egress/storage headroom is already tight. Nobody reading a
        # dashboard needs sub-minute freshness on "how many names are
        # watched"; matching the existing 900s convention rather than
        # inventing a second cadence to reason about.
        now = datetime.now(IST)
        last = getattr(self, "_last_swing_hb_write", None)
        if last is None or (now - last).total_seconds() >= 900:
            try:
                self.sb.table("swing_heartbeat").upsert({
                    "id": 1, "ts": now.isoformat(),
                    "held": held, "watched": len(self.candidates),
                    "buyable_now": buyable, "ready_now": len(ready),
                    "taken": taken, "entries_cap": mx,
                    "eligible": ", ".join(elig) or None,
                }).execute()
                self._last_swing_hb_write = now
            except Exception as e:
                logger.debug(f"  swing heartbeat write failed — {e}")

        if ready and left:
            logger.success(f"     [SWING] ready to enter: {', '.join(ready)}")
        elif buyable and not ready and left:
            # The single most useful line, and it was invisible: plans ARE
            # buyable, they are simply not the ones the ranking prefers.
            logger.info(f"     {buyable} buyable but none in today's top {keep} — "
                        f"waiting for a ranked name rather than taking the first")
        elif not left:
            # "swing:" prefixed explicitly -- this line prints right above
            # _log_intraday_state's own summary every cycle, and intraday has
            # its own, completely independent budget check (see
            # _maybe_enter_intraday's "intraday daily entry budget spent").
            # Unlabelled, the two looked like one shared gate from the console.
            logger.info(f"     swing: daily entry budget spent ({taken}/{mx})")

    def _log_intraday_state(self, setups: list) -> None:
        """
        One line per cycle: what intraday scanned and found — mirroring
        _log_swing_state's own reason for existing.

        07-Aug-2026: that function's docstring already records the ORIGINAL
        shape of this problem — "the console showed the intraday engine scan
        in detail and swing not at all" — and was added to fix it. Nobody
        added the mirror once swing had its own heartbeat: intraday only
        logs when a detection clears every gate (SETUP_*, BLOCKED_*), so a
        quiet 15s cycle with nothing to report produces no line at all,
        while swing's unconditional summary keeps printing every cycle
        regardless. From outside, that reads as "only swing is running" —
        confirmed live: several minutes of consecutive cycles with the swing
        line repeating and nothing intraday-shaped between them, on a
        session that was in fact scanning normally the whole time
        (evaluate_intraday_setups runs unconditionally in cycle(), same as
        evaluate_candidates). The absence of a line was never evidence of
        anything; there was simply no line for "scanned, found nothing" to
        be.
        """
        held = sum(1 for p in self.positions
                   if (p.get("framework") or "SWING").upper() == "INTRADAY")
        scanned = len(self._contexts or {})
        names = [s["setup"].symbol for s in (setups or [])]
        logger.info(f"  intraday: {held} held · {scanned} scanned · "
                    f"{len(setups or [])} setup(s) this cycle "
                    f"[{', '.join(names) or 'none'}]")

        # WRITTEN, NOT JUST LOGGED — 28-Aug-2026, same reasoning as swing_
        # heartbeat (migration 125). The dashboard's "Scanned" showed
        # intraday_universe's row count (~40, today's official pre-screened
        # universe) under this log line's own name, and the operator caught
        # the two disagreeing ("171 scanned" here vs. "40" on the
        # dashboard) — intraday_universe is a SUBSET of what this line
        # actually counts (self._contexts also carries bench/backup names,
        # both frameworks' open positions, and live swing candidates).
        # Extends intraday_heartbeat (migration 126) rather than a new
        # table.
        #
        # THROTTLED TO THE SAME 900s notifier.heartbeat() ALREADY USES —
        # 28-Aug-2026. This function runs every ~15s; an unthrottled write
        # here would be a second, faster heartbeat cadence competing with
        # the existing one on the same row, and 60x its write rate, right
        # as the operator flagged egress/storage headroom running tight.
        # A separate `last` tracker (not reusing notifier's) because this
        # writes even on a quiet cycle with zero setups, which notifier.
        # heartbeat() is never called for.
        now = datetime.now(IST)
        last = getattr(self, "_last_intraday_hb_write", None)
        if last is None or (now - last).total_seconds() >= 900:
            try:
                self.sb.table("intraday_heartbeat").upsert({
                    "id": 1, "ts": now.isoformat(),
                    "scanned": scanned, "held": held,
                }).execute()
                self._last_intraday_hb_write = now
            except Exception as e:
                logger.debug(f"  intraday heartbeat scanned/held write failed — {e}")

    def _closed_today(self, framework: str) -> list[dict]:
        """Today's closed legs for one framework, cached briefly.

        One indexed read serves every candidate in a cycle instead of one
        query per candidate. Cleared whenever _auto_exit acts, so a stop is
        visible to the very next entry decision (the 27-second LENSKART
        re-entry this exists for), not after the 30 s TTL.
        """
        today = str(today_ist())
        fw = (framework or "").upper()
        key = (today, fw)
        cache = getattr(self, "_closed_today_cache", None)
        if cache is None:
            cache = self._closed_today_cache = {}
        hit = cache.get(key)
        if hit is not None and time.time() - hit[0] < 30:
            return hit[1]
        try:
            rows = (self.sb.table("closed_positions")
                    .select("id,symbol,framework,entry_date,exit_date,closed_at,"
                            "exit_reason,r_multiple,realized_pnl,exit_price,"
                            "entry_price,direction,actual_qty")
                    .eq("framework", fw)
                    .eq("entry_date", today)
                    .execute().data or [])
        except Exception as e:
            logger.debug(f"  closed-today lookup failed for {fw}: {e}")
            rows = hit[1] if hit is not None else []
        # A LIVE exit sets status CLOSING and waits for reconcile to write the
        # closed row. In that window the name is gone from self.positions
        # (ACTIVE only) and absent from closed_positions -- so without this a
        # stop could be re-entered before its outcome existed. PAPER closes
        # immediately, which is exactly the parity gap this closes.
        try:
            closing = (self.sb.table("open_positions")
                       .select("symbol,framework,entry_date,exit_date,updated_at,"
                               "exit_signal,active_sl,current_price,r_multiple_current,"
                               "direction,entry_price,current_qty")
                       .eq("framework", fw).eq("entry_date", today)
                       .eq("status", "CLOSING").execute().data or [])
        except Exception as e:
            logger.debug(f"  closing-today lookup failed for {fw}: {e}")
            closing = []
        for r in closing:
            rows.append({
                "id": None, "symbol": r.get("symbol"), "framework": fw,
                "entry_date": r.get("entry_date"),
                "closed_at": r.get("updated_at") or r.get("exit_date"),
                "exit_reason": r.get("exit_signal") or "EXIT_PENDING",
                "r_multiple": r.get("r_multiple_current"),
                "realized_pnl": None,
                "exit_price": r.get("active_sl") or r.get("current_price"),
                "entry_price": r.get("entry_price"),
                "direction": r.get("direction"),
                "actual_qty": r.get("current_qty"),
            })
        cache[key] = (time.time(), rows)
        return rows

    def _failed_today(self) -> set:
        """
        Intraday names that already lost money today.

        WHY THIS EXISTS
        ---------------
        Nothing stopped the engine re-entering a name it had just been stopped
        out of. `_held_by_framework` only asks whether a symbol is held RIGHT
        NOW, and the capacity gate counts only positions currently open — so the
        moment a loser closed, its slot reopened and the same symbol was free to
        come straight back through the same engine on the same thesis.

        On 31 Jul that is exactly what happened. ACMESOLAR was stopped out for
        -1.35R and re-bought two minutes later at the same 0.57 conviction; ZEEL
        was invalidated and re-entered. Seven entries were taken against a cap of
        five because re-entries did not count against anything.

        A level that has already failed once today is not the same setup at a
        discount — it is a level with a demonstrated seller at it, and the second
        attempt is the one professionals stand down from. The cost is real and
        one-sided: a genuine second breakout is missed, which costs opportunity;
        a revenge re-entry is taken, which costs money.

        Served from _closed_today()'s short-lived cache, so a hundred
        candidates do not mean a hundred queries; that cache is cleared
        whenever an exit is acted on, so a stop is visible immediately.
        """
        return {r["symbol"] for r in self._closed_today("INTRADAY")
                if r.get("symbol")
                and float(r.get("r_multiple") or r.get("realized_pnl") or 0) < 0}

    def _held_by_framework(self, symbol: str, framework: str) -> bool:
        """
        Does THIS framework already hold this symbol, under any product?

        The product key lets swing and intraday both hold a name. It must not
        let ONE framework hold it twice. That is not hypothetical: changing
        intraday_product from CNC to MIS leaves yesterday's CNC intraday
        positions invisible to a product-keyed guard, so the engine would open a
        second MIS tranche in a name it already holds — two intraday positions,
        two stops, one thesis, and a square-off that only knows about one.

        Cross-framework is the opportunity. Within a framework it is a bug.
        """
        fw = (framework or "INTRADAY").upper()
        return any((x.get("symbol") == symbol
                    and (x.get("framework") or "SWING").upper() == fw)
                   for x in self.positions)

    def _ign_open_position(self, symbol: str) -> dict | None:
        """
        The open INTRADAY/IGN position for this symbol, if any — the
        exit-lag probe's own lookup (event_core.py, migration 135).
        Returns the actual dict from self.positions, not a copy, so a
        caller mutating it (recording the probe's own result in-process)
        stays consistent with what the next load_state() would re-fetch.

        Only one match is possible: two INTRADAY positions in the same
        symbol cannot coexist (_held_by_framework's own guard, one book
        one symbol).
        """
        for p in self.positions:
            if (p.get("symbol") == symbol
                    and (p.get("framework") or "").upper() == "INTRADAY"
                    and (p.get("sub_engine") or "").upper() == "IGN"):
                return p
        return None

    def _stock_row(self, symbol: str) -> dict:
        """
        The daily fundamentals row the shortability filter reads.

        Cached per session and loaded ONCE for the whole universe rather than
        per symbol per cycle: the filter runs inside the 15-second loop, and a
        per-name query there would put ~40 round trips in front of exit
        evaluation on live positions.

        The date is chosen the way `scanner._latest_date` chooses it — by
        whether the traded-value column is actually populated, not by max(date).
        A pipeline run dated today before the bhavcopy publishes writes a row
        with value_cr, delivery_pct and delivery_qty null, and reading a null
        traded value as ZERO is what emptied the universe on 05-Aug. Missing data
        and a failed test must not produce the same answer, so an unavailable row
        returns {} and the filter's checks that depend on it are SKIPPED rather
        than failed — the ones that matter most (runway, upper-band proxy) read
        the live context and still run.
        """
        today = today_ist().isoformat()
        if getattr(self, "_stock_rows_day", None) != today:
            self._stock_rows_day, self._stock_rows = today, {}
            try:
                from intraday import scanner
                ref = scanner._latest_date(self.sb)
                if ref:
                    rows = (self.sb.table("stock_data_daily")
                            .select("symbol,value_cr,delivery_pct,asm_flag,fo_ban_flag")
                            .eq("date", ref).execute().data) or []
                    self._stock_rows = {r["symbol"]: r for r in rows}
                    logger.debug(f"  shortability: {len(self._stock_rows)} rows from {ref}")
            except Exception as e:
                # Loud, because every check that reads this row is silently
                # skipped when it is empty — and a short filter that skips its
                # squeeze and liquidity checks is not the filter it claims to be.
                logger.warning(f"  shortability: daily rows unavailable ({e}) — the "
                               f"squeeze and liquidity checks will be SKIPPED. "
                               f"Runway and the band proxy still apply.")
        return self._stock_rows.get(symbol, {})

    def _other_framework_holding(self, symbol: str, framework: str) -> dict | None:
        """
        Is the OTHER book already in this name? Returns the position, or None.

        ONE SYMBOL, ONE BOOK — AND IT IS NOW ENFORCED IN BOTH DIRECTIONS.

        The rule was written down twice and implemented once. The intraday side
        skipped any symbol appearing in `self.positions`, which blocks a name the
        swing book holds. The swing side called `_held_by_framework(sym,
        "SWING")`, which does not look at the intraday book at all — and its own
        comment block opens with "checked across BOTH frameworks, not just
        swing" and closes by saying an intraday MIS tranche "does not block
        this". Those two sentences cannot both be true, and the code implemented
        the second one.

        The asymmetry ran in the dangerous direction. Intraday, which is PAPER,
        refused to touch a name swing held. Swing, which is REAL MONEY, would
        buy a name the paper book was already trading. So the collision could
        only ever be created by the live book, and only ever on top of a
        simulated position — which is also the case nothing reconciles, because
        one row is PAPER and one is LIVE and neither square-off knows about the
        other.

        WHY ONE BOOK PER NAME IS THE RIGHT POLICY HERE, not merely the tidy one:

          · The exit ladders contradict each other. `exit_policy` flattens MIS
            by 15:15; `position_lifecycle` runs a multi-week thesis with a
            15-session time stop. Held together, the intraday square-off sells
            into the swing plan's morning and the swing trail sits under an
            intraday stop that has already fired.
          · At Rs 20,000 it is concentration, not diversification. An intraday
            setup is sized at up to 25% of capital and a swing plan takes its
            own tranche; the same name in both books is a third of the account
            on one thesis, and neither book's sizing knows about the other.
          · The learning loop cannot attribute the result. `signal_log` scores
            the swing signal, `intraday_setups` scores the detection, and one
            price series produced both — so the same move is counted twice, once
            in each book's expectancy.

        Cross-framework was originally called "the opportunity" migration 028
        unlocked. Migration 028 unlocked the KEY — two rows can coexist without
        overwriting each other, which is what makes reconcile correct. That is a
        storage guarantee, not a trading policy, and it was read as permission.

        Switchable, because it is a policy and not a safety invariant, and the
        operator is the one who trades the account.
        """
        if not cfg_bool("one_framework_per_symbol", True):
            return None
        fw = (framework or "INTRADAY").upper()
        for x in self.positions:
            if x.get("symbol") != symbol:
                continue
            other = (x.get("framework") or "SWING").upper()
            if other and other != fw:
                return x
        return None

    def _held(self, symbol: str, product: str) -> bool:
        """
        Is this (symbol, product) already held?

        Keyed the same way open_positions is, so the guard and the constraint
        can never disagree. Asking by symbol alone was correct while one row per
        symbol was the rule; now it would refuse a legitimate intraday MIS
        tranche because a swing CNC core exists — the exact opportunity
        migration 028 was written to unlock.
        """
        p = (product or "CNC").upper()
        return any((x.get("symbol") == symbol
                    and (x.get("product") or "CNC").upper() == p)
                   for x in self.positions)

    def _confidence_floor(self) -> float:
        """
        How convinced the engine must be, given what is left to spend today.

        base at a full budget, rising linearly to `scarce` at zero remaining.
        Reading the count from the broker log rather than tracking it in memory
        keeps it correct across a restart and across the two daemons, only one
        of which is acting at a time.
        """
        base   = cfg_float("intraday_min_confidence", 0.55)
        scarce = cfg_float("intraday_min_confidence_scarce", 0.80)
        used = min(1.0, self._entries_today() / max(1, self._entry_cap()))
        return round(base + (scarce - base) * used, 3)

    def _entry_cap(self) -> int:
        """
        The budget the floor above is measuring consumption OF.

        This read `intraday_max_orders_per_day` (20) — the BROKER's daily order
        cap, a risk limit on how many orders may be sent. The budget entries
        are actually drawn from is `intraday_max_new_per_day` (10), checked in
        _maybe_enter_intraday. Two different numbers for two different things,
        and the floor was scaling against the wrong one, so it rose at exactly
        half the intended rate: on 12-Aug-2026 the tenth and final entry of the
        day left the floor reading 0.675 — "half the budget spent" — when the
        budget was in fact fully spent and the floor should have been at
        `intraday_min_confidence_scarce` (0.80) since the entry before.

        The cost was not theoretical. The floor stopped at 0.675 and stayed
        there; SDN's modal confidence on a down tape is 0.66 (0.62 base + 0.04
        for negative RS), so every short the session offered after 09:38 was
        refused by fifteen thousandths of a point, by a bar that was itself set
        by ten losing longs taken in the first six minutes.
        """
        try:
            return max(1, cfg_int("intraday_max_new_per_day", 4))
        except Exception:
            return 4

    def _entries_today(self) -> int:
        """
        Intraday positions ENTERED today, open or already closed.

        This used to read intraday_broker_log via _today_totals, which only LIVE
        orders write to. Intraday runs in PAPER, so the count was 0 on every
        cycle of every session and the rising floor never rose — it sat at the
        0.55 base from 09:15 to 15:15. That is why a 0.57 VWR was entered at
        13:40 on 31 Jul with most of the day's budget already spent, while a
        0.97 GAP at 10:43 got nothing.

        Counting POSITIONS rather than orders is also the more honest measure of
        "budget spent": an order that never became a position consumed nothing,
        and a closed position still used its slot. It reads the same in paper and
        live, which is the point — a simulation whose gates behave differently
        from the live ones is measuring a system nobody will run.
        """
        try:
            # str(): today_ist() returns a date, and comparing a date to the
            # sliced string form of entry_date is silently always False — the
            # same zero-by-accident this function exists to fix.
            today = str(today_ist())
            n = len([p for p in self.positions
                     if (p.get("framework") or "").upper() == "INTRADAY"
                     and str(p.get("entry_date") or "")[:10] == today])
            closed = (self.sb.table("closed_positions")
                      .select("id", count="exact")
                      .eq("framework", "INTRADAY")
                      .eq("entry_date", today).execute())
            return n + int(closed.count or 0)
        except Exception as e:
            # Fail to the STRICT side. An unknown count previously meant used=0,
            # i.e. the lowest floor of the day — a query failure quietly made the
            # system take worse trades. Assume the budget is spent instead.
            logger.debug(f"  entries-today count failed, assuming budget spent: {e}")
            return self._entry_cap()

    def _ign_bootstrap_used_count(self) -> int:
        """
        How many of IGN's lifetime bootstrap-override slots (act_on_setups()
        / event_core._try_ign_fast_entry(), migration 133) have already been
        spent -- across open AND closed positions, across every process this
        daemon has ever been, not just this one.

        LIFETIME, not per-day like _entries_today() -- so this is fetched
        ONCE per process lifetime and cached rather than re-queried on every
        candidate: the only way it changes within a process is
        _consume_ign_bootstrap_slot(), called right after a bootstrap entry
        is confirmed. DB-backed rather than purely in-process because this
        daemon can restart mid-session (see _rehydrate_recorded()'s own
        reasoning) -- a purely in-memory counter would silently reset to 0
        on every restart and let the lifetime cap be exceeded.
        """
        if self._ign_bootstrap_used is not None:
            return self._ign_bootstrap_used
        try:
            open_n = len([
                p for p in self.positions
                if (p.get("framework") or "").upper() == "INTRADAY"
                and (p.get("sub_engine") or "").upper() == "IGN"
                and p.get("bootstrap_override_slot") is not None])
            closed = (self.sb.table("closed_positions")
                      .select("id", count="exact")
                      .eq("framework", "INTRADAY")
                      .eq("sub_engine", "IGN")
                      .not_.is_("bootstrap_override_slot", "null")
                      .execute())
            self._ign_bootstrap_used = open_n + int(closed.count or 0)
        except Exception as e:
            # Fail to the STRICT side, same philosophy as _entries_today() --
            # an unreadable count must never read as "budget available" for
            # a mechanism whose entire point is a hard lifetime cap. NOT
            # cached as spent: the failure is transient-query shaped, so the
            # next call gets a fresh chance to read it properly rather than
            # refusing IGN's bootstrap for the rest of the process on one
            # bad query.
            logger.debug(f"  IGN bootstrap-used count failed, assuming spent: {e}")
            return cfg_int("intraday_ign_exploration_trades", 10)
        return self._ign_bootstrap_used

    def _consume_ign_bootstrap_slot(self) -> None:
        """Call ONLY immediately after _maybe_open_paper() returns True for
        a bootstrap-override entry -- a downstream failure (fill failure,
        concurrency cap, paper capacity, ...) must not cost a lifetime slot
        (constraint 6 of the design)."""
        self._ign_bootstrap_used = self._ign_bootstrap_used_count() + 1

    def _swing_positions(self) -> list[dict]:
        """
        Only this book's own holdings. check_new_entry()'s caps — position
        count, sector, industry, open-risk budget — are scoped to swing by
        the function's own docstring ("every caller today is the swing
        book"), but every call site here passed self.positions unfiltered:
        an intraday PAPER position was consuming a swing slot. 5 real swing
        holdings plus 2 intraday paper ones read as "7/7 slots used" and
        refused every swing candidate today, regardless of how many swing
        slots were actually free.
        """
        return [p for p in self.positions if (p.get("framework") or "SWING").upper() == "SWING"]

    def context_symbols(self) -> list[str]:
        """
        What needs BARS, which is the genuinely expensive list.

        One historical_data call per symbol per refresh, on an endpoint rate
        limited far more tightly than quotes. Only two things need bars: the
        intraday engines, which compute ranges and VWAP from them, and open
        positions, whose exit rules read the high-water mark.

        Swing candidates are excluded because nothing about them consumes bars.
        """
        return sorted({p["symbol"] for p in self.positions if p.get("symbol")} |
                      set(self._universe))

    def refresh_advisory(self) -> None:
        """
        Refresh event data and AI advice. SLOW timer only.

        Both are advisory: if either fails the engines carry on with mechanics
        alone, which is the correct degradation because they were never
        dependent on it.
        """
        try:
            from intraday.news_gate import NewsGate
            if self._news is None:
                self._news = NewsGate(self.sb)
            self._news.refresh(self.watch_symbols())
        except Exception as e:
            logger.warning(f"  news gate refresh failed: {e}")

        # Structural overlays — expiry-day sizedown x VIX-regime exposure.
        # Computed ONCE here rather than inside decide()/evaluate_intraday_
        # setups(), which run per-candidate every 15s: vol_exposure() and
        # expiry_size_multiplier() each read Supabase, and up to ~60 swing
        # candidates x ~40 intraday names every cycle would turn one book-level
        # read into a hundred.
        try:
            from analysis.overlays import expiry_size_multiplier, vol_exposure
            exp_mult = expiry_size_multiplier()
            vol_mult, vol_why = vol_exposure()
            # exp_mult is INTRADAY-ONLY — see the __init__ comment on these
            # two attributes for why. vol_mult alone is shared with swing.
            self._overlay_intraday_mult = exp_mult * vol_mult
            self._overlay_vol_mult = vol_mult
            note = f"expiry x{exp_mult:.2f}, {vol_why}"
            if note != self._overlay_note:
                if vol_mult < 1.0 or exp_mult < 1.0:
                    logger.info(f"  overlays: {note} -> intraday x{self._overlay_intraday_mult:.2f}, "
                                f"swing x{vol_mult:.2f}")
                self._overlay_note = note
        except Exception as e:
            # Fail OPEN to no scaling, same as the functions' own internal
            # fallback — an overlay that cannot read its input is not a
            # reason to stop trading, only a reason to stop shrinking.
            logger.warning(f"  structural overlay refresh failed: {e}")
            self._overlay_intraday_mult = 1.0
            self._overlay_vol_mult = 1.0

        # The AI reviews setups ALREADY DETECTED since the last refresh, so its
        # latency is absorbed between slow ticks rather than blocking a decision.
        #
        # OPEN POSITIONS MUST BE INTRADAY'S OWN — 27-Aug-2026. self.positions is
        # the whole open_positions table, swing and intraday pooled, same as the
        # concurrency check below (line ~4521) reads before filtering by
        # framework. This call was not filtering: the prompt told the AI "N
        # positions already open" and listed them as capacity/correlation
        # context, where N and every symbol were swing's book, not intraday's
        # (which was 0 held all session on 27-Aug). The AI cited exactly that —
        # "11 open positions limit new bets" — to veto intraday setups while
        # intraday itself held nothing. AVOID is a hard block (ai_advisor.
        # apply()), so a narrative number, not a real cap, was refusing trades.
        if self._pending_review:
            try:
                from intraday import ai_advisor, market_context as mkt
                mc = mkt.from_context(self._index_ctx)
                intraday_positions = [p for p in self.positions
                                       if (p.get("framework") or "SWING").upper() == "INTRADAY"]
                self._advice = ai_advisor.review(
                    self._pending_review, mc.state,
                    [p.get("symbol") for p in intraday_positions], self.sb)
            except Exception as e:
                logger.warning(f"  intraday AI review failed: {e}")
            finally:
                self._pending_review = []

    def refresh_universe(self) -> int:
        """
        Rebuild the intraday universe and its live-rerank bench. Daily input
        (stock_data_daily), so the underlying scan is on the slow timer —
        see scanner.universe() for why that is cheap even called every 300s.

        self._universe itself is then re-ranked continuously between slow
        ticks by rerank_universe_live(), called every 15s from cycle(). This
        call re-seeds it from the static score whenever the bench itself
        changes (a new date, or the first call of the session) — the correct
        starting point before any live tick has arrived to say otherwise.

        LIVE-REQUALIFIED ADMISSIONS ARE CARRIED FORWARD, NOT DISCARDED —
        15-Sep-2026. `scanner.universe()` is a STATIC rescore from yesterday's
        numbers; it has no way to know about a name `live_requalify_universe()`
        admitted moments ago (that method appends to `self._bench` directly,
        on its own 45s timer). An unconditional `self._bench = scanner.
        universe(...)` here silently discarded every such admission the
        instant this ran — every 300s, the SAME cadence `live_requalify_
        universe()`'s own docstring says it exists to run FASTER than ("so a
        newly-admitted name starts ticking within one of THIS timer's
        cycles, not the slow one's"). Confirmed live: 2026-09-10's log shows
        URBANCO re-logged as "LIVE REQUALIFIED" 69 times across 5.5 hours —
        once every ~287s, matching this 300s cycle almost exactly, meaning
        it was being re-discovered from scratch every cycle rather than
        staying admitted. A live admission carries `source != "bench"`
        (scanner.py's `UniverseEntry.source`, default "bench" for the
        static scan, "population_a/b/c_kite/c_ipo/d" for a requalified one);
        anything the fresh static scan didn't already reproduce this cycle
        is kept, not dropped, matching `live_requalify_universe()`'s own
        stated intent that a mid-session admission lasts the rest of the
        session.
        """
        if not cfg_bool("intraday_strategies_enabled", True):
            self._universe = []
            self._bench = []
            return 0
        try:
            from intraday import scanner
            fresh = scanner.universe(self.sb)
            self._bench = _merge_carried_bench(fresh, self._bench or [])
            limit = cfg_int("intraday_max_universe", 40)
            self._universe = [e.symbol for e in self._bench[:limit]]
        except Exception as e:
            logger.warning(f"  universe refresh failed: {e}")
            self._universe = []
            self._bench = []
        return len(self._universe)

    def rerank_universe_live(self, feed) -> None:
        """
        Re-rank self._universe from the bench using LIVE relative volume.
        Called every 15s from cycle() — cheap, since scanner.live_rerank() is
        pure arithmetic over ticks the websocket is already carrying (no DB,
        no historical_data call), which is exactly why the ranking can run on
        this loop while the expensive part (bars, in refresh_contexts()) stays
        on the 300s timer. See scanner.py's "LIVE RE-RANK" module docstring
        section for the full reasoning.

        A symbol promoted in here has no bars until the next slow tick picks
        it up via context_symbols() — a bounded, deliberate lag, not a bug;
        widening watch_symbols() to the bench is what let it start ticking at
        all rather than being invisible for the rest of the session.
        """
        if not self._bench or feed is None:
            return
        try:
            from intraday import scanner
            from intraday.config import minutes_since_open
            quotes = {e.symbol: feed.quote(e.symbol) for e in self._bench}
            limit = cfg_int("intraday_max_universe", 40)
            self._universe = scanner.live_rerank(
                self._bench, quotes, minutes_since_open(), limit)
        except Exception as e:
            logger.debug(f"  live universe re-rank skipped: {e}")

    def live_requalify_universe(self) -> int:
        """
        Stage D2, 23-Aug-2026 (docs/TRADEOS_ROADMAP.md, Track D). Checks
        names OUTSIDE today's static bench against their own live numbers
        — the gap rerank_universe_live() cannot close, because it can only
        reorder names already in the bench, and the bench is built once a
        day from yesterday's turnover/ATR.

        Runs on `intraday.config.live_requalify_interval_s()` (45s
        default), its own timer — see that function's docstring for why
        it is separate from the 300s bench rebuild. Called from run.py
        immediately followed by a resubscribe, so a newly-admitted name
        starts ticking within one of THIS timer's cycles, not the slow
        one's.

        COMPUTES AND LOGS UNCONDITIONALLY; ONLY ADMITS WHEN ARMED. Same
        "propose before it can act" shape as floor_only_rank — the check
        and its evidence accumulate in the log regardless of the switch,
        so there is something real to look at before deciding whether to
        arm `intraday_live_requalify_enabled`.

        THREE CANDIDATE POPULATIONS, THREE SEPARATE ARM SWITCHES. Stage
        D2b, 23-Aug-2026 — added after the operator armed
        `intraday_live_requalify_enabled` for Population A alone and
        separately asked for the nifty_total_market / IPO gap to be
        closed. Population B/C (unreferenced_candidates() — names outside
        stock_data_daily entirely) never ran through _qualifies(), so they
        carry weaker vetting than Population A (movement_rejected_
        candidates() — see live_requalify()'s own docstring on exactly
        which gate, min_price, is and is not covered for them). Bundling
        both under the switch the operator already armed for the
        narrower, already-reviewed population would be exactly the
        "silently widen a gate" failure this project's rules forbid — so
        Population B/C stays behind its OWN switch,
        `intraday_live_requalify_unreferenced_enabled`, defaulting OFF
        independently of Population A's.

        POPULATION D — 10-Sep-2026, docs/FINDINGS.md. Names that pass every
        static gate but were outranked out of today's bench (unlike
        Population A, which failed the movement gate outright) — confirmed
        live as why GRAPHITE/JSL/SARDAEN/PTCIL/PPLPHARMA were invisible all
        session despite qualifying. Fully vetted like the bench itself, so
        `intraday_live_requalify_unranked_enabled` ships armed True, unlike
        A/B/C's weaker-vetting caveat.
        """
        if not self._bench:
            return 0
        try:
            from intraday import scanner
            from kite.kite_client import fetch_quotes
            existing = {e.symbol for e in self._bench}
            move_pct = cfg_float("intraday_live_requalify_move_pct", 1.20)
            turnover_cr = cfg_float("intraday_live_requalify_turnover_cr", 25.0)
            min_price = cfg_float("intraday_min_price", 50.0)

            pop_a = scanner.movement_rejected_candidates(self.sb, exclude=existing)
            pop_bc = scanner.unreferenced_candidates(
                self.sb, exclude=existing | {c.symbol for c in pop_a})
            pop_d = scanner.unranked_qualifying_candidates(
                self.sb, exclude=existing | {c.symbol for c in pop_a}
                                 | {c.symbol for c in pop_bc})
            candidates = pop_a + pop_bc + pop_d
            if not candidates:
                return 0

            quotes = fetch_quotes([c.symbol for c in candidates])
            admitted = scanner.live_requalify(
                candidates, quotes, move_pct=move_pct, turnover_cr=turnover_cr,
                min_price=min_price)
            if not admitted:
                return 0
            for e in admitted:
                logger.info(f"  live requalify: {e.symbol} — {e.reason}")

            bc_symbols = {c.symbol for c in pop_bc}
            d_symbols = {c.symbol for c in pop_d}
            to_add = []
            a_enabled = cfg_bool("intraday_live_requalify_enabled", False)
            bc_enabled = cfg_bool("intraday_live_requalify_unreferenced_enabled", False)
            d_enabled = cfg_bool("intraday_live_requalify_unranked_enabled", True)
            for e in admitted:
                if e.symbol in bc_symbols:
                    if bc_enabled:
                        to_add.append(e)
                elif e.symbol in d_symbols:
                    if d_enabled:
                        to_add.append(e)
                elif a_enabled:
                    to_add.append(e)
            if to_add:
                self._bench = self._bench + to_add
            return len(admitted)
        except Exception as e:
            logger.debug(f"  live universe requalify skipped: {e}")
            return 0

    # ── evaluation ──────────────────────────────────────────────────────────
    def _sessions_held(self, entry_date) -> int:
        """
        Trading sessions since entry, on the SAME definition the pipeline uses.

        The session calendar is fetched once per day and held in memory:
        `control.position_lifecycle.sessions_between` is pure, so the only I/O
        is the one list load, and the 15-second loop stays free of per-position
        database reads.
        """
        if not entry_date:
            return 0
        from control.position_lifecycle import sessions_between, session_dates
        today = datetime.now(IST).date()
        if self._session_cal_day != today:
            # 400 days back covers any position this book could still hold.
            since = (today - timedelta(days=400)).isoformat()
            self._session_cal = session_dates(self.sb, since)
            self._session_cal_day = today
            if not self._session_cal:
                logger.warning(
                    "  session calendar unavailable — holding periods fall back "
                    "to an approximation and time-based exits may run late")
        return sessions_between(self._session_cal, entry_date, today.isoformat())

    def evaluate_positions(self, prices: dict[str, float]) -> list[dict]:
        """Run the shared exit state machine against live prices."""
        from control.position_lifecycle import evaluate_exit

        actions = []
        for p in self.positions:
            sym = p.get("symbol")
            ltp = prices.get(sym)
            if not sym or not ltp:
                continue

            # Second line of defence behind load_state()'s own filter: a row
            # with nothing left to sell can never produce a meaningful exit.
            # Without this the ladder returns EXIT_STOP every cycle forever
            # (and the notifier says "Exit all 0") while _auto_exit refuses to
            # act on qty<=0, so the position can never clear itself.
            if int(p.get("current_qty") or p.get("actual_qty") or 0) <= 0:
                warned = getattr(self, "_zero_qty_warned", None)
                if warned is None:
                    warned = self._zero_qty_warned = set()
                if sym not in warned:
                    warned.add(sym)
                    logger.error(
                        f"  {sym}: ACTIVE position with ZERO quantity skipped by "
                        f"the exit ladder — nothing to sell. The row must be "
                        f"closed or reconciled, not watched.")
                continue

            # SESSIONS, NOT CALENDAR DAYS — 18-Aug-2026. This read
            # `(datetime.now(IST).date() - entry_date).days`, while the
            # pipeline's caller of the same function counted trading sessions.
            # GABRIEL was held 8 sessions from 06-Aug to 17-Aug and this loop
            # told the operator "11 sessions", so exit_stall_days = 10 —
            # a number calibrated in sessions — actually fired at 7 of them in
            # the only process that ever fires it. Cached per day, so this
            # costs one database read a session rather than one per position
            # per 15-second cycle.
            held = self._sessions_held(p.get("entry_date"))

            # An INTRADAY position must NOT be managed by the swing policy: a
            # 3R target overrides the setup's own 2R, and a 15-SESSION time stop
            # is meaningless on a trade that must be flat by 15:20. Route by
            # framework, not by which loop happens to be running.
            if (p.get("framework") or "SWING").upper() == "INTRADAY":
                from intraday.exit_policy import (evaluate_intraday_exit,
                                                  load_intraday_policy,
                                                  last_completed_close)
                # Engine identity, same field the bootstrap-override/exit-lag
                # probe call sites already key on. "" (pooled) for any
                # position with neither field set.
                eng = (p.get("sub_engine") or p.get("strategy") or "").upper()
                if eng not in self._intraday_policy:
                    self._intraday_policy[eng] = load_intraday_policy(engine=eng or None)
                policy = self._intraday_policy[eng]
                # The close of the last FINISHED bar, for the invalidation
                # check. None when this symbol has no context or too few bars
                # yet, which `_invalidated` reads as "not confirmed" rather
                # than falling back to the tick. Only consumed when
                # `intraday_invalidation_require_close` is on.
                _c = self._contexts.get(p["symbol"])
                _bars = getattr(_c, "bars", None) or []
                d = evaluate_intraday_exit(
                    p, float(ltp), policy,
                    last_close=last_completed_close(_bars), bars=_bars)
            else:
                d = evaluate_exit(p, float(ltp), held, self._policy)
                self._track_trend_quality(p)
                self._shadow_scale_in(p, float(ltp))

                # ── Scale-out check: partial exit on regime deterioration ──
                # Only for SWING positions. Reuses evaluate_scale_out() which
                # checks regime deterioration, losing positions, and MTF conflict.
                # Only ONE regime trim per position per session.
                #
                # Without this the 15s guard re-derives the same SCALE_OUT
                # every few seconds while the regime stays bad, each one
                # halving what is left: on 2026-12-10 LAURUSLABS went
                # 9→5→3→2→1→0 in 35 seconds and five other names did the
                # same. That is a full exit executed as six partials at six
                # prices, and until the flat-row fix it also left the row
                # ACTIVE at zero. partial_booked_at is the same persisted
                # episode memory check_swing_regime_scale_outs() already
                # uses, so a restart does not repeat the trim either.
                try:
                    from control.position_lifecycle import evaluate_scale_out
                    from config import capital_for
                    if self._scale_out_episode_done(p):
                        pass
                    else:
                        regime = (self._policy or {}).get("_current_regime") or "NEUTRAL"
                        recent_regimes = [r.get("computed_regime") or r.get("regime")
                                          for r in (getattr(self, "_regime_history", []) or [])[:5]]
                        so_d = evaluate_scale_out(
                            p, float(ltp), regime=regime,
                            total_capital=capital_for(p.get("framework", "SWING")),
                            available_cash=capital_for(p.get("framework", "SWING")),
                            regime_history=getattr(self, "_regime_history", []))
                        if so_d["action"] == "SCALE_OUT":
                            actions.append({"position": p, "decision": so_d, "ltp": float(ltp)})
                except Exception as e:
                    logger.debug(f"  {p.get('symbol')}: scale-out check skipped — {e}")
            # LIVE METRICS ON EVERY CYCLE, INCLUDING WHEN NOTHING IS TO BE DONE.
            #
            # This loop only ever wrote to a position when it was ACTING on it —
            # a partial, an exit, a trail. So high_water_mark stayed at the entry
            # price for the life of the trade and max_favorable_excursion was
            # never written at all. close_position() copies those columns
            # through, which is why all fourteen closed intraday positions carry
            # NULL for both.
            #
            # The cost is that the intraday book cannot be measured the way the
            # swing book can. "Median capture ratio 3%" and "24 of 28 losers had
            # been in profit" — the two measurements that rebuilt the swing exit
            # ladder — are both computed from MFE, and neither can be asked of
            # intraday. A book that cannot be measured cannot be improved, and
            # this one is PAPER precisely so that it can be.
            #
            # HOLD is where most of the excursion happens, so writing only on
            # action would miss the peak by construction.
            self._track_excursion(p, float(ltp))

            if d["action"] == "HOLD":
                continue
            actions.append({"position": p, "decision": d, "ltp": float(ltp)})
        return actions

    def _track_trend_quality(self, p: dict) -> None:
        """
        Continuous STRONG/INTACT/FADING/BROKEN telemetry for SWING
        positions — F-46, 21-Aug-2026.

        control.exit_rules.assess_trend()/deterioration_check() only ever
        RUN inside evaluate_exit() when gain_r >= exit_deterioration_min_r
        (1.0 by default), by design — cutting a position on trend noise
        below that floor is the exact mistake the deterioration gate exists
        to prevent. But that also meant the trend read was never even
        COMPUTED for a position sitting below 1.0R, which on this book is
        most of the time. Checked live: runner_evidence/runner_verdict on
        the last 20 closed swing trades — 100% NULL. The one signal in this
        codebase that reads like an in-trade prediction had never once been
        graded against an outcome, because its own read never reached a
        closed trade to be graded against.

        This does not change what evaluate_exit() decides — it is pure
        telemetry, the same category as _track_excursion()'s MFE/MAE/HWM,
        and is read at ANY gain_r rather than gated at 1.0R: a
        deteriorating structural read is more useful on record EARLY,
        before much is at risk, than only once a position happens to have
        crossed into profit. Whether this actually predicts anything is
        exactly the question this instrumentation exists to make
        answerable — see docs/FINDINGS.md F-46.
        """
        if (p.get("framework") or "SWING").upper() != "SWING":
            return
        try:
            ctx = (self._policy or {}).get("_trend_ctx") or {}
            sig = ctx.get(p.get("symbol"))
            if not sig:
                return
            from control.exit_rules import assess_trend
            tq = assess_trend(sig, p)
            if not tq.has_evidence:
                return
            # Only write on change — same debounce _track_excursion() uses,
            # so a quiet position does not cost a DB round trip every cycle.
            if (p.get("runner_verdict") == tq.verdict
                    and p.get("runner_evidence") == tq.checks):
                return
            upd = {"runner_evidence": tq.checks, "runner_verdict": tq.verdict}
            self._update_position(p, upd)
            p.update(upd)
        except Exception as e:
            logger.debug(f"  {p.get('symbol')}: trend telemetry skipped — {e}")

    def _shadow_scale_in(self, p: dict, ltp: float) -> None:
        """
        Track E, Stage E7. Detection always runs; EXECUTION only when
        armed — `swing_scale_in_auto_entry` (both modes) and, if SWING is
        LIVE, `swing_scale_in_live_auto_entry` too (migration 114). Both
        ship OFF, so this is BYTE-FOR-BYTE the same unconditional shadow
        log F-78 built until an operator explicitly arms one or both,
        mirroring every other Stage E mechanism's build-then-arm cadence
        (F-71..F-78 built OFF, F-79 armed seven of them on one explicit
        instruction).

        Skips a symbol with an add already in flight — `scale_in_status`
        on the row, or `self._pending_scale_ins` for the same restart-
        survives-in-DB / guard-survives-in-memory split `_pending_fills`
        already uses for a fresh entry.
        """
        if (p.get("framework") or "SWING").upper() != "SWING":
            return
        sym = p.get("symbol")
        if p.get("scale_in_status") == "PENDING_FILL" or sym in self._pending_scale_ins:
            return
        try:
            from control.position_lifecycle import evaluate_scale_in
            from config import capital_for
            ctx = (self._policy or {}).get("_trend_ctx") or {}
            sig = ctx.get(sym)
            tq = None
            if sig:
                from control.exit_rules import assess_trend
                tq = assess_trend(sig, p)
            regime = (self._policy or {}).get("_current_regime") or "NEUTRAL"
            intraday_regime = regime  # same source currently

            # ── MTF regime confirmation ──
            # Derive weekly regime from last 5 daily regimes (already in memory).
            # Block scale-in if weekly RISK OFF; reduce size by 25% on daily/intraday conflict.
            mtf_size_mult = 1.0
            mtf_scale_in_blocked = False
            if cfg_bool("mtf_regime_confirmation", True):
                recent_regimes = [r.get("computed_regime") or r.get("regime")
                                  for r in (getattr(self, "_regime_history", []) or [])[:5]]
                weekly_risk_off = sum(1 for r in recent_regimes if r == "RISK OFF") >= 3
                if weekly_risk_off and cfg_bool("mtf_weekly_risk_off_blocks_scale_in", True):
                    mtf_scale_in_blocked = True
                    self._session_mtf_blocks += 1
                    self._cycle_mtf_blocks += 1
                    logger.info(f"  {sym}: scale-in blocked — weekly regime RISK OFF (MTF)")
                    return
                if regime != intraday_regime:
                    mtf_size_mult = 0.75
                    self._session_mtf_reduces += 1
                    self._cycle_mtf_reduces += 1
                    logger.info(f"  {sym}: scale-in size reduced 25% — daily/intraday regime conflict")
            # ── Dynamic sizing inputs (all in-memory, zero Supabase) ──
            cands = self.candidates or []
            india_vix = float((cands[0] or {}).get("india_vix", 0) or 0) if cands else 0.0
            adv_decline = float((cands[0] or {}).get("advance_decline_ratio", 1.0) or 1.0) if cands else 1.0
            nifty_1d_chg = float((cands[0] or {}).get("nifty_1d_chg_pct", 0) or 0) if cands else 0.0

            conf_score = 0.0
            if nifty_1d_chg > 0.5:      conf_score += 0.30
            elif nifty_1d_chg > 0:      conf_score += 0.15
            elif nifty_1d_chg < -0.5:   conf_score -= 0.30
            elif nifty_1d_chg < 0:      conf_score -= 0.15
            if india_vix <= 14:         conf_score += 0.25
            elif india_vix <= 20:       conf_score += 0.10
            elif india_vix > 26:        conf_score -= 0.25
            elif india_vix > 22:        conf_score -= 0.10
            if adv_decline >= 1.5:      conf_score += 0.20
            elif adv_decline >= 1.0:    conf_score += 0.10
            elif adv_decline <= 0.5:    conf_score -= 0.20
            elif adv_decline <= 0.8:    conf_score -= 0.10
            regime_confidence = max(0.0, min(1.0, 0.5 + conf_score))

            unrealized_pnl = sum(
                (float(pp.get("current_price") or pp.get("entry_price") or 0)
                 - float(pp.get("entry_price") or 0))
                * float(pp.get("current_qty") or pp.get("actual_qty") or 0)
                for pp in self.positions
                if (pp.get("framework") or "SWING").upper() == "SWING"
            )
            session_pnl = unrealized_pnl + self._session_realized_pnl
            session_pnl_pct = session_pnl / capital_for("SWING") if capital_for("SWING") > 0 else 0.0

            total_trades = self._session_win_count + self._session_loss_count
            recent_win_rate = (self._session_win_count / total_trades) if total_trades > 0 else 0.5

            setup_quality = float((sig or {}).get("setup_quality", 0.5) or 0.5)

            fw = p.get("framework", "SWING")
            d = evaluate_scale_in(p, ltp, tq, self._swing_positions(),
                                  regime=regime, total_capital=capital_for(fw),
                                  available_cash=capital_for(fw),
                                  regime_confidence=regime_confidence,
                                  session_pnl_pct=session_pnl_pct,
                                  recent_win_rate=recent_win_rate,
                                  consecutive_wins=self._session_consecutive_wins,
                                  consecutive_losses=self._session_consecutive_losses,
                                  setup_quality=setup_quality,
                                  vol_mult=(self._overlay_vol_mult or 1.0) * mtf_size_mult)
            if d["action"] != "SCALE_IN":
                return
            if not cfg_bool("swing_scale_in_auto_entry", False):
                logger.info(f"  {sym}: scale-in shadow — {d['detail']} — "
                           f"swing_scale_in_auto_entry is off")
                return
            logger.info(
                f"  {sym}: SCALE_IN sizing — regime_conf={regime_confidence:.2f} "
                f"session_pnl={session_pnl_pct:+.2%} win_rate={recent_win_rate:.0%} "
                f"mtf_mult={mtf_size_mult:.2f} setup_q={setup_quality:.2f} qty={d.get('qty')} "
                f"swing={regime} intraday="
                f"{getattr(getattr(self, '_last_market_ctx', None), 'state', 'n/a')}")
            self._execute_scale_in(p, ltp, d)
            self._session_scale_ins += 1
            self._cycle_scale_ins += 1
        except Exception as e:
            logger.debug(f"  {sym}: scale-in shadow check skipped — {e}")

    def _execute_scale_in(self, p: dict, ltp: float, decision: dict) -> None:
        """
        Place the ONE add-on order `evaluate_scale_in()` sized, mirroring
        `_maybe_enter_swing()`'s own submit-then-confirm shape — same
        "write back immediately" discipline the F-67 double-buy fix
        established, because this is the same class of bug: an order
        placed and not recorded is re-derived and placed again next cycle.

        DELIBERATELY DOES NOT SET status='PENDING_FILL' ON THE ROW — that
        status hides a row from every exit reader (`self.positions`, GTT
        sync, `evaluate_exit()`). The original tranche must stay under
        full management while only the ADD's fill is unresolved, so a
        separate `scale_in_status` column tracks just the add — see
        migration 114's own comment for why.

        ACCOUNTING: entry_price/planned_stop/active_sl/planned_target/
        target_price are never in any patch this method or its
        confirmation path writes. Only current_qty/actual_qty/
        original_qty/invested_value grow, and the add's own price/risk
        are recorded separately (scaled_in_price/scaled_in_stop) for
        audit only — see `evaluate_scale_in()`'s own docstring for the
        full reasoning.
        """
        from execution.gates import is_paper
        sym = p.get("symbol")
        qty = int(decision.get("add_qty") or 0)
        if qty <= 0:
            return
        add_risk = float(decision.get("add_risk_per_share") or 0)
        live = not is_paper("SWING")
        if live and not cfg_bool("swing_scale_in_live_auto_entry", False):
            logger.info(f"  {sym}: scale-in ready ({decision['detail']}) but "
                       f"SWING is LIVE and swing_scale_in_live_auto_entry "
                       f"is off — shadow only")
            return

        slip = cfg_int("swing_entry_slip_bps", 20) / 10000.0
        limit = round(ltp * (1 + slip), 1)

        if not live:
            from execution import paper_broker
            from execution.paper_broker import capacity
            _allowed, _why, _left = capacity("SWING", self.sb, order_value=qty * ltp, mode="PAPER")
            if not _allowed:
                logger.info(f"  {sym}: scale-in paper skip — {_why}")
                return
            f = paper_broker.simulate_fill(sym, "BUY", qty, "LIMIT", limit, ltp,
                                           product=paper_broker.product_for("SWING"))
            if not f.ok:
                logger.info(f"  {sym}: scale-in paper fill did not clear — {f.message}")
                return
            self._merge_scale_in_fill(p, qty, f.fill_price, add_risk)
            logger.success(f"  📄 SCALE-IN FILLED (paper) {sym} {qty} @ "
                           f"{f.fill_price:.2f} — {decision['detail']}")
            return

        # ── LIVE ────────────────────────────────────────────────────────
        from execution.order_manager import OrderRequest, place
        res = place(OrderRequest(sym, "BUY", qty, "LIMIT", limit,
                                 reason=f"SCALE_IN: {decision['detail'][:100]}"),
                    self.sb, self.notifier, framework="SWING")
        if not (res and res.ok):
            return

        try:
            self._update_position(p, {
                "scale_in_status": "PENDING_FILL",
                "scale_in_order_id": str(res.order_id),
                "scaled_in_stop": round(add_risk, 2),
                "synced_at": datetime.now(IST).isoformat(),
            })
            p["scale_in_status"] = "PENDING_FILL"
            p["scale_in_order_id"] = str(res.order_id)
            # Guard set AFTER the write, matching the F-67 fix's own
            # ordering rationale exactly: a load_state() rebuild that has
            # not yet caught up with this write must not be able to erase
            # the guard one line after it was set.
            self._pending_scale_ins[sym] = str(res.order_id)
            logger.success(f"  🟡 SCALE-IN SUBMITTED {sym} {qty} @ ~{limit} "
                           f"(order {res.order_id}) — {decision['detail']} — "
                           f"awaiting fill confirmation")
        except Exception as e:
            logger.error(f"  {sym}: scale-in BOUGHT {qty} but could not be "
                         f"recorded as pending — {e}. It may be bought again "
                         f"next cycle. Reconcile against the broker NOW.")

    def _merge_scale_in_fill(self, p: dict, filled_qty: int, avg_price: float,
                             add_risk_per_share: float | None = None) -> None:
        """
        Fold a CONFIRMED add-on fill into the existing position row.

        entry_price/planned_stop/active_sl/planned_target/target_price are
        NEVER in this patch — see `_execute_scale_in`'s own docstring and
        migration 114's header for the precedent this follows
        (`reconcile_with_broker()`'s QTY_INCREASED branch already grows
        qty/invested_value without ever touching entry_price). original_qty
        grows in lockstep with current_qty so the current_qty <
        original_qty "a partial happened" read (alerts/send_alerts.py)
        stays meaningful for the combined size.
        """
        cur_qty = int(p.get("current_qty") or p.get("actual_qty") or 0)
        cur_orig = int(p.get("original_qty") or cur_qty)
        cur_invested = float(p.get("invested_value") or 0)
        new_qty = cur_qty + filled_qty
        patch = {
            "current_qty": new_qty, "actual_qty": new_qty,
            "original_qty": cur_orig + filled_qty,
            "invested_value": round(cur_invested + filled_qty * avg_price, 2),
            "scaled_in": True, "scaled_in_qty": filled_qty,
            "scaled_in_price": avg_price,
            "scaled_in_at": datetime.now(IST).isoformat(),
            "scale_in_status": None, "scale_in_order_id": None,
        }
        if add_risk_per_share is not None:
            patch["scaled_in_stop"] = round(add_risk_per_share, 2)
        self._update_position(p, patch)
        p.update(patch)

    def _resolve_pending_scale_ins(self) -> None:
        """
        The scale-in add's own confirm step — mirrors
        `_resolve_pending_fills()` exactly, keyed on `scale_in_status`
        rather than the row's own `status`, since the original tranche
        must stay ACTIVE (and fully managed) while only its add-on order
        is unresolved. SLOW TIMER ONLY, same rationale as the entry side.
        """
        try:
            rows = (self.sb.table("open_positions").select("*")
                      .eq("scale_in_status", "PENDING_FILL").execute().data or [])
        except Exception as e:
            logger.warning(f"  pending scale-ins: could not read — {e}")
            return
        if not rows:
            return

        from kite import kite_client
        kite = kite_client.get_kite()
        if not kite:
            return

        for pos in rows:
            sym = pos.get("symbol")
            order_id = pos.get("scale_in_order_id")
            if not order_id:
                continue
            try:
                hist = kite.order_history(order_id)
            except Exception as e:
                logger.debug(f"  {sym}: scale-in order_history failed for {order_id} — {e}")
                continue
            if not hist:
                continue

            final  = hist[-1]
            status = (final.get("status") or "").upper()

            if status == "COMPLETE":
                filled_qty = int(final.get("filled_quantity") or 0)
                avg_price  = float(final.get("average_price") or 0)
                if filled_qty <= 0 or avg_price <= 0:
                    logger.warning(
                        f"  {sym}: scale-in order {order_id} reports COMPLETE "
                        f"with no usable fill data ({filled_qty} @ {avg_price}) "
                        f"— leaving PENDING rather than guessing")
                    continue
                self._promote_pending_scale_in(pos, filled_qty, avg_price)

            elif status in ("REJECTED", "CANCELLED"):
                self._discard_pending_scale_in(pos, status)

            # Anything else is still live at the exchange — check again
            # next slow tick.

    def _promote_pending_scale_in(self, pos: dict, filled_qty: int, avg_price: float) -> None:
        sym = pos.get("symbol")
        order_id = pos.get("scale_in_order_id")
        try:
            self._merge_scale_in_fill(pos, filled_qty, avg_price)
        except Exception as e:
            logger.error(f"  {sym}: scale-in fill confirmed but the position "
                         f"row could not be updated — {e}. Still PENDING; "
                         f"will retry next cycle.")
            return
        self._pending_scale_ins.pop(sym, None)
        logger.success(f"  🟢 SCALE-IN CONFIRMED {sym} {filled_qty} @ {avg_price:.2f}")
        self.notifier.send(Action(
            sym, "SCALE_IN_CONFIRMED",
            f"Add-on fill confirmed: {filled_qty} @ ₹{avg_price:.2f}",
            f"Order {order_id} completed at the broker. Original entry "
            f"price and stop are unchanged — R-multiple keeps reading the "
            f"original tranche.",
            ltp=avg_price, urgency="NORMAL", framework="SWING"), force=True)

    def _discard_pending_scale_in(self, pos: dict, status: str) -> None:
        """
        The add-on order never became shares — REJECTED, or CANCELLED (a
        LIMIT day order that expired unfilled). The row itself SURVIVES —
        unlike a discarded fresh entry, this is an add to a real, already-
        held position, not a speculative new row.
        """
        sym = pos.get("symbol")
        try:
            self._update_position(pos, {
                "scale_in_status": None, "scale_in_order_id": None,
                "scaled_in_stop": None,
            })
        except Exception as e:
            logger.error(f"  {sym}: scale-in {status} at the broker but the "
                         f"pending flag could not be cleared — {e}. Clear "
                         f"manually; the original position is unaffected.")
            return
        self._pending_scale_ins.pop(sym, None)
        logger.info(f"  {sym}: scale-in add {status.lower()} at the broker — "
                   f"original position untouched, one add still available")

    def _track_excursion(self, p: dict, ltp: float) -> None:
        """Keep high_water_mark, MFE and MAE current. Cheap, and only on change."""
        try:
            entry = float(p.get("entry_price") or 0)
            if not entry or not ltp:
                return
            # Signed IN THE POSITION'S FAVOUR. `(ltp - entry)/entry` is the price
            # move, which for a short has the opposite sign to the P&L — so a
            # short in profit recorded a negative pnl_pct, its MFE (a max) only
            # ever captured its worst moment, and its MAE (a min) captured its
            # best. Every excursion statistic inverted, silently, and the
            # give-back rule that will eventually be calibrated on this data
            # would have been calibrated on it backwards.
            d = D.normalise(p.get("direction"))
            pct = D.gain_pct(entry, ltp, d)
            hwm = D.favourable_excursion(float(p.get("high_water_mark") or 0),
                                         ltp, entry, d)
            mfe = max(float(p.get("max_favorable_excursion") or 0.0), pct)
            mae = min(float(p.get("max_adverse_excursion") or 0.0), pct)

            # R-MULTIPLE — the dashboard's primary unit, and never written here.
            # control/position_lifecycle.py (SWING) writes r_multiple_current;
            # nothing on the intraday side ever did, so every intraday position
            # showed "Awaiting first price update" for its ENTIRE life, not
            # just its opening seconds. Found via SAPPHIRE: 17 minutes open,
            # already 0.1% off entry, still r_multiple_current=None.
            #
            # planned_stop, not active_sl, to match position_lifecycle's own
            # choice — R is measured against the ORIGINAL risk, not a trailed
            # one, or the number would compress every time the stop moves
            # rather than only when the price does.
            #
            # risk_per_share returns 0.0 for a stop on the wrong side of entry
            # (bad data or a position mid-repair) — that must read as unknown,
            # not as "exactly at breakeven", so None is written explicitly
            # rather than trusting gain_r's own 0.0 fallback for a zero risk.
            stop = float(p.get("planned_stop") or 0)
            risk = D.risk_per_share(entry, stop, d)
            r_now = round(D.gain_r(entry, ltp, risk, d), 3) if risk > 0 else None

            # RUPEE P&L — the frontend's primary displayed figure
            # (PositionsTab reads p.unrealized_pnl directly), and until now
            # only ever written once a day by manage_open_positions() at EOD.
            # This loop already refreshed pnl_pct live every cycle, so the
            # dashboard showed a live percentage next to a rupee figure frozen
            # since the previous evening's batch run — for BOTH books, since
            # this function serves swing and intraday positions alike. Signed
            # with D.sign so a SHORT's P&L moves the correct way; LONG is
            # unaffected (sign=+1).
            qty = int(p.get("current_qty") or p.get("actual_qty") or 0)
            unrealized_pnl = round(D.sign(d) * (ltp - entry) * qty, 2)
            current_value = round(ltp * qty, 2)

            # Only write when something actually moved, so a quiet position does
            # not produce a database round trip every 15 seconds per name. R is
            # part of that comparison, not just the excursion stats — a
            # position flat in raw percent terms can still have crossed an
            # R-based exit rung, which is the transition this dashboard exists
            # to surface.
            prev_r = p.get("r_multiple_current")
            r_moved = (r_now is None) != (prev_r is None) or (
                r_now is not None and prev_r is not None
                and abs(r_now - float(prev_r)) >= 0.01)
            prev_pnl = p.get("unrealized_pnl")
            # ₹1, not ₹0.01: at a 1-paise trigger almost every tick wrote a
            # full open_positions UPDATE (and PostgREST returns the whole
            # ~3KB row), on the 3s guard lane. A ₹1 lag in the dashboard's
            # stored P&L is invisible; the R trigger below (0.01R ≈ ₹2-4)
            # still governs material moves.
            pnl_moved = prev_pnl is None or abs(unrealized_pnl - float(prev_pnl)) >= 1.0
            if (not r_moved and not pnl_moved
                    and abs(hwm - float(p.get("high_water_mark") or 0)) < 0.005
                    and abs(mfe - float(p.get("max_favorable_excursion") or 0)) < 0.005
                    and abs(mae - float(p.get("max_adverse_excursion") or 0)) < 0.005):
                return

            upd = {"current_price": round(ltp, 2),
                   "current_value": current_value,
                   "unrealized_pnl": unrealized_pnl,
                   "high_water_mark": round(hwm, 2),
                   "max_favorable_excursion": round(mfe, 3),
                   "max_adverse_excursion": round(mae, 3),
                   "pnl_pct": round(pct, 3),
                   "r_multiple_current": r_now}
            self._update_position(p, upd)
            p.update(upd)
        except Exception as e:
            logger.debug(f"  {p.get('symbol')}: excursion tracking skipped — {e}")

    def _update_position(self, p: dict, upd: dict) -> None:
        """
        Update ONE position row, keyed on (symbol, product).

        open_positions is unique on the pair since migration 028. Matching on
        symbol alone writes this tranche's price, stop and excursion onto the
        other one when the same name is held CNC by swing and MIS by intraday —
        the exact corruption the composite key exists to prevent, and the reason
        DESIGN_NOTES sequences the two-book capability behind clean single-book
        operation.
        """
        # returning="minimal": nobody reads this response, and PostgREST's
        # default echoes the WHOLE updated row (~3KB) back. This runs for every
        # open position on the 3s guard lane, so that echo was the daemon's
        # single largest egress line. The write itself is unchanged.
        q = self.sb.table("open_positions").update(
            upd, returning="minimal").eq("symbol", p["symbol"])
        if p.get("product"):
            q = q.eq("product", p["product"])
        q.eq("status", "ACTIVE").execute()

    def _refresh_same_day_candidates(self) -> None:
        """
        Phase 4, 26-Aug-2026 — slow-timer refresh of
        self._same_day_candidates from swing_same_day_candidates, the table
        swing/signals/same_day_discovery.py::scan() writes. Called right
        after that scan on the same 300s tick (intraday/run.py), so this is
        a cheap re-read of what was likely just written, not a second
        discovery pass.
        """
        try:
            rows = (self.sb.table("swing_same_day_candidates").select("*")
                      .eq("date", today_ist().isoformat()).execute().data or [])
        except Exception as e:
            logger.debug(f"  same-day candidates refresh failed: {e}")
            return
        self._same_day_candidates = {r["symbol"]: r for r in rows if r.get("symbol")}

    def evaluate_candidates(self, prices: dict[str, float],
                            stale_symbols: set[str] | None = None
                            ) -> list[dict]:
        """Run the shared entry decision against live prices.

        New entries are blocked on symbols whose prices are stale (e.g.
        during a websocket outage). Exits/stops are handled by
        evaluate_positions() which is not gated on staleness — a stale price
        is a bad reason to enter, but never a reason to stop protecting an
        open position.
        """
        from analysis.trade_decision import decide, ACT_SKIP
        from config import capital_for

        stale_symbols = stale_symbols or set()

        # Phase 4, 26-Aug-2026 — Stage 2. self.candidates (the evening
        # pipeline's own immutable list) is never mutated; a same-day
        # discovery is appended to a LOCAL working list only, and only
        # once its own switch is on. It then flows through the exact same
        # decide()/ranking/allocator chain below as any evening candidate
        # — no second gate, no second R:R model.
        working_candidates = self.candidates
        if cfg_bool("swing_same_day_discovery_enabled", False) and self._same_day_candidates:
            already = {c.get("symbol") for c in self.candidates}
            extra = [c for sym, c in self._same_day_candidates.items() if sym not in already]
            if extra:
                working_candidates = self.candidates + extra

        regime = "NEUTRAL"
        if self.candidates:
            regime = self.candidates[0].get("regime") or "NEUTRAL"

        # Fetched ONCE per cycle, not per candidate: it is the same number for
        # every symbol and a REST call per name would be 40 calls every 15s.
        # In PAPER mode the broker is not spending real rupees — the position
        # is sized against the paper capital (swing_capital / TOTAL_CAPITAL),
        # not the real broker cash. Fetching from Kite in paper mode silently
        # caps every entry at whatever the live account happens to hold, which
        # for a small/empty broker account is far below the paper sleeve.
        from execution.gates import is_paper
        cash = None
        if is_paper("SWING"):
            cash = capital_for("SWING")
        else:
            try:
                from kite import kite_client
                cash = float((kite_client.fetch_margins() or {}).get("available_cash") or 0) or None
            except Exception:
                cash = None

        exp_mult = self._swing_exposure().size_mult

        # ── PRE-MARKET REGIME GATE — block/restrict new swing entries ──
        # Written by start_day.py step_regime_gate() into system_config.
        # Existing positions can still exit/trim; only new entries are affected.
        min_rr_override = None
        try:
            sb = get_supabase()
            blocked_row = (
                sb.table("system_config")
                  .select("value")
                  .eq("key", "swing_entries_blocked")
                  .execute().data
            )
            if blocked_row and blocked_row[0]["value"] == "true":
                reason_row = (
                    sb.table("system_config")
                      .select("value")
                      .eq("key", "swing_block_reason")
                      .execute().data
                )
                reason = reason_row[0]["value"] if reason_row else "unknown"
                logger.info(
                    f"  Swing entries blocked by pre-market gate: {reason} — "
                    f"skipping all new entries"
                )
                return []

            # Restricted mode: VIX > 25 — only structural-edge setups, higher min_rr
            restricted_row = (
                sb.table("system_config")
                  .select("value")
                  .eq("key", "swing_entries_restricted")
                  .execute().data
            )
            restricted = (
                restricted_row
                and restricted_row[0]["value"] == "true"
            )
            struct_edge_only = False
            if restricted:
                min_rr_row = (
                    sb.table("system_config")
                      .select("value")
                      .eq("key", "swing_block_min_rr_override")
                      .execute().data
                )
                if min_rr_row and min_rr_row[0]["value"]:
                    try:
                        min_rr_override = float(min_rr_row[0]["value"])
                    except (ValueError, TypeError):
                        pass
                se_row = (
                    sb.table("system_config")
                      .select("value")
                      .eq("key", "swing_block_struct_edge_only")
                      .execute().data
                )
                struct_edge_only = (
                    se_row and se_row[0]["value"] == "true"
                )

            if struct_edge_only:
                before = len(working_candidates)
                working_candidates = [
                    c for c in working_candidates
                    if c.get("struct_edge") == "YES"
                ]
                logger.info(
                    f"  Restricted mode (VIX>25): {before} -> "
                    f"{len(working_candidates)} struct_edge=YES candidates"
                )

        except Exception as e:
            logger.debug(f"  regime gate read failed, allowing entries: {e}")

        out = []
        # Every decision this cycle, not just the buyable/approaching subset
        # `out` keeps — _allocate_shadow reads this to build the allocator's
        # reservation field, which needs the whole watch list (decide() already
        # prices and sizes every candidate; WAIT ones just weren't kept before).
        self._all_swing_decisions = []
        for c in working_candidates:
            sym = c.get("symbol")
            ltp = prices.get(sym)
            if not sym or not ltp:
                continue
            # Block new entries on stale prices — exits still work via
            # evaluate_positions() which is not gated on staleness.
            if sym in stale_symbols:
                logger.debug(f"  {sym}: swing entry skipped — price stale")
                continue
            if any(p.get("symbol") == sym for p in self.positions):
                continue  # already held
            # min_rr FROM THE REGIME — F-43, 20-Aug-2026. decide() defaults to
            # a flat 1.0 when no min_rr is passed, so this call site entered
            # every regime at the same bar; the evening pipeline's own gate
            # was already regime-aware (min_rr_to_enter_<REGIME>) and this
            # simply never read it. See trade_decision.regime_min_rr().
            from analysis.trade_decision import chase_limit, regime_min_rr
            from analysis.portfolio_constraints import compute_dynamic_multiplier

            # ── Dynamic swing position sizing multiplier ──
            # Computed from in-memory state only — zero Supabase reads.
            # Base regime comes from evening pipeline; confidence is computed
            # from live ticks at this symbol's cycle.
            all_prices = prices or {}
            nifty_price = float(all_prices.get("NIFTY 50", all_prices.get("^NSEI", 0)) or 0)
            nifty_1d_chg = float((self.candidates[0] or {}).get("nifty_1d_chg_pct", 0) or 0) if self.candidates else 0.0
            india_vix = float((self.candidates[0] or {}).get("india_vix", 0) or 0) if self.candidates else 0.0
            adv_decline = float((self.candidates[0] or {}).get("advance_decline_ratio", 1.0) or 1.0) if self.candidates else 1.0

            # Regime confidence from market structure (price vs VWAP proxy via 1d chg, VIX, breadth)
            conf_score = 0.0
            if nifty_1d_chg > 0.5:      conf_score += 0.30
            elif nifty_1d_chg > 0:      conf_score += 0.15
            elif nifty_1d_chg < -0.5:   conf_score -= 0.30
            elif nifty_1d_chg < 0:      conf_score -= 0.15
            if india_vix <= 14:         conf_score += 0.25
            elif india_vix <= 20:       conf_score += 0.10
            elif india_vix > 26:        conf_score -= 0.25
            elif india_vix > 22:        conf_score -= 0.10
            if adv_decline >= 1.5:      conf_score += 0.20
            elif adv_decline >= 1.0:    conf_score += 0.10
            elif adv_decline <= 0.5:    conf_score -= 0.20
            elif adv_decline <= 0.8:    conf_score -= 0.10
            regime_confidence = max(0.0, min(1.0, 0.5 + conf_score))

            # Session P&L: unrealized from open positions + realized from exits this cycle
            unrealized_pnl = sum(
                (float(p.get("current_price") or p.get("entry_price") or 0)
                 - float(p.get("entry_price") or 0))
                * float(p.get("current_qty") or p.get("actual_qty") or 0)
                for p in self.positions
                if p.get("framework") == "SWING"
            )
            session_pnl = unrealized_pnl + self._session_realized_pnl
            session_pnl_pct = session_pnl / capital_for("SWING") if capital_for("SWING") > 0 else 0.0

            # Win rate / streak from in-memory counters
            total_trades = self._session_win_count + self._session_loss_count
            recent_win_rate = (self._session_win_count / total_trades) if total_trades > 0 else 0.5

            setup_quality = float(c.get("setup_quality", 0.5) or 0.5)

            size_mult = compute_dynamic_multiplier(
                regime=regime,
                regime_confidence=regime_confidence,
                session_pnl_pct=session_pnl_pct,
                recent_win_rate=recent_win_rate,
                consecutive_wins=self._session_consecutive_wins,
                consecutive_losses=self._session_consecutive_losses,
                setup_quality=setup_quality,
                vol_mult=self._overlay_vol_mult * (exp_mult or 1.0),
            )

            d = decide(c, float(ltp), total_capital=capital_for("SWING"),
                       open_positions=self._swing_positions(), regime=regime,
                       min_rr=min_rr_override or regime_min_rr(regime),
                       max_chase_pct=chase_limit(c),
                       available_cash=cash,
                       vol_mult=self._overlay_vol_mult * (exp_mult or 1.0),
                       size_mult=size_mult)
            self._all_swing_decisions.append({"candidate": c, "decision": d})
            if d.action in ("BUY_NOW", "CHASE_LIMIT"):
                out.append({"candidate": c, "decision": d, "ltp": float(ltp),
                            "state": "BUYABLE"})
                continue

            # PORTFOLIO FULL, NOT A BAD TRADE.
            #
            # decide() already ran check_new_entry(), and the ONLY reason this
            # candidate was refused is the regime-scaled slot limit
            # (max_positions) — not price, R:R, or missing data. That is
            # exactly the case act_on_candidates()._replacement_case() exists
            # for: a plan competing for capital against the weakest thing
            # already held, not against cash. Before this, a candidate refused
            # here was simply dropped and never reached that comparison at
            # all — the book could be sitting at 10/6 slots (RISK_OFF) while
            # swing_max_new_per_day (a different, unrelated pacing counter)
            # still had room left in it, and the swap alert — gated only on
            # that pacing counter — would never fire. Scoped to max_positions
            # specifically, not every constraint check_new_entry can return:
            # sector/industry/risk-budget refusals are a separate question
            # not addressed here.
            if d.action == ACT_SKIP and d.block_reason == "max_positions":
                out.append({"candidate": c, "decision": d, "ltp": float(ltp),
                            "state": "SLOT_FULL"})
                continue

            # THIS is what intraday data buys the swing strategy.
            #
            # The evening pipeline computes max_entry — the exact price at which
            # a setup's R:R becomes acceptable — from the CLOSE. On 24 Jul, 20 of
            # 43 candidates were priced just above their max_entry, several by
            # under 1%. Whether those trades ever became takeable is decided
            # entirely by intraday movement the evening run cannot see, and a
            # once-daily check answers the question ~18 hours late.
            #
            # Watching the approach rather than only the arrival is the point: an
            # alert fired AT max_entry leaves no time to place anything, while
            # one fired as price closes in lets a limit rest and be filled.
            if d.action == "WAIT" and d.max_entry and float(ltp) > d.max_entry:
                approach_pct = cfg_float("intraday_entry_approach_pct", 1.0)
                gap = (float(ltp) - d.max_entry) / d.max_entry * 100
                if gap <= approach_pct:
                    out.append({"candidate": c, "decision": d, "ltp": float(ltp),
                                "state": "APPROACHING", "gap_pct": gap})
        return out

    # ── acting ──────────────────────────────────────────────────────────────
    @staticmethod
    def _runner_stop_update(d: dict) -> dict | None:
        """
        Pure: what act_on_positions should persist when evaluate_exit()
        returns RUN with a widened stop. None means nothing to write — no
        new_sl was computed, or exit_rules.py's own never-loosen guard on
        new_sl itself already decided the runner's stop isn't moving.

        Mirrors position_lifecycle.py's manage_open_positions() batch path
        (elif act == "RUN": update["active_sl"] = decision["new_sl"]) —
        same two fields, same trigger, so the live daemon and the once-a-
        day batch can never disagree about what a RUN decision means.
        """
        if d.get("action") != "RUN" or not d.get("new_sl"):
            return None
        return {"active_sl": d["new_sl"], "trail_activated": True}

    def act_on_positions(self, actions: list[dict]) -> None:
        for a in actions:
            p, d, ltp = a["position"], a["decision"], a["ltp"]
            sym = p["symbol"]
            if (d["action"].startswith("EXIT") or
                    d["action"] in ("TRAIL_SL", "BOOK_PARTIAL", "SCALE_OUT")):
                self._log_decision_trace(sym, d["action"], d)
            urgency = "CRITICAL" if d["action"].startswith("EXIT") else "NORMAL"

            r_now = None
            try:
                entry = float(p.get("entry_price") or 0)
                stop0 = float(p.get("planned_stop") or 0)
                if entry and stop0 and stop0 < entry:
                    r_now = (ltp - entry) / (entry - stop0)
            except Exception:
                pass

            qty = int(p.get("current_qty") or p.get("actual_qty") or 0)
            book = int(d.get("book_qty") or 0)
            what = (f"Sell {book} of {qty}" if book else
                    f"Exit all {qty}" if d["action"].startswith("EXIT") else
                    "Adjust stop")

            self.notifier.send(Action(
                symbol=sym, kind=d["action"],
                headline=f"{what} — {d['detail']}",
                detail=(f"Entry ₹{p.get('entry_price')} · stop ₹{p.get('active_sl')} "
                        f"· reason {d['reason']}"),
                ltp=ltp, r_multiple=r_now, urgency=urgency,
                meta={"reason": d["reason"], "book_qty": book},
                # TRAIL_SL is a book update, not an urgent action — the SL is
                # persisted to the DB regardless of the notification. Suppress
                # repeated notifications when the SL ratchets continuously
                # (AI_TIGHTEN_SL, progressive trail): wait for the full rearm
                # window (45 min default) instead of re-sending every cycle.
                restate_on_change=False,
                # A swing position's exit is swing news even though the intraday
                # loop noticed it. Routed by the POSITION, not by the process.
                framework=(p.get("framework") or "SWING").upper(),
            ))

            # TRAIL_SL is a book update, not something you do — persist it so
            # the GTT sync has the new intended stop to push to the broker.
            if d["action"] == "TRAIL_SL" and d.get("new_sl"):
                try:
                    upd = {"active_sl": d["new_sl"],
                           "updated_at": datetime.now(IST).isoformat()}
                    # BREAKEVEN is not a trail. trail_activated flips the
                    # stop-breach label to TRAIL_SL_HIT, and recording a
                    # breakeven stop as a trailing one merges two different
                    # rules into one unreadable bucket.
                    if d.get("reason") == "BREAKEVEN":
                        upd["breakeven_moved"] = True
                    else:
                        upd["trail_activated"] = True
                    self._update_position(p, upd)
                    p.update(upd)
                except Exception as e:
                    logger.warning(f"  engine: trail persist failed for {sym} — {e}")

            # RUN is also a book update, not something you do — the same
            # gap TRAIL_SL above already closed, for the other branch that
            # widens a stop. Without this, a runner's broker-side GTT stays
            # pinned to the pre-runner stop until the next day's batch
            # catches up, while the position itself is carrying the most
            # open profit it will have all trade. See _runner_stop_update's
            # own docstring for why this mirrors the batch path exactly.
            runner_upd = self._runner_stop_update(d)
            if runner_upd:
                try:
                    upd = {**runner_upd, "updated_at": datetime.now(IST).isoformat()}
                    self._update_position(p, upd)
                    p.update(upd)
                except Exception as e:
                    logger.warning(f"  engine: runner stop persist failed for {sym} — {e}")

            # RUNNER TELEMETRY, WHENEVER evaluate_exit() COMPUTED IT —
            # F-46, 21-Aug-2026. control.exit_rules' target_decision()/
            # deterioration_check() populate runner_evidence/runner_verdict/
            # runner_since_r on the RUN/EXIT_TARGET/EXIT_DETERIORATION
            # branches, but nothing in this daemon ever persisted them —
            # manage_open_positions() (the once-a-day batch path) does, and
            # by the time it runs the position has usually already been
            # closed by THIS loop. Forwarded generically rather than gated
            # on the action: these keys are SWING-only (evaluate_intraday_
            # exit never sets them), so this is inert — not just harmless —
            # for every intraday action.
            runner_fields = {k: d[k] for k in
                             ("runner_evidence", "runner_verdict", "runner_since_r")
                             if d.get(k) is not None}
            if runner_fields:
                try:
                    self._update_position(p, runner_fields)
                    p.update(runner_fields)
                except Exception as e:
                    logger.debug(f"  engine: runner telemetry persist failed "
                                f"for {sym} — {e}")

            # SCALE_OUT is a partial exit — sell a portion, reduce position.
            if d["action"] == "SCALE_OUT" and d.get("book_qty", 0) > 0:
                scale_out_qty = int(d["book_qty"])
                try:
                    from execution.order_manager import OrderRequest, place
                    from execution.gates import is_paper, auto_exit_enabled
                    fw = (p.get("framework") or "SWING").upper()
                    if auto_exit_enabled(fw):
                        live = not is_paper(fw)
                        slip = cfg_int("swing_exit_slip_bps", 30) / 10000.0
                        limit = round(ltp * (1 - slip), 1)

                        if live:
                            res = place(OrderRequest(p["symbol"], "SELL", scale_out_qty, "LIMIT",
                                                    limit, reason=f"SCALE_OUT: {d['detail']}"),
                                        self.sb, self.notifier, framework=fw)
                            if res and res.ok:
                                left = int(p.get("current_qty") or p.get("actual_qty") or 0) - scale_out_qty
                                upd = {
                                    "current_qty": max(0, left),
                                    "actual_qty": max(0, left),
                                    "kite_qty": max(0, left),
                                    "partial_booked_qty": int(p.get("partial_booked_qty") or 0) + scale_out_qty,
                                    "partial_booked_price": ltp,
                                    "partial_booked_at": datetime.now(IST).isoformat(),
                                    "updated_at": datetime.now(IST).isoformat(),
                                }
                                if d.get("new_sl"):
                                    upd["active_sl"] = d["new_sl"]
                                self._update_position(p, upd)
                                p.update(upd)
                                self._record_scale_out(p)
                                if left <= 0:
                                    self._finalize_flat_remainder(p, d, ltp)
                                logger.info(f"  {p['symbol']}: SCALE_OUT {scale_out_qty} shares, "
                                           f"remaining {left}")
                                self._session_scale_outs += 1
                                self._cycle_scale_outs += 1
                        else:
                            from execution import paper_broker
                            paper_broker.close_partial(p["symbol"], scale_out_qty, ltp,
                                                     d["reason"], d["detail"], self.sb)
                            left = int(p.get("current_qty") or p.get("actual_qty") or 0) - scale_out_qty
                            upd = {
                                "current_qty": max(0, left),
                                "actual_qty": max(0, left),
                                "kite_qty": max(0, left),
                                "partial_booked_qty": int(p.get("partial_booked_qty") or 0) + scale_out_qty,
                                "partial_booked_price": ltp,
                                "partial_booked_at": datetime.now(IST).isoformat(),
                                "updated_at": datetime.now(IST).isoformat(),
                            }
                            if d.get("new_sl"):
                                upd["active_sl"] = d["new_sl"]
                            self._update_position(p, upd)
                            p.update(upd)
                            self._record_scale_out(p)
                            if left <= 0:
                                self._finalize_flat_remainder(p, d, ltp)
                            else:
                                self.load_state()
                            self._session_scale_outs += 1
                            self._cycle_scale_outs += 1
                            logger.info(f"  {p['symbol']}: SCALE_OUT {scale_out_qty} shares (paper), "
                                       f"remaining {left}")
                except Exception as e:
                    logger.warning(f"  {p.get('symbol')}: scale-out failed — {e}")

            # Gate on the POSITION's framework, not a fixed key. This read
            # cfg_bool("intraday_auto_exit") for every position, so a swing
            # exit was permitted or refused by the intraday switch — turning
            # intraday off would have silently frozen swing partial books on a
            # LIVE account, and swing_auto_exit did nothing here at all.
            from execution.gates import auto_exit_enabled
            fw = (p.get("framework") or "SWING").upper()
            if auto_exit_enabled(fw):
                self._auto_exit(p, d, ltp)

    def _auto_exit(self, p: dict, d: dict, ltp: float) -> None:
        """
        Phase 3 exits. Gated separately from entries by the FRAMEWORK's
        own auto-exit switch — swing_auto_exit or intraday_auto_exit.

        Exits are the safer half to automate — they reduce exposure, they act on
        a position that already exists, and the quantity is bounded by what is
        held. Entries commit new capital on a judgement call, so they stay
        manual longer.
        """
        from execution.order_manager import OrderRequest, place

        # TRAIL_SL AND HOLD ARE NOT EXITS. They must never reach an order.
        #
        # This function sold current_qty for ANY action with no book_qty, and
        # TRAIL_SL has no book_qty because it moves a stop rather than selling
        # anything. So a stop adjustment placed a market-priced SELL for the
        # whole position. GABRIEL was sold at 1420.00 on a TRAIL_SL that was only
        # asking to raise its stop to 1310.
        #
        # It never fired before only because the R-based trail needs 2R and no
        # position had reached it. Any position that ever did would have been
        # liquidated by its own trail — the bug was latent, not new.
        #
        # Whitelist rather than blacklist: an action not named here does not
        # place an order. A future action added to the exit policy should have to
        # opt IN to spending money.
        # EXIT_DETERIORATION belongs here and was missing. exit_rules.py
        # computes it, position_lifecycle routes it and alerts on it, and the
        # dashboard advertises it as a capability — but the daemon silently
        # dropped it, so the one exit designed to protect a PROFITABLE position
        # whose thesis broke was the one exit that needed a human to act. That
        # is the opposite of what it is for: it exists to beat the trail, and a
        # rule that only fires when you happen to be watching cannot.
        # EXIT_GIVEBACK and EXIT_STALL are here because position_lifecycle's own
        # order-placing branch already acts on them. Leaving them out made the
        # SAME decision execute or not depending on which process evaluated it —
        # the pipeline sold, the daemon alerted — and the daemon is the one
        # running every 15 seconds during market hours, so in practice the two
        # newest loss-cutting rules would almost never have fired.
        #
        # Divergent behaviour between two callers of one decision function is
        # the exact failure the "import the decision, never reimplement it"
        # rule exists to prevent; a whitelist that disagrees with the other
        # caller's whitelist reintroduces it by the back door.
        action = (d.get("action") or "").upper()
        if action not in DAEMON_EXIT_ACTIONS:
            return

        qty = int(d.get("book_qty") or 0) or int(p.get("current_qty") or p.get("actual_qty") or 0)
        if qty <= 0:
            return
        # A partial with no book_qty would sell everything. Refuse instead.
        if action == "BOOK_PARTIAL" and int(d.get("book_qty") or 0) <= 0:
            logger.error(f"  {p.get('symbol')}: BOOK_PARTIAL with no book_qty — "
                         f"refusing rather than selling the whole position")
            return

        # An exit changes today's closed set; the re-entry policy must see it
        # on the very next cycle, not after _closed_today's 30 s TTL.
        cache = getattr(self, "_closed_today_cache", None)
        if cache:
            cache.clear()

        # Paper: there is no broker to notice the holding vanish, so the close
        # has to be written here. Full exits go through close_position so the
        # outcome record is identical to a live one; partials only shrink the
        # quantity, exactly as reconcile does for real fills.
        from execution.gates import is_paper
        fw = (p.get("framework") or "SWING").upper()
        if is_paper(fw) and (p.get("mode") or "").upper() == "PAPER":
            from execution import paper_broker
            if d["action"].startswith("EXIT"):
                paper_broker.close_position(p["symbol"], ltp, d["reason"],
                                            d["detail"], self.sb)
            else:
                left = int(p.get("current_qty") or p.get("actual_qty") or 0) - qty
                try:
                    upd = {
                        "current_qty": max(0, left),
                        # actual_qty/kite_qty ALSO SET HERE — 11-Aug-2026. This
                        # write used to touch current_qty alone. There is no
                        # broker for a paper fill to correct these two from
                        # afterward (reconcile skips PAPER rows by design), so
                        # leaving them stale here was PERMANENT, not a window —
                        # a paper PPLPHARMA-shaped position would carry a wrong
                        # kite_qty for the rest of its life. See the live path
                        # below for the fuller trace of why this matters.
                        "actual_qty": max(0, left),
                        "kite_qty": max(0, left),
                        "partial_booked_qty": int(p.get("partial_booked_qty") or 0) + qty,
                        "partial_booked_price": ltp,
                        "partial_booked_at": datetime.now(IST).isoformat(),
                    }
                    # The partial carries the stop to breakeven with it. This was
                    # dropped on the PAPER path only, so a paper position booked
                    # half and kept its original stop while the live path moved
                    # it — the two books were running different exit policies on
                    # the same decision, which defeats the point of paper.
                    if d.get("new_sl"):
                        upd["active_sl"] = d["new_sl"]
                        upd["breakeven_moved"] = True
                    self._update_position(p, upd)
                except Exception as e:
                    logger.warning(f"  paper partial failed for {p['symbol']}: {e}")
            # `left` exists only on the partial-booking branch above. A full
            # EXIT_* was already closed through close_position(), so it must
            # not be re-finalized here either — the same guard the live path
            # below uses. Without it, every paper full exit raised
            # UnboundLocalError before load_state() could clear the row.
            if not d["action"].startswith("EXIT") and left <= 0:
                self._finalize_flat_remainder(p, d, ltp)
            else:
                self.load_state()
            return
        # Marketable limit: priced through the bid so it fills like a market
        # order without accepting an unbounded price in a thin book.
        #
        # THE BUFFER SCALES WITH THE NAME FOR SWING — 18-Aug-2026. A flat 30bps
        # is a reasonable allowance for an intraday MIS exit that will be
        # force-squared anyway, and it is not one for a CNC position on a
        # 4.7%-ATR stock: GABRIEL's 17-Aug exit was priced this way, sat
        # unfilled for 2h33m above a falling market with its GTT already
        # cancelled, and was finally filled by the operator by hand. The
        # intraday book keeps its own key because its exits are minutes long
        # and its names are chosen for liquidity.
        if fw == "SWING":
            from execution.exit_orders import exit_limit_price, atr_pct_for
            limit = exit_limit_price(float(ltp), atr_pct_for(self.sb, p["symbol"]))
        else:
            limit = round(ltp * (1 - cfg_int("intraday_exit_slip_bps", 30) / 10000.0), 1)
        # framework decides which caps preflight applies and how the order is
        # attributed in the broker log. Omitting it defaulted every exit —
        # including intraday ones — to the SWING rails.
        res = place(OrderRequest(p["symbol"], "SELL", qty, "LIMIT", limit,
                                 reason=f"{d['action']}: {d['detail']}"),
                    self.sb, self.notifier, framework=fw)

        # RECORD THE EXIT AGAINST THE POSITION, IMMEDIATELY.
        #
        # Without this the row still reads current_qty=15, partial_booked_qty=0
        # after a successful sale, so the very next cycle re-derives the SAME
        # BOOK_PARTIAL and places it again. The only thing standing between that
        # and a double sale was order_manager's 5-minute duplicate window — and
        # once it lapsed, PPLPHARMA sold 7 shares at 05:35 and another 7 at
        # 05:40, leaving 1 of 15 where a 50% book was intended. Real money, and
        # the runner half of the position gone.
        #
        # Written optimistically on PLACED rather than waiting for a confirmed
        # fill, because the failure modes are not symmetric: an unfilled order
        # recorded as booked is corrected by the next reconcile against broker
        # holdings, while a filled order NOT recorded sells the position twice.
        if res and res.ok:
            # ── Track session P&L and win/loss streak for dynamic sizing ──
            try:
                exit_px = float(ltp)  # optimistic fill at current price
                entry_px = float(p.get("entry_price") or 0)
                exit_qty = int(d.get("book_qty") or 0) or int(p.get("current_qty") or p.get("actual_qty") or 0)
                exit_pnl = (exit_px - entry_px) * exit_qty
                self._session_realized_pnl += exit_pnl
                if exit_pnl > 0:
                    self._session_win_count += 1
                    self._session_consecutive_wins += 1
                    self._session_consecutive_losses = 0
                elif exit_pnl < 0:
                    self._session_loss_count += 1
                    self._session_consecutive_losses += 1
                    self._session_consecutive_wins = 0
            except Exception:
                pass

            try:
                if d["action"].startswith("EXIT"):
                    # exit_signal WAS NEVER WRITTEN HERE — F-43, 20-Aug-2026.
                    # manage_open_positions() (the once-a-day batch path)
                    # stamps it; this 15s loop, which places nearly every real
                    # exit, did not — so every swing exit later reconciled
                    # against a vanished Kite holding fell back to reconcile's
                    # own default, "BROKER_EXIT". All 14 recent swing closes
                    # carry that label, which names no rule: EXIT_GIVEBACK,
                    # EXIT_STALL, EXIT_TIME and the rest were indistinguishable
                    # from a manual sell, so post_trade_analysis, exit_audit
                    # and weekly_review could not tell which rule closed what
                    # — the one exit ladder with real analysis behind it had
                    # no feedback loop. Written on PLACED, matching the rest
                    # of this block's own optimistic-write rule below.
                    upd = {"current_qty": 0, "status": "CLOSING",
                           "exit_signal": d["reason"]}
                else:
                    left = int(p.get("current_qty") or p.get("actual_qty") or 0) - qty
                    upd = {
                        "current_qty": max(0, left),
                        # actual_qty/kite_qty ALSO SET HERE, OPTIMISTICALLY,
                        # THE SAME WAY current_qty ALREADY IS — 11-Aug-2026.
                        #
                        # This write used to touch current_qty alone.
                        # PPLPHARMA booked 5 of 11 on 10-Aug: current_qty
                        # correctly went to 6, but actual_qty and kite_qty
                        # stayed at 11 — and STAYED WRONG, confirmed live a
                        # day later (broker holding: 6; DB actual_qty/
                        # kite_qty: still 11). The reason it never
                        # self-corrected is the reconcile "already matches"
                        # fast path (position_lifecycle.py): it compares
                        # current_qty against the broker, found them equal
                        # (6 == 6, since current_qty was ALREADY right), and
                        # — reasonably, given only one pair was ever checked
                        # — concluded there was nothing left to fix. It set
                        # reconcile_status=MATCHED without ever looking at
                        # actual_qty/kite_qty, which is exactly what let the
                        # dashboard's own mismatch banner (gated on
                        # reconcile_status != 'MATCHED') stay silent while
                        # kite_qty (11) and current_qty (6) visibly
                        # disagreed on the same row. Fixed at both ends: this
                        # write no longer lets the three fields diverge in
                        # the first place, and reconcile's fast path
                        # (position_lifecycle.py) now checks all three
                        # before declaring MATCHED, as a second line of
                        # defence for any other write path that repeats this
                        # mistake.
                        "actual_qty": max(0, left),
                        "kite_qty": max(0, left),
                        "partial_booked_qty": int(p.get("partial_booked_qty") or 0) + qty,
                        "partial_booked_price": limit,
                        "partial_booked_at": datetime.now(IST).isoformat(),
                    }
                    if d.get("new_sl"):
                        upd["active_sl"] = d["new_sl"]
                upd["updated_at"] = datetime.now(IST).isoformat()
                self._update_position(p, upd)
                if not d["action"].startswith("EXIT") and left <= 0:
                    self._finalize_flat_remainder(p, d, ltp)
                else:
                    self.load_state()
            except Exception as e:
                # A recorded sale that cannot be persisted is the dangerous case,
                # so this is an error rather than a debug line.
                logger.error(f"  {p['symbol']}: SOLD {qty} but could not update the "
                             f"position row — {e}. It may be re-sold on the next "
                             f"cycle. Reconcile against the broker now.")

    def _scale_out_episode_done(self, p: dict) -> bool:
        """Has this position already been regime-trimmed today?

        Day-scoped, matching check_swing_regime_scale_outs()'s own
        `_REGIME_ACTED`/`_episode_handled` memory. The in-memory set catches
        a repeat before the DB write lands; `partial_booked_at` makes the
        answer survive a restart.
        """
        today = datetime.now(IST).date().isoformat()
        acted = getattr(self, "_scale_out_acted", None)
        if acted is None:
            acted = self._scale_out_acted = set()
        for k in [k for k in acted if k[0] != today]:
            acted.discard(k)
        return ((today, p.get("symbol")) in acted
                or str(p.get("partial_booked_at") or "")[:10] == today)

    def _record_scale_out(self, p: dict) -> None:
        """Mark today's trim so the next guard cycle cannot repeat it."""
        today = datetime.now(IST).date().isoformat()
        acted = getattr(self, "_scale_out_acted", None)
        if acted is None:
            acted = self._scale_out_acted = set()
        acted.add((today, p.get("symbol")))

    def _finalize_flat_remainder(self, p: dict, d: dict, ltp: float) -> None:
        """
        A partial that sells the LAST share is a full exit, and must be
        recorded as one.

        THE DEFECT THIS CLOSES (2026-12-10): the SCALE_OUT and BOOK_PARTIAL
        branches shrink current_qty/actual_qty/kite_qty but never look at what
        is left. When a position was scaled down to zero the row stayed
        status='ACTIVE', so the next guard cycle still watched it, the exit
        ladder still saw ltp<=sl, and _auto_exit refused it on qty<=0. That
        loop cannot terminate by itself: 9,754 EXIT_STOP lines in one session
        for five rows, plus an "Exit all 0" alert every fifteen minutes, plus
        a phantom "held" slot blocking re-entry into the name.

        It only surfaced after 6e62367 added paper_broker.close_partial:
        before that every scale-out raised AttributeError and no quantity ever
        moved. The first session the partial could execute drained eleven
        positions to zero in ~90 minutes.

        Paper has no broker to notice the row is gone, so it is closed through
        close_position() like any other exit (booked partials folded into the
        outcome). Live mirrors the full-exit branch: zero the quantity and move
        the row to CLOSING for reconcile to finish.
        """
        sym = p.get("symbol")
        fw = (p.get("framework") or "SWING").upper()
        reason = d.get("reason") or "PARTIAL_FINAL"
        detail = d.get("detail") or ""
        from execution.gates import is_paper
        if is_paper(fw) and (p.get("mode") or "").upper() == "PAPER":
            from execution import paper_broker
            if not paper_broker.close_position(sym, ltp, reason, detail, self.sb):
                logger.error(
                    f"  {sym}: the last share was sold but the paper row could "
                    f"not be closed — it is ACTIVE at zero quantity and must be "
                    f"repaired before the next cycle.")
        else:
            try:
                self._update_position(p, {
                    "current_qty": 0, "status": "CLOSING",
                    "exit_signal": reason,
                    "updated_at": datetime.now(IST).isoformat(),
                })
            except Exception as e:
                logger.error(
                    f"  {sym}: the last share was sold but the row could not "
                    f"be moved to CLOSING — {e}. It may be re-sold next cycle.")
        self.load_state()

    def _swing_exposure(self):
        """Market-exposure state for swing entries, re-read at most every 300s."""
        import time
        from analysis import market_exposure as mx
        cached = getattr(self, "_exposure_cache", None)
        if cached and time.monotonic() - cached[0] < 300:
            return cached[1]
        seen = mx.load_exposure(self.sb, datetime.now(IST).date().isoformat())
        exp = mx.for_entries(seen)
        if seen.state != "NORMAL" and (not cached or cached[2] != seen.state):
            logger.info(f"  swing exposure {seen.state}: cap {seen.max_new}, size "
                        f"x{seen.size_mult} — {'; '.join(seen.reasons)}"
                        + (" — paper research mode: recorded, not applied"
                           if exp is not seen else ""))
        self._exposure_cache = (time.monotonic(), exp, seen.state)
        return exp

    def _swing_contenders(self) -> dict:
        """
        The only swing names worth interrupting you about today.

        WATCHING AND ALERTING ARE DIFFERENT QUESTIONS
        --------------------------------------------
        Sixty plans belong on the price feed: a tick costs nothing, and the last
        time this list was narrowed six of the day's eight actionable plans went
        unwatched. But sixty plans do NOT belong in your phone. With two entries
        a day, a plan ranked fortieth cannot be bought no matter what it does, so
        an alert about it is a message you can only ignore — and the reflex you
        build for the frequent message is the one you apply to the rare one.

        So the feed stays wide and the alerts narrow to the names actually in
        contention: the top N by composite rank. That is the swing lens the
        alerts were missing — they were reporting price events, while a swing
        decision is about which plan deserves capital over one to three weeks.

        Returns {symbol: (rank_position, Ranked)} for the contenders only.
        """
        try:
            from analysis.entry_ranking import rank
            top_n = cfg_int("swing_alert_top_n", 5)
            return {r.symbol: (i + 1, r)
                    for i, r in enumerate(rank(self.candidates)[:top_n])}
        except Exception as e:
            logger.debug(f"  contender ranking unavailable: {e}")
            return {}

    def _replacement_case(self, cand_rank) -> tuple[bool, str]:
        """
        Is this plan good enough to justify replacing something already held?

        The book is finite. When it is full, a new plan is not competing against
        cash, it is competing against the weakest position you own — and that is
        a comparison the system never made. It would alert BUY on a name it had
        no room for, leaving you to work out silently whether it beat what you
        already had.

        Only a MATERIAL margin counts. Churning one holding for another of
        similar conviction pays a round trip and a fresh stop for no edge, so the
        margin has to exceed what the swap costs before it is worth naming.
        """
        held = [p for p in self.positions
                if (p.get("framework") or "SWING").upper() == "SWING"]
        if not held:
            return False, ""
        weakest, weakest_rank = None, None
        for p in held:
            raw = p.get("entry_rationale") or ""
            try:
                # "rank 79 — screener 59 · ..." — the score it was chosen on.
                val = float(raw.split("rank", 1)[1].split("—")[0].strip())
            except Exception:
                continue
            if weakest_rank is None or val < weakest_rank:
                weakest, weakest_rank = p, val
        if weakest is None:
            return False, ""
        margin = cfg_float("swing_replace_margin", 20.0)
        if cand_rank.total >= weakest_rank + margin:
            return True, (f"ranks {cand_rank.total:.0f} against {weakest['symbol']} "
                          f"at {weakest_rank:.0f} — {cand_rank.total - weakest_rank:.0f} "
                          f"points better than the weakest thing you hold")
        return False, ""

    # ── Swap recommendation & portfolio re-optimization ─────────────────────
    # Surface upgrade opportunities when the book is full or near-full.
    # These are ALERTS ONLY — no order placement happens here.

    def _surface_swap_proposals(self, regime: str) -> list:
        """
        Generate swap proposals from ALL held positions vs ALL candidates
        and push the best ones as alerts. Called when the book is full or
        when a SLOT_FULL candidate arrives.

        If swap_auto_execute is enabled, also attempts one-tap execution
        (auto-sell weak → auto-buy strong) after alerting.

        Returns the list of SwapProposal objects (may be empty).
        """
        margin = cfg_float("swing_replace_margin", 20.0)
        max_prop = cfg_int("swap_max_proposals_per_cycle", 5)

        analysis = generate_swap_proposals(
            self.positions, self.candidates,
            regime=regime, margin=margin, max_proposals=max_prop,
        )

        # Attach full position/candidate dicts so the execution layer has
        # qty, entry price, sector, etc. without re-lookup.
        pos_by_sym = {
            str(p.get("symbol", "")).upper(): p for p in self.positions
        }
        cand_by_sym = {
            str(c.get("symbol", "")).upper(): c for c in self.candidates
        }
        enriched_proposals = []
        for p in analysis.proposals:
            sell_pos = pos_by_sym.get(p.sell_symbol.upper(), {})
            buy_cand = cand_by_sym.get(p.buy_symbol.upper(), {})
            # Attach as extra fields on the dataclass (harmless if unused)
            p.sell_position = sell_pos   # type: ignore[attr-defined]
            p.buy_candidate = buy_cand   # type: ignore[attr-defined]
            enriched_proposals.append(p)

        # Persist to the in-memory store so the operator can review/approve
        for p in enriched_proposals:
            self.swap_store.add(p)

        # ── Auto-execution (opt-in, all gates default OFF) ────────────────
        # Gated on swap slots available: swing_max_swaps_per_day is a separate
        # bucket from swing_max_new_per_day (see act_on_candidates).
        swap_enabled = cfg_bool("swing_swap_enabled", False)
        swaps_today = self._count_swaps_today()
        max_swaps = cfg_int("swing_max_swaps_per_day", 2)
        swap_slots_available = max(0, max_swaps - swaps_today) if swap_enabled else 0

        if cfg_bool("swap_auto_execute", True) and swap_slots_available > 0:
            exec_results = execute_pending_swaps(
                enriched_proposals, sb=self.sb, atr_pct=2.0,
            )
            for r in exec_results:
                if r.status == "EXECUTED":
                    logger.success(
                        f"AUTO-SWAP EXECUTED: {r.proposal_key} "
                        f"sell_order={r.sell_result.get('order_id') if r.sell_result else None} "
                        f"buy_order={r.buy_result.get('order_id') if r.buy_result else None}"
                    )
                elif r.status == "PARTIAL":
                    logger.warning(
                        f"AUTO-SWAP PARTIAL: {r.proposal_key} "
                        f"sell done, buy failed: {r.blocked_reason}"
                    )
                elif r.status == "BLOCKED":
                    logger.info(
                        f"AUTO-SWAP BLOCKED: {r.proposal_key} — {r.blocked_reason}"
                    )
        elif cfg_bool("swap_auto_execute", True):
            logger.info(
                f"  Swap auto-execute: daily swap cap {max_swaps} reached "
                f"({swaps_today} today), skipping"
            )

        # Push the single best proposal as a CRITICAL alert
        if enriched_proposals:
            best = enriched_proposals[0]
            auto_exec_line = ""
            if cfg_bool("swap_auto_execute", True):
                auto_exec_line = (
                    f"\nAuto-execute: {'ON' if cfg_bool('swap_auto_execute', True) else 'OFF'} "
                    f"(one-tap swap will attempt sell→buy if all gates pass)"
                )
            self.notifier.send(Action(
                symbol=best.buy_symbol,
                kind="SWAP_RECOMMENDED",
                headline=(
                    f"SWAP: sell {best.sell_symbol} (rank {best.sell_rank:.0f}) "
                    f"→ buy {best.buy_symbol} (rank {best.buy_rank:.0f})"
                ),
                detail=(
                    f"{best.reason}\n"
                    f"Margin: {best.margin:.0f} points above the {cfg_float('swing_replace_margin', 20.0)}pt "
                    f"threshold · Regime: {regime}\n"
                    f"Manual: sell {best.sell_symbol}, then buy {best.buy_symbol} "
                    f"via Telegram approval (execution_engine.place_order / place_exit_order).\n"
                    f"Proposal stored as PROPOSED — approve/reject via swap store."
                    f"{auto_exec_line}"
                ),
                urgency="CRITICAL",
                meta={
                    "sell_symbol": best.sell_symbol,
                    "buy_symbol": best.buy_symbol,
                    "sell_rank": best.sell_rank,
                    "buy_rank": best.buy_rank,
                    "margin": best.margin,
                    "regime": regime,
                    "swap_proposal": best.to_dict(),
                    "auto_execute_enabled": cfg_bool("swap_auto_execute", True),
                },
                framework="SWING",
                push=True,
                restate_on_change=False,
                rearm=False,
            ))
            logger.info(
                f"SWAP PROPOSAL: {best.sell_symbol} → {best.buy_symbol} "
                f"(+{best.margin:.0f} pts, regime={regime})"
            )

        return enriched_proposals

    def _surface_portfolio_plan(self, regime: str, capital: float | None = None) -> dict:
        """
        Generate a full portfolio re-optimization plan and push it as an INFO
        alert. Shows what the optimal book would look like under the current
        regime's position cap: KEEP / SELL / BUY / HOLD_AND_WATCH.

        Returns the plan dict (may be empty if no changes needed).
        """
        max_positions = cfg_int(
            f"max_positions_{regime.replace(' ', '_').lower()}",
            cfg_int("max_positions_neutral", 7),
        )
        margin = cfg_float("swing_replace_margin", 20.0)

        plan = reoptimize_portfolio(
            self.positions, self.candidates,
            regime=regime, max_positions=max_positions,
            margin=margin, capital=capital,
        )

        sells = plan.sells()
        buys = plan.buys()

        if sells or buys:
            detail_lines = [plan.note]
            for a in sells:
                detail_lines.append(f"  SELL {a.symbol}: {a.reason}")
            for a in buys:
                detail_lines.append(f"  BUY  {a.symbol}: {a.reason}")
            for a in plan.keeps():
                detail_lines.append(f"  KEEP {a.symbol}: {a.reason}")

            self.notifier.send(Action(
                symbol="PORTFOLIO",
                kind="REBALANCE_PLAN",
                headline=f"Rebalance plan ({regime}): {len(sells)} sell, {len(buys)} buy",
                detail="\n".join(detail_lines),
                urgency="INFO",
                meta={
                    "regime": regime,
                    "max_positions": max_positions,
                    "current_positions": plan.current_positions,
                    "cash_freed": plan.cash_freed_by_sells,
                    "plan": plan.to_dict(),
                },
                framework="SWING",
                push=True,
                restate_on_change=True,
                rearm=False,
            ))
            logger.info(
                f"REBALANCE PLAN: {regime} — {len(sells)} sells, {len(buys)} buys "
                f"(cash freed: ₹{plan.cash_freed_by_sells:,.0f})"
            )

        return plan.to_dict()

    def _surface_entry_alerts(self, entries: list[dict]) -> None:
        """Swing entry notifications only.

        Placing the entry stays in act_on_candidates()'s action loop so
        there is exactly one entry path; this helper only narrates what
        the mechanical gates already decided.
        """
        contenders = self._swing_contenders()
        for e in entries:
            c, d, ltp = e["candidate"], e["decision"], e["ltp"]
            approaching = e.get("state") == "APPROACHING"

            # Not in contention -> no alert. The entry path below still runs, so
            # nothing that could legitimately be bought is skipped; it simply
            # stops narrating names that cannot win the day's capital.
            sym = c.get("symbol")
            place = contenders.get(sym)
            if not place:
                continue
            pos, rk = place

            if approaching:
                # Distinct kind so the notifier's de-duplication treats
                # "closing in" and "now buyable" as separate states. Sharing a
                # kind would suppress the far more important second alert as a
                # restatement of the first.
                self.notifier.send(Action(
                    symbol=c["symbol"], kind="ENTRY_APPROACHING",
                    headline=(f"#{pos} today · {e['gap_pct']:.1f}% above the buy "
                              f"limit ₹{d.max_entry:.2f} — rest a limit now"),
                    detail=(f"Below ₹{d.max_entry:.2f} this is {d.min_rr_used:g}R:R or better "
                            f"(currently {d.rr_live:.2f}).\n"
                            f"Stop ₹{d.stop} · target ₹{d.target}"
                            + (f" · at the zone low it is {d.rr_at_zone_low:.2f}R:R"
                               if d.rr_at_zone_low else "")),
                    ltp=ltp, urgency="INFO",
                    meta={"tier": c.get("ai_tier"), "max_entry": d.max_entry,
                          "state": "APPROACHING", "rank": rk.total, "rank_pos": pos},
                    framework="SWING",   # a swing plan nearing its entry limit
                    # "Still approaching" is not news the second time — only
                    # crossing into buyable (a different KIND, ENTRY) is. See
                    # restate_on_change's own docstring, 09-Sep-2026.
                    restate_on_change=False,
                    # NOR IS IT NEWS THE TENTH TIME, 45 MINUTES LATER —
                    # 23-Sep-2026. AUROPHARMA fired this exact alert 9 times
                    # in one session, every 45 minutes on the dot, never
                    # durably crossing the limit it kept naming. One heads-up
                    # per day is the whole message; see Action.rearm's own
                    # docstring.
                    rearm=False,
                ))
                continue

            # Room for another position, or is this a swap? Two different
            # decisions, and the alert should not present them as one.
            #
            # "Room" has two independent ways to run out: the day's pacing
            # counter (swing_max_new_per_day) and the regime-scaled slot
            # limit (max_positions, checked inside decide()'s own
            # check_new_entry() call). A SLOT_FULL candidate already failed
            # the second one — decide() never even got to size it — so there
            # is no daily-count question left to ask; it cannot be bought
            # regardless of pacing, and the only thing worth asking is
            # whether it beats the weakest position held.
            slot_full = e.get("state") == "SLOT_FULL"
            try:
                n_today, _m, _a = self._today_totals_cached("SWING")
            except Exception:
                n_today = 0
            max_new = cfg_int("swing_max_new_per_day", 2)
            swaps_today = self._count_swaps_today() if cfg_bool("swing_swap_enabled", False) else 0
            room = (not slot_full) and n_today < (max_new + swaps_today)
            swap, swap_why = (False, "") if room else self._replacement_case(rk)
            if not room and not swap:
                # Cannot buy it and it does not beat what is held. Silence here
                # is the correct message: there is no decision to make.
                continue

            ai_bits = " · ".join(x for x in (
                str(c.get("ai_tier") or ""),
                (f"AI: {str(c.get('ai_conviction_reason'))[:90]}"
                 if c.get("ai_conviction_reason") else ""),
                (f"note: {str(c.get('ai_note'))[:90]}" if c.get("ai_note") else ""),
            ) if x)

            # THE ALERT MUST MATCH THE LIVE GATE — 26-Aug-2026, see
            # _swing_alert_kind()'s own docstring for the RKFORGE incident
            # this closes. _allocate_shadow() already ran earlier this cycle
            # (called before act_on_candidates in the main loop), so
            # self._verdicts is already populated — this read costs nothing
            # new.
            verdict = (self._verdicts.get((sym, "CNC"))
                       if cfg_bool("swing_alert_reflect_allocator", True)
                       and not _research_mode() else None)
            kind, blocked = _swing_alert_kind(verdict, room)
            declined = kind == "ENTRY_DECLINED"
            deferred = kind == "ENTRY_DEFERRED"

            # THE ALERT MUST MATCH THE LIVE GATE, PART 2 — 23-Sep-2026,
            # AUROPHARMA. Same principle as the DECLINE/DEFER check above,
            # for a DIFFERENT gate `_maybe_enter_swing()` places an order
            # behind: liquidity. Checked only when not already DECLINED/
            # DEFERRED (that already names a real reason nothing is
            # happening; this would only muddy it), and only once decide()
            # has actually sized the trade (`d.qty` — a SLOT_FULL swap
            # candidate reaches here with qty 0, unsized, exactly like
            # _maybe_enter_swing's own qty<=0 guard skips this check for
            # it too). Confirmed live: AUROPHARMA said "BUY — in zone"/
            # "CHASE OK" dozens of times across one session while its
            # traded value (₹147.7 Cr) sat under the ₹200 Cr SWING floor —
            # a standing refusal, not a transient one, since the same name
            # was below that floor on 7 of its last 8 sessions.
            illiquid, illiq_why = False, ""
            if not (declined or deferred) and getattr(d, "qty", 0):
                liq_ok, illiq_why = self._swing_liquidity_check(sym, d.qty, ltp)
                if not liq_ok:
                    kind, blocked, illiquid = "ENTRY_ILLIQUID", True, True

            self.notifier.send(Action(
                symbol=c["symbol"],
                kind=kind,
                headline=(f"Allocator declined — {verdict.get('reason') or 'edge below the bar'}"
                          if declined
                          else f"Not yet — {verdict.get('reason') or 'a slot is held for a stronger candidate'}"
                          if deferred
                          else illiq_why if illiquid
                          else d.headline if room
                          else f"Better than what you hold — {d.headline}"),
                detail=(f"{d.reason}\n"
                        f"Stop ₹{d.stop} · target ₹{d.target}"
                        + (f" · {d.qty} sh ≈ ₹{d.invested:,.0f}, risk ₹{d.risk_amount:,.0f}"
                           if getattr(d, 'qty', None) else "")
                        + f"\n#{pos} of today's plans — {rk.why()}"
                        + (f"\n{swap_why}" if swap else "")
                        + (f"\n{ai_bits}" if ai_bits else "")
                        + (f"\nedge {verdict['edge']:.4f} vs hurdle {verdict['hurdle']:.4f}"
                           if declined and verdict.get("edge") is not None
                           and verdict.get("hurdle") is not None else "")),
                ltp=ltp, urgency="INFO" if blocked else "NORMAL",
                meta={"tier": c.get("ai_tier"), "action": d.action,
                      "rank": rk.total, "rank_pos": pos, "swap": swap,
                      "allocator_verdict": verdict.get("verdict") if verdict else None,
                      "allocator_edge": verdict.get("edge") if verdict else None,
                      "illiquid": illiquid},
                framework="SWING",       # from signal_output_daily, a swing plan
                # A DECLINE/DEFER is not a trade event — nothing was bought,
                # sold, or changed. Recorded on the dashboard like every other
                # alert, but never pushed to Telegram: the operator asked
                # twice (08-Sep-2026) not to be interrupted for a candidate
                # that never became a position.
                push=not blocked,
                # THE NUMBER IS NOT THE NEWS — 09-Sep-2026, JSWSTEEL.
                # d.headline recomputes R:R/gap/risk from a live, ticking
                # price every 15s; none of that arithmetic changes "still
                # chaseable" into a different answer, only the KIND does
                # (ENTRY -> ENTRY_DECLINED, or dropping out of `entries`
                # altogether). Without this, _material()'s integer-rounding
                # of a R:R hovering in one narrow band reads as "genuinely
                # different" almost every cycle, and intraday_restate_minutes
                # (5, live) let it restate on that cadence — confirmed live:
                # JSWSTEEL alerted 35+ times between 10:45 and 15:28 IST on
                # one unbroken recommendation. See Action.restate_on_change's
                # own docstring.
                restate_on_change=False,
                # NOR IS A REPEAT "BUY" NEWS IF IT NEVER ACTUALLY BUYS —
                # 23-Sep-2026. AUROPHARMA's ENTRY alert fired twice, 84
                # minutes apart (2x the ordinary rearm), and never once
                # resulted in a position (open_positions/closed_positions
                # both empty for it that day) — a rearmed "BUY" that keeps
                # not buying tells the operator nothing a single one did
                # not. The normal case needs no second alert either way:
                # a SUCCESSFUL entry removes the symbol from `entries` on
                # the next cycle (it is now held, not a candidate), so
                # nothing here re-fires. Applies to DECLINED/DEFERRED too,
                # for the same one-per-day reasoning restate_on_change
                # already applies to their wording.
                rearm=False,
            ))


    def _swing_liquidity_check(self, sym: str, qty: int, ltp: float) -> tuple[bool, str]:
        """
        Same liquidity/circuit-band gate `_maybe_enter_swing()` places an
        order behind — factored out 23-Sep-2026 so `act_on_candidates()` can
        ask the SAME question before building the alert, rather than send a
        plain "BUY" for a name that will refuse on this floor every single
        cycle. AUROPHARMA, 22-Sep: alerted "BUY — in zone" and "CHASE OK"
        dozens of times across a session while `stock_data_daily.value_cr`
        sat at ₹147.7 Cr against the ₹200 Cr SWING floor (`liquidity_ok()`'s
        own threshold) — a thin-name refusal, not a transient one: the same
        symbol's traded value has been below that floor on 7 of its last 8
        sessions, so this alert would read "BUY" every day indefinitely
        without ever once being buyable. Same fallback order as the live
        gate: a built SymbolContext first, `_stock_row()` (the previous
        session's `stock_data_daily` row) if none exists yet this cycle —
        see that gate's own comment on why a missing context must not read
        as unknown liquidity for a name that has real data on file.

        BLENDED LIQUIDITY — 17-Nov-2026. `value_cr` from `stock_data_daily`
        is previous-day EOD data, so today's momentum names (BELRISE,
        TVSSCS, V2RETAIL) can be blocked on yesterday's quiet session while
        thin names that were liquid yesterday but are dead today slip
        through. Where the websocket carries live session volume
        (`intraday_quote_mode_range` on), blend the two: take the max of
        EOD value and live turnover × 1.5 (partial-day run-rate
        extrapolation). Live data rescues today's breakout names; EOD is the
        conservative fallback when the socket hasn't delivered yet.
        """
        sctx = self._contexts.get(sym)
        from analysis.overlays import liquidity_ok

        # Previous-day EOD traded value (baseline — yesterday's bhavcopy).
        vcr = sctx.value_cr if sctx else None
        if not vcr:
            vcr = (self._stock_row(sym) or {}).get("value_cr")

        # Live intraday turnover from websocket: cumulative session volume
        # × current price, in crores. Only when the flag is on and the
        # socket is delivering ticks; otherwise vcr stays EOD.
        live_value_cr = None
        if sctx and sctx.session_volume and sctx.session_volume > 0 and ltp > 0:
            live_value_cr = (sctx.session_volume * ltp) / 1e7

        # Blended: max of EOD and live run-rate. Live rescues momentum
        # names blocked by yesterday's quiet session; EOD is the safe
        # fallback when live data hasn't arrived yet.
        effective = vcr or 0
        if live_value_cr is not None and live_value_cr > effective:
            effective = live_value_cr * 1.5

        return liquidity_ok(
            {"value_cr": effective, "atr_pct": sctx.atr_pct_daily if sctx else None},
            planned_value=qty * ltp, framework="SWING")

    def _maybe_enter_swing(self, c: dict, d, ltp: float) -> None:
        """
        Take a swing entry — paper or live — on a plan that is buyable NOW.

        WHY HERE AND NOT IN THE EVENING PIPELINE
        ----------------------------------------
        control/paper_entry.py runs after the close. That is fine for a
        simulated fill and impossible for a real one, because preflight requires
        an open market: a live order from the evening pipeline is rejected
        MARKET_CLOSED every time. Live entry has to happen while there is a
        market, on live prices, which means here.

        IT DOES NOT RE-DECIDE
        ---------------------
        decide() has already run and returned BUY_NOW or CHASE_LIMIT on the same
        data the alert above just reported. This acts on that decision; it does
        not form a second one. If the alert and the order ever disagree about a
        symbol, one of them is broken.

        act_on_candidates() also calls this for a SLOT_FULL candidate (decide()
        returned SKIP because the regime-scaled position cap, not this trade,
        was the refusal) so the swap comparison in that function can run. Such
        a call always carries qty=0 — decide() never sized it — and is refused
        below on that alone; the guard here just says so explicitly instead of
        falling through every rail beneath it to find that out.

        THE RAILS, IN ORDER OF WHAT EACH PROTECTS
        -----------------------------------------
          swing_auto_entry        whether entries happen at all
          swing_live_auto_entry   whether they may spend real money
          composite rank          whether this is the best use of a scarce entry
          swing_max_new_per_day   how many the strategy wants
          max_entry               never chase past the price where the plan's
                                  own R:R holds — beyond it, it is not the trade
                                  the pipeline approved
          preflight               per-order cap, daily count, daily notional,
                                  the combined account guard, available cash,
                                  and the duplicate window

        Only the last reads broker truth rather than the book, which is why it
        is last and why nothing here tries to reason around it.
        """
        if d.action not in ("BUY_NOW", "CHASE_LIMIT"):
            return
        from execution.gates import is_paper
        if not cfg_bool("swing_auto_entry", False):
            return
        live = not is_paper("SWING")
        if live and not cfg_bool("swing_live_auto_entry", False):
            return

        sym = c.get("symbol")
        # ONE SYMBOL, ONE BOOK — AND THIS SIDE NOW ACTUALLY CHECKS BOTH.
        #
        # Same framework: a second swing entry in a name already held. This is
        # unconditional. open_positions is keyed on (symbol, product) since
        # migration 028, so a same-book re-entry UPSERTs over the first — entry
        # price, stop, target and the R baseline all replaced by whichever
        # tranche bought last.
        if not sym or self._held_by_framework(sym, "SWING"):
            return

        # A BUY was already submitted for this symbol and has not yet been
        # confirmed filled — do not submit a second one. _held_by_framework
        # cannot see this on its own: it reads self.positions, which is
        # loaded from status='ACTIVE' only, and an unconfirmed entry is
        # deliberately NOT active yet (see _resolve_pending_fills). Without
        # this separate guard, a limit order still sitting unfilled at the
        # next 15s cycle would look exactly like "not held" and get bought
        # again.
        if sym in self._pending_fills:
            return

        # Same guard, for a resting Phase 3b entry (PENDING_ENTRY) — a
        # symbol already resting for a fill must not also get a second,
        # marketable attempt submitted alongside it.
        if sym in self._pending_entries:
            return

        # SAME-DAY RE-ENTRY AFTER A STOP IS OFF FOR SWING (11-Dec-2026).
        #
        # A swing thesis is multi-day. If it was stopped or invalidated the
        # same day, it was wrong on its own horizon, and re-buying it minutes
        # later is not a new thesis. LENSKART was stopped at 11:40:54 and
        # re-bought at 11:41:21 on 11-Dec. Intraday has its own quality-gated
        # policy (see control/reentry_policy.py); this one is a plain block.
        if cfg_bool("swing_block_reentry_after_stop", True):
            from control.reentry_policy import is_stop_like
            prior = [r for r in self._closed_today("SWING")
                     if str(r.get("symbol") or "").upper() == sym
                     and is_stop_like(r)]
            if prior:
                last = prior[-1]
                record_refusal("reentry_after_stop")
                if log_refusal(sym, "reentry_after_stop"):
                    logger.info(
                        f"  {sym}: swing entry blocked — stopped/invalidated today "
                        f"({last.get('exit_reason')} @ {last.get('exit_price')}); "
                        f"same-day re-entry is off "
                        f"(swing_block_reentry_after_stop)")
                return

        # Other framework: the intraday book is already in this name. The
        # comment that used to sit here claimed to check "across BOTH
        # frameworks, not just swing" and then said an intraday MIS tranche
        # "does not block this" — so the guard read as symmetric and was not.
        # Real money could be committed on top of a paper intraday position
        # while the paper book, which is the one that cannot lose anything,
        # refused to do the reverse. See _other_framework_holding for why one
        # book per name is the policy: two exit ladders that contradict each
        # other, a third of the account on one thesis, and a move that gets
        # counted twice in the learning loop.
        other = self._other_framework_holding(sym, "SWING")
        if other is not None:
            logger.info(
                f"  {sym}: the INTRADAY book holds this name "
                f"({other.get('mode') or 'PAPER'}, "
                f"{other.get('current_qty') or other.get('actual_qty')} "
                f"@ {other.get('entry_price')}) — standing down rather than "
                f"putting the swing book into the same thesis. One book per symbol")
            return

        # THE ALLOCATOR'S VETO — the swing side of the same gate that protects
        # intraday. This is the ONE choke point both act_on_candidates call
        # sites (line ~1084 and ~1147) funnel through, so the veto lives here
        # rather than being duplicated at each call site.
        #
        # A prior version of this migration wrote the veto directly into
        # act_on_candidates and it silently did not land — an edit that never
        # applied, caught only because nothing in this function referenced
        # alloc_live_swing when it should have. Placing it in the one function
        # that actually places an order is what makes that class of miss
        # impossible: there is no second path to a swing fill that could have
        # been missed.
        ok, why = self.allocator_permits(sym, "CNC", "SWING")
        if not ok:
            logger.info(f"  {sym}: allocator declined swing entry — {why[:90]}")
            return

        # Today's swing entries, counted from the BROKER LOG rather than from
        # this process, so a restart does not hand the day a fresh budget and
        # the laptop and the server cannot each take two.
        try:
            n_today, _mine, _all = self._today_totals_cached("SWING")
        except Exception:
            n_today = 0

        # Count THIS process's entries too, and take the larger.
        #
        # Reading the count from the broker log alone assumes the previous
        # insert is visible by the time the next candidate is evaluated. Three
        # entries fired three seconds apart on 30 Jul — CIPLA, ETERNAL, GABRIEL
        # — against a cap of two, because each read still saw the count from
        # before its predecessor landed. A cap enforced by a read-after-write is
        # not a cap; it is a race that usually goes your way.
        #
        # The in-process counter cannot miss its own writes. The database count
        # covers the restart case, where the counter is empty but the day's
        # entries are not. Neither is sufficient alone, so both are consulted.
        n_today = max(n_today, self._entries_taken)
        from analysis import market_exposure as mx
        exp = self._swing_exposure()
        max_new = mx.daily_cap(cfg_int("swing_max_new_per_day", 2), exp)
        # Parity with paper_entry.py: a swap (sell weak, buy strong) does not
        # consume a new-entry slot, so executed swaps today raise the effective
        # allowance. Swaps remain separately capped by swing_max_swaps_per_day.
        swaps_today = self._count_swaps_today() if cfg_bool("swing_swap_enabled", False) else 0
        max_new_effective = max_new + swaps_today
        if n_today >= max_new_effective:
            if exp.state != "NORMAL":
                logger.info(f"  {sym}: swing exposure {exp.state} — {n_today}/{max_new_effective} "
                            f"entries used today")
            return

        # A RESERVE, NOT A GAP — 11-Aug-2026, replacing the gap-based
        # pacing shipped earlier the same day. That version blocked any
        # entry arriving within a fixed window of the LAST one, and on the
        # actual 10-Aug sequence it was built from, that was the wrong
        # rule: the allocator scored 8 proposals together at 09:36:23 ("3
        # to take, 5 refused") and picked AUBANK and SCI as two of that
        # day's three best trades IN THE SAME JOINT DECISION, two seconds
        # apart. A gap would have let AUBANK through and refused SCI for
        # 20 minutes for no reason — overriding a decision the allocator
        # had already made well, at zero benefit. What actually went wrong
        # was that all THREE of the day's slots were spent on a single
        # snapshot of the first ~21 minutes (itself mostly a symptom of
        # the Kite token being stale until then), leaving nothing for the
        # remaining ~5.5 hours. See order_manager.entry_reserved()'s own
        # docstring for the full trace.
        #
        # This caps how many of TODAY's entries may land before a cutoff
        # clock time — no restriction at all on how close together they
        # are otherwise, before OR after the cutoff. Two or three
        # candidates the allocator approves together in one pass are taken
        # together exactly as it decided; only a separate, EARLY entry
        # beyond the reserved count is refused.
        #
        # max_before=0 (or an unparseable cutoff) restores exactly
        # count-only behaviour, the rollback lever. The FIRST entry of the
        # day is never gated by this at cutoffs that leave room for it.
        from execution.order_manager import entry_reserved, parse_hhmm
        reserve_n = cfg_int("swing_max_entries_before_time", 1)
        cutoff = parse_hhmm(cfg("swing_entries_time_cutoff", "10:30"))
        blocked, why = entry_reserved(n_today, datetime.now(IST), reserve_n, cutoff)
        if blocked:
            logger.info(f"  {sym}: swing entry reserved — {why}")
            return

        # Rank against the whole day's field, not against arriving first —
        # UNLESS the allocator is the one holding the veto, in which case IT
        # is that ranking now, and gating on a second, disagreeing one is not
        # a second opinion, it is a second, unrelated question.
        #
        # This gate predates the allocator (04-Aug, vs the veto's 05-Aug) and
        # was never revisited when swing_assignment's reservation mechanism
        # went live (07-Aug, same review this comment is from). Confirmed
        # against real data the day it was wired: the allocator's edge-ranked
        # winners (HEG, ACE, CHALET — edge 0.052/0.052/0.053, comfortably
        # above a bar of 0.048) were NOT in entry_ranking's top-6 by
        # final_score/timing/sector that same day, and PIDILITIND — which WAS
        # in that top-6 — never had a high enough edge to win an allocator
        # slot either. Two rankings, over two different fields (edge is
        # engine-family + regime-bucket historical R; rank is per-stock
        # final_score/AI-tier/timing/sector), each internally coherent, with
        # nothing guaranteeing their winners overlap — so swing_max_new_
        # per_day=3 logged "3 to take" on nearly every cycle all day and
        # still finished at 0/3 used.
        #
        # `here` is still computed either way — act_on_candidates' own
        # rationale string below reads it, and a plan's rank stays worth
        # recording even when it is not the gate.
        #
        # LIVE R:R, NOT THE PIPELINE'S — Track E, Stage E5, 24-Aug-2026.
        # score_plan() ranks partly on implied_rr, which is written ONLY
        # by the evening pipeline and never refreshed — `d.rr_live` (this
        # method's own decide() result, computed at `ltp` moments ago) is
        # the true live figure. See entry_ranking.live_ranking_input()'s
        # own docstring for the HAL numbers this closes the gap on.
        here = None
        try:
            from analysis.entry_ranking import score_plan, rank, live_ranking_input
            here = score_plan(live_ranking_input(c, getattr(d, "rr_live", None)))

            # ABSOLUTE RANK FLOOR — F-43, 20-Aug-2026. The top-N gate right
            # below is a RELATIVE check against today's field, and it is
            # switched OFF by design once the allocator is live
            # (alloc_live_swing, true today) — see _legacy_rank_gate_blocks'
            # own docstring. The allocator's edge is a different question
            # (opportunity cost against what else arrived this cycle), not a
            # verdict on this plan's own quality, so nothing was left
            # checking the plan's own composite score on its own terms.
            # TRAVELFOOD entered 14-Aug at rank -16 — sub-1.0 R:R, AI-flagged
            # risk — because act_on_candidates() sends anything outside the
            # top swing_alert_top_n contenders straight here with no rank
            # check at all. This floor is unconditional: it holds whether or
            # not the relative gate is armed, and whether or not the
            # allocator approved the trade on a different axis.
            floor = cfg_float("swing_min_rank_to_enter", 0.0)
            if _rank_floor_blocks(here.total, floor):
                logger.info(f"  {sym}: rank {here.total:.0f} below the floor "
                           f"{floor:.0f} — refusing regardless of daily quota "
                           f"room or allocator edge")
                return

            field = rank(self.candidates)
            keep = min(max_new * 2, len(field))
            field_totals = [r.total for r in field]
            if _legacy_rank_gate_blocks(here.total, field_totals, keep,
                                       cfg_bool("alloc_live_swing", False)):
                logger.info(f"  {sym}: rank {here.total:.0f} outside "
                           f"today's top {keep}")
                return
        except Exception as e:
            logger.warning(f"  {sym}: ranking unavailable, entry proceeding "
                           f"WITHOUT the rank check — {e}")

        qty = int(getattr(d, "qty", 0) or 0)
        if qty <= 0:
            return

        # LIQUIDITY / CIRCUIT-BAND GATE — can this be got OUT of at plan?
        # Same rationale intraday's own liquidity_ok() call documents: a CNC
        # stop is still a plan for a continuous price, and a swing position
        # is held for 1-3 weeks of chances to gap through it. Factored into
        # _swing_liquidity_check() (23-Sep-2026) so act_on_candidates() can
        # ask this SAME question before building the alert — see that
        # method's own docstring for why: a name below this floor refuses
        # here every cycle, and the alert was saying "BUY" regardless.
        liq_ok, liq_why = self._swing_liquidity_check(sym, qty, ltp)
        if not liq_ok:
            logger.info(f"  {sym}: swing entry blocked — {liq_why}")
            return

        # REFUSALS THE PLAN ITSELF ALREADY CARRIES — 18-Aug-2026.
        #
        # Placed at this choke point rather than inside score_plan() for the
        # reason entry_refusals()'s own docstring gives: a veto that is an
        # additive term can be outvoted. Placed AFTER the liquidity gate and
        # BEFORE the order so it is the last thing consulted that reads the
        # plan, and so a refusal is logged in the same shape as every other
        # stand-down here.
        from analysis.entry_ranking import entry_refusals
        refusals = entry_refusals(c, rr_live=getattr(d, "rr_live", None),
                                  rr_at_zone_low=getattr(d, "rr_at_zone_low", None))
        if refusals:
            for why in refusals:
                rkey = "entry_refusal"
                wl = why.lower()
                if "avoid_entry" in wl:
                    rkey = "ai_avoid"
                elif "filter_reason" in wl:
                    rkey = "filter_reason"
                elif "retention" in wl:
                    rkey = "rr_retention"
                elif "broken" in wl:
                    rkey = "broken_trend"
                record_refusal(rkey)
                if log_refusal(sym, rkey):
                    logger.info(f"  {sym}: swing entry refused — {why}")
            return
        why = mx.selection_refusal(exp, c, self.candidates, ltp)
        if why:
            record_refusal("selection_refusal")
            if log_refusal(sym, "selection_refusal"):
                logger.info(f"  {sym}: swing entry refused — {why}")
            return

        rationale = f"rank {here.total:.0f} — {here.why()}" if here else None

        if not live:
            from execution import paper_broker
            order_value = qty * ltp
            allowed, why, left = paper_broker.capacity("SWING", self.sb, order_value=order_value)
            if not allowed:
                logger.info(f"  📄 swing paper skip {sym} — {why}")
                return
            f = paper_broker.simulate_fill(sym, "BUY", qty, "LIMIT", ltp, ltp,
                                           product=paper_broker.product_for("SWING"))
            setup = {"stop": d.stop, "target": d.target,
                     "strategy": c.get("strategy"), "entry_rationale": rationale,
                     "sector": c.get("sector")}
            # Attribution back to signal_log — ONLY for a candidate drawn from
            # the evening pipeline's own immutable list (self.candidates). A
            # same-day-discovered candidate (working_candidates' "extra", from
            # _refresh_same_day_candidates) has no signal_log row by
            # construction — migration 122 keeps it out of signal_log
            # specifically so its outcome cannot land on an unrelated WATCH
            # signal that happens to share the symbol and poison the evening
            # pipeline's learning loop. Resolving one here regardless of
            # source would reintroduce exactly that. The two LIVE branches
            # below and control/paper_entry.py already draw this same
            # boundary; this PAPER branch was the one call site that never
            # did, so every paper swing entry — evening-sourced or not — lost
            # attribution.
            if any(ec.get("symbol") == sym for ec in self.candidates):
                from control.position_lifecycle import find_originating_signal
                try:
                    _s = find_originating_signal(self.sb, sym, today_ist().isoformat()) or {}
                    setup["signal_id"] = _s.get("id")
                    setup["signal_date"] = _s.get("date") or c.get("date")
                except Exception:
                    pass
            if f.ok and paper_broker.open_position(
                    sym, qty, f.fill_price, setup,
                    "SWING", self.sb, charges=f.charges):
                self._entries_taken += 1
                self.load_state()
            return

        # ── LIVE, RESTING LADDER — Phase 3b, 26-Aug-2026, shadow-first ──────
        #
        # swing_pending_entry_enabled off by default: today's marketable
        # chase below is unconditionally what runs. When armed, rest a
        # passive (non-marketable) limit AT the current price instead of
        # paying up through the offer — realistically fillable on the
        # book's own next tick, still strictly better than the chase's
        # ltp*(1+slip) premium, and the RKFORGE-shaped fix: no more
        # re-quoting a fresh chase price every cycle while the position
        # never actually lands. `_resolve_pending_entries()` (slow timer)
        # walks it toward `max_entry` in steps if it goes unfilled, and
        # falls back to today's ordinary chase once the ladder is
        # exhausted — a resting attempt can never cause a trade the system
        # would otherwise have taken to be missed entirely.
        if cfg_bool("swing_pending_entry_enabled", False):
            max_entry_ceiling = getattr(d, "max_entry", None)
            resting_price = round(ltp, 1)
            if max_entry_ceiling and resting_price > float(max_entry_ceiling):
                logger.info(f"  {sym}: even a passive rest at {resting_price} would "
                            f"exceed max entry {max_entry_ceiling} — not resting past "
                            f"the plan's own R:R")
                return
            from execution.order_manager import OrderRequest, place
            res = place(OrderRequest(sym, "BUY", qty, "LIMIT", resting_price,
                                     reason=f"AUTO_ENTRY_RESTING: {getattr(d, 'reason', '')[:100]}"),
                       self.sb, self.notifier, framework="SWING")
            if not (res and res.ok):
                return
            from control.position_lifecycle import find_originating_signal
            try:
                _s = find_originating_signal(self.sb, sym, today_ist().isoformat()) or {}
                _sig = {"signal_id": _s.get("id"), "signal_date": _s.get("date") or c.get("date")}
            except Exception:
                _sig = {"signal_id": None, "signal_date": c.get("date")}
            step_minutes = cfg_int("swing_pending_entry_step_minutes", 5)
            try:
                from control.position_lifecycle import _upsert_position
                _upsert_position(self.sb, {
                    "symbol": sym, "mode": "LIVE", "framework": "SWING",
                    "product": "CNC", "status": "PENDING_ENTRY",
                    "entry_order_id": str(res.order_id),
                    "entry_date": today_ist().isoformat(), "entry_price": resting_price,
                    "actual_qty": qty, "current_qty": qty, "original_qty": qty,
                    "invested_value": round(resting_price * qty, 2),
                    "current_price": resting_price, "high_water_mark": resting_price,
                    "planned_stop": d.stop, "active_sl": d.stop,
                    "planned_target": d.target, "target_price": d.target,
                    "entry_ladder_step": 0,
                    "entry_ladder_deadline": (datetime.now(IST) + timedelta(minutes=step_minutes)).isoformat(),
                    "entry_ladder_max_price": max_entry_ceiling,
                    "sl_type": "AUTO_ENTRY_RESTING", "strategy": c.get("strategy"),
                    "entry_signal_type": c.get("signal_type"),
                    **_sig,
                    "sector": c.get("sector"), "source": "auto_entry_resting",
                    "entry_rationale": rationale,
                    "entry_timing_type": c.get("entry_timing_type"),
                    "sector_rank_at_entry": c.get("sector_rank_at_entry"),
                    "synced_at": datetime.now(IST).isoformat(),
                })
                self._entries_taken += 1
                self.load_state()
                self._pending_entries[sym] = str(res.order_id)
                self._log_decision_trace(sym, "ENTRY RESTING", d)
                logger.success(f"  🟡 ENTRY RESTING {sym} {qty} @ {resting_price} "
                               f"(order {res.order_id}) — {rationale or 'no rank'} "
                               f"— resting for a better fill, ladder step 0/"
                               f"{cfg_int('swing_pending_entry_ladder_steps', 3)}")
            except Exception as e:
                logger.error(f"  {sym}: RESTED {qty} but the position row could not "
                             f"be written — {e}. It may be rested again next cycle. "
                             f"Reconcile against the broker NOW.")
            return

        # ── LIVE, MARKETABLE CHASE ───────────────────────────────────────────
        # Marketable limit priced THROUGH the offer, so it fills like a market
        # order without accepting an unbounded price in a thin book — the mirror
        # of what the exit side does, and for the same reason.
        from execution.order_manager import OrderRequest, place
        wide_bps = cfg_int("swing_entry_slip_bps", 20)
        # Computed unconditionally — switch or no switch — so real evidence
        # accumulates in the log before arming, the same shadow-first
        # cadence this project's other new mechanisms use.
        zone_aware_bps = _zone_aware_slip_bps(
            ltp, c.get("entry_zone_low"), c.get("entry_zone_high"),
            cfg_int("swing_entry_slip_tight_bps", 5), wide_bps)
        zone_aware_on = cfg_bool("swing_entry_slip_zone_aware", False)
        if round(zone_aware_bps) != wide_bps:
            logger.debug(f"  {sym}: zone-aware slip would be {zone_aware_bps:.1f}bps "
                        f"vs flat {wide_bps}bps (swing_entry_slip_zone_aware="
                        f"{zone_aware_on})")
        slip = (zone_aware_bps if zone_aware_on else wide_bps) / 10000.0
        limit = round(ltp * (1 + slip), 1)

        max_entry = getattr(d, "max_entry", None)
        if max_entry and limit > float(max_entry):
            logger.info(f"  {sym}: a {limit} limit would exceed the plan's max entry "
                        f"{max_entry} — not chasing past its own R:R")
            return

        from control.position_lifecycle import find_originating_signal
        try:
            _s = find_originating_signal(self.sb, sym, today_ist().isoformat()) or {}
            _sig = {"signal_id": _s.get("id"), "signal_date": _s.get("date") or c.get("date")}
        except Exception:
            _sig = {"signal_id": None, "signal_date": c.get("date")}

        res = place(OrderRequest(sym, "BUY", qty, "LIMIT", limit,
                                 reason=f"AUTO_ENTRY: {getattr(d, 'reason', '')[:120]}"),
                    self.sb, self.notifier, framework="SWING")
        if not (res and res.ok):
            return

        # Write it back IMMEDIATELY, for the reason the exit side learned the
        # hard way: an order placed and not recorded is re-derived and placed
        # again on the next cycle. PPLPHARMA sold twice that way.
        #
        # STATUS IS 'PENDING_FILL', NOT 'ACTIVE' — 05-Aug-2026.
        #
        # place() returning ok only means Kite accepted the order; a LIMIT day
        # order that never trades through its price expires unfilled at
        # session close, and nothing downstream of this call could tell the
        # difference. TMCV was submitted, recorded as a live position with a
        # GTT stop, and never actually bought — the exit logic spent the next
        # session trying to sell shares that did not exist, and reconcile
        # eventually invented a "sale" that corrupted signal_log's outcome
        # columns and generated an AI-consumed lesson from a trade that never
        # happened.
        #
        # PENDING_FILL is invisible to everything that matters until
        # confirmed: every existing reader of this table already filters
        # status='ACTIVE' (self.positions, GTT sync, exits, alerts, and
        # reconcile's own "in DB, not in Kite" check), so this needed no
        # changes anywhere else. _resolve_pending_fills(), on the slow timer,
        # asks Kite what actually happened and promotes or removes the row —
        # see that method for the COMPLETE / REJECTED / CANCELLED handling.
        try:
            # Local import: control.position_lifecycle imports this package, so
            # module scope would be circular. It was previously imported only
            # inside load_state(), which put the name out of scope here — every
            # auto-entry placed its order and then raised NameError writing the
            # position, leaving a real holding with no row. PPLPHARMA was bought
            # at 09:24 and never appeared in the book.
            from control.position_lifecycle import _upsert_position
            _upsert_position(self.sb, {
                "symbol": sym, "mode": "LIVE", "framework": "SWING",
                "product": "CNC", "status": "PENDING_FILL",
                "entry_order_id": str(res.order_id),
                "entry_date": today_ist().isoformat(), "entry_price": limit,
                "actual_qty": qty, "current_qty": qty, "original_qty": qty,
                "invested_value": round(limit * qty, 2),
                "current_price": limit, "high_water_mark": limit,
                "planned_stop": d.stop, "active_sl": d.stop,
                "planned_target": d.target, "target_price": d.target,
                "sl_type": "AUTO_ENTRY", "strategy": c.get("strategy"),
                "entry_signal_type": c.get("signal_type"),
                # signal_output_daily has NO id column, so c.get("id") was
                # always None and every auto-entry landed unattributed —
                # producing outcomes signal_outcomes cannot learn from, which is
                # the exact gap position_lifecycle was built to close. The id
                # lives in signal_log; find_originating_signal is what reconcile
                # already uses to backfill it.
                **_sig,
                "sector": c.get("sector"), "source": "auto_entry",
                "entry_rationale": rationale,
                # SAME GAP AS entry_rationale ABOVE, TWO MORE COMPONENTS —
                # 07-Aug-2026. Neither field was written here, so neither ever
                # reached closed_positions (close_position() at :921/:924 was
                # always carrying forward None). entry_ranking.score_plan()
                # weights entry_timing_type (rank_weight_timing) and
                # sector_rank_at_entry (rank_weight_sector) same as it weights
                # the rank that entry_rationale fixed — "a check that cannot
                # fail is not a check" applies to a weighted component exactly
                # as much as to the composite rank itself. Confirmed present on
                # signal_output_daily (final_snapshot.py writes both under
                # these exact names) before adding, not assumed.
                "entry_timing_type": c.get("entry_timing_type"),
                "sector_rank_at_entry": c.get("sector_rank_at_entry"),
                "synced_at": datetime.now(IST).isoformat(),
            })
            self._entries_taken += 1
            # ORDER MATTERS — F-67, 24-Aug-2026 (HINDCOPPER double-buy).
            # load_state() REBUILDS self._pending_fills from scratch from a
            # fresh DB read (see its own docstring). Setting the guard BEFORE
            # calling it meant a read that had not yet caught up with the
            # PENDING_FILL row this exact call just wrote silently erased the
            # guard one line after it was set — leaving _maybe_enter_swing
            # free to call place() again next cycle for the same symbol,
            # every cycle, with only order_manager's own 5-minute duplicate
            # window standing in the way. HINDCOPPER, 24-Aug: 15 blocked
            # retries over 5 minutes, then a second real BUY landed the
            # moment that window lapsed. Reconcile caught the true broker
            # quantity afterward, but the bookkeeping (partial_booked_qty,
            # original_qty) was left corrupted by the collision. Setting the
            # guard AFTER load_state() makes it immune to the rebuild by
            # construction — no read can erase an assignment it happens
            # before.
            self.load_state()
            self._pending_fills[sym] = str(res.order_id)
            self._log_decision_trace(sym, "ENTRY SUBMITTED", d)
            logger.success(f"  🟡 ENTRY SUBMITTED {sym} {qty} @ ~{limit} "
                           f"(order {res.order_id}) — {rationale or 'no rank'} "
                           f"— awaiting fill confirmation")
        except Exception as e:
            logger.error(f"  {sym}: BOUGHT {qty} but the position row could not be "
                         f"written — {e}. It may be bought again next cycle. "
                         f"Reconcile against the broker NOW.")

    def _resolve_pending_fills(self) -> None:
        """
        Ask Kite what actually happened to every entry still awaiting
        confirmation, and promote or remove the row accordingly.

        SLOW TIMER ONLY — one order_history() call per pending row, and there
        are at most a handful of these on any given day (swing_max_new_per_day
        is 2-4). Nothing here is time-critical: a fill that completed thirty
        seconds ago is exactly as confirmable now as it will be at the next
        15s tick, and Kite's order lifecycle does not need faster polling than
        the rest of this engine's slow-timer work already runs at.

        FAILS TOWARD "STILL PENDING", NEVER TOWARD A GUESS. No broker session,
        no order_history response, or an ambiguous COMPLETE with no fill data
        all leave the row exactly as it was — PENDING_FILL, invisible to
        everything, retried next cycle. tools.health's stale-pending check
        (not this function) is what surfaces a row that never resolves.
        """
        try:
            rows = (self.sb.table("open_positions").select("*")
                      .eq("status", "PENDING_FILL").execute().data or [])
        except Exception as e:
            logger.warning(f"  pending fills: could not read PENDING_FILL rows — {e}")
            return
        if not rows:
            return

        from kite import kite_client
        kite = kite_client.get_kite()
        if not kite:
            return

        for pos in rows:
            sym = pos.get("symbol")
            order_id = pos.get("entry_order_id")
            if not order_id:
                # Cannot be resolved by this path — pre-dates this fix, or was
                # written by a caller that has not adopted it. Left for a
                # human; tools.health's stale-pending check will surface it.
                continue
            try:
                hist = kite.order_history(order_id)
            except Exception as e:
                logger.debug(f"  {sym}: order_history failed for {order_id} — {e}")
                continue
            if not hist:
                # Kite exposes order history for the CURRENT trading day only
                # (the same limit reconcile's old BROKER_EXIT guess ran into).
                # A row that survives past that window cannot be resolved
                # here either — left pending rather than guessed at.
                continue

            final  = hist[-1]              # order_history is chronological
            status = (final.get("status") or "").upper()

            if status == "COMPLETE":
                filled_qty = int(final.get("filled_quantity") or 0)
                avg_price  = float(final.get("average_price") or 0)
                if filled_qty <= 0 or avg_price <= 0:
                    logger.warning(
                        f"  {sym}: order {order_id} reports COMPLETE with no "
                        f"usable fill data ({filled_qty} @ {avg_price}) — "
                        f"leaving PENDING_FILL rather than guessing")
                    continue
                self._promote_pending_fill(pos, filled_qty, avg_price)

            elif status in ("REJECTED", "CANCELLED"):
                self._discard_pending_fill(pos, status,
                                           final.get("status_message") or "")

            # Anything else — OPEN, TRIGGER PENDING, PUT ORDER REQ RECEIVED —
            # is still live at the exchange. Nothing to do; check again next
            # slow tick.

    def _promote_pending_fill(self, pos: dict, filled_qty: int, avg_price: float,
                              from_status: str = "PENDING_FILL",
                              pending_dict: dict | None = None) -> None:
        """
        Confirmed COMPLETE at the broker — this is now a real position.

        filled_qty can be LESS than what was ordered, on a partial fill.
        Kite's own settlement is the number every downstream P&L, R-multiple
        and exit-sizing computation must read, not the order this engine
        placed — so actual_qty/current_qty/invested_value are corrected here
        to match it. The plan itself (stop, target) is untouched: it was
        computed against the setup, not the fill size.

        `from_status`/`pending_dict` — 26-Aug-2026, Phase 3b. Generalized
        (defaults preserve the original PENDING_FILL/self._pending_fills
        behaviour byte-for-byte) so `_resolve_pending_entries()` can reuse
        this exact promotion logic for `PENDING_ENTRY` rows rather than a
        second copy of it.
        """
        sym = pos.get("symbol")
        pending_dict = self._pending_fills if pending_dict is None else pending_dict
        try:
            (self.sb.table("open_positions").update({
                "status": "ACTIVE",
                "entry_price": avg_price,
                "actual_qty": filled_qty, "current_qty": filled_qty,
                "original_qty": filled_qty,
                "invested_value": round(avg_price * filled_qty, 2),
                "current_price": avg_price, "high_water_mark": avg_price,
                "synced_at": datetime.now(IST).isoformat(),
            }).eq("symbol", sym).eq("product", pos.get("product") or "CNC")
              .eq("status", from_status).execute())
        except Exception as e:
            logger.error(f"  {sym}: fill confirmed but the position row could "
                         f"not be promoted to ACTIVE — {e}. Still {from_status}; "
                         f"will retry next cycle.")
            return
        pending_dict.pop(sym, None)
        logger.success(f"  🟢 ENTRY CONFIRMED {sym} {filled_qty} @ {avg_price:.2f} — now live")
        self.notifier.send(Action(
            sym, "ENTRY_CONFIRMED",
            f"Fill confirmed: {filled_qty} @ ₹{avg_price:.2f}",
            f"Order {pos.get('entry_order_id')} completed at the broker. "
            f"This position is now active and under management.",
            ltp=avg_price, urgency="NORMAL",
            framework=pos.get("framework") or "SWING"), force=True)

    def _discard_pending_fill(self, pos: dict, status: str, message: str,
                              from_status: str = "PENDING_FILL",
                              pending_dict: dict | None = None) -> None:
        """
        The order never became a position — REJECTED outright, or CANCELLED
        (which includes a LIMIT day order that simply expired unfilled at
        session close, exactly what happened to TMCV on 03-Aug).

        Deleted, not closed at 0%. A closed-at-breakeven row still reads as a
        real round trip that happened not to move — this one never existed.

        `from_status`/`pending_dict` — 26-Aug-2026, Phase 3b, same
        generalization as `_promote_pending_fill` above and for the same
        reason: `_resolve_pending_entries()` reuses this for a
        `PENDING_ENTRY` row whose resting order was rejected/cancelled at
        the broker directly (as opposed to a ladder timeout, which this
        engine initiates itself — see `_resolve_pending_entries`).
        """
        sym = pos.get("symbol")
        pending_dict = self._pending_fills if pending_dict is None else pending_dict
        try:
            (self.sb.table("open_positions").delete()
               .eq("symbol", sym).eq("product", pos.get("product") or "CNC")
               .eq("status", from_status).execute())
        except Exception as e:
            logger.error(f"  {sym}: entry {status} at the broker but the pending "
                         f"row could not be removed — {e}. Remove manually; "
                         f"nothing was actually bought.")
            return
        pending_dict.pop(sym, None)
        logger.warning(f"  🔴 ENTRY DID NOT FILL — {sym} {status.lower()} at the "
                       f"broker" + (f": {message[:100]}" if message else "")
                       + ". Nothing was bought.")
        self.notifier.send(Action(
            sym, "ENTRY_NOT_FILLED",
            f"Entry {status.lower()} — nothing was bought",
            f"Order {pos.get('entry_order_id')} for {sym} did not fill"
            + (f": {message[:150]}" if message else ".")
            + " No position was opened; this symbol is free again next cycle.",
            urgency="NORMAL", framework=pos.get("framework") or "SWING"), force=True)

    def _resolve_pending_entries(self) -> None:
        """
        The Phase 3b watcher for a resting swing entry — mirrors
        `_resolve_pending_fills()` exactly in shape, on the same slow timer,
        but owns a state `_resolve_pending_fills` does not: a `PENDING_ENTRY`
        row is a DELIBERATE minutes-scale rest at a favourable price, not the
        seconds-scale submit-then-confirm gap `PENDING_FILL` covers, and it
        can still be resting (neither filled nor rejected) when this runs —
        that is its normal state, not a fault, for as long as
        `entry_ladder_deadline` has not yet passed.

        SAME "fails toward pending, never toward a guess" discipline as
        `_resolve_pending_fills`: no broker session, no history, or an
        ambiguous COMPLETE all leave the row untouched, retried next cycle.
        """
        if not cfg_bool("swing_pending_entry_enabled", False):
            return
        try:
            rows = db_retry(
                lambda: (self.sb.table("open_positions").select("*")
                            .eq("status", "PENDING_ENTRY").execute().data or []),
                what="pending entries")
        except Exception as e:
            logger.warning(f"  pending entries: could not read PENDING_ENTRY rows — {e}")
            return
        if not rows:
            return

        from kite import kite_client
        kite = kite_client.get_kite()
        if not kite:
            return

        now = datetime.now(IST)
        max_steps = cfg_int("swing_pending_entry_ladder_steps", 3)
        step_minutes = cfg_int("swing_pending_entry_step_minutes", 5)
        fallback = cfg_bool("swing_pending_entry_fallback_to_chase", True)

        for pos in rows:
            sym = pos.get("symbol")
            order_id = pos.get("entry_order_id")
            if not order_id:
                continue
            try:
                hist = kite.order_history(order_id)
            except Exception as e:
                logger.debug(f"  {sym}: order_history failed for {order_id} — {e}")
                continue
            if not hist:
                continue

            final  = hist[-1]
            status = (final.get("status") or "").upper()

            if status == "COMPLETE":
                filled_qty = int(final.get("filled_quantity") or 0)
                avg_price  = float(final.get("average_price") or 0)
                if filled_qty <= 0 or avg_price <= 0:
                    logger.warning(
                        f"  {sym}: resting order {order_id} reports COMPLETE with "
                        f"no usable fill data ({filled_qty} @ {avg_price}) — "
                        f"leaving PENDING_ENTRY rather than guessing")
                    continue
                self._promote_pending_fill(pos, filled_qty, avg_price,
                                           from_status="PENDING_ENTRY",
                                           pending_dict=self._pending_entries)
                continue

            if status in ("REJECTED", "CANCELLED"):
                self._discard_pending_fill(pos, status, final.get("status_message") or "",
                                           from_status="PENDING_ENTRY",
                                           pending_dict=self._pending_entries)
                continue

            # Still resting at the exchange (OPEN / TRIGGER PENDING). Has its
            # own ladder deadline passed?
            deadline_raw = pos.get("entry_ladder_deadline")
            if not deadline_raw:
                continue
            try:
                deadline = datetime.fromisoformat(str(deadline_raw).replace("Z", "+00:00")).astimezone(IST)
            except Exception:
                continue
            if now < deadline:
                continue   # normal — still within this ladder step's window

            step = int(pos.get("entry_ladder_step") or 0)
            max_price = pos.get("entry_ladder_max_price")
            qty = int(pos.get("actual_qty") or pos.get("current_qty") or 0)

            if step >= max_steps:
                # LADDER EXHAUSTED. Cancel the resting order at the broker —
                # same precedent execution/exit_orders.py::_escalate_to_market
                # already uses for a stuck exit — then either fall back to
                # today's ordinary marketable chase ONCE, or stand down.
                # Either way the PENDING_ENTRY row is discarded first, so a
                # fallback fill writes a fresh row rather than colliding with
                # this one.
                try:
                    kite.cancel_order(variety=kite.VARIETY_REGULAR, order_id=order_id)
                except Exception as e:
                    logger.warning(f"  {sym}: ladder-exhausted cancel failed for "
                                   f"{order_id} — {e}. Leaving PENDING_ENTRY; "
                                   f"check manually.")
                    continue
                self._discard_pending_fill(pos, "LADDER_EXHAUSTED",
                                           f"{max_steps} reprice step(s), no fill",
                                           from_status="PENDING_ENTRY",
                                           pending_dict=self._pending_entries)
                if fallback and qty > 0:
                    self._chase_fill_fallback(sym, pos, qty)
                continue

            # REPRICE one step toward (never past) max_entry — modify-in-place
            # rather than cancel/resubmit, matching execution/exit_orders.py's
            # own simpler reprice-without-cancel precedent for a plain price
            # change.
            try:
                ltp = self._contexts.get(sym).ltp if self._contexts.get(sym) else None
            except Exception:
                ltp = None
            old_price = float(pos.get("entry_price") or 0)
            if not ltp or not old_price:
                continue
            wide_bps = cfg_int("swing_entry_slip_bps", 20)
            chase_price = round(ltp * (1 + wide_bps / 10000.0), 1)
            new_price = min(chase_price, float(max_price)) if max_price else chase_price
            new_price = max(new_price, old_price)   # a ladder only ever moves toward the chase, never back
            if new_price == old_price:
                continue
            try:
                kite.modify_order(variety=kite.VARIETY_REGULAR, order_id=order_id,
                                  order_type=kite.ORDER_TYPE_LIMIT, quantity=qty,
                                  price=new_price)
            except Exception as e:
                logger.warning(f"  {sym}: ladder reprice failed for {order_id} — {e}. "
                               f"Leaving at {old_price}, retrying next cycle.")
                continue
            new_deadline = (now + timedelta(minutes=step_minutes)).isoformat()
            try:
                (self.sb.table("open_positions").update({
                    "entry_price": new_price, "entry_ladder_step": step + 1,
                    "entry_ladder_deadline": new_deadline,
                }).eq("symbol", sym).eq("status", "PENDING_ENTRY").execute())
            except Exception as e:
                logger.warning(f"  {sym}: repriced at the broker to {new_price} but "
                               f"could not update the position row — {e}")
                continue
            logger.info(f"  {sym}: ladder step {step+1}/{max_steps} — "
                       f"resting price {old_price} -> {new_price}")

    def _chase_fill_fallback(self, sym: str, pos: dict, qty: int) -> None:
        """
        A resting ladder exhausted without filling. If
        `swing_pending_entry_fallback_to_chase` is on, attempt today's
        ORDINARY marketable chase once, so a resting attempt can never turn
        into a trade that was decided on but never actually taken — the
        same "must not cause a missed trade" guarantee the blueprint names.
        Deliberately minimal: one marketable order, not a re-run of
        `_maybe_enter_swing`'s full gate chain — the decision to buy this
        symbol already happened; this only finishes getting it filled.
        """
        try:
            ltp = self._contexts.get(sym).ltp if self._contexts.get(sym) else None
        except Exception:
            ltp = None
        if not ltp:
            logger.warning(f"  {sym}: ladder exhausted, no live price for the chase "
                           f"fallback — standing down")
            return
        wide_bps = cfg_int("swing_entry_slip_bps", 20)
        limit = round(ltp * (1 + wide_bps / 10000.0), 1)
        from execution.order_manager import OrderRequest, place
        res = place(OrderRequest(sym, "BUY", qty, "LIMIT", limit,
                                 reason="PENDING_ENTRY_LADDER_FALLBACK"),
                   self.sb, self.notifier, framework="SWING")
        if not (res and res.ok):
            logger.warning(f"  {sym}: chase fallback after ladder exhaustion "
                           f"failed — {res.message if res else 'no result'}")
            return
        from control.position_lifecycle import _upsert_position
        _upsert_position(self.sb, {
            "symbol": sym, "mode": "LIVE", "framework": "SWING",
            "product": pos.get("product") or "CNC", "status": "PENDING_FILL",
            "entry_order_id": str(res.order_id),
            "entry_date": today_ist().isoformat(), "entry_price": limit,
            "actual_qty": qty, "current_qty": qty, "original_qty": qty,
            "invested_value": round(limit * qty, 2), "current_price": limit,
            "high_water_mark": limit,
            "planned_stop": pos.get("planned_stop"), "active_sl": pos.get("planned_stop"),
            "planned_target": pos.get("planned_target"), "target_price": pos.get("planned_target"),
            "sl_type": "PENDING_ENTRY_FALLBACK", "strategy": pos.get("strategy"),
            "signal_id": pos.get("signal_id"), "signal_date": pos.get("signal_date"),
            "sector": pos.get("sector"), "source": "pending_entry_fallback",
            "entry_rationale": (pos.get("entry_rationale") or "") + " (ladder fallback chase)",
            "synced_at": datetime.now(IST).isoformat(),
        })
        self._pending_fills[sym] = str(res.order_id)
        logger.success(f"  🟡 {sym}: ladder exhausted, chase fallback submitted "
                       f"{qty} @ ~{limit} (order {res.order_id})")

    # ── intraday strategy engines ───────────────────────────────────────────
    def evaluate_intraday_setups(self, prices: dict[str, float],
                                 stale_symbols: set[str] | None = None
                                 ) -> list:
        """
        Run the dedicated intraday engines over the watch list.

        New entries are blocked on symbols whose prices are stale (e.g.
        during a websocket outage). Exits/stops are handled by
        evaluate_positions() which is not gated on staleness — a stale price
        is a bad reason to enter, but never a reason to stop protecting an
        open position.

        Gated on THREE things before a single engine runs, in this order:
        session phase, index context, then per-setup cost. Order matters — the
        cheapest check that can rule everything out goes first, and the index
        gate exists because six long-only engines with no market awareness
        produce a cluster of correlated losses on exactly the day you least
        want them.
        """
        from intraday.session import session_state
        from intraday.strategies.registry import evaluate_all
        from intraday.strategies.base import SymbolContext
        from intraday import market_context as mkt

        if not cfg_bool("intraday_strategies_enabled", True):
            return []

        st = session_state()
        if not st.can_enter:
            return []

        # Freshen the index's LTP from the live tick BEFORE gating on it — see
        # _refresh_index_ltp() for why this was missing. Mutates self._index_ctx
        # in place, so _allocate_shadow()'s own mkt.from_context() call later in
        # THIS SAME cycle sees the same fresh value without needing prices
        # threaded through separately.
        self._refresh_index_ltp(prices)
        mc = mkt.from_context(self._index_ctx)
        # OBSERVATION ONLY: expose the already-computed regime to the log
        # banner and emit a transition event on EVERY state change. No
        # decision logic reads these lines.
        self._last_market_ctx = mc
        if self._last_state.get("_market") != mc.state:
            mkt.log_state(mc)
            self._last_state["_market"] = mc.state
            # The header already shows swing's once-a-day regime from
            # market_regime; intraday's state lived only in this process.
            # Mirror it on the transition just logged above — see
            # _mirror_intraday_regime() for the (deliberately tiny) cost.
            _mirror_intraday_regime(self.sb, mc.state)
        # THE MARKET GATE IS NOW PER DIRECTION, NOT A SINGLE DOOR.
        #
        # `allow_longs` alone returned [] and skipped the whole scan — which in
        # RISK_OFF is exactly the regime a short book exists to trade. The two
        # flags are complements: RISK_OFF blocks longs and permits shorts, and
        # RISK_ON does the reverse. Bailing out early only when NEITHER is
        # permitted keeps the cheap exit for a genuinely untradeable tape while
        # letting the scan run for whichever side the market is offering.
        shorts_live = cfg_bool("intraday_allow_shorts", False) and mc.allow_shorts
        if not mc.allow_longs and not shorts_live:
            return []

        stale_symbols = stale_symbols or set()

        # STALENESS GUARD — no entry is decided on data of unknown age.
        #
        # Contexts are rebuilt on the 300-second timer. If that refresh fails —
        # broker unavailable, rate limit, a dead socket with a live cache — the
        # previous contexts stay in memory and keep being read, and every day
        # range and volume in them is from whenever the failure started. Nothing
        # about that reads as broken: the engines run, the prices tick, the
        # verdicts look ordinary.
        #
        # The bound is 420 s rather than 300 so an ordinary late refresh does not
        # blank the book; anything beyond that is a refresh that did not happen.
        # Exits are NOT gated on this — a stale range is a bad reason to enter and
        # never a reason to stop protecting an open position.
        stale = self.stale_contexts()
        if stale:
            worst = max((a for a in stale.values() if a is not None), default=None)
            logger.warning(
                f"  staleness guard: {len(stale)} context(s) older than the bound"
                + (f" (worst {worst:.0f}s)" if worst else " (age unknown)")
                + " — no new entries on those names until the next refresh")

        out = []
        # Symbols refused specifically for runway (can_short()'s cover-deadline
        # check), not for quality — the entry-side twin of the runway-tighten
        # rung in exit_policy.py. Tracked so the end-of-cycle line can point at
        # what WAS actionable in the same cycle instead of six refusals in a
        # row reading like a dead market. See the summary below the loop.
        runway_refused: list[str] = []
        for sym, ctx in (self._contexts or {}).items():
            # Already an intraday position in this name: nothing to decide, and
            # no detection worth recording — it would be the same thesis at a
            # later price. Skipped before the engines run, as it always was.
            if self._held_by_framework(sym, "INTRADAY"):
                continue
            if sym in stale:
                continue
            # Block new entries on stale prices — exits still work via
            # evaluate_positions() which is not gated on staleness.
            if sym in stale_symbols:
                logger.debug(f"  {sym}: intraday entry skipped — price stale")
                continue
            ltp = prices.get(sym)
            if not ltp:
                continue
            ctx.ltp = float(ltp)

            best, _all = evaluate_all(ctx, st.phase)
            best = self._arbitrate_symbol(best, _all)

            # SHADOWED ENGINES ARE RECORDED, NOT DISCARDED.
            #
            # A retiree earns its removal — or its reprieve — from detections
            # that were scored, and outcomes.resolve_day scores whatever is in
            # intraday_setups. If a shadowed detection is never written, the
            # engine goes quiet, the quarter passes with no evidence either way,
            # and "no data" gets read as "no edge". That is not a retirement
            # test, it is a retirement with extra steps.
            #
            # Written with verdict SHADOW so it can never be mistaken for a
            # setup that was refused on merit, and with qty 0 so it can never be
            # mistaken for one that traded.
            for s in _all:
                if s.meta.get("lifecycle") == "SHADOW":
                    try:
                        self._record_setup(s, st.phase, 0.0, "SHADOW", 0, mc_state=(mc.state if mc else None))
                    except Exception as e:
                        logger.debug(f"  shadow record failed for {s.strategy}: {e}")

            # AN ACTIVE ENGINE THAT KEEPS LOSING ARBITRATION HAS THE SAME
            # BLIND SPOT AS A SHADOWED ONE — 10-Sep-2026.
            #
            # The block above protects a RETIRED-candidate engine from going
            # quiet. It does nothing for an ACTIVE one whose setup simply was
            # not `best` this cycle — `_arbitrate_symbol()` or evaluate_all()'s
            # own top-confidence pick chose a rival instead, and that engine's
            # candidate was discarded with no row at all. Found live: RNG (11
            # taken, lifetime) and PBK (5) sit below priors_min_sample_intraday
            # (30), so `expected_r_for()` returns None for them and a None
            # NEVER wins arbitration against any rival that has a prior at
            # all — a structural lock-out that starves the very evidence that
            # would let it start winning. docs/FINDINGS.md, 10-Sep-2026.
            #
            # ARBITRATED_AWAY, not SHADOW — a different fact (eligible for
            # capital, lost the contest this cycle) deserves a different,
            # ungrepped-together verdict. qty 0, same as SHADOW, so it can
            # never be mistaken for a trade.
            for s in _all:
                if s is best or s.meta.get("lifecycle") == "SHADOW":
                    continue
                try:
                    self._record_setup(s, st.phase, 0.0, "ARBITRATED_AWAY", 0,
                                       mc_state=(mc.state if mc else None))
                except Exception as e:
                    logger.debug(f"  arbitrated-away record failed for {s.strategy}: {e}")

            if not best:
                continue

            result = self._evaluate_one_intraday_candidate(
                sym, ctx, best, mc, st, shorts_live, runway_refused)
            if result:
                out.append(result)

        # BEST FIRST, not first-seen first.
        #
        # This loop walks self._contexts, a dict, so `out` came back in watch
        # list order and act_on_setups consumed it in that order until the book
        # was full. Whichever symbol happened to sit earlier in the dict won the
        # slot — the ranking inside a symbol (evaluate_all picks its best
        # engine) had no equivalent ACROSS symbols.
        #
        # On 31 Jul four setups cleared every gate in the same minute and the
        # slot went to the alphabetically luckier one. Sorting costs nothing and
        # is the whole difference between "take five setups" and "take the best
        # five setups available at the moment of choosing".
        #
        # Tie-break on R:R: at equal conviction the trade that pays more for the
        # same risk is strictly better, and a stable second key also stops two
        # equally-rated setups from swapping places between ticks.
        out.sort(key=lambda s: (s["setup"].confidence, s["setup"].rr), reverse=True)

        msg = _runway_refusal_summary(runway_refused, out)
        if msg:
            logger.info(msg)

        return out

    def _evaluate_one_intraday_candidate(self, sym: str, ctx, best, mc, st,
                                         shorts_live: bool,
                                         runway_refused: list) -> dict | None:
        """
        Every gate one intraday detection must clear between `best` (already
        produced by registry.evaluate_all()) and being handed to the
        allocator — shortability, re-entry, cross-framework holding, event
        risk, structure, AI advice, conviction, sizing, liquidity, depth and
        cost. Returns the exact {"setup", "qty", "cost_pct", "market",
        "phase", "cost_note"} shape evaluate_intraday_setups() appends to
        its own `out` list, or None if any gate refused.

        FACTORED OUT OF evaluate_intraday_setups()'S OWN LOOP BODY — 08-Sep-
        2026, so IGN's fast-entry path (event_core.py, 2-second loop) can run
        ONE candidate through the EXACT SAME pipeline the ordinary 15s loop
        uses for the one symbol it just detected, rather than a second,
        narrower copy. The alternative — reimplementing just the shorts_live/
        can_short check and skipping sizing, liquidity, depth and the cost
        gate — would have let a fast entry bypass real economics the ordinary
        path always applies; this is why the extraction exists at all, not
        merely a code-tidiness choice. Every _record_setup() call below fires
        exactly as it does on the ordinary path, so a fast-path refusal is
        just as auditable in intraday_setups as a slow-path one, and every
        gate here runs identically regardless of which loop called it.
        """
        # Local imports, matching this file's own convention (avoids
        # circular imports at module load) — these were previously imported
        # once at the top of evaluate_intraday_setups() itself; moved here
        # because this method is now the actual consumer.
        from intraday.cost_model import is_worth_taking, round_trip
        from config import capital_for

        # ── CAN THIS BE SHORTED, AND MORE TO THE POINT, COVERED? ────────
        #
        # Runs before conviction, cost or the allocator, because it is not a
        # quality filter — it is a solvency filter. Every other gate here
        # asks whether the trade is good. This one asks whether the position
        # can be closed at all, and a "no" from it cannot be outweighed by
        # any amount of edge.
        #
        # Two switches, both of which must be on: the master
        # `intraday_allow_shorts`, and the market context actively
        # confirming weakness. A short is refused by default in every state
        # that is not RISK_OFF or CAUTION, including an unreadable index.
        #
        # THE VERDICT NAMES WHICH OF THE TWO SAID NO — 10-Aug-2026.
        # `shorts_live` is an AND of a config switch and a market state,
        # and the single verdict "BLOCKED_SHORTS_OFF" reported both as the
        # switch. On 10-Aug that produced 27 BLOCKED_SHORTS_OFF rows while
        # `intraday_allow_shorts` was true and `intraday_engine_sdn_
        # lifecycle` was ACTIVE — the refusals were the index being risk-on
        # (mc.allow_shorts False), which is the SDN engine working exactly
        # as designed. Anyone reading that histogram concluded shorting was
        # switched off and went looking for a config bug that did not
        # exist. Two causes, two names: one is a standing operator
        # decision, the other is today's tape.
        if best.is_short:
            if not shorts_live:
                self._record_setup(
                    best, st.phase, 0.0,
                    "BLOCKED_SHORTS_OFF" if not cfg_bool("intraday_allow_shorts", False)
                    else "BLOCKED_SHORTS_MARKET", 0, mc_state=(mc.state if mc else None))
                return None
            from intraday import shortability
            # NOT getattr(st, "minutes_to_close", 0). SessionState has no
            # such field — it is minutes_to_squareoff, and minutes_to_close
            # is a module function — so the default 0 was taken silently on
            # every call, and every short saw a runway of 0 - 10 = -10 min.
            # -10 >= 75 is false at every hour of every session, so no short
            # has ever cleared this gate; the log read like a market with no
            # shortable names. A getattr default is precisely what let a
            # wrong attribute name look like a working call.
            from intraday.session import minutes_to_cover_deadline
            ok_sh, why_sh, notes = shortability.can_short(
                ctx, self._stock_row(sym),
                minutes_left=minutes_to_cover_deadline())
            best.meta["shortability"] = notes
            if not ok_sh:
                # Persisted, not just logged — requeue_runway_refused_shorts()
                # reads this back tomorrow to tell a runway refusal apart
                # from a circuit-band/squeeze/liquidity one, both filed
                # under the same BLOCKED_SHORTABILITY verdict. Without it,
                # meta carried only `notes` (the checks that PASSED before
                # the one that failed), never the failure reason itself.
                best.meta["shortability_reason"] = why_sh
                self._record_setup(best, st.phase, 0.0, "BLOCKED_SHORTABILITY", 0, mc_state=(mc.state if mc else None))
                logger.info(f"      {sym}: short refused — {why_sh[:120]}")
                # "cover deadline" is the literal phrase can_short() uses
                # for the runway check specifically (shortability.py) —
                # distinct from the circuit-band/squeeze/liquidity refusals
                # the same function can also return, which are about the
                # STOCK, not the clock, and have no "try again tomorrow"
                # story the way a runway refusal does.
                if "cover deadline" in why_sh:
                    runway_refused.append(sym)
                return None

        # ONE SYMBOL, ONE BOOK. The swing book got here first, so it owns
        # the name until it closes.
        #
        # RECORDED, not skipped silently. This used to be a bare `continue`
        # at the top of the loop and it is the single most confusing thing
        # the two frameworks do to each other from the outside: the engines
        # find a setup, say nothing, and the operator sees a name the
        # scanner clearly liked produce no detection at all. A refusal that
        # leaves no row is also a rule nobody can price — the weekly review
        # cannot ask what standing down cost.
        # THE TERMINAL CHECK RUNS BEFORE THE ANNOUNCEMENT — 10-Aug-2026.
        #
        # The satellite-join notice below used to print BEFORE the
        # re-entry guard, so a name that had already lost money today
        # produced this pair, every cycle, for hours:
        #
        #   MANAPPURAM: VWR conf 0.51 — ... joining as a same-direction
        #                                  LONG satellite ...
        #   MANAPPURAM: VWR conf 0.51 — already lost money in this name
        #                                  today, standing down
        #
        # An announcement of an entry that the very next line refuses. It
        # is not merely noise: read live, it says the book is joining a
        # swing position when it is doing nothing of the kind, and it
        # repeated twice a minute across the whole session. `_failed_today`
        # is cached per session, terminal, and cheaper than the holding
        # lookup, so it belongs first on both counts.
        if cfg_bool("intraday_block_reentry_after_loss", True) \
                and sym in self._failed_today():
            if not cfg_bool("intraday_reentry_quality_gate", False):
                self._record_setup(best, st.phase, 0.0, "BLOCKED_REENTRY", 0, mc_state=(mc.state if mc else None))
                logger.info(f"      {sym}: {best.strategy} conf {best.confidence:.2f} "
                            f"— already lost money in this name today, standing down")
                return None
            # QUALITY-GATED SECOND ATTEMPT (11-Dec-2026). The hard block above
            # stays the default; when enabled, a retry must clear time, a
            # reclaim of the stopped level, the day's loss cap and the retry
            # count, and it takes reduced size. See control/reentry_policy.py
            # for why the evidence does not support a blanket block.
            from control.reentry_policy import reentry_verdict
            rows = [r for r in self._closed_today("INTRADAY")
                    if str(r.get("symbol") or "").upper() == sym]
            allowed, why, mult = reentry_verdict(
                rows, ltp=float(ctx.ltp or best.entry or 0),
                direction=best.direction,
                min_minutes=cfg_float("intraday_reentry_min_minutes", 30),
                max_retries=cfg_int("intraday_reentry_max_retries", 1),
                max_day_loss_r=cfg_float("intraday_reentry_max_day_loss_r", 1.5),
                require_reclaim=cfg_bool("intraday_reentry_require_reclaim", True),
                size_mult=cfg_float("intraday_reentry_size_mult", 0.5))
            if not allowed:
                best.meta["reentry_refused"] = why
                self._record_setup(best, st.phase, 0.0, "BLOCKED_REENTRY", 0, mc_state=(mc.state if mc else None))
                logger.info(f"      {sym}: {best.strategy} conf {best.confidence:.2f} "
                            f"— re-entry refused: {why}")
                return None
            best.meta["reentry_size_mult"] = mult
            best.meta["retry_after_stop"] = True
            logger.info(f"      {sym}: {best.strategy} conf {best.confidence:.2f} "
                        f"— second attempt allowed: {why} (size x{mult:g})")

        other = self._other_framework_holding(sym, "INTRADAY")
        if other is not None:
            if _intraday_may_join_swing_holding(other, best.direction):
                logger.info(
                    f"      {sym}: {best.strategy} conf {best.confidence:.2f} — SWING "
                    f"already holds this name ({other.get('current_qty') or other.get('actual_qty')} "
                    f"@ {other.get('entry_price')}); joining as a same-direction LONG "
                    f"satellite (intraday_allow_swing_held_symbols). The swing position "
                    f"is untouched — only this MIS tranche squares off at session end")
                # falls through to the gates below, no `return`
            else:
                self._record_setup(best, st.phase, 0.0, "BLOCKED_CROSS_FRAMEWORK", 0, mc_state=(mc.state if mc else None))
                logger.info(
                    f"      {sym}: {best.strategy} conf {best.confidence:.2f} — the "
                    f"{(other.get('framework') or 'SWING').upper()} book already holds "
                    f"this name ({other.get('current_qty') or other.get('actual_qty')} "
                    f"@ {other.get('entry_price')}). One book per symbol; the intraday "
                    f"square-off must not sell a multi-week thesis")
                return None

        # Event gate BEFORE cost: a results-day setup is not a pricing
        # question, and computing a position size for a trade that must not
        # be taken wastes the check that matters.
        # Carry the sector onto the setup. ctx has it, the setup does not,
        # and _maybe_open_paper never sees ctx — which is why sector was
        # NULL on every intraday position ever opened.
        best.meta["sector"] = ctx.sector

        if self._news is not None:
            ev = self._news.check(best.symbol, ctx.sector)
            if not ev.allow:
                self._record_setup(best, st.phase, 0.0, "BLOCKED_EVENT", 0, mc_state=(mc.state if mc else None))
                return None
            if ev.reason:
                best.meta["event_note"] = ev.reason

        # Swing STRUCTURE gate, on intraday settings. Every engine here
        # reasons about a static level — the range high, VWAP, the coil top
        # — and none knows the SEQUENCE that level sits in. Breaking the
        # opening range high while making lower highs all morning is buying
        # a lower high, which is the trade a downtrend exists to punish.
        if cfg_bool("intraday_structure_gate", True) and ctx.bars:
            from analysis.market_structure import gate_for_framework
            ok_s, why_s, st_struct = gate_for_framework(
                "INTRADAY", [b.high for b in ctx.bars], [b.low for b in ctx.bars],
                direction=best.direction)
            if not ok_s:
                self._record_setup(best, st.phase, 0.0, "BLOCKED_STRUCTURE", 0, mc_state=(mc.state if mc else None))
                return None
            best.meta["structure"] = st_struct.state

        # AI advice from the previous slow tick. Queue this setup for the
        # next review regardless, so a first sighting is never delayed
        # waiting for an opinion that takes 88 seconds to form.
        self._pending_review.append(best)
        from intraday import ai_advisor
        advice = self._advice.get(best.symbol)
        allow_ai, adj_conf, ai_note = ai_advisor.apply(best, self._advice)
        if not allow_ai:
            self._record_setup(best, st.phase, 0.0, "VETOED_AI", 0,
                               mc_state=(mc.state if mc else None), advice=advice)
            return None
        best.confidence = adj_conf
        if ai_note:
            best.meta["ai_note"] = ai_note

        # CONVICTION FLOOR, TIGHTENING AS THE DAY'S BUDGET IS SPENT.
        #
        # The cap is 5 orders a day and the session is six hours long, so
        # taking the first five qualifying setups is a strictly worse policy
        # than taking the best five — and a fixed threshold cannot express
        # that, because "good enough" at 09:20 with the whole budget intact
        # is not good enough at 14:30 with one order left.
        #
        # So the floor rises with the fraction of the budget already used.
        # Early, a decent setup is worth taking; late, only a strong one is,
        # because the alternative to a mediocre trade is no trade, and no
        # trade costs nothing while a mediocre one costs 0.21% plus the risk.
        floor = self._confidence_floor()
        if best.confidence < floor:
            self._record_setup(best, st.phase, 0.0, "BELOW_CONVICTION", 0,
                               mc_state=(mc.state if mc else None), advice=advice)
            logger.info(f"      {sym}: {best.strategy} conf {best.confidence:.2f} "
                        f"< floor {floor:.2f} — passing, budget is better spent later")
            return None

        # Size against the market state, then ask whether the trade still
        # survives its own costs at that size. A setup that only works at
        # full size on a CAUTION day is not a setup, it is leverage.
        # Three limits, smallest wins:
        #   · a fixed FRACTION of capital per position. Without this the
        #     budget was TOTAL_CAPITAL x multiplier, i.e. the entire account
        #     in a single intraday setup on any risk-on day.
        #   · the market-state multiplier, which shrinks size when the index
        #     is not cooperating.
        #   · the per-order rupee cap, the same one preflight enforces.
        #     Sizing above it would produce orders that are computed and
        #     then rejected, and in PAPER — which does not run preflight —
        #     a book the live account would have refused.
        from execution.gates import max_order_value
        pos_pct = cfg_float("intraday_max_position_pct", 25.0) / 100.0
        # mc.size_multiplier reacts to the INDEX's technical state
        # (RISK_ON/CAUTION/...); self._overlay_intraday_mult reacts to
        # expiry mechanics and the VIX level. Different signals, both
        # real — multiplied together rather than one replacing the other.
        budget = min(capital_for("INTRADAY") * pos_pct * mc.size_multiplier * self._overlay_intraday_mult,
                     max_order_value("INTRADAY"))
        # LIQUIDITY-SCALED, NOT FLAT — Stage D2h, 24-Aug-2026. Every name
        # up to here was sized at the SAME fraction of capital regardless
        # of its own liquidity — a name Population B/C just admitted got
        # exactly RELIANCE's sizing. Caps the budget to what this name's
        # own traded value can actually absorb BEFORE quantity is
        # computed, so a thin name is sized down rather than sized flat
        # and then refused outright by liquidity_ok() below. See
        # analysis.overlays.liquidity_capped_budget()'s own docstring for
        # exactly which cases this does and does not change.
        from analysis.overlays import liquidity_capped_budget
        budget = liquidity_capped_budget(ctx.value_cr, budget)
        qty = int(budget // best.entry) if best.entry else 0
        if qty <= 0:
            # RECORDED, NOT SILENT — 09-Sep-2026. Every other refusal in this
            # function calls _record_setup(); this one was a bare `return
            # None`, found while investigating why a RISK_OFF day's real
            # gainers/losers were not caught: mc.size_multiplier is 0.0 for a
            # LONG in RISK_OFF (market_context.py), which zeroes `budget`
            # here for every long candidate rather than refusing it earlier
            # with a name — the exact "a refusal that leaves no row is a
            # rule nobody can price" failure this file's own 10-Aug-2026 fix
            # closed everywhere else. mc_state is recorded so this is now the
            # queryable answer to "how many longs did the regime gate zero
            # out today", not an invisible one. See docs/FINDINGS.md,
            # 09-Sep-2026.
            self._record_setup(best, st.phase, 0.0, "BLOCKED_SIZING", 0,
                               mc_state=(mc.state if mc else None), advice=advice)
            return None

        # LIQUIDITY / CIRCUIT-BAND GATE — can this be got out of at plan?
        # Structural, not a pricing question, so it runs before the cost
        # check: a setup that cannot be exited at plan is not made viable
        # by being cheap to enter. Now mostly a backstop for the cases
        # liquidity_capped_budget() above deliberately leaves alone (no
        # data at all, or below the absolute floor) — a name sized down
        # to fit its own turnover will very rarely trip the share check
        # here too, by construction.
        from analysis.overlays import liquidity_ok
        liq_ok, liq_why = liquidity_ok(
            {"value_cr": ctx.value_cr, "atr_pct": ctx.atr_pct_daily},
            planned_value=qty * best.entry,
        )
        if not liq_ok:
            self._record_setup(best, st.phase, 0.0, "BLOCKED_LIQUIDITY", 0,
                               mc_state=(mc.state if mc else None), advice=advice)
            record_refusal("liquidity_floor")
            if log_refusal(sym, "liquidity_floor"):
                logger.info(f"      {sym}: {best.strategy} — {liq_why}")
            return None

        # EXECUTION-QUALITY DEPTH GATE — Stage D4, 24-Aug-2026. Same shape
        # as the liquidity gate above but same-second, not same-day: is the
        # book resting RIGHT NOW wide/thin enough that this fill would not
        # land near plan? ctx.depth is None until FULL mode has ticked at
        # least once for this symbol (set_depth_symbols() in run.py scopes
        # FULL mode to context_symbols() only), so this is advisory-only —
        # never refuses a candidate for lack of capture, only for a
        # measured bad book. direction LONG opens with a BUY (consumes the
        # ask side); SHORT opens with a SELL (consumes the bid side).
        from analysis.overlays import depth_ok
        side = "BUY" if best.direction == "LONG" else "SELL"
        d_ok, d_why = depth_ok(ctx.depth, side, qty)
        if not d_ok:
            self._record_setup(best, st.phase, 0.0, "BLOCKED_DEPTH", 0,
                               mc_state=(mc.state if mc else None), advice=advice)
            logger.info(f"      {sym}: {best.strategy} — {d_why}")
            return None

        # DIRECTION MUST BE PASSED, NOT DEFAULTED. is_worth_taking() was
        # made direction-aware in the sign-convention spine and defaults to
        # LONG so every pre-shorting caller keeps working unchanged — but
        # this IS the caller a short setup reaches, and omitting the
        # argument here silently invoked that same default. A short's
        # target sits BELOW entry and its stop ABOVE it; scored as LONG
        # that reads as "target is on the wrong side of entry", and every
        # short would be REJECTED_COST regardless of how good the trade
        # was — the setup detects, passes shortability and the structure
        # gate, and dies at the one check that never learned it was a
        # short. The exact shape of the open_positions.direction gap found
        # during merge review, one call site over: a correct function,
        # forgotten at its call.
        ok, why = is_worth_taking(best.entry, qty, best.target, best.stop,
                                  direction=best.direction)
        rt = round_trip(best.entry, qty)
        self._record_setup(best, st.phase, rt.pct_of_position,
                           "TAKEN" if ok else "REJECTED_COST", qty,
                           mc_state=(mc.state if mc else None), advice=advice)
        if not ok:
            return None

        return {"setup": best, "qty": qty, "cost_pct": rt.pct_of_position,
                "market": mc, "phase": st.phase, "cost_note": why}

    def _intraday_alert_worthy(self, st) -> bool:
        """
        Is this setup good enough to interrupt you, given what today has shown?

        WHY THIS CANNOT WORK LIKE THE SWING VERSION
        -------------------------------------------
        Swing ranks a FIXED field: last night's pipeline produced every plan and
        their scores, so "today's top five" is knowable at 09:15 and stable all
        day. Intraday has no such list — a setup exists only once price has made
        it, so the day's best cannot be known until the day is over, and by then
        the alert is worthless.

        So this is a STREAMING top-N: alert freely until N have been sent, then
        only for a setup that beats the weakest one already sent. That converges
        on the best N of the session without needing to see the future, and it
        degrades in the right direction — an ordinary morning still tells you
        about its best setups, while a busy one stops repeating mediocre ones.

        The alternative — a fixed confidence threshold — cannot adapt. Set it
        high and a quiet day says nothing; set it low and a busy day says
        everything. This asks the only question that matters at each moment: is
        this better than what I have already interrupted you about?
        """
        n = cfg_int("intraday_alert_top_n", 5)
        if n <= 0:
            return True
        if len(self._alerted_conf) < n:
            return True
        # Compare against the weakest of the N BEST so far, not of everything
        # ever sent. Keeping an unbounded list made min() fall with each new
        # alert, so the bar dropped as the day went on and every setup
        # eventually qualified — a top-N that ratchets the wrong way.
        return st.confidence > min(sorted(self._alerted_conf, reverse=True)[:n])

    def _record_alerted(self, st) -> None:
        """Keep only the N best confidences seen, so the bar rises not falls."""
        n = max(1, cfg_int("intraday_alert_top_n", 5))
        self._alerted_conf.append(st.confidence)
        self._alerted_conf = sorted(self._alerted_conf, reverse=True)[:n]

    def act_on_candidates(self, entries: list[dict]) -> None:
        self._surface_entry_alerts(entries)

        # Snapshot the swap count once per call. `swap_executions` is written by
        # swap_execution.execute_one_tap_swap(), not from this loop, so the value
        # cannot change between iterations — this is exactly the old behaviour.
        # It was previously one Supabase read per SLOT_FULL candidate (~74k/day).
        swap_enabled = cfg_bool("swing_swap_enabled", False)
        max_swaps = cfg_int("swing_max_swaps_per_day", 2)
        swaps_today: int | None = None

        for e in entries:
            state = e.get("state")
            c = e.get("candidate")
            d = e.get("decision")
            ltp = e.get("ltp")
            slot_full = e.get("state") == "SLOT_FULL"

            # BUYABLE: take the candidate through the same rails every swing
            # entry uses (_maybe_enter_swing: allocator veto, one book per
            # name, pacing cap, preflight). Nothing else decides here.
            if state == "BUYABLE" and not slot_full:
                self._maybe_enter_swing(c, d, ltp)
                continue

            # SLOT_FULL: decide() refused only on the regime-scaled slot cap,
            # not on price/R:R — the book has no room for this candidate right
            # now, so nothing is ordered. Log and skip rather than invent a
            # second, untested decision path.
            if slot_full:
                # ── SWAP SLOTS (separate bucket from new entries) ──
                # swing_max_swaps_per_day does NOT count against swing_max_new_per_day.
                # Uses existing swap infrastructure: swap_recommendations.py,
                # swap_execution.py, swap_store in engine.py.
                if swaps_today is None:
                    swaps_today = self._count_swaps_today()
                swap_slots_available = max(0, max_swaps - swaps_today) if swap_enabled else 0

                try:
                    n_today, _m, _a = self._today_totals_cached("SWING")
                except Exception:
                    n_today = 0
                max_new = cfg_int("swing_max_new_per_day", 2)
                room = (not slot_full) and n_today < (max_new + swaps_today)

                if slot_full and not room and swap_slots_available > 0:
                    if self._swap_guardrails_ok(c, d):
                        self._maybe_enter_swap(c, d, ltp)
                    else:
                        # Per-candidate diagnostic: 74k lines/day at INFO.
                        logger.debug(
                            f"  {c.get('symbol') if c else '?'}: swap blocked by "
                            f"guardrails — holding period / underwater check / "
                            f"per-symbol cap / exit R"
                        )
                    continue
                elif slot_full:
                    logger.info(
                        f"  {c.get('symbol') if c else '?'}: slot full — no room "
                        f"({d.reason if d else ''})"
                    )

        # ── End of action loop: surface swap & rebalance opportunities ──
        # When the book is full or near-full, tell the operator what better
        # candidates exist and which weak positions they could replace.
        # These are alerts only — no order placement happens here.
        regime = "NEUTRAL"
        try:
            regime = (self._policy or {}).get("_current_regime") or "NEUTRAL"
        except AttributeError:
            pass
        if regime == "NEUTRAL" and getattr(self, "candidates", None):
            regime = self.candidates[0].get("regime") or "NEUTRAL"

        held = sum(1 for p in (getattr(self, "positions", None) or [])
                   if (p.get("status") or "ACTIVE").upper() == "ACTIVE")
        max_pos = cfg_int(
            f"max_positions_{regime.replace(' ', '_').lower()}",
            cfg_int("max_positions_neutral", 7),
        )

        if held >= max_pos or any(e.get("state") == "SLOT_FULL" for e in entries):
            self._surface_swap_proposals(regime)
            self._surface_portfolio_plan(regime)

        # Refresh state after acting so pending fills/entries and newly
        # recorded positions are visible in this session's logs immediately,
        # not only on the next 300s load_state() timer.
        try:
            self.load_state()
        except Exception as e:
            logger.warning(f"  post-entry state reload failed: {e}")

    # ── Swap helpers ──────────────────────────────────────────────────────

    def _count_swaps_today(self) -> int:
        """Count executed swing swaps today from swap_executions table.
        Same source paper_entry.py uses — no new schema needed."""
        try:
            from config import today_ist
            today = str(today_ist())
            rows = (self.sb.table("swap_executions")
                      .select("executed_at")
                      .eq("status", "EXECUTED")
                      .gte("executed_at", f"{today} 00:00:00")
                      .execute().data or [])
            return len(rows)
        except Exception:
            return 0

    def _maybe_enter_swap(self, c: dict, d, ltp: float) -> None:
        """Attempt a swap entry for a SLOT_FULL candidate via swap bucket.
        Delegates to _maybe_enter_swing which already runs allocator_permits
        veto, daily cap, reserve pacing, rank floor, legacy rank gate."""
        self._maybe_enter_swing(c, d, ltp)

    def _find_weakest_held_position(self, candidate: dict) -> dict | None:
        """Find the weakest held SWING position that's a swap candidate."""
        held = [p for p in self.positions
                if (p.get("framework") or "SWING").upper() == "SWING"
                and str(p.get("symbol", "")).upper() != str(candidate.get("symbol", "")).upper()]
        if not held:
            return None
        weakest = None
        weakest_rank = None
        for p in held:
            raw = p.get("entry_rationale") or ""
            try:
                val = float(raw.split("rank", 1)[1].split("—")[0].strip())
            except Exception:
                continue
            if weakest_rank is None or val < weakest_rank:
                weakest, weakest_rank = p, val
        return weakest

    def _symbol_swapped_today(self, symbol: str) -> bool:
        """Check if this symbol was swapped today (buy or sell leg)."""
        try:
            from config import today_ist
            today = str(today_ist())
            rows = (self.sb.table("swap_executions")
                      .select("executed_at")
                      .eq("status", "EXECUTED")
                      .gte("executed_at", f"{today} 00:00:00")
                      .execute().data or [])
            for r in rows:
                if (str(r.get("sell_symbol") or "").upper() == symbol
                        or str(r.get("buy_symbol") or "").upper() == symbol):
                    return True
            return False
        except Exception:
            return False

    def _swap_guardrails_ok(self, candidate: dict, decision) -> bool:
        """
        Time-based guardrails to prevent swap churn:
        1. Minimum holding period before a position can be swapped out
        2. Only swap positions below breakeven (don't sell winners)
        3. Max one swap per symbol per day (no whipsaw)

        Guardrail 4 (controlled-loss exit threshold) was deliberately dropped:
        "controlled loss" has no non-arbitrary definition and realizing a loss
        is an operator decision. Re-addable later as a single config line.
        """
        from config import today_ist, cfg_int
        from datetime import datetime

        sym = str(candidate.get("symbol", "")).upper()
        today = today_ist()

        # ── Guardrail 1: minimum holding period ──
        min_hold = cfg_int("swap_min_holding_days", 3)
        weakest = self._find_weakest_held_position(candidate)
        if weakest is None:
            return False
        entry_date_str = str(weakest.get("entry_date") or "")[:10]
        if entry_date_str:
            try:
                entry_date = datetime.fromisoformat(entry_date_str).date()
                days_held = (today - entry_date).days
                if days_held < min_hold:
                    return False
            except ValueError:
                pass

        # ── Guardrail 2: only swap underwater positions ──
        current_r = float(weakest.get("current_r") or 0.0)
        if current_r >= 0.0:
            return False  # don't sell winners

        # ── Guardrail 3: max one swap per symbol per day ──
        max_per_symbol = cfg_int("swap_max_per_symbol_per_day", 1)
        if self._symbol_swapped_today(sym):
            return False

        return True

    def act_on_setups(self, setups: list) -> None:
        for s in setups:
            st, qty, mc = s["setup"], s["qty"], s["market"]
            # A quality-gated retry after a stop carries reduced size.
            _retry_mult = float(st.meta.get("reentry_size_mult") or 1.0)
            if _retry_mult != 1.0 and qty > 0:
                qty = max(1, int(qty * _retry_mult))
            corro = st.meta.get("corroborated_by") or []

            # THE ALLOCATOR'S VETO, before the position is opened or alerted.
            # Recorded as a refusal so the decision stays in intraday_setups
            # rather than vanishing — a setup that was found and then declined
            # on opportunity cost is evidence, and dropping it silently would
            # make the allocator unscoreable against the greedy path.
            ok, why = self.allocator_permits(st.symbol, "MIS", "INTRADAY")
            bootstrap_slot = None
            if not ok:
                self._record_setup(st, s["phase"], s.get("cost_pct") or 0.0,
                                   "ALLOCATOR_DECLINED", 0, mc_state=(mc.state if mc else None))
                logger.info(f"      {st.symbol}: allocator declined — {why[:90]}")
                # THE BOUNDED BOOTSTRAP OVERRIDE — 08-Sep-2026, migration 133.
                # IGN launched with no INTRADAY/IGN prior of its own (see
                # ignition.py's own header and docs/FINDINGS.md, 08-Sep-2026)
                # so every proposal falls through to the pooled INTRADAY/ALL
                # prior, which is currently negative — a well-formed IGN
                # setup cannot clear the edge/hurdle bar on that alone.
                # UNCONDITIONAL within the cap (constraint 5): every IGN
                # decline gets the same treatment while slots remain, no
                # cherry-picking which declines "look" better — that would
                # bias the sample toward looking better than a fair test.
                # The allocator's own honest verdict is ALWAYS recorded
                # above first; this never touches allocation_decisions, only
                # whether the decline is ACTED on.
                if st.strategy == "IGN":
                    used = self._ign_bootstrap_used_count()
                    cap = cfg_int("intraday_ign_exploration_trades", 10)
                    if used < cap:
                        bootstrap_slot = used + 1
                        logger.info(f"      {st.symbol}: IGN bootstrap-override "
                                    f"slot {bootstrap_slot}/{cap} — proceeding "
                                    f"despite the decline above")
                if bootstrap_slot is None:
                    continue
                pick_label = None
            else:
                # TOP_PICK vs EXPLORATION — read from the same verdict
                # `allocator_permits` just consulted, so the label can never
                # disagree with the decision that let this setup through. None
                # whenever `alloc_intraday_pick_label` is off or no arrival
                # population existed to build a label bar from; carried onto the
                # position itself (paper_broker.open_position -> closed_positions)
                # rather than left in allocation_decisions' JSON, which is where it
                # lived before and where nobody could query it.
                pick_label = (self._verdicts.get((st.symbol, "MIS")) or {}).get("pick_label")
            # In PAPER mode, actually TAKE the setup. Without this the
            # simulation measures exits but never a full round trip, and a
            # system judged only on how it leaves trades tells you nothing
            # about which trades it should have entered.
            opened_ok = self._maybe_open_paper(st, qty, mc, phase=s["phase"],
                                   cost_pct=s.get("cost_pct") or 0.0,
                                   pick_label=pick_label,
                                   bootstrap_override_slot=bootstrap_slot,
                                   entry_path=("retry_after_stop" if st.meta.get("retry_after_stop")
                                               else "bootstrap" if bootstrap_slot is not None
                                               else "ordinary"))
            if bootstrap_slot is not None and opened_ok:
                # Only a CONFIRMED write consumes the lifetime slot
                # (constraint 6) — a downstream failure (fill failure,
                # concurrency cap, paper capacity, ...) must not.
                self._consume_ign_bootstrap_slot()

            if not self._intraday_alert_worthy(st):
                logger.info(f"      {st.symbol}: {st.strategy} conf {st.confidence:.2f} "
                            f"does not beat the weakest of today's "
                            f"{cfg_int('intraday_alert_top_n', 5)} alerted setups — quiet")
                continue
            self._record_alerted(st)

            # THE WORDING MUST SAY WHAT ACTUALLY HAPPENED — 09-Sep-2026.
            # "SDN — buy 19 @ ..." read identically whether `_maybe_open_
            # paper()` a few lines above actually opened the paper position
            # or was refused underneath it (BLOCKED_CONCURRENCY, a capacity
            # cap, a race) — the operator had no way to tell a real paper
            # fill from a setup that fired and went nowhere, and asked
            # directly: does this mean a buy happened? `opened_ok` (the
            # confirmed-write signal `_maybe_open_paper` already returns,
            # used a few lines up to gate the IGN bootstrap slot) answers
            # that with certainty available nowhere else at this call site.
            # A setup that did NOT convert to a position is not a trade
            # event by this project's own definition — recorded on the
            # dashboard like every other alert (intraday_setups already
            # carries the refusal reason `_maybe_open_paper` wrote), but not
            # pushed, same `push` mechanism already used for a declined/
            # deferred swing candidate.
            self.notifier.send(Action(
                symbol=st.symbol, kind=f"SETUP_{st.strategy}",
                headline=(f"{st.strategy} — BOUGHT {qty} @ ₹{st.entry:.2f}, "
                          f"stop ₹{st.stop:.2f}, target ₹{st.target:.2f} "
                          f"(R:R {st.rr:.1f})"
                          if opened_ok else
                          f"{st.strategy} — setup at ₹{st.entry:.2f} fired but "
                          f"was NOT taken (stop ₹{st.stop:.2f}, target "
                          f"₹{st.target:.2f}, R:R {st.rr:.1f})"),
                detail=(f"{st.rationale}\n"
                        f"Dies if: {st.invalidation}\n"
                        f"Risk {st.risk_pct:.2f}% · reward {st.reward_pct:.2f}% · "
                        f"{s['cost_note']}\n"
                        f"Market {mc.state} (size ×{mc.size_multiplier:g}) · {s['phase']}"
                        + (f"\nAlso flagged by: {', '.join(corro)}" if corro else "")),
                ltp=st.entry, urgency="NORMAL" if opened_ok else "INFO",
                meta={"strategy": st.strategy, "qty": qty, "rr": round(st.rr, 2),
                      "opened": opened_ok},
                framework="INTRADAY",
                push=opened_ok,
            ))

    def _ensure_allocator(self):
        """The one Allocator instance, built lazily. Shared with _allocate_shadow
        so arbitration and selection cannot end up on two different prior sets."""
        if self._allocator is None:
            from allocation.allocator import Allocator
            self._allocator = Allocator(self.sb)
            self._allocator.refresh_priors()
            self._allocator.refresh_priority_criteria()
        return self._allocator

    def _arbitrate_symbol(self, best, found):
        """
        When two engines fire on the SAME symbol, which one proposes it.

        WHY THIS IS NOT `registry.evaluate_all`'s JOB ANY MORE — 19-Aug-2026
        --------------------------------------------------------------------
        `evaluate_all` sorts `found` by `-confidence` and hands back the top
        ACTIVE setup. One position per symbol is correct — the book cannot
        hold two — but CONFIDENCE IS THE WRONG TIE-BREAK, and it is wrong in a
        way that was measured rather than suspected. Over every
        TAKEN-and-resolved row, terciled within each engine, gross R runs:

            SDN  +0.725 / +0.265 / +0.191   inverted
            PDL  -0.606 / -0.816 / -1.000   inverted
            VWR  +0.123 / +0.347 / -0.529   inverted at the top
            ORB  -0.424 / -0.641 / -0.220   noise, at n=1030
            VCE  -0.599 / -0.510 / +0.430   ordered as intended

        Confidence is computed by each engine from its own ingredients and is
        not one quantity across engines, so comparing ORB's 0.78 with VCE's
        0.78 is comparing two different measurements that share a scale by
        coincidence. Every cross-engine comparison built on it inherits that.

        The allocator already owns a number that IS comparable — the prior's
        mean R, the engine's own realised record, on the same ladder
        (band -> engine -> family -> book) that will price the proposal
        seconds later. `expected_r_for` is that exact lookup, so arbitration
        and selection cannot disagree about which engine is better regarded.

        DEGRADES TO TODAY'S BEHAVIOUR WHENEVER THERE IS NO EVIDENCE. A prior
        below `priors_min_sample_intraday` returns None, not 0.0, and a None
        never wins the comparison — with no usable priors at all the tie-break
        falls through to confidence exactly as before. That matters right now:
        most of the population above predates the F-33 stop fix, so this must
        not manufacture an opinion where the sample cannot support one.

        Only runs when two or more ACTIVE engines fired on one symbol, which
        is the only case it can change.
        """
        if not best or len(found or []) < 2:
            return best
        if (cfg("intraday_symbol_arbitration", "prior") or "prior").lower() != "prior":
            return best
        from intraday.strategies.registry import LIFECYCLE_ACTIVE
        fundable = [s for s in found
                    if (s.meta or {}).get("lifecycle") == LIFECYCLE_ACTIVE]
        if len(fundable) < 2:
            return best
        try:
            from allocation.proposal import from_intraday
            alloc = self._ensure_allocator()
            ranked = []
            for s in fundable:
                p = from_intraday(s, 1)          # qty=1: only the PRIOR is read
                if p is None:
                    continue
                e_r = alloc.expected_r_for(p)
                # None sorts last on the first key without being confused for a
                # measured zero; confidence and rr remain the tie-breaks among
                # engines whose evidence is equally absent.
                ranked.append(((e_r is not None), e_r if e_r is not None else 0.0,
                               float(s.confidence or 0.0), float(s.rr or 0.0), s))
            if not ranked:
                return best
            ranked.sort(key=lambda t: t[:4], reverse=True)
            picked = ranked[0][-1]
            if picked is not best:
                logger.info(f"      {picked.symbol}: {picked.strategy} proposes "
                            f"(measured E[R] {ranked[0][1]:+.3f}) over "
                            f"{best.strategy} conf {best.confidence:.2f}")
            return picked
        except Exception as e:
            # Arbitration is an improvement on a tie-break, never a
            # precondition for trading. A failure here returns the engine's
            # own choice rather than dropping the symbol.
            logger.debug(f"  symbol arbitration skipped for {best.symbol}: {e}")
            return best

    def _setup_is_new(self, s, verdict: str) -> bool:
        """
        Has this setup already been recorded this session?

        The decision loop runs every 15 seconds, and a setup that is valid at
        11:00 is usually still valid at 11:00:15 — so recording on every cycle
        wrote CONCOR/PDL four times in two minutes and would have produced
        thousands of near-identical rows a day. That breaks two things at once:
        the storage budget this package was designed around, and the scorecard,
        because a hit rate computed over duplicates counts one setup fifty
        times and buries every other engine.

        A setup is NEW when its symbol+engine has not been seen today, or when
        its levels have moved materially — a genuinely different trade at a
        different price, rather than the same one restated.
        """
        key = f"{s.symbol}:{s.strategy}"
        prev = self._recorded.get(key)
        if prev is None:
            return True
        prev_entry, prev_verdict = prev
        # A cost verdict flipping is worth recording: the same setup becoming
        # takeable (or ceasing to be) is a real change.
        if prev_verdict != verdict:
            return True
        drift = cfg_float("intraday_setup_dedup_pct", 0.35) / 100.0
        return bool(prev_entry and abs(s.entry - prev_entry) / prev_entry > drift)

    def _maybe_open_paper(self, st, qty: int, mc, phase: str = "?",
                          cost_pct: float = 0.0, pick_label: str | None = None,
                          bootstrap_override_slot: int | None = None,
                          entry_path: str | None = None) -> bool:
        """
        Simulate the entry, so the paper book contains real round trips.
        Returns True only once a position row is confirmed written — see
        act_on_setups()/_try_ign_fast_entry() for the one thing this return
        value gates: whether an IGN bootstrap-override slot (migration 133)
        is actually consumed.

        Gated on capacity as well as the usual rails: a simulation that opens
        forty positions tests nothing about a system that can hold five, and its
        results would not transfer to the account it exists to inform.

        EVERY REFUSAL BELOW IS RECORDED — 10-Aug-2026. This function used to be
        the one place in the whole cost/allocator/capacity chain that refused a
        setup silently: BLOCKED_SHORTABILITY, BLOCKED_STRUCTURE, VETOED_AI,
        ALLOCATOR_DECLINED and every other gate upstream write a row explaining
        themselves, but a setup that cleared ALL of them and then hit a
        concurrency cap, a daily budget, a paper-broker capacity refusal, a
        race against `_held_by_framework`, a failed fill, or a bare exception
        simply vanished. `tools/taken_reconciliation.py` measured the result on
        this account: 27 of 85 TAKEN detections across 10 sessions had NEITHER
        a real position NOR an ALLOCATOR_DECLINED row — a setup that passed
        every quality gate and the allocator's own opportunity-cost check, and
        then disappeared with no trace of why. That is exactly the "a refusal
        that leaves no row is a rule nobody can price" failure this file's own
        cross-framework guard was written to stop, one level deeper in the
        same function.

        08-Sep-2026: the function's OWN success was one more gap of the same
        shape, one level deeper still — `paper_broker.open_position()` has
        returned a real `bool` since it was written, and nothing here ever
        looked at it. A write failure there was invisible not just to the
        caller but to this function itself. Fixed as part of the IGN
        bootstrap-override build (constraint 6: only a CONFIRMED entry may
        consume a lifetime slot), not bundled in silently — see
        docs/FINDINGS.md, 08-Sep-2026.
        """
        from execution.gates import is_paper

        def _blocked(verdict: str) -> bool:
            self._record_setup(st, phase, cost_pct, verdict, 0, mc_state=(mc.state if mc else None))
            return False

        # Two switches, mirroring control/paper_entry.py for swing.
        # intraday_auto_entry says whether setups are taken at all;
        # intraday_live_auto_entry says whether that may spend real money.
        # Both existed in system_config and NOTHING read them — the panel showed
        # them as on, and they did nothing, which is the same class of failure as
        # swing_auto_entry before it was wired.
        if not cfg_bool("intraday_auto_entry", True):
            return _blocked("BLOCKED_AUTO_ENTRY_OFF")

        # How many NEW intraday positions today. Distinct from
        # intraday_max_orders_per_day, which caps ORDERS — the same distinction
        # swing needed, and for the same reason: one is a safety rail against a
        # runaway loop, the other is a decision about concentration.
        # TWO limits, and they are not the same question.
        #
        # `intraday_max_concurrent` is about attention and correlation: how many
        # open intraday risks at once. `intraday_max_new_per_day` is about churn:
        # how many times the system is allowed to be wrong before it stops for
        # the day.
        #
        # This checked only currently-OPEN positions against max_new_per_day, so
        # every close freed a slot and the "daily" cap could never bind. On
        # 31 Jul it permitted 7 entries under a cap of 4 — and since 5 of those
        # 7 lost, the cap that was supposed to stop the bleeding was the one
        # measuring the wrong thing.
        open_now = len([p for p in self.positions
                        if (p.get("framework") or "").upper() == "INTRADAY"])
        if open_now >= cfg_int("intraday_max_concurrent",
                               cfg_int("intraday_max_new_per_day", 4)):
            return _blocked("BLOCKED_CONCURRENCY")
        if self._entries_today() >= cfg_int("intraday_max_new_per_day", 4):
            logger.info(f"  {st.symbol}: intraday daily entry budget spent "
                        f"({self._entries_today()}) — no more new risk today")
            return _blocked("BLOCKED_DAILY_BUDGET")

        # A RESERVE, NOT A GAP — 11-Aug-2026, replacing the same day's
        # gap-based pacing. See order_manager.entry_reserved()'s docstring
        # and _maybe_enter_swing's own comment for the full reasoning: a
        # fixed minimum gap between entries blocks candidates the allocator
        # already approved TOGETHER, in one joint scoring pass, purely
        # because of arrival timing — overriding a decision that was
        # already opportunity-cost-aware, at zero benefit.
        #
        # DEFAULT OFF (0) FOR INTRADAY, DELIBERATELY, UNLIKE SWING'S 1. Two
        # reasons swing's evidence does not transfer here: (1) no verified
        # intraday incident of the SAME failure — the direct check
        # (intraday_setups timing) is contaminated by pre-dedup duplicate
        # rows and closed_positions has no entry-clock-time column, so this
        # was left unmeasured rather than guessed at; (2) ORB-family
        # engines are STRUCTURALLY supposed to cluster shortly after the
        # opening range closes — an early reserve would fight a genuine
        # feature of that engine, not a bug, without evidence it is needed.
        # Raise intraday_max_entries_before_time above 0 only with the same
        # kind of evidence swing's default was built on.
        from execution.order_manager import entry_reserved, parse_hhmm
        reserve_n = cfg_int("intraday_max_entries_before_time", 0)
        cutoff = parse_hhmm(cfg("intraday_entries_time_cutoff", "10:00"))
        blocked, why = entry_reserved(self._entries_today(), datetime.now(IST),
                                      reserve_n, cutoff)
        if blocked:
            logger.info(f"  {st.symbol}: intraday entry reserved — {why}")
            return _blocked("BLOCKED_ENTRY_RESERVED")
        if not is_paper("INTRADAY"):
            if not cfg_bool("intraday_live_auto_entry", False):
                logger.info(f"  {st.symbol}: INTRADAY is LIVE and "
                            f"intraday_live_auto_entry is off — alerting only")
                return _blocked("BLOCKED_LIVE_AUTO_ENTRY_OFF")
            # Live auto-entry is deliberately not implemented here. Committing
            # capital on a single live tick is the highest-variance action this
            # system can take, and it is not one to enable by flipping a switch.
            logger.warning(f"  {st.symbol}: live auto-entry is not implemented — "
                           f"entries stay manual. Alerting only.")
            return _blocked("BLOCKED_LIVE_NOT_IMPLEMENTED")
        try:
            from execution import paper_broker
            order_value = qty * float(getattr(st, "entry", 0) or 0)
            allowed, why, _left = paper_broker.capacity("INTRADAY", self.sb, order_value=order_value)
            if not allowed:
                logger.info(f"  📄 paper skip {st.symbol} — {why}")
                return _blocked("BLOCKED_PAPER_CAPACITY")
            if self._held_by_framework(st.symbol, "INTRADAY"):
                return _blocked("BLOCKED_ALREADY_HELD")
            # A SHORT OPENS WITH A SELL. Hardcoding "BUY" would have simulated
            # the wrong leg: paper_broker fills a BUY at the worse side of the
            # spread going UP, so a short's entry would have been modelled at a
            # price better than reality on the wrong side, and its charges
            # attributed to the entry leg rather than the exit one.
            f = paper_broker.simulate_fill(st.symbol, D.entry_side(st.direction),
                                           qty, "LIMIT", st.entry, st.entry,
                                           product=paper_broker.product_for("INTRADAY"),
                                           value_cr=st.meta.get("value_cr"))
            if not f.ok:
                logger.info(f"  📄 fill failed {st.symbol} — {f.message}")
                return _blocked("BLOCKED_FILL_FAILED")
            from intraday.exit_policy import invalidation_level_from
            inv_level, inv_note = invalidation_level_from(st)
            entry_rationale = st.rationale
            if bootstrap_override_slot is not None:
                # Human-readable convenience only — the authoritative,
                # queryable record is the bootstrap_override_slot COLUMN
                # itself (migration 133), written by open_position() below
                # from this same dict. See act_on_setups()/
                # _try_ign_fast_entry() for what this marker means: this
                # entry proceeded despite an allocator DECLINE/DEFER, as one
                # of IGN's 10 lifetime bootstrap slots.
                n_slots = cfg_int("intraday_ign_exploration_trades", 10)
                entry_rationale = (f"[IGN-BOOTSTRAP {bootstrap_override_slot}/{n_slots}] "
                                   f"{entry_rationale or ''}").strip()
            opened_ok = paper_broker.open_position(
                st.symbol, qty, f.fill_price,
                {"stop": st.stop, "target": st.target, "strategy": st.strategy,
                 # setdefault()'d onto every setup at detection (registry.py,
                 # F-39) — st.strategy fallback here only guards a setup built
                 # by a path that bypasses the registry entirely (tests,
                 # mainly), not the live detection loop.
                 "sub_engine": st.meta.get("sub_engine") or st.strategy,
                 "invalidation_level": inv_level, "invalidation_note": inv_note,
                 "sector": st.meta.get("sector"),
                 "pick_label": pick_label,
                 "entry_rationale": entry_rationale,
                 "bootstrap_override_slot": bootstrap_override_slot,
                 # 'ordinary'/'bootstrap'/'fast_organic'/'fast_bootstrap' —
                 # see migration 139. Caller-supplied, not inferred here:
                 # act_on_setups() and _try_ign_fast_entry() are the only
                 # two call sites and each knows which of the four it is.
                 "entry_path": entry_path,
                 # FOUND DURING MERGE REVIEW, migration 047: this was the one
                 # missing link. The entry FILL already used D.entry_side(
                 # st.direction) a few lines up, so a short's opening leg was
                 # already correct — but without this key the resulting row
                 # carried no direction at all, and every later reader
                 # (excursion tracking, the exit ladder, cover-vs-sell at
                 # square-off) would read it back as None -> LONG. A short
                 # would have opened correctly and then been managed as a
                 # long for the rest of its life.
                 "direction": st.direction},
                "INTRADAY", self.sb, charges=f.charges)
            if not opened_ok:
                # paper_broker.open_position() has returned a real bool since
                # it was written; nothing here ever looked at it until this
                # gap was found alongside the IGN bootstrap-override build —
                # a write failure this deep was previously indistinguishable
                # from a clean success. See this function's own docstring.
                return _blocked("BLOCKED_POSITION_WRITE_FAILED")
            # Reload so the same setup cannot be opened twice in one session and
            # so the exit engine sees it on the very next cycle.
            self.load_state()
            return True
        except Exception as e:
            logger.warning(f"  paper entry failed for {st.symbol}: {e}")
            # A FIXED verdict string, not the exception folded into it — every
            # other reader of this column (taken_reconciliation, engine_
            # scorecard, the priors) does an exact match against cost_verdict,
            # and a dynamic value would silently stop matching any of them.
            # The detail belongs in meta, same as ai_note/event_note elsewhere.
            st.meta["exception"] = str(e)[:200]
            return _blocked("BLOCKED_EXCEPTION")

    def square_off_paper(self, prices: dict) -> int:
        """
        Force every INTRADAY paper position flat at the configured time.

        An intraday position that survives the close is not an intraday
        position — it is an accidental overnight hold, and letting the
        simulation keep one would make paper results describe a strategy nobody
        intends to run. Live MIS is squared off by the broker; paper has no
        broker, so this stands in for it.
        """
        from execution.gates import is_paper
        if not is_paper("INTRADAY"):
            return 0
        from intraday.session import phase_at, SQUARE_OFF, CLOSED
        if phase_at() not in (SQUARE_OFF, CLOSED):
            return 0

        closed = 0
        from execution import paper_broker
        for p in list(self.positions):
            if (p.get("framework") or "").upper() != "INTRADAY":
                continue
            if (p.get("mode") or "").upper() != "PAPER":
                continue
            px = prices.get(p["symbol"]) or p.get("current_price")
            if not px:
                # A SHORT WITH NO PRICE IS THE ONE CASE THAT MUST BE LOUD.
                #
                # A long left open by a missing price is an accidental overnight
                # hold in a simulation — untidy, and it distorts the paper
                # results. A short left open is the shape of the failure that in
                # the live book becomes short delivery and an auction penalty of
                # roughly 20% of the trade. Same code path, two very different
                # consequences, so they do not get the same log level.
                if D.is_short(p.get("direction")):
                    logger.error(
                        f"  ⚠ {p['symbol']}: SHORT could not be covered at square-off "
                        f"— no price available. In the live book this is short "
                        f"delivery and an auction penalty. Cover it by hand and "
                        f"find out why the feed had no price for this name.")
                continue
            # `close_position` is the flattening leg — a BUY for a short. Named
            # explicitly rather than left implicit so the intent survives the
            # next person to read it.
            if paper_broker.close_position(
                    p["symbol"], float(px), "SQUARE_OFF",
                    ("intraday session ended — covering the short"
                     if D.is_short(p.get("direction")) else
                     "intraday session ended — flat by design"),
                    self.sb, side=D.exit_side(p.get("direction"))):
                closed += 1
        if closed:
            logger.info(f"  📄 squared off {closed} paper intraday position(s)")
            self.load_state()
        return closed

    def _allocate_shadow(self, entries: list, setups: list) -> None:
        """
        Score what both books just proposed, record the verdicts, act on none.

        BUFFERED, NEVER WRITTEN HERE. select() appends to an in-memory buffer;
        the 300-second timer flushes it. A synchronous write in this loop would
        put a network round trip in front of exit evaluation on live positions,
        which is the one latency this system cannot afford.
        """
        # VERDICTS ARE SCOPED TO THE CYCLE THAT PRODUCED THEM.
        #
        # `self._verdicts` was only ever ASSIGNED, at the end of this function,
        # and every path that returns early left the PREVIOUS cycle's verdicts
        # in place — while allocator_permits kept reading them. A DECLINE issued
        # at 09:20 against one setup would then veto a different setup in the
        # same name at 14:00, on arithmetic that no longer referred to it. Worse,
        # turning alloc_shadow_enabled off mid-session while alloc_live_* stayed
        # on froze the last verdicts permanently, because those two switches are
        # read independently.
        #
        # Cleared FIRST, so a stale verdict cannot survive any exit from here.
        # An empty map fails open, which is the documented behaviour.
        self._verdicts = {}

        if not cfg_bool("alloc_shadow_enabled", True):
            return

        # Always compute and record the hurdle (bar) for each framework,
        # even when there are no proposals. This ensures the dashboard has
        # a current bar value to display.
        from intraday.session import session_state
        from intraday import market_context as mkt
        st = session_state()
        mc = mkt.from_context(self._index_ctx)
        minutes_left = max(st.minutes_to_squareoff or 0, 0)
        today = today_ist().isoformat()
        swing_used = len([x for x in self.positions
                          if (x.get("framework") or "SWING").upper() == "SWING"
                          and str(x.get("entry_date") or "")[:10] == today])
        swing_max = max(cfg_int("swing_max_new_per_day", 2), 1)
        intra_max = max(cfg_int("intraday_max_new_per_day", 4), 1)
        slots = {"SWING":    max(swing_max - swing_used, 0),
                 "INTRADAY": max(intra_max - self._entries_today(), 0)}

        # Record bar for each framework that has slots (or had slots earlier)
        # SWING bucket from swing's own regime, INTRADAY from mc.state
        from allocation import hurdle as H
        swing_regime = (self._policy or {}).get("_current_regime") or "NEUTRAL"
        intraday_regime = mc.state
        if slots["SWING"] >= 0:  # record even at 0 slots so bar is visible
            self._allocator.record_bar("SWING",
                                       H.regime_bucket(swing_regime),
                                       slots["SWING"], 0,  # swing_minutes_left=0
                                       max_slots=swing_max)
        if slots["INTRADAY"] >= 0:
            self._allocator.record_bar("INTRADAY",
                                       H.regime_bucket(intraday_regime),
                                       slots["INTRADAY"], minutes_left,
                                       max_slots=intra_max)

        if not entries and not setups:
            return

        from allocation.proposal import from_intraday, from_swing

        props = []
        for e in entries or []:
            d = e.get("decision") if isinstance(e, dict) else e
            # `evaluate_candidates` builds these dicts as {"candidate": c,
            # "decision": d, "ltp": ..., "state": ...} — there has never been a
            # "plan" key. `e.get("plan")` silently returned None on every call
            # since the allocator was wired in, so from_swing's `strategy` and
            # `final_score` reads always saw an empty dict: every swing
            # Proposal's source fell to the "CONTINUATION" literal regardless
            # of engine, and native_rank was always 0.0. `c` (the candidate,
            # a signal_output_daily row) is what actually carries both fields.
            p = from_swing(d, e.get("candidate") if isinstance(e, dict) else None)
            if p:
                props.append(p)
        for s in setups or []:
            setup = s.get("setup") if isinstance(s, dict) else s
            qty   = int((s.get("qty") if isinstance(s, dict) else 0) or 0)
            p = from_intraday(setup, qty)
            if p:
                props.append(p)
        if not props:
            return

        v = self._score_proposals(props)
        takes = sum(1 for x in v if x["verdict"] == "TAKE")

        # Keyed for the veto below. (symbol, product) is the same key
        # open_positions has been unique on since migration 028 — a bare symbol
        # would let a swing CNC tranche and an intraday MIS tranche of one name
        # collide, which is the corruption that key exists to prevent.
        self._verdicts = {(x["proposal"].symbol, x["proposal"].product): x for x in v}

        # Recomputed here, not carried out of _score_proposals() — this is
        # display only (the log line below), and _score_proposals()'s own
        # contract is "returns the verdict list, nothing more" so a fast-path
        # caller scoring one candidate never has to unpack or discard a
        # tuple it doesn't need. Cheap: arithmetic over self.positions and
        # config, no I/O, same numbers _score_proposals() computed internally.
        today = today_ist().isoformat()
        swing_used = len([x for x in self.positions
                          if (x.get("framework") or "SWING").upper() == "SWING"
                          and str(x.get("entry_date") or "")[:10] == today])
        swing_max = max(cfg_int("swing_max_new_per_day", 2), 1)
        intra_max = max(cfg_int("intraday_max_new_per_day", 4), 1)
        slots = {"SWING":    max(swing_max - swing_used, 0),
                 "INTRADAY": max(intra_max - self._entries_today(), 0)}

        live_books = [b for b in ("intraday", "swing")
                      if cfg_bool(f"alloc_live_{b}", False)]
        mode = f"LIVE for {'+'.join(live_books)}" if live_books else "shadow"
        bars = {x["proposal"].framework: (x.get("hurdle_inputs") or {})
                for x in v}
        detail = " · ".join(
            f"{fw} slots {slots.get(fw, '?')} bar "
            + ("cold start" if (i or {}).get("cold_start")
               else f"{(i or {}).get('base')}"
                    + (" POOLED" if (i or {}).get("pooled_across_buckets") else "")
                    + ((f" FLOORED@{float((i or {}).get('absolute_floor') or 0):g}")
                       if (i or {}).get("absolute_floor_applied") else ""))
            for fw, i in bars.items())
        logger.info(f"  allocator ({mode}): {len(v)} proposal(s) scored, "
                    f"{takes} to take, {len(v)-takes} refused — {detail}")

        # Structured edge-floor snapshot for diagnostics; does not affect trading.
        self._last_edge_floor = {
            "proposals": len(v),
            "taken": takes,
            "refused": len(v) - takes,
            "bars": bars,
        }

        # A BOOK THAT STANDS DOWN MUST SAY WHY, LOUDLY — 10-Aug-2026.
        #
        # The absolute edge floor can legitimately refuse an entire session's
        # proposals: if every candidate's net-of-cost expected R is negative,
        # taking none of them is the correct answer, not a malfunction. But
        # "correct" and "obvious from the console" are different properties,
        # and a quiet book has been misread as a broken one in this project
        # more than once. So when the floor is the thing doing the refusing,
        # the line says so in the operator's terms rather than leaving them to
        # infer it from a bar that reads 0.0.
        for fw, i in bars.items():
            if (i or {}).get("absolute_floor_applied") and not any(
                    x["verdict"] == "TAKE" and x["proposal"].framework == fw for x in v):
                record_refusal("edge_floor")
                if log_refusal(fw, "edge_floor"):
                    logger.warning(
                        f"  {fw}: every proposal this cycle was refused by the ABSOLUTE "
                        f"EDGE FLOOR, not by a market judgement. The measured "
                        f"{fw.lower()} population is currently negative "
                        f"(unclamped bar {(i or {}).get('base')}), so every candidate's "
                        f"expected R is below its own round trip. Standing down is the "
                        f"correct answer to that — but if this persists for a full "
                        f"session, the prior is the thing to investigate "
                        f"(tools/expectancy_ledger.py), not the bar.")
        return v

    def _score_proposals(self, props: list, minutes_left: int | None = None) -> list[dict]:
        """
        The scoring-only half of what _allocate_shadow() does — factored out
        08-Sep-2026 so a caller that needs a verdict for ONE candidate outside
        the ordinary 15s cycle (IGN's fast-entry path, event_core.py) can get
        one without touching self._verdicts, which _allocate_shadow() owns
        for the cycle-wide view both books read all cycle long.

        WHY THIS MUST NEVER TOUCH self._verdicts ITSELF
        -------------------------------------------------
        self._verdicts is a shared, cycle-scoped dict: allocator_permits(),
        the swing alert-kind logic and the pick-label logic all read it
        assuming it reflects the FULL set of candidates the ordinary 15s
        cycle just proposed. A caller scoring one single candidate out of
        band (a 2-second tick, mid-cycle) that overwrote this dict would
        silently narrow that shared view to just its own candidate until the
        next 15s cycle ran — corrupting whatever any other code path reads
        from it in between. This function returns the verdict list and stops;
        assigning self._verdicts is _allocate_shadow()'s job alone.

        Pure arithmetic plus one call into Allocator.select() (in-memory,
        microseconds, no I/O beyond the prior cache) — no synchronous network
        or database write, so it is safe on a 2-second loop. select() DOES
        buffer every verdict it returns (TAKE and DECLINE alike); the slow-
        timer flush() writes them, so a verdict scored here reaches
        allocation_decisions like any other. See tests/
        test_fast_entry_audit_trail.py.
        """
        from allocation.allocator import Allocator
        from intraday.session import session_state
        from intraday import market_context as mkt

        if self._allocator is None:
            self._allocator = Allocator(self.sb)
            self._allocator.refresh_priors()
            self._allocator.refresh_priority_criteria()
            self._allocator.refresh_hurdle_populations()

        st = session_state()
        mc = mkt.from_context(self._index_ctx)

        # SLOTS ARE PER BOOK, FROM EACH BOOK'S OWN CAP.
        #
        # This was `alloc_max_slots` (2, pooled) minus EVERY position entered
        # today in EITHER framework. One swing entry in the morning therefore
        # left the intraday book — which is governed by intraday_max_new_per_day
        # (4) — with a single slot for the whole session, and two entries of any
        # kind left it with none, at which point hurdle() returns an infinite
        # bar and every setup is declined. Nothing in the intraday logs said so;
        # the cap that bound was the swing book's morning.
        #
        # The two books do not share an entry budget in any other part of this
        # system, and the allocator is an opportunity-cost optimiser, not a risk
        # control — the risk controls are the per-book caps, the sector cap and
        # the combined account guard, all of which still run. So each book
        # brings its own number.
        today = today_ist().isoformat()
        swing_used = len([x for x in self.positions
                          if (x.get("framework") or "SWING").upper() == "SWING"
                          and str(x.get("entry_date") or "")[:10] == today])
        swing_max = max(cfg_int("swing_max_new_per_day", 2), 1)
        intra_max = max(cfg_int("intraday_max_new_per_day", 4), 1)
        slots = {"SWING":    max(swing_max - swing_used, 0),
                 "INTRADAY": max(intra_max - self._entries_today(), 0)}

        # THE SECOND INSTANCE OF THE SAME MISSING ATTRIBUTE, found while
        # reading the fix for the first one.
        #
        # SessionState has `minutes_to_squareoff`. It has never had
        # `minutes_to_close` — that is a module FUNCTION in
        # intraday/session.py — so getattr's default was taken on every
        # call since the allocator was first wired in (cbbefc4), and the
        # allocator has always been told the session has 0 minutes left.
        #
        # hurdle() computes `time_frac = minutes_left / alloc_session_minutes`
        # and `time_mult = 1 + alloc_time_weight * time_frac`. At
        # minutes_left = 0 that is time_mult = 1.0, every cycle, forever —
        # so the "bar is HIGH at 09:20 because five hours of arrivals
        # remain, and LOW at 14:45 because an unspent slot earns nothing"
        # half of the hurdle's own docstring has never once operated. The
        # scarcity term still worked, which is why the bar still moved at
        # all and nothing looked obviously dead.
        #
        # `minutes_left` is now a parameter, defaulting to None, so the
        # ordinary call site (which never passes it) computes it exactly as
        # before — a fast-path caller could override it, though IGN's own
        # fast-entry path does not: the same real session clock applies to
        # it as to everything else.
        if minutes_left is None:
            minutes_left = max(st.minutes_to_squareoff or 0, 0)

        # swing_assignment()'s reservation field, built and unused since it was
        # written: `select()` never received a `field` kwarg, so swing has run
        # as a pure stopping rule its whole life — arrivals judged one at a
        # time, no memory of a better untriggered plan elsewhere in the field.
        # decide() already prices and sizes every watched candidate every
        # cycle (evaluate_candidates() just discarded the WAIT ones); this
        # reuses that, plus the allocator's own scoring, so an untriggered
        # plan is measured in the same edge units as a triggered one.
        from allocation import policies as swing_policies
        from allocation.scoring import swing_family
        triggered_syms = {p.symbol for p in props if p.framework == "SWING"}
        field = []
        for item in getattr(self, "_all_swing_decisions", []):
            c, d = item["candidate"], item["decision"]
            if d.symbol in triggered_syms:
                field.append({"symbol": d.symbol, "triggered": True})
                continue
            if None in (d.entry, d.stop, d.target) or not d.qty:
                continue   # decide() could not size it — excluded, not invented
            edge = self._allocator.score_hypothetical(
                d.symbol, d.entry, d.stop, d.target, d.qty, "CNC",
                swing_family(c.get("strategy")), native_rank=float(c.get("final_score") or 0.0))
            if edge is None:
                continue
            pt = swing_policies.p_trigger(d.dist_to_zone_pct, minutes_left, c.get("atr_pct"))
            if pt is None:
                continue
            field.append({"symbol": d.symbol, "triggered": False, "edge": edge, "p_trigger": pt})

        # swing_regime: swing's OWN once-a-day regime (market_regime table,
        # already loaded into self._policy at daemon start for Track E's
        # regime-aware exits), not mc.state — intraday's 15s index reading,
        # which is what `regime` above is and what INTRADAY proposals
        # correctly keep using. See Allocator.select()'s own docstring for
        # why the two must not share a bucket.
        #
        # swing_minutes_left=0 — same reasoning, one parameter over, F-88's
        # bucket fix never covered `minutes_left`. `minutes_left` below is
        # `minutes_to_squareoff`, intraday's own clock; a SWING plan held
        # for 1-3 weeks has no relationship to today's square-off, but
        # hurdle()'s time_mult was moving swing's bar with it regardless —
        # measured 0.4152 (market open) vs 0.3136 (near square-off) on an
        # identical proposal. 0 makes hurdle()'s time_frac exactly 0, so
        # time_mult is a constant 1.0 no-op for SWING; INTRADAY is
        # unaffected — it never reads this parameter, only the original
        # `minutes_left`. See Allocator.select()'s own docstring and
        # tests/test_hurdle_minutes_left_framework.py.
        return self._allocator.select(
            props, regime=mc.state,
            slots_by_framework=slots,
            max_slots_by_framework={"SWING": swing_max, "INTRADAY": intra_max},
            minutes_left=minutes_left,
            field=field,
            open_positions=self.positions,
            swing_regime=(self._policy or {}).get("_current_regime"),
            swing_minutes_left=0)

    def allocator_permits(self, symbol: str, product: str, framework: str) -> tuple[bool, str]:
        """
        Does the allocator allow this entry? THE VETO.

        Until 05-Aug-2026 `alloc_live_*` set a column value in
        allocation_decisions and nothing else — the allocator scored, recorded,
        and the greedy path took whatever it always would have. Flipping the
        switch would have produced a system REPORTING itself as live-allocating
        while allocating nothing, which is the silent-success failure this
        project has hit four times. This is the consumer that makes the switch
        mean what it says.

        FAILS OPEN, DELIBERATELY. A proposal the allocator never saw — because
        scoring threw, or because the adapter could not express it — is allowed
        through. The allocator is an opportunity-cost optimiser layered on top
        of gates that have already said yes; it is not a safety control, and
        turning its absence into a refusal would make an allocator bug look
        exactly like a market with no opportunities. The gates that ARE safety
        controls (cost, structure, event, conviction, staleness) have all run
        before this point and none of them fails open.
        """
        if not cfg_bool(f"alloc_live_{framework.lower()}", False):
            return True, "allocator not live for this book"
        v = (getattr(self, "_verdicts", None) or {}).get((symbol, product))
        if framework.upper() == "SWING":
            from execution.gates import swing_research_mode
            if swing_research_mode():
                return True, (f"paper research mode — allocator "
                              f"{(v or {}).get('verdict', 'no verdict')} recorded, not enforced")
        if v is None:
            return True, "no allocator verdict — failing open"
        if v["verdict"] == "TAKE":
            return True, v.get("reason") or "allocator selected it"

        # ── THE FLOOR MUST NOT CREATE AN ABSORBING STATE — 10-Aug-2026 ──────
        #
        # `alloc_edge_absolute_floor` refuses any proposal whose expected R
        # does not cover its own round trip. Correct for real capital. On a
        # PAPER book it is a trap, and the replay proved it: across 10
        # sessions the floored policy took ZERO trades.
        #
        # Zero trades means zero new TAKEN rows. `priors_intraday_taken_only`
        # builds every prior FROM TAKEN rows. So the prior freezes at whatever
        # it was the day the floor engaged, and no amount of engine
        # improvement can ever show up in it — the book cannot demonstrate it
        # got better because it is not allowed to try. Once negative, silent
        # forever. That is this project's own "a check that cannot pass"
        # failure, one level up: a GATE that cannot be cleared.
        #
        # The floor's purpose is to protect capital. A paper book has none.
        # So: LIVE books are blocked, PAPER books explore and are RECORDED.
        #
        # "BUT A SIMULATION MUST BEHAVE LIKE THE LIVE SYSTEM." It does, and
        # this is why the carve-out is honest rather than a fudge: BOTH
        # verdicts are written for every proposal — the allocator's DECLINE
        # goes to `allocation_decisions` exactly as it would live, and the
        # exploration trade goes to `intraday_setups`. So the live-equivalent
        # P&L ("what the floor would have saved") is computable exactly, at
        # any time, from data already on disk. The simulation measures BOTH
        # systems at once, which is strictly more information than measuring
        # the blocked one and learning nothing.
        #
        # `alloc_floor_blocks_paper` flips it back for anyone who wants the
        # paper book to mirror the live block exactly and accept the freeze.
        # ── THE WAIVER WAS UNRANKED, AND THAT WAS THE REAL DEFECT ───────────
        # 12-Aug-2026. The carve-out above was written to stop the floor
        # freezing the prior, and that reasoning still holds. What it got wrong
        # was its SCOPE: it waved through every floor-declined proposal in the
        # cycle, which discarded the allocator's edge ORDER and its
        # `slots_left` budget along with the floor. The allocator scored five
        # proposals at 09:30:28, ranked them, declined all five — and the paper
        # book opened all five. The book was not exploring; it had no selection
        # at all, and the day's whole budget went to arrival order.
        #
        # `floor_only_rank` (policies.intraday_stopping) is that same ranking,
        # computed in the same pass by the same rule against the pre-floor bar.
        # Permitting only ranked proposals means paper and live now run ONE
        # decision procedure with ONE ranking and ONE slot budget. The only
        # divergence left is whether the absolute floor binds, and it is capped
        # at the top `slots_left` rather than unbounded.
        #
        # WHY NOT SIMPLY MAKE THEM IDENTICAL. `alloc_floor_blocks_paper=true`
        # does exactly that and the operator may set it. The cost is measured,
        # not theoretical: scoring.intraday_priors() fetches every resolved row
        # in intraday_setups with NO time bound, so a prior that has gone
        # negative never ages out. Zero trades means zero new TAKEN rows means
        # the prior cannot move, and no engine improvement can ever reach it.
        # The honest fix for the divergence is to make the floor stop binding —
        # a positive prior — not to remove the only path that can produce one.
        floor_declined = ((v.get("hurdle_inputs") or {}).get("absolute_floor_applied")
                          and v["verdict"] != "DEFER")
        if floor_declined and not cfg_bool("alloc_floor_blocks_paper", False):
            from execution.gates import is_paper
            rank = v.get("floor_only_rank")
            if is_paper(framework) and rank is not None:
                return True, (f"below the absolute floor, but {framework} is PAPER "
                              f"and the allocator ranked it #{rank + 1} of the "
                              f"slots available — taken as EXPLORATION so the prior "
                              f"keeps learning; the DECLINE is recorded and the "
                              f"live-equivalent book excludes it")
            if is_paper(framework):
                return False, (v.get("reason") or "below the absolute floor")

        return False, v.get("reason") or f"allocator returned {v['verdict']}"

    def _record_setup(self, s, phase: str, cost_pct: float, verdict: str, qty: int,
                      mc_state: str | None = None, advice=None) -> None:
        """
        Persist every setup DETECTED, including cost rejections.

        `advice` (an ai_advisor.Advice, migration 128) is only ever passed by
        call sites AFTER ai_advisor.apply() ran — a setup blocked earlier
        (BLOCKED_STRUCTURE etc.) never reached the AI and correctly stays
        NULL. Needed because cost_verdict alone only ever captured AVOID
        (as VETOED_AI); PREFER/NEUTRAL never had anywhere to land.

        "How often did ORB fire and how did those resolve" is unanswerable if
        only taken trades are stored — and that question is the only way an
        engine's lifecycle state can ever be justified rather than guessed.

        `mc_state` RECORDS THE MARKET REGIME AT DETECTION — 11-Aug-2026, and
        the second attempt at this specific column. hurdle.py's own docstring
        already documents the first one: a query once tried to read a column
        `regime_at_detection` that no migration had added and no code had ever
        written, PostgREST rejected the whole request, and a bare `except`
        swallowed it — see migrations/000-ish history and hurdle.py's "THE BAR
        IS MEASURED IN THE SAME UNITS" section. This is that column, built the
        other way round: added by migration 068 FIRST, written HERE, so the
        column exists before anything tries to read it.

        Every call site passes its own local `mc` (a market_context.
        MarketContext, in scope at all twelve of them — evaluate_intraday_
        setups computes it once per cycle, _maybe_open_paper and
        act_on_setups both receive or unpack it). Optional and defaults to
        None rather than being required, so a call site that genuinely has no
        market context (there are none today, but a future one might) fails
        soft into an unclassified row rather than a crash.

        WHAT THIS ENABLES, NOT WHAT IT DOES. This function does not use
        mc_state to change anything — see allocation/scoring.py's
        regime_fit_multiplier(), which is the mechanism that eventually will,
        gated at weight 0.0 pending exactly the evidence this column exists
        to accumulate. Writing the data and using it are different
        commitments; this is only the first one.
        """
        if not self._setup_is_new(s, verdict):
            return
        # SCORED UNDER THE FAMILY, RECORDED WITH THE CONDITION.
        #
        # `strategy` is what the learning loop groups on, so writing the family
        # there is what actually raises detections-per-engine — ORB's 30 becomes
        # the family's 230 — and what makes a monthly verdict statistically
        # possible. The condition that fired is kept in meta.sub_engine, so
        # nothing is lost and a family can be split again on evidence.
        #
        # Falls back to the engine's own name when no family is set, so a
        # detection from before this change reads exactly as it did.
        family = s.meta.get("family") or s.strategy
        # Local JSONL audit log — EVERY verdict (TAKEN + blocked) survives
        # daemon restarts and is visible in /logs/intraday_setups.jsonl.
        # Supabase only gets TAKEN (Option A: reduce ingestion ~80%).
        try:
            detected_at = datetime.now(IST).isoformat()
            audit = {
                "ts": detected_at,
                "trade_date": today_ist().isoformat(),
                "symbol": s.symbol,
                "strategy": family,
                "phase": phase,
                "direction": s.direction,
                "entry": s.entry, "stop": s.stop, "target": s.target,
                "risk_pct": round(s.risk_pct, 3),
                "reward_pct": round(s.reward_pct, 3),
                "rr": round(s.rr, 2),
                "confidence": s.confidence,
                "rationale": s.rationale,
                "invalidation": s.invalidation,
                "cost_pct": cost_pct,
                "cost_verdict": verdict,
                "corroborated_by": ",".join(s.meta.get("corroborated_by") or []) or None,
                "meta": {**s.meta, "qty": qty},
                "regime_at_detection": mc_state,
                "detected_at": detected_at,
                "ai_verdict": advice.verdict if advice else None,
                "ai_source": advice.source if advice else None,
            }
            log_dir = Path("logs")
            log_dir.mkdir(exist_ok=True)
            with open(log_dir / "intraday_setups.jsonl", "a", encoding="utf-8") as f:
                f.write(json.dumps(audit, default=str) + "\n")
        except Exception:
            # Local logging must never break the cycle
            pass

        # Supabase: ONLY TAKEN (Option A — blocks go to local JSONL only)
        if verdict == "TAKEN":
            try:
                self.sb.table("intraday_setups").insert({
                    "trade_date": today_ist().isoformat(),
                    "symbol": s.symbol, "strategy": family, "phase": phase,
                    "direction": s.direction, "entry": s.entry, "stop": s.stop,
                    "target": s.target, "risk_pct": round(s.risk_pct, 3),
                    "reward_pct": round(s.reward_pct, 3), "rr": round(s.rr, 2),
                    "confidence": s.confidence, "rationale": s.rationale,
                    "invalidation": s.invalidation, "cost_pct": cost_pct,
                    "cost_verdict": verdict,
                    "corroborated_by": ",".join(s.meta.get("corroborated_by") or []) or None,
                    # NATIVE DICT, NOT A JSON STRING — found 20-Aug-2026 while
                    # chasing why meta->>'atr_pct_daily' and meta->>'retest_
                    # confirmed' returned NULL from plain SQL. `meta` is a jsonb
                    # column; the Supabase client already serializes a dict into
                    # it natively. json.dumps()-ing it here first meant the
                    # client serialized a STRING, so every row since sub_engine
                    # (or ATR, or anything else) was added has stored a JSON
                    # STRING inside the jsonb column, not a JSON OBJECT — every
                    # historical row confirmed via jsonb_typeof(meta)='string'.
                    # `_engine_of()` (allocation/scoring.py) already defends
                    # against this with its own json.loads() fallback, which is
                    # the only reason the prior/arbitration pipeline has been
                    # reading sub_engine correctly at all — but any OTHER
                    # consumer, including plain SQL (this session's own repeated
                    # diagnostic queries), silently gets NULL instead of the
                    # data. json.loads(json.dumps(...)) round-trips through the
                    # same default=str sanitising (numpy/Decimal/datetime values
                    # in s.meta become plain strings) while landing on an
                    # ordinary dict — the input the client needs to serialize it
                    # as a native object, not a second layer of string.
                    "meta": json.loads(json.dumps({**s.meta, "qty": qty}, default=str)),
                    "regime_at_detection": mc_state,
                    # Stage D3, 24-Aug-2026 (migration 106) — found while
                    # building tools/event_core_compare.py: this table had NO
                    # detection timestamp at all, only scored_at (end of day).
                    # Gate D3's own "measured latency improvement in seconds"
                    # criterion is unmeasurable without it. Nullable column,
                    # every row from here forward carries the real moment the
                    # trusted polling loop recorded this detection.
                    "detected_at": datetime.now(IST).isoformat(),
                    "ai_verdict": advice.verdict if advice else None,
                    "ai_source": advice.source if advice else None,
                }).execute()
                self._recorded[f"{s.symbol}:{s.strategy}"] = (s.entry, verdict)
            except Exception as e:
                logger.debug(f"  setup record failed for {s.symbol}: {e}")
        else:
            # Blocked/VETOED/BELOW_CONVICTION: already logged locally, skip Supabase
            self._recorded[f"{s.symbol}:{s.strategy}"] = (s.entry, verdict)

    # ── one cycle ───────────────────────────────────────────────────────────
    def guard_positions(self, prices: dict[str, float]) -> list[dict]:
        """
        The exit ladder alone, on a faster clock than the full cycle.

        WHY THIS IS SEPARATE FROM cycle() — 19-Aug-2026
        ------------------------------------------------
        Two jobs share the 15-second timer and they do not have the same cost
        or the same urgency.

        FINDING a setup is expensive — ~120 symbols x 9 engines, plus the
        allocator — and it is not urgent: an opening-range break is the same
        trade fifteen seconds later, and every entry engine carries its own
        chase guard (`vce_max_chase_pct`, `confirmation_pct`) that refuses a
        move already gone. Scanning faster mostly re-derives the same answer
        and writes more `intraday_setups` rows for it.

        PROTECTING an open position is the opposite on both counts. It reads
        `self.positions` — in memory, typically 0-4 rows, no database read at
        all — and it is the one thing in this loop where a delay has a
        directly measurable price: a stop breached at T is not acted on until
        the next cycle boundary, so up to a full interval of adverse movement
        is absorbed before the exit is even proposed. Measured on 19-Aug the
        loop ran a 16.0s median and a 44s maximum, so that window is real.

        WRITES NOTHING UNLESS AN EXIT ACTUALLY FIRES. `evaluate_positions` is
        pure over in-memory state and `act_on_positions` only touches the
        database when a rung triggers, which is a handful of events a session
        — so raising this cadence does not move the Supabase footprint, which
        is the constraint that ruled out simply lowering the whole cycle.

        Deliberately does NOT: refresh contexts, merge live bars, re-rank the
        universe, evaluate candidates or setups, or run the allocator. Those
        stay on the slow timer where they belong, so this cannot change which
        trades are entered — only how quickly the ones already open are
        defended.
        """
        actions = self.evaluate_positions(prices)
        if actions:
            self.act_on_positions(actions)
        return actions

    def _log_decision_trace(self, sym: str, event: str, decision) -> None:
        """INFO-only trace of parameters an existing decision already computed.

        Read-only by design: this emits values the engine has already decided
        with. It never recomputes, never gates, never changes an order.
        """
        mc = getattr(self, "_last_market_ctx", None)
        intraday_regime = mc.state if mc else "n/a"
        swing_regime = (self._policy or {}).get("_current_regime") or "NEUTRAL"
        if hasattr(decision, "as_dict"):
            dd = decision.as_dict()
        elif isinstance(decision, dict):
            dd = decision
        else:
            return
        keys = (
            "action", "rr", "min_rr_used", "max_entry", "entry", "stop",
            "target", "qty", "risk_amount", "invested", "dist_to_zone_pct",
            "stale_price", "block_reason", "reason", "detail", "new_sl",
            "book_qty",
        )
        parts = [f"{k}={dd[k]}" for k in keys if dd.get(k) is not None]
        logger.info(f"  {sym}: {event} | swing={swing_regime} intraday={intraday_regime} | "
                    + " ".join(parts))

    def cycle(self, prices: dict[str, float], sync_gtt: bool = False,
              feed=None, stale_symbols: set[str] | None = None) -> dict:
        # Cleared FIRST, unconditionally — every _today_totals_cached() call
        # below this point in THIS cycle reuses one fetch; the next cycle()
        # invocation gets a fresh one. Same "cleared first so nothing stale
        # survives an early return" discipline _allocate_shadow() already
        # uses for self._verdicts.
        self._today_totals_cache = {}
        self._cycle_scale_outs = 0
        self._cycle_scale_ins = 0
        self._cycle_mtf_blocks = 0
        self._cycle_mtf_reduces = 0
        # ── WARM-START — first cycle after a restart ────────────────────────
        # Contexts are normally built on the 300s slow timer. On the first
        # cycle after a restart they are empty, so the daemon is blind for up
        # to five minutes. Build them now instead: one extra context refresh
        # on the first cycle, zero overhead every cycle after.
        # Only mark warm-start done if contexts were actually rebuilt — if the
        # broker is down, we retry on the next cycle instead of staying blind.
        if not self._warm_started:
            built = self.refresh_contexts()
            if built > 0:
                self._warm_started = True
                logger.info(f"  warm-start: {built} context(s) rebuilt on first cycle after restart")
            else:
                logger.debug("  warm-start: contexts not yet available, will retry next cycle")

        # Live day range, volume and VWAP onto the contexts BEFORE anything
        # reads them. Cheap — a dict lookup per symbol over data the websocket
        # already delivered — and it is what makes a 10:47 breakout measured
        # against a 10:47 range instead of a 10:45 one. No-op unless quote mode
        # is on. `feed` is optional so existing callers keep working unchanged.
        if feed is not None:
            try:
                self.apply_live_quotes(feed)
            except Exception as e:
                # A failed overlay must leave the fetched context in place, not
                # take the cycle down. The staleness guard still applies.
                logger.debug(f"  live quote overlay skipped: {e}")
            try:
                self.merge_live_bars(feed)
            except Exception as e:
                # Same contract as the quote overlay above: a failed merge
                # leaves whatever bars refresh_contexts() last gave a symbol
                # in place rather than taking the cycle down.
                logger.debug(f"  live bar merge skipped: {e}")
            try:
                self.apply_live_depth(feed)
            except Exception as e:
                # Same contract — a failed depth overlay leaves ctx.depth
                # exactly as it was, read as "no data yet" by depth_ok(),
                # never as a reason to take the cycle down.
                logger.debug(f"  live depth overlay skipped: {e}")

        # Re-rank the intraday universe from live relative volume, every
        # cycle. Cheap (pure arithmetic over already-ticking quotes) and has
        # no immediate effect within THIS cycle — self._universe is only read
        # by watch_symbols()/context_symbols(), both consumed on the 300s
        # slow timer — so doing this here, before anything else, means the
        # slow timer always sees whatever the freshest 15s of ticks implied.
        self.rerank_universe_live(feed)

        pos_actions = self.evaluate_positions(prices)
        self.act_on_positions(pos_actions)

        exit_count = sum(1 for a in pos_actions if a["decision"]["action"].startswith("EXIT"))
        trail_count = sum(1 for a in pos_actions if a["decision"]["action"] == "TRAIL_SL")

        entries = []
        if cfg_bool("intraday_watch_candidates", True):
            entries = self.evaluate_candidates(prices,
                                               stale_symbols=stale_symbols)

        # Dedicated intraday engines — separate from the swing candidate watch
        # above, which evaluates swing plans against live prices.
        setups = []
        try:
            setups = self.evaluate_intraday_setups(prices,
                                                   stale_symbols=stale_symbols)
        except Exception as e:
            logger.warning(f"  intraday strategies failed: {e}")

        # ── ALLOCATION, OBSERVING ONLY ──────────────────────────────────────
        #
        # Placed AFTER both books have produced proposals and BEFORE either acts,
        # which is the only position from which it can see the same choice the
        # live path is about to make. Read-only with respect to everything the
        # live path subsequently reads, and wrapped so it cannot break the cycle.
        #
        # In shadow it records what it WOULD have chosen and changes nothing —
        # act_on_* below run exactly as they always have. That is not a
        # limitation, it is the evidence-gathering mode the promotion gate is
        # denominated in: >=30 scored DISAGREEMENTS with the greedy path, which
        # cannot be counted without a row per proposal the allocator refused.
        try:
            self._allocate_shadow(entries, setups)
        except Exception as e:
            logger.debug(f"  allocator skipped: {e}")

        # The live path, unchanged.
        if entries:
            self.act_on_candidates(entries)
        if setups:
            self.act_on_setups(setups)

        # SWING, SAID OUT LOUD.
        #
        # The console showed the intraday engine scan in detail and swing not at
        # all — so "why did it not buy" had no answer on screen, only in a
        # database. Both books are managed by this loop; both should report.
        try:
            self._log_swing_state(prices)
        except Exception as e:
            logger.debug(f"  swing summary failed: {e}")

        try:
            self._log_intraday_state(setups)
        except Exception as e:
            logger.debug(f"  intraday summary failed: {e}")

        self.square_off_paper(prices)

        gtt_result = None
        if sync_gtt and gtt_enabled():
            from execution import gtt_manager
            gtt_result = gtt_manager.sync(self.positions, prices, self.notifier)

        # ── Drift Sentinel (every N cycles) ──────────────────────────────────
        self._drift_sentinel_cycle += 1
        drift_actions = 0
        if (self._drift_sentinel_cycle % self._drift_sentinel_interval) == 0:
            if cfg_bool("engine_intelligence_enabled", True) and cfg_bool("drift_sentinel_enabled", False):
                try:
                    from swing.brain.drift_sentinel import run_drift_check_cycle
                    drift_result = run_drift_check_cycle()
                    drift_actions = drift_result.get("actions", 0)
                    if drift_result.get("alerts", 0) > 0:
                        logger.info(f"  Drift Sentinel: {drift_result['alerts']} alerts, {drift_actions} actions")
                except Exception as e:
                    logger.debug(f"  Drift Sentinel skipped: {e}")

        return {
            "positions": len(self.positions),
            "candidates": len(self.candidates),
            "position_actions": len(pos_actions),
            "exit_count": exit_count,
            "trail_count": trail_count,
            "scale_out_count": getattr(self, "_cycle_scale_outs", 0),
            "scale_in_count": getattr(self, "_cycle_scale_ins", 0),
            "mtf_block_count": getattr(self, "_cycle_mtf_blocks", 0),
            "mtf_reduce_count": getattr(self, "_cycle_mtf_reduces", 0),
            "entry_signals": len(entries),
            "buyable": sum(1 for e in entries if e.get("state") == "BUYABLE"),
            "intraday_setups": len(setups),
            "gtt": gtt_result,
            "phase": autonomy_phase(),
            "drift_actions": drift_actions,
        }


# ═══════════════════════════════════════════════════════════════════════════════════
# CONTINUOUS AGENTS MANAGER
# ═══════════════════════════════════════════════════════════════════════════════════
# Runs swing intelligence agents continuously during market hours (09:15-15:30 IST,
# Mon-Fri, excl. NSE holidays). Each agent runs at its own SCHEDULE_SECONDS interval.
# Started/stopped by IntradayEngine slow timer based on market hours.
# ═══════════════════════════════════════════════════════════════════════════════════

class AgentManager:
    """
    Manages lifecycle of continuous swing intelligence agents.
    
    Agents are run in background threads, each at its own schedule.
    Only runs during market hours (checked via _is_trading_time()).
    """
    
    # (module_name, class_name)
    AGENT_SPECS = [
        ("engine_exit_agent", "EngineExitAgent"),
        ("engine_entry_agent", "EngineEntryAgent"),
        ("engine_param_adapter", "EngineParamAdapter"),
        ("engine_regime_embedding", "EngineRegimeEmbeddingAgent"),
        ("engine_risk_budget", "EngineRiskBudgetAgent"),
        ("engine_drift_sentinel", "EngineDriftSentinel"),
        ("engine_data_quality", "EngineDataQualityAgent"),
        ("engine_portfolio_constraints", "EnginePortfolioConstraintsAgent"),
        ("engine_global_macro_agent", "EngineGlobalMacroAgent"),
        ("engine_discovery_agent", "EngineDiscoveryAgent"),
        ("engine_news_sentiment_agent", "EngineNewsSentimentAgent"),
        ("engine_fixed_cost_amortization", "EngineFixedCostAmortizationAgent"),
        ("engine_execution_shortfall", "EngineExecutionShortfallAgent"),
        ("engine_expiry_calendar", "EngineExpiryCalendarAgent"),
        ("engine_kelly_sizing", "EngineKellySizingAgent"),
        ("engine_capital_recycling", "EngineCapitalRecyclingAgent"),
    ]
    
    def __init__(self, sb, logger_instance=logger):
        self.sb = sb
        self.log = logger_instance
        self._threads: dict[str, threading.Thread] = {}
        self._agents: dict[str, object] = {}
        self._stop_events: dict[str, threading.Event] = {}
        self._running = False
        self._lock = threading.Lock()
    
    def _is_trading_time(self) -> bool:
        """Check if we're within NSE trading hours on a valid trading day."""
        try:
            from config import today_ist, IST
            now = datetime.now(IST)
            
            # Weekend check
            if now.weekday() >= 5:  # Saturday=5, Sunday=6
                return False
            
            # Holiday check via nse_holidays table
            today_str = today_ist().isoformat()
            holiday = self.sb.table("nse_holidays").select("date").eq("date", today_str).execute().data
            if holiday:
                return False
            
            # Trading hours: 09:15 - 15:30 IST
            market_open = datetime.now(IST).replace(hour=9, minute=15, second=0, microsecond=0)
            market_close = datetime.now(IST).replace(hour=15, minute=30, second=0, microsecond=0)
            current_time = now
            
            if current_time < market_open or current_time > market_close:
                return False
            
            return True
        except Exception:
            # Fail open - if we can't determine, allow run (safer for debugging)
            return True
    
    def _agent_runner(self, agent_module: str, agent_class_name: str, stop_event: threading.Event):
        """Background thread that runs agent at its schedule."""
        try:
            # Import agent class dynamically
            module = __import__(f"swing.brain.{agent_module}", fromlist=[agent_class_name])
            agent_class = getattr(module, agent_class_name)
            agent = agent_class(sb=self.sb)

            def _run_checked():
                """Run once, and say so when a claimed result changed nothing.

                An agent that returns details but leaves the intelligence
                document untouched is either writing somewhere else (legitimate)
                or not writing at all (the failure this exists to expose). It
                warns rather than raises: a false negative must never stop a
                working agent.
                """
                r = agent.run_once() or {}
                # REPORT WHAT IT DID, every run. Before this the result was
                # discarded unless intelligence_changed was False, so sixteen
                # threads ran all session with nothing in the log but "started"
                # and, eventually, "stopped" — no way to tell a working agent
                # from one returning dormant/disabled/error forever.
                status = (r.get("status") or "unknown")
                try:
                    from swing.brain.observability import format_agent_result
                    detail = format_agent_result(r)
                except Exception:
                    detail = ""
                line = f"  Agent {agent_module}: {status}"
                if detail:
                    line += f" ({detail})"
                if status.lower() in ("error", "failed"):
                    self.log.warning(line)
                else:
                    self.log.info(line)
                if (r.get("status") == "success" and r.get("details")
                        and r.get("intelligence_changed") is False):
                    self.log.warning(
                        f"  Agent {agent_module}: reported details but the "
                        f"intelligence document did not change -- verify its "
                        f"output actually landed somewhere")
                return r
            
            self.log.info(f"  Agent {agent_module} started (schedule: {agent.SCHEDULE_SECONDS}s)")
            
            # Initial run if trading time
            if self._is_trading_time():
                try:
                    _run_checked()
                except Exception as e:
                    self.log.error(f"  Agent {agent_module} initial run failed: {e}")
            
            # Continuous loop
            while not stop_event.is_set():
                if stop_event.wait(timeout=agent.SCHEDULE_SECONDS):
                    break  # Stop event set
                
                if self._is_trading_time():
                    try:
                        _run_checked()
                    except Exception as e:
                        self.log.error(f"  Agent {agent_module} run failed: {e}")
                else:
                    self.log.debug(f"  Agent {agent_module}: outside trading hours, skipping")
                    
        except Exception as e:
            self.log.error(f"  Agent {agent_module} runner error: {e}")
        finally:
            self.log.info(f"  Agent {agent_module} stopped")
    
    def start_all(self):
        """Start all enabled agents."""
        with self._lock:
            if self._running:
                self.log.warning("  AgentManager: already running")
                return
            
            self._running = True
            self._threads = {}
            self._agents = {}
            self._stop_events = {}
            
            for agent_module, agent_class_name in self.AGENT_SPECS:
                # Check if agent is enabled via config
                try:
                    if not cfg_bool(f"{agent_module}_enabled", True):
                        self.log.debug(f"  Agent {agent_module} disabled via config")
                        continue
                except Exception:
                    pass  # Default to enabled
                
                stop_event = threading.Event()
                self._stop_events[agent_module] = stop_event
                
                thread = threading.Thread(
                    target=self._agent_runner,
                    args=(agent_module, agent_class_name, stop_event),
                    daemon=True,
                    name=f"agent-{agent_module}"
                )
                self._threads[agent_module] = thread
                thread.start()
            
            self.log.info(f"  AgentManager: started {len(self._threads)} agents")
    
    def stop_all(self):
        """Stop all agents."""
        with self._lock:
            if not self._running:
                return
            
            self._running = False
            
            for agent_module, stop_event in self._stop_events.items():
                stop_event.set()
            
            for agent_module, thread in self._threads.items():
                thread.join(timeout=10)
                if thread.is_alive():
                    self.log.warning(f"  Agent {agent_module} did not stop gracefully")
            
            self._threads.clear()
            self._stop_events.clear()
            self._agents.clear()
            self.log.info("  AgentManager: all agents stopped")
    
    def is_running(self) -> bool:
        return self._running
    
    def get_status(self) -> dict:
        """Get status of all managed agents."""
        return {
            "running": self._running,
            "active_count": len([t for t in self._threads.values() if t.is_alive()]),
            "total_configured": len(self._threads),
            "agents": list(self._threads.keys()),
        }


def _maybe_start_agents(self) -> None:
    """Start agents if market is open and not already running."""
    if self._agent_manager is None:
        self._agent_manager = AgentManager(self.sb)
    
    if not self._agents_running and self._agent_manager._is_trading_time():
        logger.info("  Market hours detected — starting continuous agents")
        self._agent_manager.start_all()
        self._agents_running = True


def _maybe_stop_agents(self) -> None:
    """Stop agents if market is closed and currently running."""
    if self._agents_running and self._agent_manager is not None:
        if not self._agent_manager._is_trading_time():
            logger.info("  Market hours ended — stopping continuous agents")
            self._agent_manager.stop_all()
            self._agents_running = False


# Monkey-patch the methods onto IntradayEngine
IntradayEngine._maybe_start_agents = _maybe_start_agents
IntradayEngine._maybe_stop_agents = _maybe_stop_agents
