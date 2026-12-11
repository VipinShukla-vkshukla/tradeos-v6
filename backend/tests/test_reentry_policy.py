"""
Same-day re-entry policy (11-Dec-2026).

WHAT THIS CATCHES
-----------------
Swing had no same-day re-entry block at all: LENSKART was stopped at
11:40:54 and re-bought at 11:41:21. Intraday had a blanket after-loss block,
even though the measured same-framework second legs are mixed (6 cases,
second leg +0.50R avg vs -0.08R first). These pin the policy that replaces
both: swing blocks after a stop outright; intraday allows a retry only after
time, a reclaim, the retry count and the day's loss cap, and at reduced size.
"""

from __future__ import annotations

from datetime import datetime

from config import IST

_NOW = IST.localize(datetime(2026, 12, 11, 12, 0))


def _row(**kw):
    base = {"id": 1, "symbol": "X", "exit_reason": "STOP_LOSS_HIT",
            "r_multiple": -0.5, "exit_price": 100.0,
            "closed_at": "2026-12-11T11:30:00+05:30", "direction": "LONG"}
    base.update(kw)
    return base


def test_no_prior_leg_allows_full_size():
    from control.reentry_policy import reentry_verdict
    ok, why, mult = reentry_verdict([], ltp=101.0, now=_NOW)
    assert ok and mult == 1.0, (ok, why, mult)


def test_a_non_stop_close_is_a_new_trade_not_a_retry():
    from control.reentry_policy import reentry_verdict
    ok, why, mult = reentry_verdict(
        [_row(exit_reason="TARGET_HIT", r_multiple=1.2)], ltp=50.0, now=_NOW)
    assert ok and mult == 1.0, (ok, why, mult)


def test_too_soon_after_a_stop_is_refused():
    from control.reentry_policy import reentry_verdict
    ok, why, mult = reentry_verdict(
        [_row(closed_at="2026-12-11T11:50:00+05:30")], ltp=101.0,
        min_minutes=30, now=_NOW)
    assert not ok and mult == 0.0
    assert "min since the stop" in why


def test_no_reclaim_of_the_stopped_level_is_refused():
    from control.reentry_policy import reentry_verdict
    ok, why, mult = reentry_verdict([_row()], ltp=99.0, now=_NOW)
    assert not ok and mult == 0.0
    assert "reclaimed" in why


def test_reclaim_after_time_allows_half_size():
    from control.reentry_policy import reentry_verdict
    ok, why, mult = reentry_verdict([_row()], ltp=101.0, now=_NOW,
                                    min_minutes=30, size_mult=0.5)
    assert ok and mult == 0.5, (ok, why, mult)
    assert "retry after" in why


def test_short_reclaims_downward():
    from control.reentry_policy import reentry_verdict
    row = _row(direction="SHORT")
    ok, _why, _mult = reentry_verdict([row], ltp=99.0, direction="SHORT", now=_NOW)
    assert ok
    ok, why, _mult = reentry_verdict([row], ltp=101.0, direction="SHORT", now=_NOW)
    assert not ok and "short" in why


def test_retry_count_is_capped():
    from control.reentry_policy import reentry_verdict
    rows = [_row(closed_at="2026-12-11T10:00:00+05:30"),
            _row(id=2, closed_at="2026-12-11T11:00:00+05:30")]
    ok, why, mult = reentry_verdict(rows, ltp=101.0, max_retries=1, now=_NOW)
    assert not ok and mult == 0.0
    assert "retried" in why


def test_the_days_loss_cap_wins_even_after_time_and_reclaim():
    from control.reentry_policy import reentry_verdict
    ok, why, mult = reentry_verdict([_row(r_multiple=-1.8)], ltp=101.0,
                                    max_day_loss_r=1.5, now=_NOW)
    assert not ok and mult == 0.0
    assert "cap" in why


def test_missing_stop_price_is_refused_when_a_reclaim_is_required():
    from control.reentry_policy import reentry_verdict
    ok, why, _mult = reentry_verdict([_row(exit_price=None)], ltp=101.0, now=_NOW)
    assert not ok and "cannot confirm" in why


def test_closed_today_is_cached_then_refetched_after_clearing():
    from intraday.engine import IntradayEngine

    class _Q:
        def __init__(self, rows): self.rows = rows
        def select(self, *a, **k): return self
        def eq(self, *a, **k): return self
        def execute(self):
            from types import SimpleNamespace
            return SimpleNamespace(data=self.rows)

    class _SB:
        def __init__(self): self.calls = []
        def table(self, name):
            self.calls.append(name)
            return _Q([{"symbol": "X", "r_multiple": -0.5}]
                      if name == "closed_positions" else [])

    eng = IntradayEngine.__new__(IntradayEngine)
    eng.sb = _SB()
    assert eng._closed_today("SWING")
    assert eng._closed_today("SWING")
    assert eng.sb.calls.count("closed_positions") == 1, (
        "second read inside the TTL must not hit Supabase")
    eng._closed_today_cache.clear()
    eng._closed_today("SWING")
    assert eng.sb.calls.count("closed_positions") == 2, (
        "an exit clears the cache, so the next read is fresh")


TESTS = [
    ("no prior leg allows full size", test_no_prior_leg_allows_full_size),
    ("a non-stop close is a new trade", test_a_non_stop_close_is_a_new_trade_not_a_retry),
    ("too soon after a stop is refused", test_too_soon_after_a_stop_is_refused),
    ("no reclaim of the stopped level is refused",
     test_no_reclaim_of_the_stopped_level_is_refused),
    ("reclaim after time allows half size", test_reclaim_after_time_allows_half_size),
    ("short reclaims downward", test_short_reclaims_downward),
    ("retry count is capped", test_retry_count_is_capped),
    ("the day's loss cap wins", test_the_days_loss_cap_wins_even_after_time_and_reclaim),
    ("missing stop price is refused", test_missing_stop_price_is_refused_when_a_reclaim_is_required),
    ("closed today is cached then refetched", test_closed_today_is_cached_then_refetched_after_clearing),
]
