"""Tests for the Layer 2 local read-through cache.

Offline only: uses a FakeSB, never touches Supabase.
"""
import os
import sys
import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from cache import local_cache as lc


class _NotFake:
    def __init__(self, q):
        self._q = q
    def is_(self, *a, **k):
        return self._q


class _FakeQuery:
    def __init__(self, rows):
        self._rows = rows
        self.not_ = _NotFake(self)
    def select(self, *a, **k):
        return self
    def eq(self, *a, **k):
        return self
    def gte(self, *a, **k):
        return self
    def gt(self, *a, **k):
        return self
    def lt(self, *a, **k):
        return self
    def lte(self, *a, **k):
        return self
    def in_(self, *a, **k):
        return self
    def is_(self, *a, **k):
        return self
    def order(self, *a, **k):
        return self
    def limit(self, *a, **k):
        return self
    def range(self, *a, **k):
        return self
    def insert(self, *a, **k):
        return self
    def update(self, *a, **k):
        return self
    def upsert(self, *a, **k):
        return self
    def delete(self, *a, **k):
        return self
    def execute(self):
        class R:
            data = self._rows
            count = len(self._rows)
        return R()


class _FakeSB:
    def __init__(self, rows):
        self._rows = rows
    def table(self, name):
        q = _FakeQuery(list(self._rows.get(name, [])))
        # attach table name for sync
        q._table = name
        return q
    def rpc(self, *a, **k):
        return None


def test_apply_filters_eq():
    rows = [{"a": 1}, {"a": 2}, {"a": 1}]
    out = lc._apply_filters(rows, [("eq", "a", 1)])
    assert len(out) == 2


def test_apply_filters_gte_lt():
    rows = [{"x": 1}, {"x": 5}, {"x": 10}]
    out = lc._apply_filters(rows, [("gte", "x", 5), ("lt", "x", 10)])
    assert [r["x"] for r in out] == [5]


def test_apply_filters_in():
    rows = [{"s": "A"}, {"s": "B"}, {"s": "C"}]
    out = lc._apply_filters(rows, [("in", "s", ["A", "C"])])
    assert [r["s"] for r in out] == ["A", "C"]


def test_project():
    rows = [{"a": 1, "b": 2}, {"a": 3, "b": 4}]
    out = lc._project(rows, "a")
    assert out == [{"a": 1}, {"a": 3}]


def test_builder_chain_returns_rows_from_fake():
    # Allowlist contains stock_data_daily; force flag on via env
    os.environ["TRADEOS_LOCAL_CACHE"] = "1"
    try:
        # inject a fake real client by monkeypatching _real_sb
        fake = _FakeSB({"stock_data_daily": [{"id": 1, "date": "2026-12-02", "v": 5},
                                             {"id": 2, "date": "2026-12-02", "v": 7}]})
        orig = lc._real_sb
        lc._real_sb = lambda: fake
        # clear cache
        try:
            c = lc._conn_get()
            c.execute("DELETE FROM cache_blob")
            c.commit()
        except Exception:
            pass
        b = lc._Builder(None, "stock_data_daily")
        b._client = None
        # rebuild using CachedClient path manually
        cc = lc.CachedClient(fake)
        bb = cc.table("stock_data_daily").select("*").eq("date", "2026-12-02")
        resp = bb.execute()
        assert [r["v"] for r in resp.data] == [5, 7]
        # second call should hit cache (no new fetch needed; fake unchanged)
        bb2 = cc.table("stock_data_daily").select("*").eq("date", "2026-12-02")
        resp2 = bb2.execute()
        assert [r["v"] for r in resp2.data] == [5, 7]
    finally:
        lc._real_sb = orig
        os.environ.pop("TRADEOS_LOCAL_CACHE", None)
        lc._invalidate_flag_cache()


def test_flag_off_delegates():
    os.environ.pop("TRADEOS_LOCAL_CACHE", None)
    lc._invalidate_flag_cache()
    # _sys_config not set -> flag off
    import config
    config._sys_config = None
    assert lc._flag_on() is False


def test_unsupported_operator_falls_through():
    # not_is is unsupported -> should call _replay_live (fake execute)
    os.environ["TRADEOS_LOCAL_CACHE"] = "1"
    try:
        fake = _FakeSB({"stock_data_daily": [{"id": 1, "x": None}]})
        orig = lc._real_sb
        lc._real_sb = lambda: fake
        lc._invalidate_flag_cache()
        # force flag on via env (already set)
        cc = lc.CachedClient(fake)
        bb = cc.table("stock_data_daily").select("*").not_.is_("x", "null")
        # _execute_read sees not_is -> _replay_live -> fake.execute()
        resp = bb.execute()
        assert resp.data == [{"id": 1, "x": None}]
    finally:
        lc._real_sb = orig
        os.environ.pop("TRADEOS_LOCAL_CACHE", None)
        lc._invalidate_flag_cache()


