"""
Every logic check this project has, offline, in one run.

    python -m tools.verify           all of it
    python -m tools.verify --module direction_spine
    python -m tools.verify --quiet   one line per module, failures in full

HOW THIS DIFFERS FROM tools/health.py
--------------------------------------
`health` asks the RUNNING SYSTEM questions — is the broker reachable, does the
schema have this column, is a daemon holding the lease, is the database near
its ceiling. It needs credentials and it tells you whether today is safe.

`verify` asks the LOGIC questions — does a short mirror a long, does the
allocator score both directions, is the long path unchanged. It needs nothing
but the source tree, runs in about a second, and tells you whether a CHANGE is
safe. Run it after editing; run `health` before trading.

WHY IT EXISTS
-------------
Every check in `tests/` was previously written into a scratch directory, run
once, and thrown away when the session ended. The next session that touched the
same code rewrote it — and in between there was no regression net at all. Two
defects shipped straight through that gap, both of the same shape: a function
whose signature defaults `direction` to LONG, called without it.

The suite is deliberately dependency-free — no pytest, no fixtures framework,
no database — because a check that needs setting up is a check that gets
skipped, and this project has already paid for that lesson in `health`'s own
docstring.

EXIT CODE
---------
0 clean, 1 something failed. Suitable for a pre-commit hook or CI.
"""

from __future__ import annotations

import argparse
import importlib
import sys
import traceback
from dataclasses import dataclass
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from loguru import logger

