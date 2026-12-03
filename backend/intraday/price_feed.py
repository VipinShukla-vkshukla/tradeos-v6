"""
Live prices — KiteTicker websocket, with quote polling as a fallback.

WHY A WEBSOCKET RATHER THAN POLLING
-----------------------------------
Polling /quote every 30s for 40 symbols is 1,200 REST calls a session and still
leaves a 30-second blind spot on every stop. The websocket pushes ticks as they
happen, costs one connection, and does not consume the REST rate limit at all.

WHY POLLING IS STILL HERE
-------------------------
A websocket is a stateful thing on a laptop: wifi drops, the machine sleeps,
Zerodha restarts a server. When it is not connected the system must degrade to
something that still works rather than to nothing — the failure mode that made
the old monitor useless was silently having no prices at all and skipping every
cycle while reporting success.

TICKS UPDATE STATE; A TIMER DECIDES
-----------------------------------
This class only maintains "latest price per symbol". It deliberately does not
call back into decision logic on every tick — see intraday/config.eval_interval_s.
"""

from __future__ import annotations

import sys
import threading
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent))

from loguru import logger
from config import IST, cfg_bool, cfg_float, cfg_int
from intraday.bar_builder import BarBuilder


class PriceFeed:
    """
    Thread-safe latest-price store fed by a websocket or a poller.

    `source` is always truthful about where the numbers came from, because a
    price that is 15 minutes stale and a price that is live must never be
    presented identically — that distinction is the difference between a valid
    stop decision and a wrong one.
    """

    def __init__(self, symbols: list[str]):
        self.symbols = sorted(set(symbols))
        self._px: dict[str, float] = {}
        self._at: dict[str, datetime] = {}
        self._quote: dict[str, dict] = {}
        self._lock = threading.Lock()
        # Minute bars built from this feed's own ticks — see bar_builder.py
        # for why. Independent lock, independent of quote mode: an LTP-only
        # tick still has a price to fold into a bar, just not a volume.
        self._bars = BarBuilder()
        self._ticker = None
        self._connected = False
        self.last_ws_error: str | None = None
        self.last_ws_error_at: datetime | None = None
        self.last_ws_event: str | None = None
        self.last_ws_connected_at: datetime | None = None
        self.last_resubscribe_at: datetime | None = None
        self.last_resubscribe_symbol_count: int = 0
        self._token_to_symbol: dict[int, str] = {}
        self.source = "none"
        self.mode = "ltp"
        self._capture_quote = False
        # "Dirty" symbols — Stage D3, 24-Aug-2026 (intraday/event_core.py).
        # A symbol enters here the moment its price has moved meaningfully
        # since event_core last looked at it, so a consumer running far more
        # often than the 15s/eval_interval_s cycle can react to exactly the
        # names that changed, not the whole watchlist. `_dirty_baseline`
        # holds the price AS OF THE LAST DRAIN, not the last tick — comparing
        # every tick to the immediately-prior one would mark a symbol dirty
        # on ordinary tick-to-tick noise; comparing to "since last actually
        # looked at" is the question that matters for deciding whether to
        # re-run detection early.
        self._dirty: set[str] = set()
        self._dirty_baseline: dict[str, float] = {}
        # 5-level market depth (Kite FULL mode) — Stage D4, 24-Aug-2026.
        # `_depth_symbols` is the CURRENT FULL-mode subset, tracked so
        # set_depth_symbols() can tell "no change" from "something to do"
        # without a redundant set_mode() call every slow tick.
        self._depth: dict[str, dict] = {}
        self._depth_symbols: set[str] = set()
        # WebSocket reconnection state
        self._ws_reconnect_attempts: int = 0
        self._ws_last_reconnect_at: datetime | None = None
        self._ws_reconnect_timer: threading.Timer | None = None

    # ── read side ───────────────────────────────────────────────────────────
    def get(self, symbol: str) -> float | None:
        with self._lock:
            return self._px.get(symbol)

    def all_prices(self) -> dict[str, float]:
        with self._lock:
            return dict(self._px)

    def quote(self, symbol: str) -> dict | None:
        """
        Live day range, volume and average price for one symbol, or None.

        None means "quote mode is off, or this symbol has not ticked yet", and
        the caller must fall back rather than treat absence as zero. A zero
        volume and an unknown volume are different facts and only one of them
        is a reason to refuse a setup.
        """
        with self._lock:
            q = self._quote.get(symbol)
            return dict(q) if q else None

    def depth(self, symbol: str) -> dict | None:
        """
        Live 5-level market depth (Kite FULL mode), Stage D4, 24-Aug-2026.

        None means "no depth yet" — the symbol has never been put in FULL
        mode, or `set_depth_symbols()` only just applied and no FULL tick
        has arrived — NOT "the book is empty". A caller (analysis.
        overlays.depth_ok()) must treat absence as advisory-only, same
        contract as `quote()` above.
        """
        with self._lock:
            d = self._depth.get(symbol)
            return dict(d) if d else None

    def bars(self, symbol: str, since: datetime | None = None) -> list:
        """
        Minute bars for `symbol`, built live from this feed's own tick
        stream — see bar_builder.py for why this exists and what it does
        not replace. Empty until enough ticks have arrived to close at
        least one minute bucket; never raises.
        """
        return self._bars.closed_bars(symbol, since=since)

    def bar_count(self, symbol: str) -> int:
        return self._bars.bar_count(symbol)

    def age_seconds(self, symbol: str) -> float | None:
        with self._lock:
            at = self._at.get(symbol)
        return (datetime.now(IST) - at).total_seconds() if at else None

    def is_price_stale(self, symbol: str, max_age_seconds: int | None = None) -> bool:
        """
        True when this symbol's last price is older than `max_age_seconds`.

        Default threshold comes from `intraday_price_stale_seconds` (120s).
        A symbol never priced at all is stale. Used by the entry path to block
        new entries on stale prices during a websocket outage while still
        allowing exit/stops to be evaluated on the last known price.
        """
        threshold = max_age_seconds if max_age_seconds is not None else cfg_int(
            "intraday_price_stale_seconds", 120)
        with self._lock:
            at = self._at.get(symbol)
        if at is None:
            return True
        return (datetime.now(IST) - at).total_seconds() > threshold

    def stale_symbols(self, max_age_seconds: int | None = None) -> set[str]:
        """
        All symbols whose last price is older than `max_age_seconds`.

        Includes symbols that have never been priced. Returns an empty set
        when the websocket is live and all prices are fresh — callers can
        check `feed.connected` first to avoid the computation entirely.
        """
        threshold = max_age_seconds if max_age_seconds is not None else cfg_int(
            "intraday_price_stale_seconds", 120)
        now = datetime.now(IST)
        stale: set[str] = set()
        with self._lock:
            for sym, at in self._at.items():
                if (now - at).total_seconds() > threshold:
                    stale.add(sym)
        for sym in self.symbols:
            if sym not in self._at:
                stale.add(sym)
        return stale

    def _set(self, symbol: str, price: float) -> None:
        with self._lock:
            self._px[symbol] = price
            self._at[symbol] = datetime.now(IST)
            # DIRTY-MARKING IS O(1) AND STAYS THAT WAY — same "no I/O, no
            # logging" rule on_ticks() itself is built on. A cfg_float() call
            # here would be a dict lookup against the process-wide config
            # cache (already loaded, no I/O) on the websocket thread for
            # every tick of the whole watchlist; kept cheap on purpose, not
            # gated behind a slower path.
            base = self._dirty_baseline.get(symbol)
            if base and base > 0:
                threshold = cfg_float("intraday_event_core_dirty_pct", 0.05)
                if threshold > 0 and abs(price - base) / base * 100.0 >= threshold:
                    self._dirty.add(symbol)
            else:
                # First price ever seen for this symbol — nothing to compare
                # against yet. Seeds the baseline so the NEXT meaningful move
                # is measured from a real prior price, not from zero.
                self._dirty_baseline[symbol] = price

    def drain_dirty(self) -> set[str]:
        """
        Every symbol marked dirty since the last drain, and resets the
        baseline for each to its CURRENT price — the next dirty mark for
        that symbol will be measured from here, not from whatever ticks
        arrived while nobody was draining. Thread-safe: called from the
        main daemon loop while `_set()` keeps running on the websocket
        thread underneath it.
        """
        with self._lock:
            if not self._dirty:
                return set()
            out = set(self._dirty)
            self._dirty.clear()
            for sym in out:
                px = self._px.get(sym)
                if px:
                    self._dirty_baseline[sym] = px
            return out

    @property
    def connected(self) -> bool:
        return self._connected

    def _refresh_capture_flags(self) -> bool:
        """
        Should the socket be carrying quote fields at all?

        True when the feature is on OR the parity harness is armed. Kept as an
        attribute rather than read inside on_ticks so the handler stays a pure
        in-memory update, and recomputed on the slow timer so ARMING PARITY
        MID-SESSION TAKES EFFECT — the first version captured this once at
        connect time, which meant arming it at 12:42 did nothing until the
        daemon was restarted the next morning.

        Returns True when the value changed, so the caller knows to re-issue
        set_mode.
        """
        want = (cfg_bool("intraday_quote_mode_range", False)
                or cfg_bool("intraday_quote_mode_vwap", False)
                or cfg_bool("intraday_quote_parity_log", False))
        changed = want != self._capture_quote
        self._capture_quote = want
        return changed

    # ── websocket ───────────────────────────────────────────────────────────
    def start_websocket(self) -> bool:
        """
        Connect and subscribe. Returns False if it could not start, in which
        case the caller should poll instead.
        """
        try:
            from kiteconnect import KiteTicker
            from config import KITE_API_KEY
            from kite.token_manager import get_access_token
            from kite import kite_client

            token = get_access_token()
            if not token:
                logger.warning("  price_feed: no Kite session — websocket unavailable")
                return False

            # The ticker speaks instrument tokens, not trading symbols.
            kite = kite_client.get_kite()
            if not kite:
                return False
            instruments = kite.ltp([f"NSE:{s}" for s in self.symbols])
            self._token_to_symbol = {
                int(v["instrument_token"]): k.split(":", 1)[1]
                for k, v in (instruments or {}).items()
            }
            if not self._token_to_symbol:
                logger.warning("  price_feed: no instrument tokens resolved")
                return False

            # Seed from the same call so decisions can be made immediately
            # instead of waiting for the first tick on a quiet symbol.
            for k, v in (instruments or {}).items():
                self._set(k.split(":", 1)[1], float(v.get("last_price") or 0))

            # Close any previous ticker before opening a fresh one so a
            # reconnect cannot leave a half-open socket from a 1006 drop.
            if self._ticker:
                try:
                    self._ticker.close()
                except Exception:
                    pass
                self._ticker = None

            ticker = KiteTicker(KITE_API_KEY, token)
            # KiteTicker has built-in reconnect; cap retries and use safe delays.
            try:
                ticker.reconnect_max_tries = cfg_int("kite_ws_reconnect_max_tries", KiteTicker.RECONNECT_MAX_TRIES)
                ticker.reconnect_max_delay = cfg_int("kite_ws_reconnect_max_delay_s", KiteTicker.RECONNECT_MAX_DELAY)
            except Exception:
                pass

            # CAPTURE IS BROADER THAN CONSUMPTION, AND HAS TO BE.
            #
            # The first version tied capture to intraday_quote_mode alone, which
            # made the parity harness unable to ever collect anything: the fields
            # it compares are only captured once the switch it is meant to
            # justify is already on. Arming parity, running a session and finding
            # zero rows was not a quiet failure — it was a guarantee.
            #
            # So the socket subscribes in QUOTE mode when EITHER the feature or
            # the parity log wants it, and `apply_live_quotes` decides separately
            # whether anything acts on what was captured.
            self._refresh_capture_flags()

            def on_ticks(ws, ticks):
                # THE HANDLER DOES NO I/O AND NO LOGGING. Not a style
                # preference — this runs on the websocket thread for every tick
                # of ~95 symbols, and a single logger call or database write in
                # here would back the socket up behind it and make prices late
                # in exactly the fast market where lateness costs money.
                # In-memory writes under one lock, then return.
                for t in ticks:
                    sym = self._token_to_symbol.get(int(t.get("instrument_token", 0)))
                    px = t.get("last_price")
                    if not sym or not px:
                        continue
                    self._set(sym, float(px))
                    # O(1), no I/O — see bar_builder.py. Unconditional (not
                    # gated on _capture_quote below): an LTP-only tick still
                    # has a price worth folding into a bar, it just carries
                    # no volume_traded to size it with. Building bars from
                    # ticks is a strict addition of information either way.
                    self._bars.record_tick(
                        sym, float(px), datetime.now(IST),
                        cum_volume=t.get("volume_traded"))
                    # 5-level market depth — Stage D4, 24-Aug-2026. Deliberately
                    # ABOVE the _capture_quote gate below: _capture_quote is
                    # intraday_quote_mode_range/vwap, a switch about OHLC/VWAP
                    # capture that has nothing to do with FULL mode. Gating
                    # depth capture on it would mean set_depth_symbols() could
                    # successfully put a symbol in FULL mode, real depth-
                    # carrying ticks would arrive, and this handler would still
                    # never store them unless someone separately also armed an
                    # unrelated quote-capture switch — a capture that cannot
                    # capture, found before it ever shipped armed. Only a tick
                    # from a symbol actually in FULL mode carries this key at
                    # all; every other watched symbol's ticks simply have
                    # nothing here. Same O(1), no-I/O rule as bars above — a
                    # plain dict overwrite, not a merge, since depth is
                    # replaced wholesale on every FULL tick, never partial.
                    depth = t.get("depth")
                    if depth:
                        with self._lock:
                            self._depth[sym] = depth
                    # A plain attribute read — no config lookup, no I/O. The flag
                    # is recomputed on the slow timer by _refresh_capture_flags.
                    if not self._capture_quote:
                        continue
                    ohlc = t.get("ohlc") or {}
                    # Only the fields present in this tick are written. QUOTE
                    # ticks carry ohlc and volume; a stray LTP tick does not,
                    # and overwriting a known day range with None would turn a
                    # live field back into an unknown one.
                    q = {}
                    if ohlc:
                        q["day_open"]  = ohlc.get("open")
                        q["day_high"]  = ohlc.get("high")
                        q["day_low"]   = ohlc.get("low")
                        q["prev_close"] = ohlc.get("close")
                    if t.get("volume_traded") is not None:
                        q["volume"] = t.get("volume_traded")
                    if t.get("average_traded_price") is not None:
                        q["vwap"] = t.get("average_traded_price")
                    if q:
                        q["at"] = datetime.now(IST)
                        with self._lock:
                            self._quote.setdefault(sym, {}).update(q)

            def on_connect(ws, response):
                ws.subscribe(list(self._token_to_symbol))
                # MODE_LTP carries only last price, so day range, volume and the
                # exchange's own average price came from a 300-second historical
                # refresh — a breakout at 10:47 judged against a range built at
                # 10:45. MODE_QUOTE carries all of them on the same socket.
                #
                # FULL is still not requested: it adds market depth, which
                # nothing here reads, at a large bandwidth cost.
                #
                # Behind a switch defaulting OFF because the specification
                # requires one session of dual logging before trusting parity —
                # see tools/quote_parity.
                if self._capture_quote:
                    ws.set_mode(ws.MODE_QUOTE, list(self._token_to_symbol))
                    self.mode = "quote"
                else:
                    ws.set_mode(ws.MODE_LTP, list(self._token_to_symbol))
                    self.mode = "ltp"
                self._connected = True
                self.source = "kite_ws"
                self.last_ws_event = "connected"
                self.last_ws_connected_at = datetime.now(IST)
                self.last_ws_error = None
                # Reset reconnection backoff state on successful connection
                self._reset_reconnect_state()
                logger.success(f"  price_feed: websocket connected, "
                               f"{len(self._token_to_symbol)} symbols, mode={self.mode}")

            def on_close(ws, code, reason):
                self._connected = False
                self.last_ws_event = f"closed:{code}"
                logger.warning(f"  price_feed: websocket closed ({code}: {reason})")
                # Schedule immediate reconnection with exponential backoff
                self._schedule_reconnect()

            def on_error(ws, code, reason):
                self._connected = False
                self.last_ws_error = f"{code}: {reason}"
                self.last_ws_error_at = datetime.now(IST)
                self.last_ws_event = "error"
                logger.warning(f"  price_feed: websocket error ({code}: {reason})")
                # Schedule reconnection on error as well
                self._schedule_reconnect()

            ticker.on_ticks = on_ticks
            ticker.on_connect = on_connect
            ticker.on_close = on_close
            ticker.on_error = on_error

            # threaded=True keeps the reconnect loop off the decision thread.
            ticker.connect(threaded=True, disable_ssl_verification=False)
            self._ticker = ticker
            return True

        except Exception as e:
            logger.warning(f"  price_feed: websocket start failed — {e}")
            return False

    def stop(self) -> None:
        try:
            if self._ticker:
                self._ticker.close()
        except Exception:
            pass
        # Cancel any pending reconnection timer
        if self._ws_reconnect_timer:
            self._ws_reconnect_timer.cancel()
            self._ws_reconnect_timer = None
        self._connected = False

    # ── websocket reconnection ───────────────────────────────────────────────
    def _schedule_reconnect(self) -> None:
        """Schedule a websocket reconnection attempt with exponential backoff."""
        if self._ws_reconnect_timer:
            self._ws_reconnect_timer.cancel()

        # Exponential backoff: 5s, 10s, 20s, 40s, 60s (capped)
        base_delay = 5
        max_delay = 60
        delay = min(base_delay * (2 ** self._ws_reconnect_attempts), max_delay)

        self._ws_last_reconnect_at = datetime.now(IST)
        logger.info(f"  price_feed: scheduling websocket reconnect in {delay}s "
                    f"(attempt {self._ws_reconnect_attempts + 1})")

        self._ws_reconnect_timer = threading.Timer(delay, self._attempt_reconnect)
        self._ws_reconnect_timer.daemon = True
        self._ws_reconnect_timer.start()

    def _attempt_reconnect(self) -> None:
        """Attempt to reconnect the websocket. Called by timer."""
        self._ws_reconnect_timer = None
        self._ws_reconnect_attempts += 1

        # Cap attempts to avoid infinite looping; run.py also retries on slow timer
        if self._ws_reconnect_attempts > 10:
            logger.warning(f"  price_feed: max reconnection attempts reached "
                           f"({self._ws_reconnect_attempts}), giving up until slow timer")
            return

        try:
            from kite import kite_client
            kite = kite_client.get_kite()
            if kite and self.start_websocket():
                logger.success("  price_feed: websocket reconnected successfully")
                self._ws_reconnect_attempts = 0  # Reset on success
                return
            else:
                logger.warning("  price_feed: reconnection failed (no Kite session or start failed)")
        except Exception as e:
            logger.warning(f"  price_feed: reconnection attempt failed: {e}")

        # Schedule next attempt
        self._schedule_reconnect()

    def _reset_reconnect_state(self) -> None:
        """Call when websocket connects successfully to reset backoff state."""
        self._ws_reconnect_attempts = 0
        if self._ws_reconnect_timer:
            self._ws_reconnect_timer.cancel()
            self._ws_reconnect_timer = None

    # ── fallback ────────────────────────────────────────────────────────────
    def poll_once(self) -> int:
        """
        Refresh every symbol over REST. Used when the websocket is down.

        Falls through Kite -> yfinance rather than giving up, because a delayed
        price still supports a stop decision while no price supports none. The
        source string records which, so nothing downstream can mistake a 15
        minute old print for a live one.
        """
        try:
            from analysis.trade_decision import fetch_live_prices
            prices, source = fetch_live_prices(self.symbols)
            for s, p in (prices or {}).items():
                self._set(s, float(p))
            if prices:
                self.source = source
            return len(prices or {})
        except Exception as e:
            logger.warning(f"  price_feed: poll failed — {e}")
            return 0

    def resubscribe(self, symbols: list[str]) -> None:
        """Track a changed watch list without tearing down the connection."""
        new = sorted(set(symbols))
        if new == self.symbols:
            return
        self.symbols = new
        self.last_resubscribe_at = datetime.now(IST)
        self.last_resubscribe_symbol_count = len(new)
        if self._connected and self._ticker:
            try:
                from kite import kite_client
                kite = kite_client.get_kite()
                instruments = kite.ltp([f"NSE:{s}" for s in new]) if kite else {}
                tokens = {int(v["instrument_token"]): k.split(":", 1)[1]
                          for k, v in (instruments or {}).items()}
                self._token_to_symbol = tokens
                self._ticker.subscribe(list(tokens))
                # Resubscribing must not silently drop back to LTP. The
                # universe is rebuilt on the slow timer, so a mode reset here
                # would quietly disable quote fields mid-session and every
                # consumer would fall back without anything saying so.
                #
                # This is also where a mid-session change to either switch takes
                # effect: the daemon calls resubscribe on the same 300s timer
                # that re-reads config, so arming the parity log is live within
                # one slow tick rather than at the next restart.
                if self._refresh_capture_flags():
                    logger.info(f"  price_feed: switching to "
                                f"{'QUOTE' if self._capture_quote else 'LTP'} mode")
                self.mode = "quote" if self._capture_quote else "ltp"
                mode = (self._ticker.MODE_QUOTE if self.mode == "quote"
                        else self._ticker.MODE_LTP)
                self._ticker.set_mode(mode, list(tokens))
                logger.info(f"  price_feed: resubscribed to {len(tokens)} symbols")
            except Exception as e:
                logger.warning(f"  price_feed: resubscribe failed — {e}")

    def set_depth_symbols(self, symbols: list[str]) -> None:
        """
        Put exactly `symbols` in Kite's FULL (depth) mode; every other
        currently-watched symbol stays at the connection's baseline mode
        (LTP/QUOTE). Stage D4, 24-Aug-2026.

        SELF-CONTAINED — does NOT rely on resubscribe() having just run.
        resubscribe() only re-applies mode when the watch LIST itself
        changed (`if new == self.symbols: return`), but the depth-worthy
        subset (positions + the live universe, `IntradayEngine.context_
        symbols()`) can change composition on its own faster cadence
        without the overall watch list changing at all. Diffs against the
        CURRENT depth set so a symbol dropped from it is explicitly
        reverted to baseline mode and its now-stale depth dropped, rather
        than left in FULL (and its book quietly aging) indefinitely.

        Kite's per-connection instrument ceiling (3,000, verified live
        23-Aug-2026) applies identically regardless of mode — this is
        NOT competing for a smaller FULL-mode-specific budget, only for
        the bandwidth of richer per-tick payloads, which is why this
        stays scoped to context_symbols() (~40-120 names) rather than
        the whole bench.

        GATED ON intraday_depth_mode_enabled, not just at the run.py call
        site — this is the one call that actually asks Kite for FULL mode,
        and gating only the caller would still leave a symbol stuck in
        FULL mode forever if the switch were ever turned off mid-session.
        Treating a disabled switch as "the desired depth set is empty"
        instead of returning early reuses the same revert-to-baseline path
        below, so flipping the switch off actively un-asks for depth
        rather than merely stopping new asks.
        """
        if not cfg_bool("intraday_depth_mode_enabled", False):
            symbols = []
        if not self._connected or not self._ticker:
            return
        new = set(symbols) & set(self._token_to_symbol.values())
        if new == self._depth_symbols:
            return
        added = new - self._depth_symbols
        removed = self._depth_symbols - new
        try:
            sym_to_token = {v: k for k, v in self._token_to_symbol.items()}
            if added:
                tokens = [sym_to_token[s] for s in added if s in sym_to_token]
                if tokens:
                    self._ticker.set_mode(self._ticker.MODE_FULL, tokens)
            if removed:
                base_mode = (self._ticker.MODE_QUOTE if self.mode == "quote"
                            else self._ticker.MODE_LTP)
                tokens = [sym_to_token[s] for s in removed if s in sym_to_token]
                if tokens:
                    self._ticker.set_mode(base_mode, tokens)
                    with self._lock:
                        for s in removed:
                            self._depth.pop(s, None)
            self._depth_symbols = new
            logger.info(f"  price_feed: depth (FULL) mode on {len(new)} symbol(s)")
        except Exception as e:
            logger.warning(f"  price_feed: set_depth_symbols failed — {e}")
