"""Per-run lesson-loop cache + deferred outcome writes (09-Dec-2026).

Background: the lesson confidence loop runs once per closed trade. It used
to issue three Supabase reads per trade (two of them paged over the whole
active lesson set with no date window) plus one UPDATE per matched lesson
(up to 8). On 2026-12-09 `22_post_trade` took 1439s for ~110 trades with AI
disabled, nearly all of it sequential round trips, and the lessons table
grows every day.

This module pins the replacements in `ai/post_trade_analysis.py`:

  1. reads are cached per symbol/sector/scenario for the run, so the same
     lesson set is not paged again for every trade,
  2. the persist loop's dedup read is cached per sector and written through
     by the loop's own updates/inserts, and
  3. outcome updates are buffered and flushed as ONE update per distinct
     lesson, with `_pending_view()` keeping later trades' counters exactly
     what a fresh database read would have returned (including dropping a
     lesson that the run has already retired).

No live database and no AI call: a small in-memory fake stands in for the
Supabase client.
"""

from __future__ import annotations

from types import SimpleNamespace

from tests import cfg_ctx


class _FakeTable:
    """Just enough of the PostgREST builder for the lesson-loop queries."""

    def __init__(self, store, name, counters):
        self._store    = store
        self._name     = name
        self._counters = counters
        self._filters  = []
        self._contains = []
        self._ilike    = []
        self._gte      = []
        self._order    = None
        self._limit    = None
        self._range    = None
        self._patch    = None

    def select(self, *_):
        self._counters["selects"] += 1
        return self

    def eq(self, col, val):
        self._filters.append((col, val))
        return self

    def contains(self, col, val):
        self._contains.append((col, val))
        return self

    def ilike(self, col, val):
        self._ilike.append((col, val))
        return self

    def gte(self, col, val):
        self._gte.append((col, val))
        return self

    def order(self, col, desc=False):
        self._order = (col, desc)
        return self

    def limit(self, n):
        self._limit = n
        return self

    def range(self, lo, hi):
        self._range = (lo, hi)
        return self

    def update(self, patch):
        self._patch = patch
        return self

    def execute(self):
        rows = self._store.get(self._name, [])
        matched = []
        for r in rows:
            if not all(r.get(c) == v for c, v in self._filters):
                continue
            if not all(str(r.get(c) or "") >= str(v) for c, v in self._gte):
                continue
            if any(not set(v) <= set(r.get(c) or []) for c, v in self._contains):
                continue
            if any(str(v).strip("%").lower() not in str(r.get(c) or "").lower()
                   for c, v in self._ilike):
                continue
            matched.append(r)

        if self._patch is not None:
            self._counters["updates"].append(dict(self._patch))
            for r in matched:
                r.update(self._patch)
            return SimpleNamespace(data=[dict(r) for r in matched])

        if self._order:
            col, desc = self._order
            matched.sort(key=lambda r: r.get(col) or "", reverse=desc)
        if self._limit is not None:
            matched = matched[:self._limit]
        if self._range is not None:
            lo, hi = self._range
            matched = matched[lo:hi + 1]
        return SimpleNamespace(data=[dict(r) for r in matched])


class FakeSB:
    def __init__(self, lessons: list[dict]):
        self._store   = {"lessons": [dict(r) for r in lessons]}
        self.counters = {"selects": 0, "updates": []}

    def table(self, name):
        return _FakeTable(self._store, name, self.counters)


def _lesson(id_, sym="AAA", sector="Tech", scenario="Loss/False-Breakout",
            applied=0, worked=0, conf=0.5, source="RULE_BASED") -> dict:
    return {
        "id": id_, "corrective_rule": "Rule: hold AAA while trend intact",
        "scenario_type": scenario,
        "impacted_sector": sector, "times_applied": applied,
        "times_worked": worked, "confidence": conf,
        "scenario_context": f"{sym} TEST grade=C subtype=BREAKOUT_SETUP",
        "source": source, "linked_symbols": [sym], "date": "2026-12-01",
        "is_active": True,
    }


