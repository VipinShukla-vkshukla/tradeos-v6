"""
Select, recheck the basket, buffer the verdicts. Never place an order.

    select(proposals, context) -> list[verdict]

THE STRUCTURAL PROHIBITION
--------------------------
This module does not import `execution`, and must never be made to. It is not a
convention — it is the mechanism that makes shadow mode safe to run against a
live book. A component that cannot import the thing that places orders cannot
place one by accident, however wrong its arithmetic, however confused its
priors, however badly someone wires its call-site. `tools/health` asserts it by
inspection.

Everything here returns data. The caller decides what to do with a TAKE, and the
caller is the only thing that touches execution.

WHAT MAKES THIS DIFFERENT IN KIND FROM WHAT CAME BEFORE
--------------------------------------------------------
Every verdict is recorded, including DECLINE. Phase 3 recorded what it did;
Phase 4 records what it decided, which includes the fifty-four proposals it
turned down. That record is the entire reason the allocator can ever be scored:
"the allocator beat greedy" is a claim about the trades it did not take.
"""

from __future__ import annotations

import json
import sys
import statistics
from collections import defaultdict
from datetime import datetime, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent))

from loguru import logger
from config import IST, cfg_bool, cfg_float, cfg_int, get_supabase, today_ist

from allocation import hurdle as H
from allocation import policies as P
from allocation import scoring as S
from allocation.scoring import Prior
from allocation.proposal import Proposal
from allocation.arbiter import Arbiter, PortfolioTruth
from allocation.agents import agent_for
from allocation.policies import (
    get_dynamic_slots, get_engine_group_slots,
    _build_correlation_cache, _engine_correlation_penalty
)
from ml.edge_predictor import (
    predict_edge_for_engine, train_edge_models, get_predictor,
    EdgePredictor, MIN_SAMPLES_PER_ENGINE,
)
from ml.feature_store import record_proposal_features

TAKE, DEFER, DECLINE = P.TAKE, P.DEFER, P.DECLINE


def _deployable_capital() -> float:
    """
    The REAL rupees the two books may deploy together.

    Swing's sleeve is real capital always. Intraday's sleeve is real only when
    that book is LIVE — while it is PAPER, `capital_for("INTRADAY")` is a
    simulation budget that must not widen the sector cap the real book is
    measured against (config.capital_for() documents the same conditional).

    This is deliberately NOT `TOTAL_CAPITAL` and deliberately NOT the plain sum
    of both sleeves: in PAPER the sum exceeds the account, in LIVE it equals it.
    Today both readings coincide with TOTAL_CAPITAL, so this changes no
    effective limit; it stops the joint check from disagreeing with the
    per-entry check on the day intraday goes live or swing_capital is set
    explicitly.
    """
    try:
        return PortfolioTruth.read().deployable
    except Exception:
        from config import TOTAL_CAPITAL
        return TOTAL_CAPITAL


def _hold_days_for_proposal(framework: str, source: str, book_days: float, book_n: int,
                            swing_by_family: dict[str, tuple[float, int]]
                            ) -> tuple[float, int]:
    """
    Which (days, n) a proposal's edge divides by. SWING ONLY branches away
    from the book-pooled figure — see allocation/swing_hold_days.py.

    INTRADAY always returns (book_days, book_n) unchanged, regardless of
    what `swing_by_family` holds — this is the one line that must never
    move for that book, and it is proven never to by
    test_swing_hold_days.py::test_intraday_is_never_affected_by_the_swing_
    family_dict.
    """
    if framework != "SWING":
        return book_days, book_n
    return swing_by_family.get(source, (book_days, book_n))