#: Ordered by what it costs to be wrong about, not alphabetically. The long
#: path guards the book that holds real money and the only track record this
#: system owns — if it fails, nothing below it matters.
MODULES = [
    ("orb retest + measured-move target", "tests.test_orb_retest_and_target"),
    ("engine fairness + confidence bands", "tests.test_engine_fairness_and_bands"),
    ("gabriel gap",        "tests.test_gabriel_gap"),
    ("ai json parsing",     "tests.test_ai_json_parsing"),
    ("ai truncation raises instead of returning half an answer",
     "tests.test_ai_truncation"),
    ("supabase transient retry", "tests.test_db_retry"),
    ("expiry context write (generated timestamp)", "tests.test_expiry_context_write"),
    ("swing alert reflects allocator verdict", "tests.test_swing_alert_allocator_verdict"),
    ("notifier push flag (silent-but-recorded alerts)", "tests.test_notifier_push_flag"),
    ("alert delivery gaps (rejections + heartbeat silence)", "tests.test_alert_delivery_gaps"),
    ("swing illiquid-name alert (below the SWING liquidity floor)", "tests.test_swing_illiquid_alert"),
    ("setup alert reflects the actual open result", "tests.test_setup_alert_reflects_open_result"),
    ("telegram approval routes through order_manager", "tests.test_telegram_fill_slot_accounting"),
    ("candidate monitor lease-gated fallback", "tests.test_candidate_monitor_lease_fallback"),
    ("position alert lease-gated + material-change dedup", "tests.test_position_alert_dedup"),
    ("swing zone-aware entry slip", "tests.test_swing_zone_aware_slip"),
    ("swing resting entry ladder", "tests.test_swing_pending_entry_ladder"),
    ("swing same-day setup discovery", "tests.test_swing_same_day_discovery"),
    ("apply swing engine lifecycle", "tests.test_apply_swing_lifecycle"),
    ("book value snapshot", "tests.test_snapshot_book_value"),
    ("static analysis",     "tests.test_static_analysis"),
    ("replay harness",      "tests.test_replay_harness"),
    ("long path unchanged", "tests.test_long_path_unchanged"),
    ("direction spine",     "tests.test_direction_spine"),
    ("regime vocabulary",   "tests.test_regime_vocabulary"),
    ("regime hysteresis: no stuck NEUTRAL or RISK OFF", "tests.test_regime_hysteresis"),
    ("regime index inputs from real history, never carried forward", "tests.test_regime_index_inputs"),
    ("swing market exposure (correction size and pace)", "tests.test_market_exposure"),
    ("AI position actions scoped to the swing row", "tests.test_ai_position_actions_scope"),
    ("session calendar survives a failed evening pipeline", "tests.test_session_calendar"),
    ("health freshness catches one missed evening", "tests.test_health_freshness"),
    ("swing_data_since cutoff reaches the learning readers", "tests.test_swing_data_since"),
    ("thin swing family keeps its measured history", "tests.test_swing_prior_thin_family"),
    ("excluded history stays visible as a reference", "tests.test_reference_window"),
    ("exit action whitelists (one definition, four readers)", "tests.test_exit_action_whitelists"),
    ("swing chase allowance (an explicit 0 must mean 0)", "tests.test_chase_allowance"),
    ("setup quality scoring (measurement only, never a gate)", "tests.test_setup_quality"),
    ("swing paper research mode (verdicts recorded, not enforced)", "tests.test_swing_paper_research_mode"),
    ("chartink sheet mirror cannot abort the pipeline", "tests.test_chartink_sheet_mirror"),
    ("allocator direction", "tests.test_allocator_direction"),
    ("allocator priors",    "tests.test_allocator_priors"),
    ("swing engine attribution", "tests.test_swing_engine_attribution"),
    ("swing paper entry signal attribution", "tests.test_swing_paper_signal_attribution"),
    ("hurdle percentile",   "tests.test_hurdle_percentile"),
    ("apply live quotes",   "tests.test_apply_live_quotes"),
    ("track excursion pnl", "tests.test_track_excursion"),
    ("intraday heartbeat",  "tests.test_intraday_heartbeat"),
    ("short engine",        "tests.test_short_engine"),
    ("book isolation",      "tests.test_book_isolation"),
    ("swing reservation",   "tests.test_swing_reservation"),
    ("capital split",       "tests.test_capital_split"),
    ("paper capacity",      "tests.test_paper_capacity"),
    ("swing rank collision", "tests.test_swing_rank_collision"),
    ("hurdle dedup",         "tests.test_hurdle_dedup"),
    ("hurdle since floor",   "tests.test_hurdle_since"),
    ("allocation_decisions JSONB slimming", "tests.test_alloc_decisions_jsonb_slim"),
    ("allocation_decisions archive-then-delete", "tests.test_archive_allocation_decisions"),
    ("allocation_decisions write-time collapse", "tests.test_alloc_write_collapse"),
    ("allocator flush re-queues on insert/update failure", "tests.test_allocator_flush_requeue"),
    ("hurdle repeat_count expansion", "tests.test_hurdle_repeat_count"),
    ("allocation_decisions retroactive backfill compaction", "tests.test_compact_allocation_decisions"),
    ("quote_parity write-time collapse", "tests.test_quote_parity_collapse"),
    ("feature edge study",   "tests.test_feature_edge_study"),
    ("intraday volume decay", "tests.test_intraday_volume_decay"),
    ("sub_engine on positions", "tests.test_sub_engine_on_positions"),
    ("scanner live requalify", "tests.test_scanner_live_requalify"),
    ("nifty_total_market refresh payload", "tests.test_ingest_nifty_total_market"),
    ("kite mainboard symbol filter", "tests.test_kite_client"),
    ("NSE IPO archive refresh payload", "tests.test_ingest_ipo_listings"),
    ("liquidity-capped position sizing", "tests.test_overlays_liquidity"),
    ("paper broker liquidity-scaled slippage", "tests.test_paper_broker_slippage"),
    ("paper broker partial exit (scale-out)", "tests.test_paper_close_partial"),
    ("flat position lifecycle (zero-qty rows must not stay open)",
     "tests.test_flat_position_lifecycle"),
    ("intraday candidates read is TTL-cached", "tests.test_candidates_cache"),
    ("macro domestic NULL columns", "tests.test_macro_domestic_defaults"),
    ("weekly_review show_open", "tests.test_weekly_review_show_open"),
    ("SDN breakdown retest", "tests.test_sdn_breakdown_retest"),
    ("ai tier weight review", "tests.test_ai_tier_weight_review"),
    ("swing hold days",      "tests.test_swing_hold_days"),
    ("swing family maturity review", "tests.test_swing_family_maturity_review"),
    ("quote parity verdicts",  "tests.test_quote_parity"),
    ("allocator edge floor",   "tests.test_edge_floor"),
    ("gated intraday priors",  "tests.test_gated_priors"),
    ("setup dedup rehydration", "tests.test_setup_rehydration"),
    ("break confirmation",      "tests.test_break_confirmation"),
    ("close invalidation",      "tests.test_close_invalidation"),
    ("ai prompt size",          "tests.test_ai_prompt_size"),
    ("replay candidate dedup", "tests.test_replay_dedup"),
    ("floor exploration",      "tests.test_floor_exploration"),
    ("exit audit sanity",      "tests.test_exit_audit_sanity"),
    ("intraday giveback calibrated", "tests.test_intraday_giveback"),
    ("exit ladder replay",     "tests.test_exit_ladder_replay"),
    ("taken reconciliation",   "tests.test_taken_reconciliation"),
    ("paper entry verdicts",   "tests.test_paper_entry_verdicts"),
    ("benchmark snapshot",     "tests.test_benchmark"),
    ("screener weight",        "tests.test_screener_weight"),
    ("intraday universe live rerank", "tests.test_universe_rerank"),
    ("universe requalify survives 300s rebuild", "tests.test_universe_requalify_persistence"),
    ("vwap reclaim refinement", "tests.test_vwap_reclaim"),
    ("bars built from ticks", "tests.test_bar_builder"),
    ("rr weight reduced on tercile evidence", "tests.test_rr_weight"),
    ("entry reserve", "tests.test_entry_reserve"),
    ("exit rules live vwap", "tests.test_exit_rules_live_vwap"),
    ("intraday short runway tighten", "tests.test_intraday_short_runway_tighten"),
    ("runway refusal summary", "tests.test_runway_refusal_summary"),
    ("runway requeue", "tests.test_runway_requeue"),
    ("gap down bounce engine", "tests.test_gap_down_bounce"),
    ("ingest asm gsm dedup and isolation", "tests.test_ingest_asm_gsm"),
    ("data quality resolved alert", "tests.test_data_quality_resolved_alert"),
    ("MSL completeness gate is relative to the day's shortlist", "tests.test_msl_completeness_gate"),
    ("partial book quantity sync", "tests.test_partial_book_quantity_sync"),
    ("day position merge (T+1 settlement lag)", "tests.test_day_position_merge"),
    ("same-day reconcile drift check", "tests.test_reconcile_drift_check"),
    ("stale token alerting", "tests.test_token_alerting"),
    ("regime-aware engine fit (shipped inert)", "tests.test_regime_fit"),
    ("brain_proposals walk-forward backtest", "tests.test_proposal_backtest"),
    ("validate_config paper capacity", "tests.test_validate_config_paper_capacity"),
    ("expectancy ledger scores shorts", "tests.test_expectancy_ledger_shorts"),
    ("preflight host and lease guards", "tests.test_preflight_host_and_lease"),
    ("startup claim retry + SIGTERM handler", "tests.test_startup_claim_retry"),
    ("planner regime symmetry and cost floor (shipped inert)",
     "tests.test_planner_regime_and_cost"),
    ("outcome resolution gap (row cap + loud alert)",
     "tests.test_outcome_resolution_gap"),
    ("resolve_day session guard (F-27 mechanism A)",
     "tests.test_resolve_day_session_guard"),
    ("single daemon startup lock", "tests.test_daemon_lock"),
    ("structural stop (engines keep their own stop)",
     "tests.test_structural_stop"),
    ("engine priced on its own record, not its family's",
     "tests.test_engine_own_prior"),
    ("SDN confidence cap (shipped inert)",
     "tests.test_sdn_confidence_cap"),
    ("detection instrumentation (ATR + pre-cap stop recorded)",
     "tests.test_detection_instrumentation"),
    ("F-43 swing book review (rank floor, regime min_rr, exit reprice)",
     "tests.test_f43_swing_review"),
    ("F-46 pace calibration (family stall clock, trend telemetry)",
     "tests.test_f46_pace_calibration"),
    ("price feed dirty-symbol tracking", "tests.test_price_feed_dirty"),
    ("event core shadow detection", "tests.test_event_core"),
    ("event core vs trusted-loop comparison (Gate D3)", "tests.test_event_core_compare"),
    ("execution-quality depth gate (Stage D4)", "tests.test_overlays_depth"),
    ("price feed depth (FULL-mode) plumbing (Stage D4)", "tests.test_price_feed_depth"),
    ("engine depth overlay onto contexts (Stage D4)", "tests.test_apply_live_depth"),
    ("same-day self-monitor (Stage D5, shipped inert)", "tests.test_same_day_fit"),
    ("same-day calibration walk-forward (Stage D5)", "tests.test_same_day_calibration"),
    ("templated candidate engine (Stage D6)", "tests.test_candidate_template"),
    ("templated candidate shadow runner (Stage D6)", "tests.test_candidate_shadow"),
    ("candidate approval decision (Stage D6)", "tests.test_approve_candidate"),
    ("F-67 pending-fill race (HINDCOPPER double-buy)",
     "tests.test_pending_fill_race"),
    ("Track E Stage E2 swing feature-edge study",
     "tests.test_swing_feature_edge_study"),
    ("F-68 follow-up: entry_grade persistence",
     "tests.test_post_trade_grade"),
    ("Track E Stage E3: AI tighten + regime-aware exits",
     "tests.test_stage_e3_ai_tighten_and_regime"),
    ("Track E Stage E4: early invalidation + sector decay",
     "tests.test_stage_e4_early_invalidation_and_sector_decay"),
    ("Track E Stage E4: participation/delivery decay",
     "tests.test_stage_e4_participation_decay"),
    ("Track E Stage E5: live R:R at the entry-ranking call site",
     "tests.test_stage_e5_live_rr_ranking"),
    ("Track E Stage E5: weekly_structure vocabulary fix",
     "tests.test_stage_e5_weekly_structure_vocabulary"),
    ("Track E Stage E5 pieces 2-3: entry shadow checks",
     "tests.test_stage_e5_entry_shadow_checks"),
    ("Track E Stage E6: swing recency validator",
     "tests.test_swing_recency_validator"),
    ("Track E Stage E6: swing engine lifecycle review",
     "tests.test_swing_engine_lifecycle_review"),
    ("Track E Stage E7: position scale-in (detection only)",
     "tests.test_stage_e7_scale_in"),
    ("Track E Stage E7: position scale-in execution",
     "tests.test_stage_e7_scale_in_execution"),
    ("runner-stop persistence gap (live 15s loop)",
     "tests.test_runner_stop_persistence"),
    ("swing hurdle bucket sourced from swing's own regime",
     "tests.test_swing_regime_bucket"),
    ("swing floor-exploration carve-out (floor_only_rank wiring)",
     "tests.test_swing_floor_exploration"),
    ("post-trade analyzer: deepseek thinking disabled",
     "tests.test_post_trade_thinking_disabled"),
    ("AI usage/cost tracking (migration 127)",
     "tests.test_ai_usage_tracker"),
    ("ai_decision_batch_size raised 5->15",
     "tests.test_ai_decision_batch_size"),
    ("post_trade batched AI lessons (option 5A)",
     "tests.test_post_trade_batch"),
    ("post_trade lesson loop: per-run cache + deferred writes",
     "tests.test_post_trade_lesson_loop"),
    ("AI candidate cache — reuse unchanged prior-day verdicts",
     "tests.test_ai_candidate_cache"),
    ("ai_tier/ai_conviction removed from evening AI output",
     "tests.test_ai_tier_conviction_removed"),
    ("candidate_monitor: signal_type filter + BLUEJET fix",
     "tests.test_candidate_monitor_no_tier"),
    ("intraday AVOID veto: soft-nudge instead of hard block",
     "tests.test_ai_advisor"),
    ("intraday_setups.ai_verdict/ai_source persisted (migration 128)",
     "tests.test_intraday_setups_ai_verdict"),
    ("swing swap sees slot-limit refusals, not just daily-pace ones",
     "tests.test_swing_slot_full_swap"),
    ("hurdle's minutes_left is now per-framework — SWING no longer follows intraday's clock",
     "tests.test_hurdle_minutes_left_framework"),
    ("hurdle's arrival population is cached on the slow timer, not fetched every cycle",
     "tests.test_hurdle_population_cache"),
    ("_today_totals is cached per cycle, not re-fetched per candidate",
     "tests.test_today_totals_cache"),
    ("_score_proposals extraction — pure delegation, self._verdicts owned once",
     "tests.test_score_proposals_extraction"),
    ("IGN (Ignition Momentum) engine — circuit/volume-pump detection",
     "tests.test_ignition"),
    ("IGN fast-entry path wiring (event_core.py)",
     "tests.test_ignition_fast_entry"),
    ("IGN bootstrap override — bounded lifetime cold-start exit (migration 133)",
     "tests.test_ign_bootstrap_override"),
    ("IGN exit-lag probe — measures the 15s-cycle gap, changes nothing (migration 135)",
     "tests.test_ign_exit_lag_probe"),
    ("intraday engine registry sync — wired into run.py, lifecycle/description bugs fixed",
     "tests.test_intraday_registry_sync"),
    ("scanner Population D — outranked-but-qualifying live catch-up",
     "tests.test_scanner_population_d"),
    ("intraday per-engine exit policy — load_intraday_policy(engine=...)",
     "tests.test_intraday_per_engine_policy"),
    ("intraday ARBITRATED_AWAY recording — a losing ACTIVE engine is not discarded",
     "tests.test_intraday_arbitrated_away_recording"),
    ("daily trend indicators — SuperTrend, Wilder DMI/ATR/RSI, feature panel",
     "tests.test_trend_indicators"),
    ("Kite daily history — completed sessions only, integrity guards, worker",
     "tests.test_daily_history"),
    ("IGN daily trend gate — disarmed by default, records the panel, abstains on no data",
     "tests.test_ign_trend_gate"),
    ("IGN feature study statistics — independent unit, pre-registration, holdout",
     "tests.test_ign_feature_stats"),
    ("IGN feature study glue — statuses, lookahead guard, holdout preflight, resume",
     "tests.test_ign_feature_study"),
    ("IGN event study features — look-ahead guards, live-IGN parity, hand-computed values",
     "tests.test_ign_event_features"),
    ("IGN event study collector — request windows, per-day split, resumability",
     "tests.test_ign_event_data"),
    ("IGN event study simulator — hand-worked trades, fast vs reference agreement, no look-ahead",
     "tests.test_ign_event_sim"),
    ("IGN event table builder — cells, no look-ahead into features, skip reasons, sealed holdout",
     "tests.test_ign_event_table"),
    ("IGN event study selection — planted edge found, pure noise not, walk-forward leaks nothing",
     "tests.test_ign_event_study"),
    ("IGN event study freeze and holdout — noise refused, thresholds frozen, holdout sealed until earned",
     "tests.test_ign_event_freeze"),
    ("IGN event study model stage — planted signal found, no-skill drift refused, no outcome leaks into a fold",
     "tests.test_ign_event_model"),
    ("IGN archive scanner — hand-worked day, liquidity and gap rules, equals the tested reference on random histories",
     "tests.test_ign_archive_events"),
    ("Discovery archetype scanner — ORB, VWAP reversion, gap, prior-day break, RSI2, each against a hand-worked or independent reference",
     "tests.test_discover_archetypes"),
    ("Kite history downloader — complete and exact, resumable, token-safe, market-hours-safe",
     "tests.test_kite_history"),
    ("Kite history CLI — status, verify exit codes, token refusal, README limits",
     "tests.test_kite_history_cli"),
    ("Kite history report — coverage numbers, integrity pass, printed headline",
     "tests.test_kite_history_report"),
    ("IGN short-side and forming-candle studies — guard, arming sign rule, live/study quantity parity",
     "tests.test_ign_new_studies"),
    ("IGN trend modes — short gate, confidence score into the bands, forming-candle panel",
     "tests.test_ign_trend_modes"),
    ("IGN fast-entry verdicts reach allocation_decisions — buffered by select(), flushed on the slow timer",
     "tests.test_fast_entry_audit_trail"),
    ("IGN trend-panel health check — fails on unwritten, leaked, stale, low coverage",
     "tests.test_ign_trend_health"),
]


