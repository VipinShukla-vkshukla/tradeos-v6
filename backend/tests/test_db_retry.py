"""
config.db_retry() — bounded retry for transient Supabase transport drops.

WHY THIS EXISTS
---------------
On 2026-12-10 the daemon logged repeated "Server disconnected" /
"ConnectionTerminated" errors on Supabase reads: candidate loads, pending
entry rows, correlation caches. Those reads were single-shot, so one dropped
HTTP/2 stream meant the caller silently continued with an EMPTY list. For open
positions that means the exit ladder watches nothing; for pending entries it
can re-submit an entry whose row it could not read.

These tests pin the shape: transient errors retry, non-transient errors fail
immediately, and the last error is re-raised once attempts are exhausted.
"""

from __future__ import annotations

from config import db_retry


def test_transient_error_is_retried_then_succeeds():
    calls = {"n": 0}

    def flaky():
        calls["n"] += 1
        if calls["n"] < 3:
            raise RuntimeError("Server disconnected")
        return "ok"

    assert db_retry(flaky, attempts=3, base_delay=0) == "ok"
    assert calls["n"] == 3


def test_non_transient_error_is_not_retried():
    calls = {"n": 0}

    def broken():
        calls["n"] += 1
        raise RuntimeError("column does not exist")

    try:
        db_retry(broken, attempts=3, base_delay=0)
    except RuntimeError as e:
        assert "column does not exist" in str(e)
    else:
        raise AssertionError("a schema error must propagate")
    assert calls["n"] == 1, (
        f"a non-transient error must fail on the first attempt, got "
        f"{calls['n']} attempts")


def test_last_transient_error_is_reraised_after_attempts():
    calls = {"n": 0}

    def always_down():
        calls["n"] += 1
        raise ConnectionError("connection reset by peer")

    try:
        db_retry(always_down, attempts=3, base_delay=0)
    except ConnectionError:
        pass
    else:
        raise AssertionError("exhausted retries must re-raise the last error")
    assert calls["n"] == 3


def test_correlation_read_survives_one_dropped_connection():
    """The real call site: a transient drop must not silently empty the
    correlation matrix for the rest of the allocation run."""
    from types import SimpleNamespace
    from unittest.mock import patch
    from swing.brain import engine_groups as eg

    calls = {"n": 0}

    class _Q:
        def select(self, *a, **k): return self
        def eq(self, *a, **k): return self
        def gte(self, *a, **k): return self
        def lte(self, *a, **k): return self
        def order(self, *a, **k): return self
        def range(self, *a, **k): return self

        def execute(self):
            calls["n"] += 1
            if calls["n"] == 1:
                raise RuntimeError("Server disconnected")
            return SimpleNamespace(data=[])

    class _SB:
        def table(self, name): return _Q()

    group = next((g for g, v in eg.ENGINE_GROUPS.items() if v.get("engines")), None)
    assert group, "no engine group with engines to exercise"
    with patch("config.get_supabase", return_value=_SB()), \
         patch.object(eg, "is_engine_runnable", return_value=True):
        out = eg.get_intra_group_correlation(group, days=60)

    assert out.get("correlation_matrix") == {}
    assert calls["n"] >= 2, (
        f"the first transient drop must be retried, got {calls['n']} call(s)")


TESTS = [
    ("db_retry retries a transient error then succeeds",
     test_transient_error_is_retried_then_succeeds),
    ("db_retry does not retry a schema error",
     test_non_transient_error_is_not_retried),
    ("db_retry re-raises the last transient error",
     test_last_transient_error_is_reraised_after_attempts),
    ("correlation read survives one dropped connection",
     test_correlation_read_survives_one_dropped_connection),
]