_TRADE = {"symbol": "AAA", "sector": "Tech", "pnl_pct": 2.0,
          "max_favorable_excursion": 3.0}
_CTX = {"signal_type": "BREAKOUT_SETUP"}
_LESSON_DATA = {"scenario_type": "Loss/False-Breakout"}


def test_reads_are_cached_per_symbol_and_sector():
    from ai import post_trade_analysis as pta
    sb = FakeSB([_lesson("L1")])
    pta.reset_lesson_loop_state()

    first = pta._find_applicable_lessons(sb, _TRADE, _CTX, _LESSON_DATA)
    selects_after_first = sb.counters["selects"]
    second = pta._find_applicable_lessons(sb, _TRADE, _CTX, _LESSON_DATA)

    assert [r["id"] for r in first] == ["L1"]
    assert [r["id"] for r in second] == ["L1"]
    assert sb.counters["selects"] == selects_after_first, (
        f"second analysis re-queried lessons "
        f"({selects_after_first} -> {sb.counters['selects']} selects)")


def test_sector_read_is_shared_across_symbols():
    from ai import post_trade_analysis as pta
    sb = FakeSB([_lesson("L1", sym="AAA"), _lesson("L2", sym="BBB")])
    pta.reset_lesson_loop_state()

    pta._find_applicable_lessons(
        sb, {"symbol": "AAA", "sector": "Tech"}, _CTX, _LESSON_DATA)
    after_first = sb.counters["selects"]
    pta._find_applicable_lessons(
        sb, {"symbol": "BBB", "sector": "Tech"}, _CTX, _LESSON_DATA)

    # Second symbol only pays for its own Match 1 read: the sector list and
    # the scenario list are already cached.
    assert sb.counters["selects"] - after_first == 1, (
        f"expected 1 new select for the second symbol, got "
        f"{sb.counters['selects'] - after_first}")


def test_updates_are_buffered_then_flushed_once_per_lesson():
    from ai import post_trade_analysis as pta
    sb = FakeSB([_lesson("L1")])
    pta.reset_lesson_loop_state()
    applicable = pta._find_applicable_lessons(sb, _TRADE, _CTX, _LESSON_DATA)

    loss = {"symbol": "AAA", "pnl_pct": -2.0, "max_favorable_excursion": 3.0}
    pta._update_lesson_outcomes(sb, applicable, _TRADE, {}, {})   # win
    pta._update_lesson_outcomes(sb, applicable, loss, {}, {})     # loss

    assert sb.counters["updates"] == [], "updates must be buffered until flush"
    assert pta._lesson_pending["L1"]["times_applied"] == 2
    assert pta._lesson_pending["L1"]["times_worked"] == 1, (
        "Loss/ rule works on the loss and not on the win")

    flushed = pta.flush_lesson_updates(sb)
    assert flushed == {"updated": 1, "retired": 0, "failed": 0}
    assert len(sb.counters["updates"]) == 1, (
        f"expected ONE update for the lesson, got "
        f"{len(sb.counters['updates'])}")
    row = sb._store["lessons"][0]
    assert (row["times_applied"], row["times_worked"]) == (2, 1)
    assert pta._lesson_pending == {} and pta._lessons_cache == {}


def test_retired_lesson_drops_out_of_later_matches():
    from ai import post_trade_analysis as pta
    sb = FakeSB([_lesson("L1")])
    pta.reset_lesson_loop_state()

    with cfg_ctx({"lesson_retire_min_applications": "1",
                  "lesson_retire_win_rate": "0.9"}):
        applicable = pta._find_applicable_lessons(sb, _TRADE, _CTX, _LESSON_DATA)
        pta._update_lesson_outcomes(sb, applicable, _TRADE, {}, {})
        assert pta._lesson_pending["L1"]["is_active"] is False, (
            "one win on a Loss/ rule is below 0.9 win rate -> retire")

        # The DB row is still is_active=true until flush; the pending view
        # must already hide it, exactly as a fresh read would.
        again = pta._find_applicable_lessons(sb, _TRADE, _CTX, _LESSON_DATA)
        assert again == []

    pta.flush_lesson_updates(sb)
    assert sb._store["lessons"][0]["is_active"] is False