@dataclass
class Result:
    module: str
    name: str
    ok: bool
    detail: str = ""


def _run_one(fn) -> tuple[bool, str]:
    """A failure is a result, never a crash — one broken test must not hide the rest."""
    try:
        fn()
        return True, ""
    except AssertionError as e:
        return False, str(e) or "assertion failed with no message"
    except Exception as e:
        return False, f"{type(e).__name__}: {e}\n{traceback.format_exc(limit=3)}"


def run(only: str | None = None, quiet: bool = False) -> int:
    logger.info("=" * 74)
    logger.info("TradeOS verify — offline logic checks (no database, no broker)")
    logger.info("=" * 74)

    results: list[Result] = []
    for label, dotted in MODULES:
        if only and only not in dotted:
            continue
        try:
            mod = importlib.import_module(dotted)
        except Exception as e:
            results.append(Result(label, "import", False, f"{type(e).__name__}: {e}"))
            logger.error(f"  ✗  {label}: could not import — {e}")
            continue

        tests = getattr(mod, "TESTS", None)
        if not tests:
            # A module with no TESTS list is not "passing", it is not running.
            results.append(Result(label, "TESTS list", False,
                                  "module exposes no TESTS — nothing ran"))
            logger.error(f"  ✗  {label}: exposes no TESTS list, so nothing ran")
            continue

        failed_here = []
        for name, fn in tests:
            ok, detail = _run_one(fn)
            results.append(Result(label, name, ok, detail))
            if not ok:
                failed_here.append((name, detail))

        if failed_here:
            logger.error(f"  ✗  {label}  ({len(failed_here)}/{len(tests)} failed)")
            for name, detail in failed_here:
                logger.error(f"       {name}")
                for line in detail.strip().splitlines()[:6]:
                    logger.error(f"         {line}")
        elif not quiet:
            logger.success(f"  ✓  {label}  ({len(tests)} checks)")
        else:
            logger.info(f"  ok {label} ({len(tests)})")

    if not results:
        logger.error(f"  no modules matched --module {only!r}")
        return 1

    bad = [r for r in results if not r.ok]
    logger.info("")
    logger.info("─" * 74)
    if bad:
        logger.error(f"  {len(bad)} of {len(results)} checks FAILED.")
        logger.error("  Fix these before committing — every one of them was written "
                     "because the thing it checks has already broken once.")
        return 1
    logger.success(f"  all {len(results)} checks passed across "
                   f"{len({r.module for r in results})} modules")
    return 0


def main() -> int:
    ap = argparse.ArgumentParser(description="Offline logic checks for TradeOS")
    ap.add_argument("--module", help="run only modules whose name contains this")
    ap.add_argument("--quiet", action="store_true",
                    help="one line per module; failures still print in full")
    a = ap.parse_args()
    return run(only=a.module, quiet=a.quiet)


if __name__ == "__main__":
    sys.exit(main())
