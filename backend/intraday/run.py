"""
Market-hours daemon — the entrypoint.

    python -m intraday.run                 # run until the close
    python -m intraday.run --once          # one cycle, then exit (for testing)
    python -m intraday.run --dry           # never write to the broker
    python -m intraday.run --status        # show phase, gates and watch list

WHY MARKET HOURS AND NOT 24/7
-----------------------------
NSE equities trade 09:15-15:30 Mon-Fri: 31 hours of the 168 in a week. Outside
them there are no ticks, so a 24/7 loop would hold a broker session it cannot
use, and write rows describing nothing. It also would not help: the Kite token
expires daily at 07:30 regardless, so continuous running does not remove the one
manual step in the day.

Running continuously would also QUIETLY BREAK the point-in-time guarantee.
signal_output_daily is keyed (date, symbol) and upserted, so a second run on the
same day overwrites the first. The immutable daily snapshot is a property of
running once per day; it is not something more frequency improves.
"""

from __future__ import annotations

import argparse
import signal
import sys
import time
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent))

from loguru import logger
from config import IST, cfg_int, get_supabase, get_system_config, is_kill_switch_active, today_ist
from intraday.config import (is_trading_session, is_market_open, is_holiday,
                             autonomy_phase, gtt_enabled, orders_enabled,
                             eval_interval_s, gtt_sync_interval_s, poll_interval_s,
                             position_guard_interval_s, live_requalify_interval_s)
from intraday.engine import IntradayEngine
from intraday.notifier import Notifier
from intraday.price_feed import PriceFeed
from intraday import lease
from execution.gates import trading_mode, LIVE
from logs.intraday_formatter import (
    log_session_start,
    log_cycle_summary,
    log_session_end,
    log_immediate_gaps,
)
from control.capital_check import log_capital_status


def _banner() -> None:
    phase = autonomy_phase()
    logger.info("=" * 70)
    logger.info(f"TradeOS Intraday | phase {phase} | "
                f"GTT {'ON' if gtt_enabled() else 'off'} | "
                f"orders {'ON' if orders_enabled() else 'off'} | "
                f"mode: intraday={trading_mode('INTRADAY')}, swing={trading_mode('SWING')}")

    # Read both intraday and swing caps from Supabase
    sb = get_supabase()
    ic_rows = sb.table("system_config").select("key,value").in_("key", [
        "intraday_max_order_value", "intraday_max_orders_per_day", "intraday_max_notional_per_day"
    ]).execute().data
    iq = {r["key"]: float(r["value"]) for r in ic_rows}

    sw_rows = sb.table("system_config").select("key,value").in_("key", [
        "swing_max_order_value", "swing_max_orders_per_day", "swing_max_notional_per_day"
    ]).execute().data
    sq = {r["key"]: float(r["value"]) for r in sw_rows}

    intraday_caps = f"₹{iq.get('intraday_max_order_value', 0):,.0f}/order, {int(iq.get('intraday_max_orders_per_day', 0))}/day, ₹{iq.get('intraday_max_notional_per_day', 0):,.0f}/day notional"
    swing_caps = f"₹{sq.get('swing_max_order_value', 0):,.0f}/order, {int(sq.get('swing_max_orders_per_day', 0))}/day, ₹{sq.get('swing_max_notional_per_day', 0):,.0f}/day notional"

    if orders_enabled():
        if trading_mode("INTRADAY") == LIVE or trading_mode("SWING") == LIVE:
            logger.warning(f"  ORDERS ARE LIVE — intraday: {intraday_caps} | swing: {swing_caps}")
        else:
            logger.info(f"  PAPER EXECUTION — intraday={trading_mode('INTRADAY')}, "
                        f"swing={trading_mode('SWING')} (simulated fills only, no broker orders) "
                        f"| intraday: {intraday_caps} | swing: {swing_caps}")
    logger.info("=" * 70)


def _handle_sigterm(signum, frame) -> None:
    """
    Convert SIGTERM into the same clean shutdown Ctrl+C already gets — F-83,
    25-Aug-2026.

    Python installs a default handler for SIGINT (raises KeyboardInterrupt)
    but NONE for SIGTERM, so `systemctl stop`/`restart` — which sends
    SIGTERM — was killing this process without ever reaching the `finally:`
    block in main()'s own try/except/finally, meaning `lease.release(sb)`
    never ran and today's setups were never resolved on a server-side
    restart. The lease then only clears once its TTL naturally lapses
    (`intraday_lease_ttl_seconds`, 120s default), not immediately, on every
    single `systemctl restart` — including the routine ones a code deploy
    triggers. Raising the SAME exception here reuses the existing, already-
    correct cleanup path instead of duplicating it.
    """
    raise KeyboardInterrupt()


def status() -> dict:
    sb = get_supabase()
    eng = IntradayEngine(sb)
    eng.load_state()
    st = {
        "phase": autonomy_phase(),
        "gtt_enabled": gtt_enabled(),
        "orders_enabled": orders_enabled(),
        "kill_switch": is_kill_switch_active(),
        "trading_session": is_trading_session(),
        "market_open": is_market_open(),
        "positions": [p["symbol"] for p in eng.positions],
        "candidates": [c["symbol"] for c in eng.candidates],
        "universe_size": eng.refresh_universe(),
    }
    try:
        cur = (sb.table("intraday_daemon_lease").select("holder,hostname,expires_at")
                 .eq("id", 1).execute().data or [])
        st["lease_holder"] = (cur[0].get("hostname") or cur[0].get("holder") or "none") if cur else "none"
    except Exception:
        st["lease_holder"] = "unavailable"
    for k, v in st.items():
        logger.info(f"  {k:<16}: {v}")
    return st