class Allocator:
    """Stateless per cycle apart from the write buffer and DEFER book."""

    def __init__(self, sb=None):
        self.sb = sb or get_supabase()
        self._buffer: list[dict] = []
        self._deferred: dict[tuple, dict] = {}
        self._priors: dict | None = None
        # {engine: {feature: {category, ...}}} — VALIDATED, favourable
        # categorical findings only. See refresh_priority_criteria().
        self._priority_criteria: dict | None = None
        self._hold_days: dict[str, tuple[float, int]] = {}
        # ENGINE_INTELLIGENCE_v2 snapshot, refreshed on the slow timer alongside
        # the priors. select() reads news sentiment and the entry bandit from it;
        # before this existed both reads referenced an undefined `intelligence`
        # and raised NameError on the first scored proposal.
        self._intelligence: dict = {}
        # SWING ONLY — see allocation/swing_hold_days.py. Empty dict means
        # "nothing measured yet", and select()'s lookup already falls back to
        # the book-pooled self._hold_days["SWING"] whenever a family is
        # absent, so an empty dict here behaves exactly as if this feature
        # did not exist — the same fail-open shape as self._priors being None.
        self._swing_hold_days_by_family: dict[str, tuple[float, int]] = {}
        # (framework, bucket) -> hurdle._empirical_base()'s own (base, meta,
        # edges) tuple. See refresh_hurdle_populations()'s own docstring —
        # empty until the first refresh, which select() below handles by
        # falling through to hurdle()'s live fetch (cached_population=None
        # is a cache miss, not an error).
        self._hurdle_populations: dict[tuple[str, str], tuple] = {}
        # STORAGE — 08-Sep-2026, see migration 129 and _write_or_collapse().
        # (symbol, framework, product, trade_date) -> {verdict, regime_bucket,
        # edge, row_ref, row_id}. `row_ref` is the exact dict object sitting
        # in self._buffer for an anchor not yet flushed; flush() nulls it and
        # sets row_id once the insert returns. Scoped by trade_date in the
        # key itself, so a stale prior-day entry simply never matches again —
        # no explicit reset needed for a process that runs one trading day.
        self._collapse_state: dict[tuple, dict] = {}
        # row_id -> fields to sync for an anchor that already flushed before
        # this cycle's collapse decision arrived. Applied on the same 300s
        # timer flush() already uses — never inside the 15s cycle.
        self._pending_updates: dict[int, dict] = {}
        # The day _collapse_state was last pruned for. See _write_or_collapse().
        self._collapse_day: str | None = None
        
        # Correlation cache for cross-engine correlation penalties
        self._corr_cache: dict[str, dict[str, float]] = {}
        self._corr_cache_regime: str | None = None
        
        # ── ENHANCEMENT 4: ML EDGE PREDICTION ─────────────────────────────
        self._ml_predictor: EdgePredictor | None = None
        self._ml_models_refreshed: bool = False

    # ── priors, refreshed on the slow timer rather than per cycle ──────────
    def refresh_priors(self) -> None:
        try:
            self._priors = {**S.intraday_priors(self.sb), **S.swing_priors(self.sb)}
            for fw in ("SWING", "INTRADAY"):
                self._hold_days[fw] = S.expected_hold_days(self.sb, fw)
            # SWING ONLY. A failure here must not take down the book-pooled
            # figure refreshed just above — caught separately so a broken
            # per-family query degrades to the existing behaviour rather than
            # losing this cycle's whole prior refresh over a swing-only add-on.
            try:
                from allocation.swing_hold_days import expected_hold_days_by_family
                self._swing_hold_days_by_family = expected_hold_days_by_family(self.sb)
            except Exception as e:
                logger.warning(f"  allocator: swing per-family hold_days failed "
                               f"({e}) — using the book-pooled figure for every family")
        except Exception as e:
            logger.warning(f"  allocator: prior refresh failed ({e}) — keeping previous")

        # The engine-intelligence snapshot select() reads for news sentiment and
        # the entry bandit. Refreshed here, on the same slow timer as the priors,
        # and in its own try: a broken intelligence read must not cost this
        # cycle's priors.
        try:
            from swing.signals.engine_registry import load_intelligence
            self._intelligence = load_intelligence() or {}
        except Exception as e:
            logger.warning(f"  allocator: intelligence refresh failed ({e}) — keeping previous")

    # ── DAILY PRIOR REFRESH FROM CLOSED POSITIONS ───────────────────────────
    def refresh_priors_daily(self, trade_date: str | None = None) -> dict:
        """
        Refresh priors with yesterday's closed positions.
        Called daily (e.g., from daily pipeline) to incorporate latest outcomes.
        
        Args:
            trade_date: Date to process (YYYY-MM-DD). Defaults to yesterday.
            
        Returns:
            Dict with update stats: engines updated, trades processed, etc.
        """
        if trade_date is None:
            from config import today_ist
            from datetime import timedelta
            trade_date = str(today_ist() - timedelta(days=1))
        
        logger.info(f"  allocator: daily prior refresh for {trade_date}")
        
        # Ensure priors are initialized
        if self._priors is None:
            self.refresh_priors()
        
        # Fetch closed positions from yesterday
        # exit_date filter bounds this to one day's closes — no artificial
        # limit needed; we need every closed position for an accurate prior.
        try:
            closed = (self.sb.table("closed_positions")
                        .select("symbol,framework,source,r_multiple,hold_days,"
                                "entry_price,actual_qty,realized_pnl,"
                                "entry_date,exit_date,direction")
                        .eq("exit_date", trade_date)
                        .order("exit_date", desc=False)
                        .execute().data or [])
        except Exception as e:
            logger.warning(f"  daily prior refresh: failed to fetch closed positions ({e})")
            return {"updated": 0, "error": str(e)}
        
        if not closed:
            logger.info(f"  no closed positions for {trade_date}")
            return {"updated": 0, "trades": 0, "message": "no closed positions"}
        
        # Group by framework/engine
        from collections import defaultdict
        engine_outcomes = defaultdict(list)
        
        for row in closed:
            framework = (row.get("framework") or "SWING").upper()
            source = row.get("source") or row.get("strategy")
            if not source:
                continue
            
            # Use r_multiple directly from closed_positions
            r_multiple = row.get("r_multiple")
            if r_multiple is None:
                continue
            
            key = f"{framework}/{source}"
            engine_outcomes[key].append(float(r_multiple))
        
        # Update in-memory priors
        updated_engines = 0
        total_trades = 0
        
        for engine_key, outcomes in engine_outcomes.items():
            if len(outcomes) < 3:  # Need minimum sample
                continue
            
            # Get existing prior
            existing = self._priors.get(engine_key) if self._priors else None
            
            # Calculate new stats
            import statistics
            sorted_outcomes = sorted(outcomes)
            n = len(outcomes)
            mean_r = statistics.fmean(outcomes)
            median_r = statistics.median(outcomes)
            stderr = statistics.stdev(outcomes) / (n ** 0.5) if n > 1 else float("nan")
            p10 = sorted_outcomes[int(0.10 * (n - 1))]
            p90 = sorted_outcomes[int(0.90 * (n - 1))]
            
            # Merge with existing prior (weighted by sample size)
            if existing and existing.usable:
                # Weighted average: old_weight * old_mean + new_weight * new_mean
                old_n = existing.n
                new_n = n
                total_n = old_n + new_n
                combined_mean = (existing.mean_r * old_n + mean_r * new_n) / total_n
                
                # Recalculate stderr for combined
                # Approximate: pool variances
                old_var = (existing.stderr ** 2) * old_n if existing.stderr != float("nan") else 0
                new_var = statistics.variance(outcomes) if n > 1 else 0
                combined_var = (old_var + new_var) / total_n if total_n > 1 else 0
                combined_stderr = (combined_var / total_n) ** 0.5 if total_n > 1 else float("nan")
                
                # Update prior in place
                existing.mean_r = combined_mean
                existing.median_r = statistics.median(
                    [existing.median_r] * old_n + [median_r] * new_n
                ) if n > 0 else existing.median_r
                existing.stderr = combined_stderr
                existing.n = total_n
                existing.p10 = min(existing.p10, p10)
                existing.p90 = max(existing.p90, p90)
                existing.hit_rate = (
                    (existing.hit_rate * old_n + sum(1 for v in outcomes if v > 0)) / total_n
                    if existing.hit_rate is not None else sum(1 for v in outcomes if v > 0) / total_n
                )
                existing.note = f"updated {trade_date} (+{n} trades)"
                
                updated_engines += 1
                total_trades += n
                
                logger.info(f"  updated prior for {engine_key}: n={total_n}, "
                           f"mean_r={combined_mean:+.3f}, hit_rate={existing.hit_rate:.1%}")
            else:
                # Create new prior
                from allocation.scoring import Prior
                self._priors[engine_key] = Prior(
                    key=engine_key,
                    n=n,
                    mean_r=mean_r,
                    median_r=median_r,
                    stderr=statistics.stdev(outcomes) / (n ** 0.5) if n > 1 else float("nan"),
                    p10=sorted_outcomes[int(0.10 * (n - 1))],
                    p90=sorted_outcomes[int(0.90 * (n - 1))],
                    trigger_rate=None,
                    below_floor=False,
                    note=f"created {trade_date} ({n} trades)",
                    hit_rate=sum(1 for v in outcomes if v > 0) / n,
                )
                updated_engines += 1
                total_trades += n
                logger.info(f"  created prior for {engine_key}: n={n}, "
                           f"mean_r={mean_r:+.3f}")
        
        logger.success(f"Daily prior refresh complete: {updated_engines} engines, "
                      f"{total_trades} trades processed for {trade_date}")
        
        return {
            "updated": updated_engines,
            "trades": total_trades,
            "date": trade_date,
        }

    def refresh_priority_criteria(self) -> None:
        """
        Load VALIDATED, categorical `FEATURE_FILTER` findings from
        `brain_proposals` into the same-shape cache `_confirmation_key`
        reads — 22-Aug-2026, F-50.

        Same refresh discipline as `refresh_priors()`: read on the slow
        timer (`intraday/run.py`'s 300s tick), never inside the 15s
        decision loop, so a Supabase read never sits on the hot path a
        "Pure." function is documented to never touch.

        FAVOURABLE FINDINGS ONLY. `feature_edge_study.py`'s categorical
        splits can validate in either direction — a category the data
        prefers (SDN/auto, 85% win) or one it avoids (GAP/i.t., 6% win).
        This cache holds only the first kind. The operator's own
        instruction was explicit: "add it as priority criteria and not
        the hard filter to block everything" — de-prioritising a category
        is functionally a soft block by another name, a materially
        different and riskier mechanic than "prefer this when there is a
        choice", and was not asked for. Avoid-findings stay visible via
        `tradeos learn show`, for a human to act on directly.

        NUMERIC FINDINGS ARE NOT READ HERE, DELIBERATELY. A validated
        numeric split (e.g. GAP/atr_pct_daily) needs the tercile boundary
        that produced it to be matched consistently against a live
        candidate; that boundary exists today only inside a human-readable
        `evidence` string, not a structured field. Reading it back
        correctly is a real, separate piece of work — see this function's
        own test file for the explicit refusal to guess at parsing it.
        """
        try:
            rows = (self.sb.table("brain_proposals").select("target_key,current_value")
                     .eq("status", "VALIDATED").eq("proposal_type", "FEATURE_FILTER")
                     .eq("current_value", "favourable")
                     .order("id").execute().data or [])
        except Exception as e:
            logger.warning(f"  allocator: priority-criteria refresh failed ({e}) — keeping previous")
            return
        self._priority_criteria = P.build_priority_criteria(rows)

    def refresh_hurdle_populations(self) -> None:
        """
        Pre-fetch hurdle()'s arrival population for every (framework,
        bucket) combination, on the same slow timer as refresh_priors() —
        31-Aug-2026. Every call to `hurdle()` was re-running `_empirical_
        base()`'s full PAGED fetch from scratch, with nothing upstream ever
        caching it: measured live, the SWING/WEAK population alone (~29-85
        pages depending on the day's row count) was being re-fetched on
        essentially every 15-second cycle — 1,401 full re-fetches in one
        session, 118,977 of that day's 187,801 total API requests (63%).

        Four combinations, not a lookup keyed on whatever the current regime
        happens to be — `regime_bucket()` only ever returns STRONG or WEAK,
        so this is the complete set, and pre-fetching all four means
        select()'s cache lookup can never miss because the wrong bucket
        wasn't warmed. Failures degrade to a per-entry cold-start tuple
        (`_empirical_base()` already does this internally and never raises)
        rather than losing the whole cache over one bad combination.
        """
        from allocation.hurdle import _empirical_base, STRONG, WEAK
        try:
            self._hurdle_populations = {
                (fw, bucket): _empirical_base(bucket, fw, self.sb)
                for fw in ("SWING", "INTRADAY")
                for bucket in (STRONG, WEAK)
            }
        except Exception as e:
            logger.warning(f"  allocator: hurdle population refresh failed "
                           f"({e}) — keeping previous")

    def refresh_correlation_cache(self, regime: str = "NEUTRAL") -> None:
        """
        Refresh cross-engine correlation cache on the slow timer.
        Called periodically (e.g., every 5 minutes) to update correlation penalties.
        """
        if (getattr(self, "_corr_cache_regime", None) == regime
                and getattr(self, "_corr_cache", None)):
            return  # Already cached for this regime
        
        try:
            self._corr_cache = _build_correlation_cache(regime)
            self._corr_cache_regime = regime
            logger.debug(f"  allocator: correlation cache refreshed for regime {regime}")
        except Exception as e:
            logger.warning(f"  allocator: correlation cache refresh failed ({e}) — keeping previous")

    def refresh_ml_models(self, force: bool = False) -> None:
        """
        Refresh ML edge prediction models on the slow timer.
        Trains models for engines with sufficient labeled data.
        Fail-open: if training fails, existing empirical priors are used unchanged.
        """
        if getattr(self, "_ml_models_refreshed", False) and not force:
            return
        
        try:
            result = train_edge_models(lookback_days=90)
            self._ml_models_refreshed = True
            ok = result.get("ok", False)
            engine_results = result.get("engines", {})
            for eng, r in engine_results.items():
                status = "trained" if r.get("ok") else f"skipped ({r.get('samples', 0)} samples)"
                logger.debug(f"  allocator: ML model {eng}: {status}")
            if not ok:
                logger.warning("  allocator: ML edge models not fully trained — empirical priors only")
        except Exception as e:
            logger.warning(f"  allocator: ML model refresh failed ({e}) — empirical priors only")

    def _ml_edge_for(self, engine: str, features: dict) -> tuple[float, float]:
        """
        Get ML-predicted edge for an engine given proposal features.
        
        Returns (ml_edge, weight) where weight is the ML confidence [0,1].
        If ML is not usable, returns (0.0, 0.0) so the empirical prior is used unchanged.
        """
        if not cfg_bool("alloc_ml_edge_enabled", True):
            return 0.0, 0.0
        
        # Lazy-init predictor
        if getattr(self, "_ml_predictor", None) is None:
            self._ml_predictor = get_predictor(self.sb)
        
        # Ensure models are trained
        if not getattr(self, "_ml_models_refreshed", False):
            self.refresh_ml_models()
        
        result = self._ml_predictor.predict_edge(engine, features)
        if not result["usable"]:
            return 0.0, 0.0
        
        return result["predicted_r"], result["confidence"]

    def score_hypothetical(self, symbol: str, entry: float, stop: float, target: float,
                           qty: int, product: str, source: str,
                           native_rank: float = 0.0, direction: str = "LONG") -> float | None:
        """
        Edge for a plan that has not triggered yet, same pipeline as a live one.

        Feeds swing_assignment()'s reservation field: an untriggered candidate
        needs to be compared against the bar in the same units as a triggered
        proposal, which means the same prior lookup and the same cost model,
        not an approximation.
        """
        pri = self._prior_for(Proposal(symbol=symbol, framework="SWING", product=product,
                                       entry=entry, stop=stop, target=target, quantity=qty,
                                       source=source, native_rank=native_rank, direction=direction))
        days, _ = self._hold_days.get("SWING", (1.0, 0))
        return S.score(entry, stop, target, qty, product, pri, days,
                       direction=direction).get("edge")

    def expected_r_for(self, p: Proposal) -> float | None:
        """
        The prior mean R this proposal WOULD be priced on, or None when no
        rung of the ladder has a usable sample.

        Exists so a caller outside this module can ask "which of these
        competing setups has the better measured record" without building a
        second lookup. `intraday/engine.py` uses it to arbitrate between two
        engines firing on the SAME symbol, a choice that was previously made
        on raw `confidence` — a number measured 19-Aug-2026 to be inverted for
        SDN/PDL/VWR and noise for ORB at n=1030, and which in any case means
        something different in every engine that computes it.

        Returns None rather than 0.0 for an absent prior, and the distinction
        is the whole point: 0.0 is a MEASURED flat expectation, absence is no
        opinion, and a caller that collapsed them would rank an unmeasured
        engine ahead of one measured slightly negative. Same rule as
        `_row_gross_r` and `confidence_band`.
        """
        pri = self._prior_for(p)
        return pri.mean_r if (pri is not None and pri.usable) else None

    def _prior_for(self, p: Proposal):
        if self._priors is None:
            self.refresh_priors()
        pri = self._priors or {}

        # A BELOW-FLOOR PRIOR IS STILL A `Prior` OBJECT, AND OBJECTS ARE
        # TRUTHY. `pri.get(key) or pri.get(fallback)` therefore never falls
        # through when `key` exists with even one observation — it falls
        # through only when the key is ABSENT. `swing_priors()` populates a
        # key for every `signal_type` with at least one row, below-floor or
        # not, so a thin-but-present class prior (the exact case the
        # docstring below describes as "a missing class prior falls back to
        # the book") could never reach that fallback. `planned_stop` was only
        # populated from 28-Jul-2026, so almost every swing engine bucket is
        # currently below the 30-sample floor: every one of them resolved to
        # a NEUTRAL prior (e_r = 0 - cost_r, always negative) instead of the
        # book's own usable distribution, which can never clear a positive
        # hurdle. `_usable()` checks the flag explicitly instead of relying
        # on truthiness.
        def _usable(key: str):
            got = pri.get(key)
            return got if got is not None and got.usable else None

        # SHORT PROPOSALS MUST NEVER FALL BACK TO THE LONG POPULATION.
        #
        # scoring.intraday_priors() keys a short engine's distribution as
        # "{framework}/{source}/SHORT" — a genuinely different population, per
        # its own docstring: different base rate, different failure mode, a
        # different tail. Before this branch existed every proposal was LONG,
        # so a two-step ladder (class, then book) was complete. It stopped
        # being complete the moment a Proposal could carry direction="SHORT":
        # unmodified, this ladder would look up "INTRADAY/SDN" — a key that
        # does not exist for the short-only SDN family — miss, and fall
        # through to "INTRADAY/ALL", which is now explicitly the LONG-only
        # book-level distribution. A short would be scored against a
        # population that excludes every short ever observed, which is the
        # exact cross-class borrowing this docstring's own next line forbids.
        # THE ENGINE'S OWN RECORD FIRST, THEN ITS FAMILY'S -- 18-Aug-2026.
        #
        # `p.source` is the FAMILY (proposal.from_intraday sets it from
        # family_of()). Pricing on the family alone means GAP is scored on
        # ORB's record: over 1,766 TAKEN-and-resolved rows, structural-stop
        # only, GAP is +0.587R (n=144) and ORB is -0.534R (n=186) -- and they
        # are the same family. Under `alloc_edge_absolute_floor` that is the
        # difference between a proposal that clears zero and one that never
        # can, decided by evidence belonging to another engine.
        #
        # The family remains the FALLBACK, which is what makes the merge
        # still worth having: a new or thin engine inherits its family's
        # sample rather than dropping to the whole book. `_usable()` gates
        # each rung on the sample floor, so an engine only prices on itself
        # once it has earned the observations.
        sub = str((p.meta or {}).get("sub_engine") or p.source or "").upper()

        # ── THE BAND RUNG — 19-Aug-2026 ─────────────────────────────────────
        #
        # `native_rank` is the setup's own confidence x100 (proposal.
        # from_intraday), so the confidence the engine assigned is recoverable
        # here without widening Proposal. Banded FIRST because it is the most
        # specific evidence available: "what this engine's setups at THIS
        # confidence level have actually returned", rather than that engine's
        # record pooled across confidence levels it does not treat alike.
        #
        # THE BAND IS COMPUTED BY THE SAME FUNCTION THAT BUILT THE KEY.
        # scoring.confidence_band() is called on both sides on purpose — see
        # its docstring for the two occasions this repository has already
        # shipped a builder and a consumer that disagreed about a key, each
        # time producing a feature that was entirely inert and silent about
        # it. `_usable()` still gates this rung on the sample floor, so a band
        # with too few observations falls straight through to the un-banded
        # engine key, which is exactly today's behaviour.
        #
        # When `alloc_intraday_confidence_bands` is false, band_edges() is
        # never consulted: confidence_band() returns None, no rung is
        # inserted, and this ladder is the one that shipped before.
        band = (S.confidence_band(p.native_rank / 100.0)
                if cfg_bool("alloc_intraday_confidence_bands", False)
                and p.native_rank is not None else None)
        banded = f"{sub}{S.BAND_SEP}{band}" if band else None

        # ── ESTABLISHED VS ADMITTED — Stage D2h, 24-Aug-2026 ─────────────────
        #
        # `p.meta["universe_population"]` (proposal.py::from_intraday(),
        # threaded from Setup.meta, stamped at detection by registry.py) —
        # "bench"/"population_a" for a name build_universe() or its own
        # live-ATR requalification vetted with real stock_data_daily
        # history; "population_b"/"population_c_*" for a name Track D's
        # wider universe admitted with NONE. scoring.py's own "ESTABLISHED
        # VS ADMITTED" section is the other half of this — it builds the
        # `/ADMITTED`-suffixed keys this ladder now tries first for one.
        #
        # ADMITTED NEVER FALLS THROUGH TO ESTABLISHED'S OWN NUMBERS. Same
        # rule the SHORT ladder above already enforces for direction — "a
        # missing OR below-floor class prior is NOT borrowed from a
        # neighbour" applies exactly as much across this axis. An admitted
        # proposal with no prior of its own yet reaches the SAME neutral
        # cold-start distribution the rest of this function reaches for
        # everyone — never established's prior, which would silently
        # re-introduce the contamination this split exists to prevent.
        pop = str((p.meta or {}).get("universe_population") or "bench")
        admitted = pop.startswith("population_b") or pop.startswith("population_c")

        if (p.direction or "LONG").upper() == "SHORT":
            if admitted:
                return (_usable(f"{p.framework}/{sub}/ADMITTED/SHORT")
                        or _usable(f"{p.framework}/ALL/ADMITTED/SHORT")
                        or S._dist(f"{p.framework}/NONE/ADMITTED/SHORT", [], floor=10**9))
            return ((_usable(f"{p.framework}/{banded}/SHORT") if banded else None)
                    or _usable(f"{p.framework}/{sub}/SHORT")
                    or _usable(f"{p.framework}/{p.source}/SHORT")
                    or _usable(f"{p.framework}/ALL/SHORT")
                    or S._dist(f"{p.framework}/NONE/SHORT", [], floor=10**9))

        if admitted:
            return (_usable(f"{p.framework}/{sub}/ADMITTED")
                    or _usable(f"{p.framework}/ALL/ADMITTED")
                    or S._dist(f"{p.framework}/NONE/ADMITTED", [], floor=10**9))

        # Most specific first, then the book, then neutral. A missing OR
        # below-floor class prior is NOT borrowed from a neighbour — it falls
        # back to the book's own distribution and is flagged, because an
        # invented prior is indistinguishable from a measured one downstream.
        return ((_usable(f"{p.framework}/{banded}") if banded else None)
                or _usable(f"{p.framework}/{sub}")
                or _usable(f"{p.framework}/{p.source}")
                or _usable(f"{p.framework}/ALL")
                or S._dist(f"{p.framework}/NONE", [], floor=10**9))

    # ── the decision ───────────────────────────────────────────────────────
    def select(self, proposals: list[Proposal], *, regime: str = "NEUTRAL",
               slots_left: int = 0, minutes_left: int = 0,
               open_positions: list[dict] | None = None,
               field: list[dict] | None = None,
               slots_by_framework: dict[str, int] | None = None,
               max_slots_by_framework: dict[str, int] | None = None,
               swing_regime: str | None = None,
               swing_minutes_left: int | None = None) -> list[dict]:
        """
        One cycle. Pure arithmetic over in-memory data — microseconds, no I/O
        beyond the prior cache, and no synchronous write anywhere.

        SLOTS ARE PER BOOK. `slots_left` was one pooled number handed to both
        policies, and it was wrong in both directions at once: the caller
        computed it as `alloc_max_slots(2) - every position entered today in
        EITHER book`, so a single swing entry in the morning capped the intraday
        book — whose own governance allows four new positions a day — at one for
        the rest of the session, and two entries of any kind capped it at zero.
        Meanwhile the same number was passed to each policy independently, so
        the "pooled" budget was never enforced jointly either: each book could
        take up to it. Over-restrictive within a book, under-restrictive across
        them, and invisible in either book's own logs.

        Each book now brings its own budget, from its own configured cap.
        `slots_left` remains as the fallback for callers that have not been
        updated, so nothing silently loses its limit.

        BUCKETS ARE PER BOOK TOO, same reasoning as slots. `regime` is
        whatever the caller's own live signal is — for the daemon that is
        `mc.state`, intraday's 15-second index reading (RISK_ON/NEUTRAL/
        CAUTION/RISK_OFF). Swing does not have a 15-second regime; it has a
        once-a-day one (`market_regime`, TRENDING/RISK ON/RECOVERING/
        NEUTRAL/RISK OFF), and `regime_bucket()` was written to recognise
        both vocabularies for exactly this reason. But a single `bucket`
        computed once here, before the per-framework loop, applied that
        SAME intraday-sourced value to swing proposals too — measured live,
        21-Aug through 28-Aug: swing's own daily regime read NEUTRAL every
        one of those 14 sessions (always WEAK), while the bucket actually
        stored on swing's own `allocation_decisions` rows split STRONG/WEAK
        within single days, tracking intraday's tick-by-tick reading
        instead. `swing_regime`, when supplied, is swing's OWN regime
        (`_current_regime` off `intraday/engine.py`'s once-a-session policy
        load) and buckets SWING proposals from it; INTRADAY proposals are
        completely unaffected — `regime` and its bucket are computed exactly
        as before for that half of the loop. A caller that does not pass
        `swing_regime` gets the old, shared-bucket behaviour for both
        books, so the existing test callers of `select()`
        (`test_allocator_direction.py`, `test_engine_fairness_and_bands.py`)
        keep their current, unchanged result.

        MINUTES_LEFT IS THE SAME BUG, ONE PARAMETER OVER — 31-Aug-2026.
        `hurdle()`'s other time-varying input never got the fix above.
        `minutes_left` is intraday's own `minutes_to_squareoff` (engine.py's
        `_allocate_shadow`) and was applied to BOTH books' bars — a SWING
        proposal's bar loosening as intraday's 15:15 square-off approaches,
        though a swing plan is held for 1-3 WEEKS and has no relationship to
        today's clock. Measured directly against `hurdle()`: same bucket,
        population and slots, only minutes_left changed — the SWING bar
        moved from 0.4152 (91.7th percentile) at market open to 0.3136
        (80.1st percentile) near square-off. docs/FINDINGS.md, 31-Aug-2026,
        and `tests/test_hurdle_minutes_left_framework.py` (which pinned the
        bug before this fix and now asserts the fix instead).

        `swing_minutes_left`, when supplied, replaces `minutes_left` for the
        SWING half of the loop only — INTRADAY always reads the original
        `minutes_left` parameter, unconditionally, the same isolation
        `swing_regime` already proved safe above. A caller that does not
        pass it (every caller before this change) gets exactly today's
        shared-clock behaviour for both books — this parameter is additive
        and opt-in, not a default-behaviour change.

        `intraday/engine.py::_allocate_shadow` passes `swing_minutes_left=0`
        — SWING's scarcity is already correctly slot-based
        (`slots_by_framework`/`max_slots_by_framework`); it does not need a
        minutes-based time term at all, and 0 neutralises `hurdle()`'s
        `time_mult` to an exact 1.0 no-op (`time_frac = min(0/session, 1) =
        0`) rather than inventing a new, unevidenced meaning for it. Matches
        this file's own standing policy on unevidenced per-regime tuning:
        "Per-regime fitting is ... gated on years of data, not on
        cleverness."

        HURDLE'S ARRIVAL POPULATION IS READ FROM refresh_hurdle_populations()'S
        CACHE, NOT FETCHED HERE — 31-Aug-2026. See that method's own
        docstring for the egress this closes. `self._hurdle_populations.get
        ((fw, bucket))` misses (returns None) until the first refresh has
        run; `hurdle()` treats a None cached_population as "fetch it
        yourself", so a cold cache degrades to exactly today's live-fetch
        behaviour rather than a wrong answer.
        """
        if not proposals:
            return []
        shared_bucket = H.regime_bucket(regime)
        swing_bucket = H.regime_bucket(swing_regime) if swing_regime else shared_bucket
        # Read ONCE per cycle from the slow-timer cache refreshed in
        # refresh_priors(). getattr, not direct access, because tests build an
        # Allocator via __new__ and set only the attributes their scenario needs.
        intel = getattr(self, "_intelligence", None) or {}
        out: list[dict] = []

        # ── ENHANCEMENT 3: DYNAMIC SLOT ALLOCATION ──────────────────────────
        # If slots_by_framework not provided, calculate dynamic slots per framework
        if not slots_by_framework:
            slots_by_framework = {}
            for fw in ("SWING", "INTRADAY"):
                fw_regime = swing_regime if fw == "SWING" else regime
                slots_by_framework[fw] = get_dynamic_slots(fw, fw_regime, slots_left)
            logger.debug(f"  allocator: dynamic slots = {slots_by_framework}")

        # Group-level slot distribution (optional, for finer control)
        group_slots = {}
        if cfg_bool("alloc_group_slots_enabled", False):
            for fw in ("SWING", "INTRADAY"):
                fw_regime = swing_regime if fw == "SWING" else regime
                group_slots[fw] = get_engine_group_slots(fw, fw_regime, slots_by_framework.get(fw, slots_left))
            logger.debug(f"  allocator: group slots = {group_slots}")

        # Ensure correlation cache is fresh for current regime. getattr for the
        # same __new__-constructed-instance reason as _hurdle_populations below.
        if (not getattr(self, "_corr_cache", None)
                or getattr(self, "_corr_cache_regime", None) != regime):
            self.refresh_correlation_cache(regime)

        # ── ENHANCEMENT 4: REFRESH ML MODELS ──────────────────────────────
        # Train ML edge models on the slow timer before scoring proposals
        self.refresh_ml_models()

        # Separate swing and intraday verdicts for cross-book optimization
        swing_verdicts = []
        intraday_verdicts = []

        for fw in ("SWING", "INTRADAY"):
            book = [p for p in proposals if p.framework == fw]
            if not book:
                continue
            agent = agent_for(fw)
            bucket = agent.bucket(shared_bucket, swing_bucket)
            fw_slots = (slots_by_framework or {}).get(fw, slots_left)
            fw_max   = (max_slots_by_framework or {}).get(fw)
            fw_minutes_left = agent.minutes_left(minutes_left, swing_minutes_left)
            # getattr, not self._hurdle_populations directly — same reason
            # allocator_permits() reads self._verdicts that way.
            # Allocator.__new__(Allocator) (test_engine_fairness_and_bands.py,
            # test_allocator_direction.py) builds an instance without ever
            # running __init__, so this attribute may not exist at all; a
            # miss must degrade to hurdle()'s live fetch, not crash.
            cached = (getattr(self, "_hurdle_populations", None) or {}).get((fw, bucket))
            bar, inputs = H.hurdle(bucket, fw_slots, fw_minutes_left, fw, self.sb,
                                   max_slots=fw_max, cached_population=cached)
            days, n_days = self._hold_days.get(fw, (1.0, 0))

            scored = []
            for p in book:
                pri = self._prior_for(p)
                # direction=p.direction: without it every SHORT proposal was
                # scored as LONG. scoring.score()'s own coherence check then
                # read a short's stop (above entry) as "incoherent", returned
                # edge=None, and policies.intraday_stopping declines a None
                # edge as "not scoreable" — every short refused before its
                # prior or its cost was ever weighed, silently, because the
                # DEFAULT direction absorbed the missing argument instead of
                # raising.
                # SWING ONLY — per-engine-family hold_days instead of the
                # book-pooled figure, so a family whose setups genuinely take
                # longer to resolve is not divided by the same divisor as one
                # that resolves quickly. See allocation/swing_hold_days.py for
                # the full reasoning, and _hold_days_for_proposal() above for
                # the proof that INTRADAY's line is never touched.
                p_days, p_n = _hold_days_for_proposal(
                    fw, p.source, days, n_days, self._swing_hold_days_by_family)
                # engine_family=p.source, market_state=regime — both optional,
                # both pass straight through to regime_fit_multiplier(),
                # which is 1.0 (no-op) unless intraday_regime_fit_weight is
                # deliberately raised above 0. `regime` here is whatever this
                # evaluate() call was given, which for the live intraday path
                # is mc.state (RISK_ON/NEUTRAL/CAUTION/RISK_OFF) — see
                # engine.py::_allocate_shadow. p.source is the engine FAMILY
                # for intraday proposals (from_intraday()) and the swing
                # family for swing ones; ENGINE_ARCHETYPE only recognises the
                # former, so a swing proposal here always reads "unclassified
                # — no opinion" and this is a genuine no-op for that book.
                sc = S.score(p.entry, p.stop, p.target, p.quantity, p.product,
                             pri, p_days, direction=p.direction,
                             engine_family=p.source, market_state=regime)
                
                # ── ENHANCEMENT 2: CROSS-ENGINE CORRELATION PENALTY ─────────
                # Apply correlation penalty to edge before policy
                if cfg_bool("alloc_correlation_penalty_enabled", True) and sc.get("edge") is not None:
                    engine = str((p.meta or {}).get("sub_engine") or p.source or "").upper()
                    penalty = _engine_correlation_penalty(engine, [], self._corr_cache)
                    if penalty < 1.0:
                        sc["edge"] = sc["edge"] * penalty
                        sc["correlation_penalty"] = penalty
                        logger.debug(f"  allocator: correlation penalty for {engine}: {penalty:.2f}")
                
                # ── ENHANCEMENT 4: ML EDGE PREDICTION ─────────────────────
                # Blend ML-predicted edge with empirical prior edge.
                # blended = empirical * (1 - weight) + ml * weight
                # Weight = ML confidence [0,1]. If ML unusable, empirical unchanged.
                if sc.get("edge") is not None:
                    engine_key = str((p.meta or {}).get("sub_engine") or p.source or "").upper()
                    # Extract point-in-time features from proposal meta
                    ml_features = {
                        "rsi_daily": (p.meta or {}).get("rsi_daily"),
                        "rsi_weekly": (p.meta or {}).get("rsi_weekly"),
                        "adx": (p.meta or {}).get("adx"),
                        "vol_ratio": (p.meta or {}).get("vol_ratio"),
                        "delivery_pct": (p.meta or {}).get("delivery_pct"),
                        "atr_pct": (p.meta or {}).get("atr_pct"),
                        "ret_6m": (p.meta or {}).get("ret_6m"),
                        "dist_sma50": (p.meta or {}).get("dist_sma50"),
                        "rs_vs_nifty": (p.meta or {}).get("rs_vs_nifty"),
                        "consol_range": (p.meta or {}).get("consol_range"),
                        "breakout_setup": (p.meta or {}).get("breakout_setup"),
                        "score_adjusted": (p.meta or {}).get("score_adjusted") or (p.meta or {}).get("score"),
                        "days_in_list": (p.meta or {}).get("days_in_list"),
                        "validity_score": (p.meta or {}).get("validity_score"),
                        "expected_r_msl": (p.meta or {}).get("expected_r_msl"),
                        "trend_maturity": (p.meta or {}).get("trend_maturity"),
                        "velocity_state": (p.meta or {}).get("velocity_state"),
                        "eap_action": (p.meta or {}).get("eap_action"),
                        "regime": regime,
                        "sector_rank": (p.meta or {}).get("sector_rank"),
                        "india_vix": (p.meta or {}).get("india_vix"),
                        "nifty_5d_chg_pct": (p.meta or {}).get("nifty_5d_chg_pct"),
                        "above_200dma_pct": (p.meta or {}).get("above_200dma_pct"),
                        "fii_net_20d": (p.meta or {}).get("fii_net_20d"),
                    }
                    # ── Record ML features for training loop ──────────────────
                    try:
                        record_proposal_features(
                            symbol=p.symbol,
                            framework=p.framework,
                            engine=engine_key,
                            trade_date=today_ist().isoformat(),
                            features=ml_features,
                            context={
                                "regime": regime,
                                "slots_left": slots_left,
                                "fw_slots": fw_slots,
                                "direction": p.direction,
                            },
                        )
                    except Exception as e:
                        logger.debug(f"  allocator: failed to record ML features for {p.symbol}: {e}")
                    ml_edge, ml_weight = self._ml_edge_for(engine_key, ml_features)
                    if ml_weight > 0 and sc["edge"] is not None:
                        empirical_edge = sc["edge"]
                        blended = empirical_edge * (1 - ml_weight) + ml_edge * ml_weight
                        sc["edge"] = round(blended, 5)
                        sc["ml_edge"] = ml_edge
                        sc["ml_weight"] = ml_weight
                        sc["ml_usable"] = True
                        logger.debug(
                            f"  allocator: ML edge for {engine_key}: "
                            f"empirical={empirical_edge:+.4f} ML={ml_edge:+.4f} "
                            f"weight={ml_weight:.2f} blended={blended:+.4f}"
                        )
                    else:
                        sc["ml_usable"] = False
                
                # ── NEWS SENTIMENT CONVICTION MULTIPLIER ───────────────────────
                # Apply news sentiment as edge multiplier before policy.
                # Reads the slow-timer snapshot, and Proposal is a dataclass:
                # symbol is an attribute, sector lives in meta. The previous
                # version read an undefined `intelligence` and called p.get(),
                # so it raised before it could ever apply a multiplier.
                if sc.get("edge") is not None:
                    news = intel.get("meta", {}).get("news_sentiment", {})
                    if news and cfg_bool("news_sentiment_conviction_enabled", True):
                        sector = (p.meta or {}).get("sector")
                        symbol = p.symbol
                        sector_score = news.get("sector", {}).get(sector, {}).get("score", 0) if sector else 0
                        symbol_score = news.get("symbol", {}).get(symbol, {}).get("score", 0) if symbol else 0
                        # Combine sector + symbol, cap at ±1.0
                        combined_score = max(sector_score, symbol_score)
                        combined_score = max(-1.0, min(1.0, combined_score))
                        # Map [-1,1] to [0.8, 1.2] multiplier
                        sentiment_mult = 1.0 + 0.2 * combined_score
                        sc["edge"] = sc["edge"] * sentiment_mult
                        sc["news_sentiment_mult"] = round(sentiment_mult, 3)
                        logger.debug(f"  allocator: news sentiment for {symbol} ({sector}): mult={sentiment_mult:.3f}")

                # ── ENTRY AGENT p_trigger THRESHOLD ────────────────────────────
                # Apply bandit-recommended p_trigger as minimum conviction floor.
                # Only when the proposal actually carries a conviction in meta:
                # Proposal has no conviction field, and treating "absent" as 0
                # would reject every proposal the moment a bandit threshold was
                # written. Absent means "cannot judge", not "no conviction".
                if sc.get("edge") is not None:
                    bandit = intel.get("engines", {}).get(p.source, {}).get("entry_bandit", {})
                    if bandit and cfg_bool("entry_bandit_p_trigger_enabled", True):
                        p_trigger = bandit.get("p_trigger_threshold")
                        conviction = (p.meta or {}).get("conviction")
                        if p_trigger and conviction is not None and conviction < p_trigger:
                            # Below bandit threshold — decline
                            sc["edge"] = None
                            sc["entry_bandit_rejected"] = True
                            sc["p_trigger_required"] = p_trigger
                            logger.debug(f"  allocator: entry bandit rejected {p.symbol} (conviction {conviction:.2f} < {p_trigger:.2f})")

                scored.append({"proposal": p, "symbol": p.symbol, **sc,
                               "hold_days_n": p_n})

            verdicts = agent.policy(
                scored, bar, fw_slots, field,
                inputs.get("bar_before_floor"),
                getattr(self, "_priority_criteria", None))
            label_bar = inputs.get("label_bar")
            for v in verdicts:
                v["hurdle"] = (None if bar in (float("inf"), float("-inf"))
                               else round(bar, 5))
                v["hurdle_inputs"] = inputs
                v["regime_bucket"] = bucket
                # ── THE PICK LABEL — 19-Aug-2026 ────────────────────────────
                #
                # Additive to the verdict already decided above; changes
                # nothing about TAKE vs DECLINE. `label_bar` is a STRICTER,
                # time-aware quantile of the same arrival population `bar`
                # itself is drawn from — see allocation/hurdle.py's own header
                # comment on why this exists as a label rather than a second
                # gate. Only meaningful for something actually TAKEN; a
                # DECLINE has no pick to label. `label_bar is None` covers both
                # "the switch is off" and "no edges population existed to
                # build one from" — in either case this stays silent rather
                # than guessing.
                if fw == "INTRADAY" and v.get("verdict") == P.TAKE and label_bar is not None:
                    edge = v.get("edge")
                    v["pick_label"] = ("TOP_PICK" if edge is not None and edge >= label_bar
                                       else "EXPLORATION")
            
            # Separate verdicts for cross-book optimization
            if fw == "SWING":
                swing_verdicts = verdicts
            else:
                intraday_verdicts = verdicts

        # ── ENHANCEMENT 5: CROSS-BOOK OPTIMIZATION ──────────────────────────
        # PortfolioTruth carries the real sleeves (a PAPER intraday book is 0)
        # and the Arbiter owns the joint checks. _basket_recheck stays a method
        # on this class so existing callers and tests keep binding to it.
        truth = PortfolioTruth.read(open_positions)
        out = Arbiter().settle(
            swing_verdicts, intraday_verdicts, truth=truth,
            field=field, regime=regime, swing_regime=swing_regime,
            basket_check=self._basket_recheck,
        )
        self._age_deferrals(out)
        for v in out:
            self._write_or_collapse(v)
        return out

    # ── basket recheck ─────────────────────────────────────────────────────
    def _basket_recheck(self, verdicts: list[dict], open_positions: list[dict]) -> list[dict]:
        """
        Do the selections, TAKEN TOGETHER, breach a constraint?

        The existing checker compares ONE proposal against held positions.
        Nothing has ever compared two simultaneous selections against each
        other — so two names in the same sector could each pass a sector cap
        individually and breach it jointly, and the breach would appear one
        cycle later as a position that should not exist.

        Drops the weakest until the basket holds. Weakest by edge, not by
        arrival order: which two of three were chosen is a decision, and
        letting it fall out of dict ordering would make it unreconstructable.
        """
        if not cfg_bool("alloc_basket_recheck", True):
            return verdicts
        taken = [v for v in verdicts if v["verdict"] == TAKE]
        if len(taken) < 2:
            return verdicts

        cap = cfg_float("portfolio_sector_cap_pct", 35.0)
        cap_value = _deployable_capital() * cap / 100.0

        by_sector: dict[str, float] = {}
        for pos in open_positions:
            sec = str(pos.get("sector") or "").lower()
            by_sector[sec] = by_sector.get(sec, 0.0) + float(pos.get("invested_value") or 0)

        taken.sort(key=lambda v: -(v.get("edge") or 0))
        kept = set()
        for v in taken:
            p: Proposal = v["proposal"]
            sec = str(p.meta.get("sector") or "").lower()
            after = by_sector.get(sec, 0.0) + p.value
            if sec and after > cap_value:
                v["verdict"] = DECLINE
                v["reason"] = (f"basket recheck: taking this together with the "
                               f"{len(kept)} already selected would put sector "
                               f"'{sec}' at Rs {after:,.0f} against a Rs {cap_value:,.0f} "
                               f"cap. Individually it passed; together it does not")
                continue
            by_sector[sec] = after
            kept.add(p.key())
        return verdicts

    # ── DEFER lifecycle ────────────────────────────────────────────────────
    def _age_deferrals(self, verdicts: list[dict]) -> None:
        """
        DEFER has a defined lifecycle, not an implicit one.

        Re-arms on a cadence, is invalidated by a bounded drift from the price
        it was deferred at, and expires at a stated time. Without all three a
        deferral is a leak: the proposal is neither taken nor refused, it simply
        stops being anybody's problem, and it never resolves into evidence.
        """
        drift_pct = cfg_float("alloc_defer_max_drift_pct", 0.75)
        now = datetime.now(IST)
        for v in verdicts:
            if v["verdict"] != DEFER:
                continue
            p: Proposal = v["proposal"]
            prev = self._deferred.get(p.key())
            if prev:
                moved = abs(p.entry - prev["entry"]) / prev["entry"] * 100.0
                if moved > drift_pct:
                    v["verdict"] = DECLINE
                    v["reason"] = (f"deferred at {prev['entry']:.2f}, now {p.entry:.2f} "
                                   f"({moved:.2f}% away) — this is no longer the "
                                   f"proposal that was deferred")
                    self._deferred.pop(p.key(), None)
                    continue
            self._deferred[p.key()] = {"entry": p.entry, "at": now}

    # ── write-time collapse — migration 129, 08-Sep-2026 ────────────────────
    @staticmethod
    def is_material_change(state: dict | None, *, verdict, regime_bucket, edge,
                            now, edge_threshold: float, heartbeat_s: float) -> bool:
        """
        The one predicate deciding "new anchor row" vs. "fold into the
        existing one's repeat_count" — shared verbatim between the live 15s
        path (_write_or_collapse, below) and tools/compact_allocation_
        decisions.py's retroactive backfill (10-Sep-2026), so the two can
        never silently drift into judging the same history two different
        ways. `state` is the anchor's own tracked {verdict, regime_bucket,
        edge, first_decided_at} (or None for "no anchor yet").
        """
        return (
            state is None
            or verdict != state["verdict"]
            or regime_bucket != state["regime_bucket"]
            or (edge is None) != (state["edge"] is None)
            or (edge is not None and state["edge"] is not None
                and abs(edge - state["edge"]) >= edge_threshold)
            or (now - state["first_decided_at"]).total_seconds() >= heartbeat_s
        )

    def _write_or_collapse(self, v: dict) -> None:
        """
        Route a verdict to self._buffer either as a brand-new row or as a
        repeat_count bump on the last row written for this exact candidate —
        SWING only, and only when alloc_write_collapse_swing_enabled is on.
        Every other case (INTRADAY, or the switch off) appends via _record()
        exactly as before this migration — byte-identical behaviour, not an
        approximation of it, because repeat_count defaults to 1 and hurdle()
        expanding one row by repeat_count=1 is a no-op.

        The predicate — verdict change, regime_bucket change, |edge move| >=
        threshold, or heartbeat elapsed since the row was FIRST written — is
        the one measured live against 208,247 real SWING rows before this
        shipped (see migration 129's own comment): 97.7% fewer physical
        rows, 0.00000 hurdle-bar delta, exact verdict-count reconciliation.
        Deliberately does NOT treat DECLINE and DEFER as equivalent (that
        variant reached a similar reduction but blurred ~0.4% of rows
        between the two verdicts) and does NOT exempt TAKE from collapsing —
        the transition INTO TAKE is itself a verdict change and is always
        kept as the permanent entry record; only a TAKE that stays open
        across cycles with nothing else moving gets folded into repeat_count,
        which is exactly the NETWEB pattern this migration was built to fix.
        """
        p: Proposal = v["proposal"]
        if p.framework != "SWING" or not cfg_bool("alloc_write_collapse_swing_enabled", False):
            self._buffer.append(self._record(v))
            return

        now = datetime.now(IST)
        self._prune_collapse_state(now)
        key = (p.symbol, p.framework, p.product, now.date().isoformat())
        row = self._record(v)
        if self._collapse_or_anchor(
                key, verdict=v.get("verdict"), regime_bucket=v.get("regime_bucket"),
                edge=v.get("edge"), row=row, now=now,
                edge_threshold=cfg_float("alloc_write_collapse_edge_threshold", 0.03),
                heartbeat_s=cfg_int("alloc_write_collapse_heartbeat_s", 1800)):
            self._buffer.append(row)

    def _prune_collapse_state(self, now: datetime) -> None:
        """
        Day-scoped state must not outlive its day.

        Keys embed the date, so a stale entry can never match again, but it also
        never leaves: a daemon kept alive across a rollover would grow this dict
        forever. Prune once per day, not per call.
        """
        today_key = now.date().isoformat()
        if getattr(self, "_collapse_day", None) == today_key:
            return
        self._collapse_state = {k: s for k, s in self._collapse_state.items()
                                if k[3] == today_key}
        self._pending_updates = {
            rid: upd for rid, upd in self._pending_updates.items()
            if any(s.get("row_id") == rid for s in self._collapse_state.values())
        }
        self._collapse_day = today_key

    def _collapse_or_anchor(self, key: tuple, *, verdict, regime_bucket, edge,
                            row: dict, now: datetime,
                            edge_threshold: float, heartbeat_s: float) -> bool:
        """
        Shared bookkeeping for real verdicts and BAR snapshots.

        Returns True when `row` is a NEW anchor and the caller must append it.
        Returns False when this observation is folded into the anchor's
        repeat_count, in which case the DB write is routed to wherever the
        anchor physically lives: the buffered dict itself, or a queued UPDATE
        by id for one already flushed.
        """
        state = self._collapse_state.get(key)
        if self.is_material_change(state, verdict=verdict,
                                   regime_bucket=regime_bucket, edge=edge,
                                   now=now, edge_threshold=edge_threshold,
                                   heartbeat_s=heartbeat_s):
            self._collapse_state[key] = {
                "verdict": verdict, "regime_bucket": regime_bucket, "edge": edge,
                "first_decided_at": now, "row_ref": row, "row_id": None,
            }
            return True

        state["edge"] = edge
        state["repeat_count"] = state.get("repeat_count", 1) + 1
        if state["row_ref"] is not None:
            # Still sitting in self._buffer, unflushed — mutate the same dict
            # object flush() will insert; no separate write needed.
            state["row_ref"]["repeat_count"] = state["repeat_count"]
            state["row_ref"]["edge"] = edge
            state["row_ref"]["decided_at"] = now.isoformat()
        else:
            # Already flushed in an earlier cycle — queue an UPDATE by id,
            # applied on the next flush() tick, never inside this 15s cycle.
            self._pending_updates[state["row_id"]] = {
                "repeat_count": state["repeat_count"],
                "edge": edge,
                "decided_at": now.isoformat(),
            }
        return False

    # ── recording ──────────────────────────────────────────────────────────
    def _record(self, v: dict) -> dict:
        p: Proposal = v["proposal"]
        # STORAGE — 27-Aug-2026. hurdle_inputs/meta are debugging payload for
        # ONE specific row, never read back by any code path: hurdle.py's own
        # population query selects symbol/edge/framework/regime_bucket/
        # trade_date only, outcomes.py's select/update never name either
        # column, and allocator_report.py's select("*") never references them
        # despite fetching everything. Confirmed by grepping every read of
        # this table before this change, not assumed. Measured 27-Aug-2026:
        # the two columns average ~761 of a ~1000-1100 byte row (70-75%), and
        # DECLINE/DEFER are ~95%+ of rows written (candidates that hover near
        # their zone for hours get re-logged every cycle without converting).
        # A TAKE keeps both columns in full — it is a real (paper or live)
        # trade's permanent record, not disposable. Neither the row itself,
        # nor `edge`, nor `regime_bucket`, nor anything hurdle() or outcomes.py
        # reads changes here — see docs/FINDINGS.md, 27-Aug-2026, for the full
        # investigation this followed.
        slim = v["verdict"] != TAKE
        decided_at = datetime.now(IST).isoformat()
        return {
            "decided_at": decided_at,
            # STORAGE — 08-Sep-2026, migration 129. repeat_count=1 and
            # first_decided_at=decided_at on every row is what makes the
            # write-collapse feature a no-op when it's off (or for
            # INTRADAY, which never collapses): hurdle.py expands a row by
            # repeat_count before taking a percentile, and 1 copy of 1 edge
            # value is exactly what it reads today.
            "repeat_count": 1, "first_decided_at": decided_at,
            "symbol": p.symbol, "framework": p.framework, "product": p.product,
            "direction": p.direction,
            "source": p.source, "verdict": v["verdict"], "reason": v.get("reason"),
            # `source` is the FAMILY (proposal.from_intraday sets it that
            # way), so GAP/PDL/ORB and PBK/VWR are indistinguishable in every
            # report built from this table — confirmed 20-Aug-2026 while
            # trying to compare GAP's own day against ORB's and finding no
            # way to. `sub_engine` is the same field the prior ladder and
            # this session's arbitration already key on
            # (allocator._prior_for), so this is read visibility, not new
            # plumbing: intraday_setups.meta.sub_engine, `p.meta` (from
            # from_intraday), copied through here.
            "sub_engine": (p.meta or {}).get("sub_engine"),
            "entry": p.entry, "stop": p.stop, "target": p.target,
            "quantity": p.quantity,
            "edge": v.get("edge"), "e_r": v.get("e_r"), "cost_r": v.get("cost_r"),
            "r_target": v.get("r_target"), "friction": v.get("friction"),
            "hold_days": v.get("hold_days"), "prior_n": v.get("prior_n"),
            "prior_below_floor": v.get("prior_floor"),
            "hurdle": v.get("hurdle"),
            # NATIVE DICT, NOT A JSON STRING — same fix as intraday/engine.py
            # ::_record_setup's meta field, 20-Aug-2026, and found the same
            # way: jsonb_typeof(hurdle_inputs)='string' on every row this
            # session ever wrote, confirmed live. hurdle_inputs is a jsonb
            # column; the client already serializes a dict into it natively.
            # json.dumps() first meant every row stored a JSON STRING inside
            # the jsonb column — hurdle_inputs->>'floor_only_rank' (this
            # session's own diagnostic queries) returned NULL on every row,
            # not because the rank was absent. round-tripped through loads
            # (default=str still sanitises non-JSON-native values) to land
            # on a plain dict instead of a second layer of string.
            "hurdle_inputs": (None if slim else
                              json.loads(json.dumps(v.get("hurdle_inputs") or {}, default=str))),
            # The bucket the bar was drawn for, as a COLUMN rather than only
            # inside hurdle_inputs. _empirical_base segments the arrival
            # distribution on it, and a segmentation that has to parse JSON to
            # filter is one nobody will keep working.
            "regime_bucket": v.get("regime_bucket"),
            "native_rank": p.native_rank,
            "shadow": not cfg_bool(f"alloc_live_{p.framework.lower()}", False),
            "meta": None if slim else json.dumps(p.meta, default=str),
        }

    def flush(self) -> int:
        """
        Write the buffer. CALLED ON THE SLOW TIMER, NEVER IN THE CYCLE.

        A synchronous write inside the decision loop puts a network round trip
        in front of exit evaluation on live positions. The catch-and-continue
        wrapper protects against a write FAILING by RE-QUEUING rather than
        losing it; it does nothing about a write being SLOW, and slow is the
        failure that costs money here.

        STORAGE — 08-Sep-2026, migration 129. Two independent write groups,
        both still only on this slow timer, never the 15s cycle:
          - new physical rows (self._buffer), as before this migration.
          - repeat_count/edge/decided_at SYNCS for a collapsed candidate
            whose anchor row already flushed in an earlier cycle
            (self._pending_updates) — a candidate hovering unchanged for
            longer than one flush interval needs its repeat_count kept
            current in the DB, not just in this process's memory.
        """
        n = 0
        if self._buffer:
            rows, self._buffer = self._buffer, []
            # id(dict) -> collapse_state entry, for every anchor still
            # unflushed going into this call — lets the insert's own
            # returned rows (same order as sent) tell us each anchor's new
            # DB id, so a LATER cycle's collapse can route to an UPDATE
            # instead of assuming the row is still sitting in the buffer.
            pending_anchor = {id(s["row_ref"]): s for s in self._collapse_state.values()
                               if s.get("row_ref") is not None}
            try:
                resp = self.sb.table("allocation_decisions").insert(rows).execute()
                inserted = resp.data or []
                for row, back in zip(rows, inserted):
                    st = pending_anchor.get(id(row))
                    if st is not None and back.get("id") is not None:
                        st["row_id"] = back["id"]
                        st["row_ref"] = None
                n = len(rows)
            except Exception as e:
                # RE-QUEUE, DO NOT DISCARD — 08-Sep-2026. This used to pop
                # `rows` out of self._buffer and never put them back: a single
                # transient PostgREST/network failure silently erased up to
                # 300 seconds of decisions across BOTH frameworks — including
                # a TAKE that had already, correctly, gated a real entry via
                # self._verdicts (a separate in-memory dict select() builds
                # from this same per-cycle loop). Confirmed live: every
                # INTRADAY position closed 2026-09-01..07 carries a genuine
                # DECLINE in allocation_decisions for its own (symbol, date,
                # direction) and zero TAKE rows — this is the mechanism.
                #
                # `rows + self._buffer` re-queues the SAME dict objects, not
                # copies — load-bearing, not stylistic. self._collapse_state's
                # row_ref for an unflushed SWING anchor IS one of these exact
                # objects, mutated in place by _write_or_collapse() when the
                # same candidate recurs; a copy would silently orphan the
                # anchor. `pending_anchor` above is rebuilt fresh from
                # self._collapse_state on every call, so repeated consecutive
                # failures never go stale. See docs/FINDINGS.md, 08-Sep-2026
                # ("Intraday trader review") and tests.test_allocator_flush_
                # requeue for the full trace and the regression coverage.
                logger.error(f"  allocator: flush of {len(rows)} verdict(s) FAILED — "
                             f"re-queued for the next attempt: {e}")
                self._buffer = rows + self._buffer

        if self._pending_updates:
            # Iterate a SNAPSHOT, delete from the LIVE dict only on success —
            # not a pop-everything-then-retry-failures shape, because this is
            # per-row (unlike the bulk insert above): row 1's sync can succeed
            # while row 2's fails in the same pass, and a succeeded sibling
            # must never be re-sent. Single-threaded execution (this whole
            # daemon runs on one thread — see event_core.py's own docstring)
            # means nothing else can touch self._pending_updates mid-loop.
            updates = dict(self._pending_updates)
            for row_id, fields in updates.items():
                try:
                    self.sb.table("allocation_decisions").update(fields).eq("id", row_id).execute()
                    del self._pending_updates[row_id]
                except Exception as e:
                    logger.error(f"  allocator: repeat_count sync for row {row_id} FAILED — "
                                 f"will retry next flush: {e}")

        return n

    def record_bar(self, framework: str, bucket: str, slots_left: int,
                   minutes_left: int, max_slots: int | None = None) -> float | None:
        """
        Compute and record the hurdle (bar) for a framework without any proposals.
        
        This ensures the dashboard always has a current bar value even when no
        candidates exist for a framework in a given cycle. The row is written
        with verdict="BAR" so it's distinguishable from real decisions.
        """
        try:
            cached = (getattr(self, "_hurdle_populations", None) or {}).get((framework, bucket))
            bar, inputs = H.hurdle(bucket, slots_left, minutes_left, framework, self.sb,
                                   max_slots=max_slots, cached_population=cached)
            if bar in (float("inf"), float("-inf")):
                return None
            bar = round(bar, 5)
            now = datetime.now(IST)
            row = {
                "decided_at": now.isoformat(),
                "repeat_count": 1,
                "first_decided_at": now.isoformat(),
                "symbol": f"BAR_{framework}",
                "framework": framework,
                "product": "BAR",
                "direction": "LONG",
                "source": "BAR",
                "verdict": "BAR",
                "reason": "hurdle snapshot",
                "sub_engine": None,
                "entry": 0.0,
                "stop": 0.0,
                "target": 0.0,
                "quantity": 0,
                "edge": None,
                "e_r": None,
                "cost_r": None,
                "r_target": None,
                "friction": None,
                "hold_days": None,
                "prior_n": None,
                "prior_below_floor": None,
                "hurdle": bar,
                "hurdle_inputs": inputs,
                "regime_bucket": bucket,
                "native_rank": 0.0,
                "shadow": True,
                "meta": None,
            }
            # BAR rows are snapshots, not decisions: entry/stop/target are all
            # 0, so nothing can ever resolve them and every row ever written
            # was permanent. They were appended in full on every 15s cycle for
            # both books. Same anchor/repeat_count bookkeeping as a real
            # verdict, applied unconditionally -- the row carries no decision
            # content, so only the latest value is worth keeping.
            self._prune_collapse_state(now)
            key = (row["symbol"], row["framework"], row["product"],
                   now.date().isoformat())
            if self._collapse_or_anchor(
                    key, verdict=row["verdict"],
                    regime_bucket=row["regime_bucket"], edge=None, row=row,
                    now=now, edge_threshold=0.0,
                    heartbeat_s=cfg_int("alloc_write_collapse_heartbeat_s", 1800)):
                self._buffer.append(row)
            return bar
        except Exception as e:
            logger.debug(f"  allocator: record_bar failed for {framework}: {e}")
            return None