def test_write_invalidates_cache():
    os.environ["TRADEOS_LOCAL_CACHE"] = "1"
    try:
        fake = _FakeSB({"master_shortlist": [{"id": 1, "date": "2026-12-02", "sym": "A"}]})
        orig = lc._real_sb
        lc._real_sb = lambda: fake
        lc._invalidate_flag_cache()
        cc = lc.CachedClient(fake)
        # prime cache
        r1 = cc.table("master_shortlist").select("*").execute()
        assert len(r1.data) == 1
        # write -> invalidate
        cc.table("master_shortlist").insert({"id": 2, "date": "2026-12-02", "sym": "B"}).execute()
        # cache cleared; next read re-syncs from fake (still 1 row since fake unchanged)
        r2 = cc.table("master_shortlist").select("*").execute()
        assert r2.data is not None
    finally:
        lc._real_sb = orig
        os.environ.pop("TRADEOS_LOCAL_CACHE", None)
        lc._invalidate_flag_cache()


class _CountQuery:
    """PostgREST-faithful fake: the count header exists only when requested."""

    def __init__(self, rows):
        self._rows = rows
        self._count_requested = False

    def select(self, *a, **k):
        self._count_requested = k.get("count") == "exact"
        return self

    def eq(self, *a, **k):
        return self

    def gte(self, *a, **k):
        return self

    def limit(self, *a, **k):
        return self

    def range(self, *a, **k):
        return self

    def order(self, *a, **k):
        return self

    def execute(self):
        class R:
            data = list(self._rows)
            count = len(self._rows) if self._count_requested else None
        return R()


class _CountFakeSB:
    def __init__(self, rows_by_table):
        self._rows_by_table = rows_by_table

    def table(self, name):
        return _CountQuery(self._rows_by_table.get(name, []))

    def rpc(self, *a, **k):
        return None


def test_passthrough_preserves_count_exact():
    """A non-allowlisted table must return the same count as the real client.

    Regression: _replay_live() used to drop count="exact", so C01's
    `.count or 0` turned 497 real rows into 0 and halted the pipeline.
    """
    os.environ["TRADEOS_LOCAL_CACHE"] = "1"
    fake = _CountFakeSB({"chartink_raw_data": [{"id": i} for i in range(497)]})
    orig = lc._real_sb
    lc._real_sb = lambda: fake
    lc._invalidate_flag_cache()
    try:
        # the fake itself is faithful: no header request -> no count
        assert fake.table("chartink_raw_data").select("id").execute().count is None
        assert fake.table("chartink_raw_data").select("id", count="exact").execute().count == 497

        cached = lc.CachedClient(fake)
        r = (cached.table("chartink_raw_data")
                   .select("id", count="exact")
                   .eq("date", "2026-12-02").execute())
        assert r.count == 497, "count='exact' lost on the passthrough path"
        assert len(r.data) == 497

        # allowlisted tables keep their locally-computed count (unaffected)
        fake2 = _CountFakeSB({"master_shortlist": [{"id": 1}, {"id": 2}]})
        lc._real_sb = lambda: fake2
        c = lc._conn_get()
        c.execute("DELETE FROM cache_blob WHERE table_name='master_shortlist'")
        c.commit()
        rc = lc.CachedClient(fake2).table("master_shortlist").select("id", count="exact").execute()
        assert rc.count == 2
    finally:
        lc._real_sb = orig
        os.environ.pop("TRADEOS_LOCAL_CACHE", None)
        lc._invalidate_flag_cache()


def test_every_cache_map_key_is_a_cached_table():
    """A stale entry is how executed_at survived: nothing checked the maps agree."""
    assert set(lc.WATERMARK_COL) <= set(lc.ALLOWED)
    assert set(lc.APPEND_DATE_COL) <= set(lc.ALLOWED)
    assert set(lc.APPEND_DATE_WINDOW) <= set(lc.ALLOWED)


def test_allocation_decisions_date_column_exists_in_its_migration():
    """
    The column hardcoded for the append sync must be one the table really has.

    This is the check that was missing when APPEND_DATE_COL named `executed_at`
    on allocation_decisions: the query failed on every sync, the exception was
    swallowed, and the cache served stale rows indefinitely.
    """
    import re
    from pathlib import Path

    migration = (Path(__file__).parent.parent / "db" / "migrations"
                 / "041_allocation_decisions.sql")
    sql = migration.read_text(encoding="utf-8")
    col = lc.APPEND_DATE_COL["allocation_decisions"]
    assert re.search(rf"\b{re.escape(col)}\b", sql), (
        f"local_cache syncs allocation_decisions by '{col}', which the "
        f"migration does not define")