def main(once: bool = False, dry: bool = False) -> None:
    # Registered before anything else — see _handle_sigterm's own docstring.
    # A signal delivered before this line runs falls back to Python's (or
    # systemd's) default handling, same as before this fix; the window is
    # milliseconds, not a regression this needed to close.
    signal.signal(signal.SIGTERM, _handle_sigterm)

    if dry:
        import os
        os.environ["DRY_RUN"] = "True"

    _banner()
    sb = get_supabase()
    notifier = Notifier(sb)
    engine = IntradayEngine(sb, notifier)

    if is_holiday(sb):
        logger.info("NSE holiday — nothing to do")
        return

    # ── REFUSE TO BE THE SECOND DAEMON (migration 077) ──────────────────────
    #
    # Before this, a second daemon STARTED and ran as a standby, and standby is
    # a role rather than a mutex: one config read, one database exception or
    # one 30-second renew interval separates it from acting. On 2026-08-10 at
    # 09:36 that gap was 62 seconds and six real orders went into the live
    # account from two processes at once, interleaved with nine echoes of the
    # account-wide latch that forbids them.
    #
    # This runs before load_state(), before the universe, before any order can
    # be considered. An expired lease is still claimable — see
    # lease._lock_verdict — so a legitimate restart after a crash is never
    # blocked; only a LIVE holder refuses.
    #
    # RETRIED, NOT A SINGLE SHOT — F-83, 25-Aug-2026. A lone attempt answers
    # "may I claim RIGHT NOW" and nothing was left running to ask again if
    # the answer changed a minute later: the systemd timer fires once a day,
    # and a manual restart (`tradeos vcn fix`) exits the moment it is
    # refused. Confirmed live: stopping the other holder did not bring
    # Oracle back, because Oracle had already given up and nothing was
    # watching for the lease to free up. claim_startup_lock_with_retry()
    # calls the SAME unmodified compare-and-swap on a bounded poll instead
    # of once — see its own docstring for why retrying the check is safe
    # while still never honouring _is_primary() against a live holder.
    lock = lease.claim_startup_lock_with_retry(sb)
    if not lock.granted:
        logger.error("═" * 74)
        logger.error("  REFUSING TO START — another intraday daemon holds this account")
        logger.error(f"  {lock.detail}")
        logger.error("")
        logger.error("  Every duplicate guard in order_manager is per-process — the "
                     "5-minute")
        logger.error("  duplicate-order window, the account-wide block latch and the "
                     "daily caps")
        logger.error("  are all module globals, so two daemons halve all four. This "
                     "is the")
        logger.error("  mechanism behind 'PPLPHARMA sold twice'.")
        logger.error("")
        logger.error("  To hand over: stop the running daemon. A clean shutdown "
                     "releases the")
        logger.error("  lease immediately. To watch without trading, use "
                     "`python -m tools.simulate`,")
        logger.error("  which writes nothing. To disable this check:")
        logger.error("    UPDATE system_config SET value='false' "
                     "WHERE key='intraday_single_daemon_lock';")
        logger.error("═" * 74)
        return
    logger.success(f"  startup lock: {lock.detail}")

    # Exactly one daemon may ACT. A second one anywhere — laptop and server
    # both running — would place every exit order twice and send every alert
    # twice, because the duplicate guards are per-process and cannot see each
    # other. Standby computes everything and commits nothing.
    ls = lease.acquire(sb)
    if ls.may_act:
        logger.success(f"  role: ACTIVE ({lease.instance_id()})")
    else:
        logger.warning(f"  role: STANDBY — {ls.detail}")
        logger.warning("  Watching only. No orders, no alerts, no writes. This "
                       "process promotes itself automatically if the active one "
                       "stops renewing.")

    engine.load_state()
    # ONCE, AT STARTUP — not on the slow timer with load_state(). This carries
    # today's already-persisted detections into the in-memory dedup map so a
    # mid-session restart does not re-record the whole morning, which would
    # re-inflate both the prior population and the allocator's arrival bar.
    # See IntradayEngine._rehydrate_recorded().
    engine._rehydrate_recorded()
    # ALSO ONCE, AT STARTUP — 09-Sep-2026. registry.sync_to_db() has existed
    # since migration 014 and was never called from anywhere in this
    # codebase (grep confirmed): intraday_strategy_config, the table the
    # frontend's engine cards read their "conditions" text from
    # (frontend/lib/supabase.ts::getIntradayStrategyConfig()), has had zero
    # rows for every intraday engine, not just the ones added since —
    # exactly the "a step that completes producing nothing" failure this
    # file's own CLAUDE.md names as the dominant one. Idempotent and never
    # overwrites an operator's own edit (see its own docstring); gated on
    # `ls.may_act` so a STANDBY process, which commits nothing else either,
    # does not race the active one to insert the same rows.
    if ls.may_act:
        from intraday.strategies import registry
        try:
            registry.sync_to_db(sb)
        except Exception as e:
            logger.debug(f"  engine registry sync skipped: {e}")
    engine.refresh_universe()
    symbols = engine.watch_symbols()
    if not symbols:
        logger.warning("No positions and no tiered candidates — nothing to watch")
        if not once:
            return

    engine.refresh_contexts()
    engine.refresh_advisory()
    logger.info(f"Watching {len(symbols)} symbols: {', '.join(symbols[:12])}"
                + (f" +{len(symbols)-12} more" if len(symbols) > 12 else ""))

    feed = PriceFeed(symbols)
    if not feed.start_websocket():
        logger.warning("  Falling back to REST polling — prices refresh every "
                       f"{poll_interval_s()}s instead of continuously")

    last_eval = 0.0
    last_guard = 0.0
    last_lease = 0.0
    last_ws_try = time.time()
    blind_cycles = 0
    was_active = ls.may_act
    last_gtt = 0.0
    last_state = 0.0
    last_requalify = 0.0
    last_beat = 0.0
    last_poll = 0.0
    last_event_core = 0.0
    last_standby_state = 0.0
    last_priors_day = None
    # Alerted once per stretch of blindness, not once per cycle — see
    # kite.token_manager.should_alert_now(). Reset alongside blind_cycles
    # itself whenever prices resume, so a LATER stretch (WiFi drops again
    # at 13:00) can alert again.
    token_alert_sent = False

    # ── Intraday log polish state tracking ──────────────────────────────────
    cycle_count = 0
    session_start_time = time.time()
    last_cycle_log = 0
    total_exits = 0
    total_stops_trailed = 0
    total_failed_entries = 0
    unscored_outcomes_count = 0
    allocator_total_candidates = 0
    allocator_declined_count = 0
    slippage_exceed_count = 0
    same_setup_rejected_days = 0
    gaps_summary = []
    improvements_summary = []

    # Read regime gate state from system_config (written by start_day.py
    # step_regime_gate()). Defaults to NOT blocked/restricted if missing.
    swing_entries_blocked = False
    swing_entries_restricted = False
    swing_block_sizing_override = None

    # Default regime label in case market_regime read fails
    regime_label = "NEUTRAL"
    vix_value = None
    fii_flag = None
    try:
        blk = sb.table("system_config").select("value").eq("key", "swing_entries_blocked").execute().data
        swing_entries_blocked = blk and blk[0]["value"] == "true"
        rstr = sb.table("system_config").select("value").eq("key", "swing_entries_restricted").execute().data
        swing_entries_restricted = rstr and rstr[0]["value"] == "true"
        sz = sb.table("system_config").select("value").eq("key", "swing_block_sizing_override").execute().data
        swing_block_sizing_override = sz[0]["value"] if sz else None
        # Read current regime/VIX/FII. Regime/VIX come from market_regime;
        # FII comes from fii_dii_flow (not market_regime.fii_flag).
        # compute_regime writes computed_regime (shadow) or regime (full) —
        # prefer computed_regime, same as load_live_exit_context/engine load.
        regime_rows = sb.table("market_regime").select("regime,computed_regime,india_vix").order("date", desc=True).limit(1).execute().data or []
        regime_label = ((regime_rows[0].get("computed_regime") or regime_rows[0].get("regime")) if regime_rows else None) or "NEUTRAL"
        vix_value = regime_rows[0].get("india_vix") if regime_rows else None
        # If latest market_regime row has null VIX, use latest non-null VIX.
        if vix_value is None:
            vix_rows = (sb.table("market_regime").select("india_vix")
                          .not_.is_("india_vix", "null")
                          .order("date", desc=True).limit(1).execute().data or [])
            if vix_rows:
                vix_value = vix_rows[0].get("india_vix")
        # Fallback to macro_indicators if market_regime has no VIX.
        if vix_value is None:
            try:
                macro_rows = (sb.table("macro_indicators").select("indicator_value")
                                .eq("indicator_name", "India VIX")
                                .order("indicator_date", desc=True).limit(1).execute().data or [])
                if macro_rows:
                    vix_value = macro_rows[0].get("indicator_value")
            except Exception:
                pass
        fii_flag = None
        try:
            fii_rows = (sb.table("fii_dii_flow").select("fii_flag")
                          .order("date", desc=True).limit(1).execute().data or [])
            if fii_rows:
                fii_flag = fii_rows[0].get("fii_flag") or "NEUTRAL"
        except Exception:
            pass
    except Exception as e:
        logger.debug(f"Regime gate read from system_config failed: {e}")

    # Capital reconciliation (paper-aware) — surface in banner
    try:
        _cap = log_capital_status(sb)
        _cap_sev = _cap.get("severity")
        _cap_msg = _cap.get("message")
    except Exception as _e:
        _cap_sev = None
        _cap_msg = str(_e)
    # Websocket diagnostics snapshot (if feed available)
    _ws_err = getattr(feed, "last_ws_error", None) if "feed" in locals() else None
    _mc = getattr(engine, "_last_market_ctx", None)
    _intraday_regime = getattr(_mc, "state", None)
    _intraday_size = getattr(_mc, "size_multiplier", None)

    # Log session start banner (regime, VIX, FII, entry gate status)
    log_session_start(
        phase=autonomy_phase(),
        gtt=gtt_enabled(),
        orders=orders_enabled(),
        dry_run=dry,
        regime=regime_label,
        vix=vix_value,
        fii_flag=fii_flag,
        entries_blocked=swing_entries_blocked,
        entries_restricted=swing_entries_restricted,
        sizing_override=swing_block_sizing_override,
        capital_severity=_cap_sev,
        capital_message=_cap_msg,
        ws_last_error=_ws_err,
        intraday_regime=_intraday_regime,
        intraday_size_mult=_intraday_size,
    )

    try:
        while True:
            now = time.time()

            if not once and not is_trading_session():
                logger.info("Outside the trading session — shutting down")
                break

            if is_kill_switch_active():
                logger.error("Kill switch active — intraday daemon stopping")
                break

            # Retry the websocket when it is down and a session has appeared.
            #
            # start_websocket() ran once at boot. The systemd timer starts this
            # daemon at 09:00, but the Kite token is not written until you log in
            # — often after the open. So the very first attempt reliably failed,
            # the daemon fell back to REST polling, and REST needs the same token,
            # so it collected nothing for the entire session while reporting
            # itself healthy. The only cure was an ssh restart.
            #
            # Cheap to attempt: get_kite() returns None instantly with no session,
            # so this costs nothing until there is genuinely something to connect
            # with. Rate limited so a persistent outage does not spin.
            if not feed.connected and now - last_ws_try >= cfg_int("intraday_ws_retry_seconds", 60):
                last_ws_try = now
                try:
                    from kite import kite_client
                    try:
                        if kite_client.get_kite() and feed.start_websocket():
                            logger.success("  price_feed: websocket retry started — "
                                           "a session appeared after startup; waiting for on_connect")
                        else:
                            logger.warning("  price_feed: websocket retry did not connect "
                                           "(no Kite session or start failed)")
                    except Exception as e:
                        logger.warning(f"  price_feed: websocket retry failed: {e}")
                except Exception as e:
                    logger.debug(f"  websocket retry failed: {e}")

            # Poll only when the websocket is not carrying the load.
            if not feed.connected and now - last_poll >= poll_interval_s():
                feed.poll_once()
                last_poll = now

            # Re-check the lease every cycle. A process that paused long enough
            # to lose it must not resume acting — a standby has almost certainly
            # promoted itself by then.
            if now - last_lease >= 30:
                ls = lease.renew(sb)
                if ls.may_act and not was_active:
                    logger.success("  PROMOTED to ACTIVE — taking over the book")
                elif not ls.may_act and was_active:
                    logger.warning(f"  DEMOTED to standby — {ls.detail}")
                was_active = ls.may_act
                last_lease = now

            if now - last_eval >= eval_interval_s() or once:
                prices = feed.all_prices()
                if prices and not was_active:
                    # Standby: keep state warm so a promotion is instant, but
                    # commit nothing. Throttled to 60s: load_state() re-reads
                    # signal_output_daily select-* for the latest date
                    # (~300KB) plus open_positions, so at the 15s eval cadence
                    # a standby daemon burns ~450MB/day of Supabase egress
                    # doing work the 300s slow timer below already does. A
                    # minute of staleness in a standby changes nothing a
                    # promotion would act on differently.
                    if now - last_standby_state >= 60:
                        engine.load_state()
                        last_standby_state = now
                elif prices:
                    blind_cycles = 0
                    token_alert_sent = False
                    sync = (now - last_gtt >= gtt_sync_interval_s())
                    # During a websocket outage, prices from the cache are
                    # stale. New entries must be blocked on stale prices while
                    # exits/stops still evaluate on the last known price.
                    stale_symbols = (
                        feed.stale_symbols() if not feed.connected else set())
                    try:
                        result = engine.cycle(prices, sync_gtt=sync, feed=feed,
                                              stale_symbols=stale_symbols)
                        if sync:
                            last_gtt = now
                    except Exception as e:
                        logger.exception(f"  engine.cycle failed — {e}")
                        result = None

                    # ── Per-cycle heartbeat — always logged, even with zero actions.
                    #    This is the operator's "is the daemon alive?" signal.
                    #    Before this, nothing was logged when all entries were
                    #    refused, making a silent stand-down indistinguishable
                    #    from a dead process.
                    if result is None:
                        last_eval = now
                        last_guard = now
                        continue
                    buyable = result.get("buyable", 0)
                    regime = (engine.candidates[0].get("regime") or "NEUTRAL"
                              if engine.candidates else "NEUTRAL")

                    # Allocator's ACTUAL verdict this cycle. The pre-market
                    # gate badge only reads regime/VIX and cannot know that the
                    # edge floor refused the whole book — surface it here so a
                    # stand-down reads as a decision, not a dead process.
                    _verdicts = getattr(engine, "_verdicts", None) or {}
                    if _verdicts:
                        _takes = sum(1 for x in _verdicts.values()
                                     if x.get("verdict") == "TAKE")
                        _floored = any(
                            (x.get("hurdle_inputs") or {}).get("absolute_floor_applied")
                            and x.get("verdict") != "TAKE"
                            for x in _verdicts.values())
                        allocator_state = (
                            f"EDGE FLOOR — all {len(_verdicts)} refused"
                            if _floored and _takes == 0
                            else f"{_takes}/{len(_verdicts)} take")
                    else:
                        allocator_state = None

                    log_cycle_summary(
                        cycle_count=cycle_count,
                        positions_held=len(engine.positions),
                        candidates_watched=len(engine.candidates),
                        buyable=buyable,
                        entries_taken=engine._entries_taken,
                        entry_cap=cfg_int("swing_max_new_per_day", 2),
                        exits_executed=result.get("exit_count", 0),
                        stops_trailed=result.get("trail_count", 0),
                        regime=regime,
                        vix=vix_value or 0.0,
                        block_reason=("swing_entries_blocked"
                                      if swing_entries_blocked else None),
                        restricted=swing_entries_restricted,
                        same_day_discoveries=len(engine._same_day_candidates),
                        live_requalify_admitted=0,
                        allocator_state=allocator_state,
                        scale_outs=getattr(engine, "_cycle_scale_outs", 0),
                        scale_ins=getattr(engine, "_cycle_scale_ins", 0),
                        mtf_blocks=getattr(engine, "_cycle_mtf_blocks", 0),
                        mtf_reduces=getattr(engine, "_cycle_mtf_reduces", 0),
                        intraday_regime=getattr(engine._last_market_ctx, "state", None)
                        if getattr(engine, "_last_market_ctx", None) else None,
                        intraday_size_mult=getattr(engine._last_market_ctx, "size_multiplier", None)
                        if getattr(engine, "_last_market_ctx", None) else None,
                    )

                    # ── Intraday log polish: immediate gap detection ──────────
                    cycle_count += 1
                    total_exits += result.get("exit_count", 0)
                    total_stops_trailed += result.get("trail_count", 0)

                    log_immediate_gaps(
                        cycle_count=cycle_count,
                        websocket_connected=feed.connected,
                        prices_available=bool(prices),
                        regime_gate_blocked=swing_entries_blocked,
                        entries_taken=engine._entries_taken,
                        entry_cap=cfg_int("swing_max_new_per_day", 2),
                        unscored_intraday=unscored_outcomes_count,
                        stale_contexts=len(engine.stale_contexts()),
                        failed_entries=total_failed_entries,
                        same_day_discoveries=len(engine._same_day_candidates),
                        allocator_total_candidates=allocator_total_candidates,
                        allocator_declined_count=allocator_declined_count,
                        slippage_exceed_count=slippage_exceed_count,
                        kill_switch_active=is_kill_switch_active(),
                        same_setup_rejected_days=same_setup_rejected_days,
                        # Cross-day trend counters are log text only, but each
                        # cycle wrote four SELECT-then-UPDATE pairs to
                        # system_config (~15k Supabase requests/day). Passing
                        # None keeps the rest of the gap report intact and
                        # skips only those counters.
                        sb=None,
                    )
                else:
                    # An ACTIVE instance that cannot see prices is not merely
                    # idle — it is BLOCKING. The lease grants authority on
                    # liveness, and renewing is something a blind process does
                    # perfectly well, so it keeps a healthy standby in reserve
                    # while doing nothing itself. That is exactly how a live
                    # partial book sat unexecuted for a session: the server held
                    # the lease with an unreadable token while the laptop, fully
                    # able to trade, watched in standby.
                    #
                    # So stand down. Authority should follow capability, and the
                    # standby's takeover is bounded by the lease TTL. If no one
                    # else can see prices either, this process re-acquires on the
                    # next cycle and nothing is lost.
                    blind_cycles += 1
                    logger.warning(f"  no prices yet — skipping evaluation "
                                   f"({blind_cycles} cycle(s))")

                    # A PUSH NOTIFICATION, NOT JUST A LOG LINE — 11-Aug-2026.
                    # On 10-Aug this WARNING printed every cycle for 21
                    # minutes at the open before anyone noticed, because
                    # nobody was watching the log live. should_alert_now()
                    # fires this exactly once per stretch of blindness
                    # (reset above whenever prices resume), and
                    # alert_if_stale() itself no-ops silently if the token
                    # actually is valid — so this is safe to call on ANY
                    # blindness, not just a token problem specifically; a
                    # websocket blip with a fine token sends nothing.
                    # Regardless of was_active: a stale broker token affects
                    # every instance identically, unlike the lease handoff
                    # below, which is about machine-specific capability.
                    from kite.token_manager import should_alert_now, alert_if_stale
                    threshold = cfg_int("intraday_token_alert_after_cycles", 4)
                    if should_alert_now(blind_cycles, threshold, token_alert_sent):
                        if alert_if_stale(
                                f"Intraday daemon: no live prices for "
                                f"{blind_cycles} cycles (~{blind_cycles * 15}s).",
                                sb=sb):
                            token_alert_sent = True

                    if was_active and blind_cycles >= cfg_int("intraday_blind_cycles_before_standdown", 8):
                        logger.error(f"  {blind_cycles} cycles with no prices while ACTIVE — "
                                     f"releasing the lease so a standby that CAN see "
                                     f"prices takes over")
                        lease.release(sb)
                        was_active = False
                        blind_cycles = 0
                        token_alert_sent = False
                last_eval = now
                last_guard = now

            # ── FAST LANE: OPEN POSITIONS ONLY ──────────────────────────────
            #
            # Runs between full cycles, never instead of one — the full cycle
            # above already evaluates positions first and stamps `last_guard`,
            # so this only fires when a full cycle is NOT due.
            #
            # Gated on `was_active` for the same reason the full cycle is: a
            # standby instance holds no lease and must commit nothing, and
            # act_on_positions() places real exits. Gated on `once` so a
            # single-shot invocation stays single-shot.
            elif (was_active and not once
                  and now - last_guard >= position_guard_interval_s()):
                guard_prices = feed.all_prices()
                if guard_prices:
                    try:
                        acted = engine.guard_positions(guard_prices)
                        if acted:
                            logger.info(f"  guard: {len(acted)} position action(s) "
                                        f"between cycles")
                    except Exception as e:
                        # The fast lane must never be able to take the daemon
                        # down — the slow cycle is the system of record and
                        # will re-evaluate the same positions moments later.
                        logger.warning(f"  position guard failed: {e}")
                last_guard = now

            # Reload positions/candidates periodically so a fill reported through
            # Telegram, or a manual exit, is picked up without a restart.
            if now - last_state >= 300:
                # RE-READ system_config FIRST, BEFORE ANYTHING CONSULTS IT.
                #
                # get_system_config() caches on first read and, until 04-Aug-2026,
                # nothing in this process ever refreshed it. A daemon that booted
                # at 09:00 therefore answered every cfg_*() call for the rest of
                # the session with the values that were true at 09:00 — including
                # the kill switch checked on line 146 of this loop, every second,
                # against a dict that could not change.
                #
                # So `master_kill_switch = true` set during a live session was
                # stored, displayed as set, and ignored: the operator would pull
                # the handle, see it engaged, and the daemon would keep trading.
                # The same staleness silently disabled the config layer of
                # rollback, which is the one rollback layer that needs no deploy.
                #
                # It belongs on this timer and not the fast one: the fast path
                # does no blocking I/O, and a bounded 300-second lag on a switch
                # is the difference between a control that is slow and one that
                # does not exist. Cost is ~20 narrow reads per session.
                get_system_config(refresh=True)
                engine.load_state()
                engine.refresh_universe()
                feed.resubscribe(engine.watch_symbols())
                # Bars refresh on the same slow timer: minute candles change
                # once a minute, and the historical endpoint is rate-limited far
                # more tightly than quotes.
                engine.refresh_contexts()
                # Stage D4, 24-Aug-2026 — ships OFF (intraday_depth_mode_
                # enabled defaults false, so set_depth_symbols() no-ops until
                # armed). Depth (FULL) mode scoped to context_symbols()
                # (positions + the live universe, ~40-120 names), not the
                # whole bench — the only population that can ever actually
                # generate an entry decision. Self-contained; does not
                # depend on resubscribe() having just fired above.
                try:
                    feed.set_depth_symbols(engine.context_symbols())
                except Exception as e:
                    logger.warning(f"  depth-mode symbol refresh failed: {e}")
                # Live evidence for the runner/deterioration exit checks —
                # see refresh_trend_context(). Same slow timer as everything
                # else here; off by default (exit_live_trend_ctx).
                engine.refresh_trend_context()

                # ── Swing regime refresh (intraday live → swing cache) ───────
                # Swing caches _current_regime from market_regime once at daemon
                # start and never re-reads it. This refreshes it from the live
                # intraday market context every slow-timer cycle so swing exits
                # use today's live market conditions, not yesterday's EOD cache.
                # Intraday's own regime logic is NOT changed — its state is only
                # read as input here. Vocabulary mapping handles the gap between
                # intraday's 4 states and swing's 5 states.
                try:
                    _mc = getattr(engine, "_last_market_ctx", None)
                    live_intraday_regime = getattr(_mc, "state", None) if _mc else None
                    if live_intraday_regime:
                        # Intraday (underscore) → Swing (space) vocabulary.
                        # Intraday CAUTION has no swing equivalent → NEUTRAL.
                        # Swing TRENDING and RECOVERING have no intraday equivalent
                        # → only reachable from the EOD pipeline, not here.
                        intraday_to_swing = {
                            "RISK_ON": "RISK ON",
                            "NEUTRAL": "NEUTRAL",
                            # CAUTION is a deteriorating tape, not a neutral
                            # one. It used to map to NEUTRAL here while
                            # engine_registry.INTRADAY_TO_SWING_REGIME mapped
                            # the same word to RECOVERING -- two answers for
                            # one fact. RECOVERING is the conservative side
                            # (lower engine weights, tighter exits).
                            "CAUTION": "RECOVERING",
                            "RISK_OFF": "RISK OFF",
                        }
                        fresh_swing_regime = intraday_to_swing.get(
                            str(live_intraday_regime).upper())
                        if fresh_swing_regime:
                            cached_swing_regime = (
                                (engine._policy or {}).get("_current_regime") or "NEUTRAL")
                            if fresh_swing_regime != cached_swing_regime:
                                engine._policy["_current_regime"] = fresh_swing_regime
                                logger.info(
                                    f"  swing regime refreshed intraday — "
                                    f"{cached_swing_regime} -> {fresh_swing_regime} "
                                    f"(live market context: {live_intraday_regime})")
                            # Mirror live swing regime to Supabase every slow
                            # cycle, not only on change — the dashboard dates
                            # the mirror by updated_at, and a change-only write
                            # left no row at all on days when the EOD regime
                            # already equalled the live one at startup. Same
                            # pattern as intraday_market_regime for the
                            # intraday badge. A failed write is logged: the
                            # in-memory update above still stands, but the
                            # badge then silently stays on the EOD value.
                            try:
                                sb.table("system_config").upsert({
                                    "key": "swing_market_regime",
                                    "value": fresh_swing_regime,
                                    "updated_at": datetime.now(IST).isoformat(),
                                }).execute()
                            except Exception as e:
                                logger.warning(
                                    f"  swing regime mirror to system_config "
                                    f"failed — {e}")
                except Exception as e:
                    logger.debug(f"  swing intraday regime refresh skipped: {e}")

                # Yesterday's runway-refused shorts that gapped down again —
                # see requeue_runway_refused_shorts(). Self-gated to run once,
                # only in the OPENING phase; off by default.
                engine.requeue_runway_refused_shorts()
                # Stage D6, 24-Aug-2026 — ships OFF (intraday_candidate_
                # shadow_enabled defaults false). Templated shadow detectors
                # for operator-approved discover_engines.py candidates; see
                # intraday/candidate_shadow.py's own module docstring for
                # why the slow timer is the right cadence (nothing here
                # changes faster than once per session).
                try:
                    from intraday import candidate_shadow
                    n = candidate_shadow.check(engine)
                    if n:
                        logger.debug(f"  candidate_shadow: {n} shadow detection(s)")
                except Exception as e:
                    logger.debug(f"  candidate_shadow check failed: {e}")
                # UNFILLED EXITS GET WALKED FORWARD. On the slow timer for
                # the same reason gtt_manager.sync() is: a modify is a broker
                # write. Placed before refresh_advisory so an exit that is
                # still working is chased before anything advisory runs, and
                # ahead of the fill confirmation below so a reprice and its
                # confirmation cannot land in the same pass.
                try:
                    from execution.exit_orders import reprice_stale_exits
                    r = reprice_stale_exits(engine.sb, prices=None)
                    if r.get("repriced") or r.get("marketed"):
                        logger.info(
                            f"  exits: {r['repriced']} repriced, "
                            f"{r['marketed']} escalated to MARKET")
                except Exception as e:
                    logger.warning(f"  exit reprice pass skipped — {e}")

                # Event data and AI advice — both too slow and too static for
                # the fast loop, both purely advisory to it.
                engine.refresh_advisory()
                # Confirm every swing entry still awaiting a broker fill.
                # Slow timer for the same reason as everything else here: a
                # LIMIT order does not resolve faster than the exchange
                # resolves it, and this is one order_history() call per
                # pending row, not per cycle.
                try:
                    engine._resolve_pending_fills()
                except Exception as e:
                    logger.warning(f"  pending-fill resolution failed: {e}")
                # Phase 3b of the swing framework evolution blueprint,
                # 26-Aug-2026 — same slow-timer placement, resolves a
                # RESTING entry (status='PENDING_ENTRY') rather than the
                # submit-then-confirm gap the call above covers. No-ops
                # unless swing_pending_entry_enabled is on.
                try:
                    engine._resolve_pending_entries()
                except Exception as e:
                    logger.warning(f"  pending-entry resolution failed: {e}")
                # Phase 4 of the swing framework evolution blueprint,
                # 26-Aug-2026 — same-day setup discovery, scoped to VBD/
                # SBS/RSB only (see swing/signals/same_day_discovery.py's
                # own docstring). Same slow-timer cadence as everything
                # else here; the module itself no-ops unless watched
                # symbols and their contexts are available.
                try:
                    from swing.signals import same_day_discovery
                    same_day_discovery.scan(list(engine._contexts.keys()),
                                            engine._contexts, sb, today_ist().isoformat())
                    engine._refresh_same_day_candidates()
                except Exception as e:
                    logger.warning(f"  same-day discovery failed: {e}")
                # Stage E7's own add-on confirm step — same slow-timer
                # placement and reasoning, kept separate because it
                # resolves scale_in_status, not the row's own status.
                try:
                    engine._resolve_pending_scale_ins()
                except Exception as e:
                    logger.warning(f"  pending scale-in resolution failed: {e}")
                # The exit side of the same problem. intraday/engine.py writes
                # status='CLOSING' the moment a live SELL is placed — optimistic,
                # before the fill is confirmed — and nothing ever read that status
                # back out again until 10-Aug-2026: reconcile_with_broker() existed,
                # already contained an 06-Aug fix for exactly this, and was never
                # called from anywhere the daemon actually runs. Three real sales
                # (TRAVELFOOD, KIMS, BHEL) went permanently invisible to P&L before;
                # ETERNAL and CIPLA did the same today before this line existed.
                # CNC-only by the function's own filter — an intraday MIS fill, if
                # intraday ever goes live, is untouched by it.
                try:
                    from control.position_lifecycle import reconcile_with_broker
                    reconcile_with_broker(sb, today_ist().isoformat())
                except Exception as e:
                    logger.warning(f"  broker reconciliation failed: {e}")
                # Flush the allocator's verdict buffer HERE, on the slow timer,
                # never in the 15-second cycle. Buffered writes that never flush
                # leave silent holes in the promotion evidence, and the gate is
                # denominated in exactly these rows — so a failure is logged
                # loudly rather than swallowed.
                if engine._allocator is not None:
                    n = engine._allocator.flush()
                    if n:
                        logger.info(f"  allocator: flushed {n} verdict(s)")
                    # Priors are EOD-static intraday: intraday_priors reads
                    # resolved outcome_pct (written only by resolve_day at
                    # the close) and swing_priors reads outcome_* on plans
                    # (written only by the evening pipeline). Re-fetching
                    # them every 300s all session re-downloads identical
                    # populations — swing_priors alone is a live, uncached
                    # fetch_all of signal_output_daily (~250-900KB depending
                    # on swing_data_since). Refresh once per day here; the
                    # allocator's own lazy init in _score_proposals covers a
                    # mid-day restart. Hurdle populations are NOT throttled:
                    # today's arrivals legitimately enter them intraday.
                    _today_s = today_ist().isoformat()
                    if last_priors_day != _today_s:
                        engine._allocator.refresh_priors()
                        last_priors_day = _today_s
                    engine._allocator.refresh_priority_criteria()
                    engine._allocator.refresh_hurdle_populations()

                # ── Agent health summary (continuous agents) ──────────────────
                try:
                    rows = sb.table("agent_heartbeats").select(
                        "agent_name,status,last_run,consecutive_failures"
                    ).execute().data or []
                    unhealthy = [r for r in rows if r["status"] in ("degraded", "unhealthy")]
                    stale = []
                    for r in rows:
                        if r["last_run"]:
                            lr = datetime.fromisoformat(r["last_run"].replace("Z", "+00:00"))
                            if (datetime.now(IST) - lr).total_seconds() > 3600:
                                stale.append(r)
                    if unhealthy:
                        logger.warning(
                            f"  AGENT HEALTH: {len(unhealthy)} unhealthy — "
                            f"{', '.join(r['agent_name'] for r in unhealthy)}")
                    elif stale:
                        logger.warning(
                            f"  AGENT HEALTH: {len(stale)} stale (>1h) — "
                            f"{', '.join(r['agent_name'] for r in stale)}")
                    else:
                        logger.info(f"  AGENT HEALTH: {len(rows)} agents healthy")
                except Exception as e:
                    logger.debug(f"  agent health check skipped: {e}")

                # ── Start/stop continuous agents based on market hours ─────────
                try:
                    engine._maybe_start_agents()
                    engine._maybe_stop_agents()
                except Exception as e:
                    logger.debug(f"  agent manager skipped: {e}")

                last_state = now

            # Stage D2, 23-Aug-2026 (docs/TRADEOS_ROADMAP.md, Track D). Its
            # own, faster timer — see live_requalify_interval_s()'s own
            # docstring for why this cannot share the 300s block above: that
            # scan is a genuinely expensive 1,800+-row historical read, this
            # is a handful of REST quote calls against a small, pre-filtered
            # list. Resubscribing immediately when something new is admitted
            # — not waiting for the next 300s cycle — is the entire point of
            # giving this its own clock.
            if was_active and now - last_requalify >= live_requalify_interval_s():
                try:
                    admitted = engine.live_requalify_universe()
                    if admitted:
                        feed.resubscribe(engine.watch_symbols())
                except Exception as e:
                    logger.warning(f"  live universe requalify failed: {e}")
                last_requalify = now

            if now - last_beat >= 900:
                notifier.heartbeat(
                    f"{len(engine.positions)} positions, {len(engine.candidates)} candidates, "
                    f"prices via {feed.source}"
                )
                last_beat = now

            # Stage D3, the event-driven core — SHADOW ONLY, ships behind
            # intraday_event_core_enabled (false by default). Own timer, far
            # tighter than eval_interval_s, on purpose — see intraday/
            # event_core.py's own module docstring for why this stays on the
            # SAME thread as the rest of this loop rather than a dedicated
            # worker thread. `was_active` gated for the same reason the fast
            # lane above is: a standby instance holds no lease and must not
            # spend cycles on work whose only output is a log write.
            if was_active and now - last_event_core >= cfg_int("intraday_event_core_interval_s", 2):
                try:
                    from intraday import event_core
                    n = event_core.check(engine, feed)
                    if n:
                        logger.debug(f"  event_core: {n} shadow detection(s)")
                except Exception as e:
                    logger.debug(f"  event_core check failed: {e}")
                last_event_core = now

            if once:
                break
            time.sleep(1)

    except KeyboardInterrupt:
        logger.info("Interrupted — shutting down")
    except Exception as e:
        logger.exception(f"daemon crashed — {e}")
        raise
    finally:
        feed.stop()

        # RESOLVE THE DAY'S SETUPS BEFORE LETTING GO.
        #
        # intraday/outcomes.py was written to answer "did the setup work" for
        # every setup DETECTED, including the ones rejected on cost — because
        # "ORB fired 40 times and 12 would have worked" is a far more useful
        # statement than "we took 3 ORB trades and 1 worked", and only the first
        # can justify enabling, shadowing or retiring an engine.
        #
        # Nothing called it. 282 setups had accumulated with cost_verdict
        # recorded and outcome NULL on every single row — the decisions were
        # kept and the results were not, so no engine could be judged and the
        # conviction floor had no evidence behind its numbers.
        #
        # Runs while ACTIVE only, so two daemons do not both replay the same
        # bars, and never fatally: a failure here must not stop the daemon
        # exiting cleanly, because the alternative is a lease held by a dead
        # process.
        try:
            if was_active:
                from intraday import outcomes
                res = outcomes.resolve_day(sb=sb)
                logger.info(f"  outcomes resolved: {res}")
                # AND ANY DAY THIS PATH MISSED.
                #
                # The line above only ever scores the day it runs on, and it
                # only runs when the daemon reached this `finally` while holding
                # the lease. Every other ending — a crash, a hard kill, a closed
                # laptop, the lease held by the other machine — leaves that
                # session unscored, and nothing used to come back for it. 241 of
                # the first 460 detections were orphaned exactly this way.
                #
                # Idempotent and cheap: it resolves nothing when nothing is
                # outstanding, and one symbol fetch per symbol when something is.
                bf = outcomes.backfill(sb=sb)
                if bf.get("resolved"):
                    logger.success(f"  backfilled {bf['resolved']} outcome(s) from "
                                   f"{bf['days']} earlier session(s)")
                # AND SHOUT IF EITHER PASS LEFT WORK BEHIND.
                #
                # `res` above could report 1000 resolved and still have left
                # 1289 rows unscored — the fetch was capped and nothing said
                # so. That is now visible in `complete`, and a daemon that
                # cannot finish its own day must not exit quietly: this is the
                # last moment anything looks at the intraday book until the
                # next session, and on a Friday the next session is after the
                # weekly review.
                if not res.get("complete", True) or not bf.get("complete", True):
                    outcomes.alert_unscored(sb=sb)
        except Exception as e:
            logger.warning(f"  could not resolve today's outcomes — {e}")

        lease.release(sb)
        logger.info("Intraday daemon stopped")

        # ── Session end summary ──────────────────────────────────────────
        log_session_end(
            total_cycles=cycle_count,
            total_duration=time.time() - session_start_time,
            entries_taken=engine._entries_taken,
            entry_cap=cfg_int("swing_max_new_per_day", 2),
            exits_executed=total_exits,
            stops_trailed=total_stops_trailed,
            positions_at_close=len(engine.positions),
            unfilled_entries=len(engine._pending_fills) + len(engine._pending_entries),
            unscored_outcomes=unscored_outcomes_count,
            gaps=gaps_summary,
            improvements=improvements_summary,
            scale_outs=getattr(engine, "_session_scale_outs", 0),
            scale_ins=getattr(engine, "_session_scale_ins", 0),
            mtf_blocks=getattr(engine, "_session_mtf_blocks", 0),
            mtf_reduces=getattr(engine, "_session_mtf_reduces", 0),
            ws_last_error=getattr(feed, "last_ws_error", None),
            capital_severity=_cap_sev,
        )


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description="TradeOS v7 — Intraday monitor")
    ap.add_argument("--once", action="store_true", help="one cycle then exit")
    ap.add_argument("--dry", action="store_true", help="force DRY_RUN, no broker writes")
    ap.add_argument("--status", action="store_true", help="print gates and watch list")
    a = ap.parse_args()
    if sys.platform == "win32":
        # This only ever runs interactively on the laptop — the server runs
        # the identical code under systemd, with no console to title. A named
        # window is what makes an ACTIVE/STANDBY handoff something you can
        # watch happen instead of reconstructing from two logs afterwards,
        # which is how the 2026-08-06 lease handoff had to be diagnosed.
        try:
            import ctypes
            ctypes.windll.kernel32.SetConsoleTitleW("LAPTOP - TradeOS Intraday")
        except Exception:
            pass
    if a.status:
        status()
    else:
        main(once=a.once, dry=a.dry)
