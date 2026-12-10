"""
intraday/engine.py::load_state() caches the candidate read for a bounded TTL.

WHY THIS EXISTS
----------------
load_state() runs on run.py's 300 s slow timer and used to read
signal_output_daily twice per tick: a date probe, then every column of every
plan for that date. The plans are written by the evening snapshot and nothing
in the intraday process writes them, so 288 re-downloads a day bought no
freshness. The cache is deliberately TTL-bounded rather than session-long:
another process can still update rows mid-session (outcomes.py,
final_snapshot.py), so the daemon re-reads at least every
intraday_candidates_cache_ttl_s (default 1800). Setting it to 0 restores the
old read-every-tick behaviour exactly.
"""

from __future__ import annotations

from tests import cfg_ctx


class _Query:
    """Just enough of the Supabase builder for load_state(): select/order/
    limit/eq/in_, with signal_output_daily's reads counted."""

    def __init__(self, db, name):
        self.db, self.name = db, name
        self.cols = None

    def select(self, *a, **k):
        self.cols = a[0] if a else "*"
        return self

    def order(self, *a, **k):
        return self

    def limit(self, *a, **k):
        return self

    def eq(self, *a, **k):
        return self

    def in_(self, *a, **k):
        return self

    def execute(self):
        if self.name == "open_positions":
            return type("R", (), {"data": []})()
        if self.name == "signal_output_daily":
            self.db.sod_reads.append(self.cols)
            if self.cols == "date":
                return type("R", (), {"data": [{"date": "2026-12-10"}]})()
            return type("R", (), {"data": [{"symbol": "AAA"}]})()
        return type("R", (), {"data": []})()


class _DB:
    def __init__(self):
        self.sod_reads: list[str] = []

    def table(self, name):
        return _Query(self, name)


def _engine(db):
    from intraday.engine import IntradayEngine
    eng = IntradayEngine(sb=db)
    eng._policy = {}   # skip the live policy/regime reads
    return eng


def test_second_load_state_within_ttl_does_not_reread_plans():
    with cfg_ctx({"intraday_candidates_cache_ttl_s": "1800"}):
        db = _DB()
        eng = _engine(db)
        eng.load_state()
        assert len(db.sod_reads) == 2, db.sod_reads   # date probe + rows
        kept = eng.candidates
        eng.load_state()
        assert len(db.sod_reads) == 2, (
            f"a second tick inside the TTL must not touch signal_output_daily, "
            f"got: {db.sod_reads}")
        assert eng.candidates == kept


def test_ttl_zero_restores_read_every_tick():
    with cfg_ctx({"intraday_candidates_cache_ttl_s": "0"}):
        db = _DB()
        eng = _engine(db)
        eng.load_state()
        eng.load_state()
        assert len(db.sod_reads) == 4, db.sod_reads


def test_expired_ttl_rereads():
    with cfg_ctx({"intraday_candidates_cache_ttl_s": "1800"}):
        db = _DB()
        eng = _engine(db)
        eng.load_state()
        eng._candidates_cached_at -= 1801
        eng.load_state()
        assert len(db.sod_reads) == 4, db.sod_reads


TESTS = [
    ("second tick inside the TTL does not re-read plans",
     test_second_load_state_within_ttl_does_not_reread_plans),
    ("ttl=0 restores read-every-tick", test_ttl_zero_restores_read_every_tick),
    ("expired TTL re-reads", test_expired_ttl_rereads),
]