def test_pending_view_overrides_cached_counters():
    from ai import post_trade_analysis as pta
    pta.reset_lesson_loop_state()
    row = {"id": "L1", "times_applied": 3, "times_worked": 1, "confidence": 0.33}
    assert pta._pending_view(row) is row, "untouched lesson passes through"

    pta._lesson_pending["L1"] = {"times_applied": 4, "times_worked": 2,
                                 "confidence": 0.5, "is_active": True}
    view = pta._pending_view(row)
    assert (view["times_applied"], view["times_worked"],
            view["confidence"]) == (4, 2, 0.5)
    assert row["times_applied"] == 3, "cached row must not be mutated"

    pta._lesson_pending["L1"]["is_active"] = False
    assert pta._pending_view(row) is None
    pta.reset_lesson_loop_state()


def test_existing_lessons_read_is_cached_and_written_through():
    from ai import post_trade_analysis as pta
    sb = FakeSB([_lesson("L1")])
    pta.reset_lesson_loop_state()

    # "BREAKOUT_SETUP" appears in scenario_context but is NOT the lesson's
    # scenario_type: matching it used to return L1, which meant the dedup
    # filter was matching prose, not the column.
    assert pta.load_existing_lessons(sb, "TEST", "Tech", "BREAKOUT_SETUP") == []

    first = pta.load_existing_lessons(sb, "TEST", "Tech", "Loss/False-Breakout")
    selects_after_first = sb.counters["selects"]
    second = pta.load_existing_lessons(sb, "TEST", "Tech", "Loss/False-Breakout")
    assert [r["id"] for r in first] == [r["id"] for r in second] == ["L1"]
    assert sb.counters["selects"] == selects_after_first, (
        "second dedup read for the same sector must come from the run cache")

    # A dedup hit updates the row in the DB *and* in the cached list, so the
    # next trade's dedup check sees the incremented counters.
    duplicate = {"corrective_rule": "Rule: hold AAA while trend intact"}
    assert pta.handle_lesson_dedup(sb, duplicate, second) is True
    assert second[0]["times_applied"] == 1
    assert sb._store["lessons"][0]["times_applied"] == 1


def test_short_symbol_strategy_prefix_still_skips():
    """National-UM case, 10-Dec-2026: 'NATIONALUM GAP' is 14 chars, the stored
    context 'NATIONALUM GAP grade=C ...' is longer. Comparing truncated
    20-char strings for equality never matched, so every rerun re-analysed
    every trade and double-counted the learning loop."""
    from ai import post_trade_analysis as pta
    stored = ["NATIONALUM GAP grade=C subtype=BREAKOUT_SETUP | P&L: 2.0%"]
    assert pta._lesson_exists_for(
        {"symbol": "NATIONALUM", "strategy": "GAP"}, stored) is True
    assert pta._lesson_exists_for(
        {"symbol": "NATIONALUM", "strategy": "OTHER"}, stored) is False
    assert pta._lesson_exists_for(
        {"symbol": "MCX", "strategy": "GAP"}, stored) is False


TESTS = [
    ("lesson reads cached per symbol/sector/scenario",
     test_reads_are_cached_per_symbol_and_sector),
    ("sector read shared across symbols",
     test_sector_read_is_shared_across_symbols),
    ("outcome updates buffered, flushed once per lesson",
     test_updates_are_buffered_then_flushed_once_per_lesson),
    ("retired lesson drops out of later matches",
     test_retired_lesson_drops_out_of_later_matches),
    ("pending view overrides cached counters without mutating them",
     test_pending_view_overrides_cached_counters),
    ("existing-lessons read cached per sector and written through",
     test_existing_lessons_read_is_cached_and_written_through),
    ("short symbol+strategy prefix still skips analysed trades",
     test_short_symbol_strategy_prefix_still_skips),
]