class _MutableQuery:
    """PostgREST-faithful enough to prove update visibility: honours
    eq/gt/gte/in, order, range and mutates rows on update()."""

    def __init__(self, rows, sb=None):
        self._rows = rows
        self._sb = sb
        self._filters = []
        self._order = []
        self._range = None
        self._payload = None
        self._write = None

    def select(self, *a, **k):
        return self

    def eq(self, col, val):
        self._filters.append(("eq", col, val))
        return self

    def gt(self, col, val):
        self._filters.append(("gt", col, val))
        return self

    def gte(self, col, val):
        self._filters.append(("gte", col, val))
        return self

    def in_(self, col, vals):
        self._filters.append(("in", col, vals))
        return self

    def order(self, col, desc=False):
        self._order.append((col, desc))
        return self

    def range(self, a, b):
        self._range = (a, b)
        return self

    def limit(self, n):
        self._range = (0, n - 1)
        return self

    def update(self, payload, **kwargs):
        self._payload, self._write = payload, "update"
        if self._sb is not None:
            # Record the PostgREST options the cache proxy forwarded.
            self._sb.last_update_kwargs = kwargs
        return self

    def insert(self, payload):
        self._payload, self._write = payload, "insert"
        return self

    @staticmethod
    def _coerce(val, sample):
        # The watermark is stored as text ("1"); PostgREST compares it as a
        # query string, so coerce to the row's own type before comparing.
        if sample is None:
            return val
        try:
            return type(sample)(val)
        except Exception:
            return val

    def _matching(self):
        out = list(self._rows)
        for op, col, val in self._filters:
            if op == "eq":
                out = [r for r in out if r.get(col) == val]
            elif op == "gt":
                out = [r for r in out
                       if r.get(col) is not None and r.get(col) > self._coerce(val, r.get(col))]
            elif op == "gte":
                out = [r for r in out
                       if r.get(col) is not None and r.get(col) >= self._coerce(val, r.get(col))]
            elif op == "in":
                out = [r for r in out if r.get(col) in val]
        for col, desc in reversed(self._order):
            out.sort(key=lambda r: r.get(col), reverse=desc)
        return out

    def execute(self):
        if self._write == "update":
            for r in self._matching():
                r.update(self._payload)
            payload, self._write = self._payload, None
            class _R:
                data = [payload]
            return _R()
        if self._write == "insert":
            self._rows.append(self._payload)
            payload, self._write = self._payload, None
            class _R:
                data = [payload]
            return _R()
        rows = self._matching()
        if self._range is not None:
            rows = rows[self._range[0]:self._range[1] + 1]
        class _R:
            data = rows
            count = None
        return _R()


class _MutableFakeSB:
    def __init__(self, rows_by_table):
        self._rows_by_table = rows_by_table
        #: kwargs of the last update() the cache proxy forwarded to the client.
        self.last_update_kwargs: dict = {}

    def table(self, name):
        return _MutableQuery(self._rows_by_table.setdefault(name, []), self)


def test_append_table_update_is_visible_after_write():
    """Step 19 updates ai_conviction_reason on EXISTING signal_log rows.

    The append cache syncs by id watermark, so before the fix the pre-update
    row stayed cached forever and C14 reported "0/N BUY signals enriched"
    minutes after the enrichment had committed (2026-12-09 and 2026-12-04).
    """
    os.environ["TRADEOS_LOCAL_CACHE"] = "1"
    today = lc._today()
    fake = _MutableFakeSB({"signal_log": [
        {"id": 1, "date": today, "symbol": "AAA", "ai_conviction_reason": None},
    ]})
    orig = lc._real_sb
    lc._real_sb = lambda: fake
    lc._invalidate_flag_cache()
    try:
        c = lc._conn_get()
        c.execute("DELETE FROM cache_blob WHERE table_name='signal_log'")
        c.commit()

        cc = lc.CachedClient(fake)
        # Prime the cache the way any pre-enrichment read does.
        r1 = cc.table("signal_log").select("*").eq("date", today).execute()
        assert r1.data[0]["ai_conviction_reason"] is None

        # The enrichment write: same row id, new column value. `returning`
        # is the PostgREST option the daemon's hot position writes now pass;
        # the proxy must forward it rather than silently dropping it.
        cc.table("signal_log").update({"ai_conviction_reason": "thesis"},
                                      returning="minimal").eq("id", 1).execute()
        assert fake.last_update_kwargs.get("returning") == "minimal", (
            "the cache proxy dropped a PostgREST option the caller asked for")

        # The next reader must see the update, not the cached pre-update row.
        r2 = cc.table("signal_log").select("*").eq("date", today).execute()
        assert r2.data[0]["ai_conviction_reason"] == "thesis"
    finally:
        lc._real_sb = orig
        os.environ.pop("TRADEOS_LOCAL_CACHE", None)
        lc._invalidate_flag_cache()
        c = lc._conn_get()
        c.execute("DELETE FROM cache_blob WHERE table_name='signal_log'")
        c.commit()
