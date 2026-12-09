"""
swing/brain/engine_global_macro_agent.py::_fetch_domestic_data().

WHY THIS EXISTS
----------------
The market_regime columns are read through `r.get(key, default)`, but
dict.get's default only applies when the KEY is absent. The columns exist
and can be NULL, so float(None) raised

    float() argument must be a string or a real number, not 'NoneType'

and the whole domestic block was discarded (logged as a warning on every
run). The fix must fall back ONLY for None: above_200dma_pct = 0 is a real
market extreme, not "unknown", and must not silently read as 50.
"""

from __future__ import annotations


class _Query:
    def __init__(self, rows):
        self._rows = rows

    def select(self, *a, **k):
        return self

    def order(self, *a, **k):
        return self

    def limit(self, *a, **k):
        return self

    def execute(self):
        return type("R", (), {"data": self._rows})()


class _DB:
    def __init__(self, rows):
        self._rows = rows

    def table(self, name):
        assert name == "market_regime"
        return _Query(self._rows)


def _fetch(row):
    import swing.brain.engine_global_macro_agent as M
    saved = M.get_supabase
    M.get_supabase = lambda: _DB([row])
    try:
        # _fetch_domestic_data() never touches self; skipping __init__
        # keeps this offline (no Supabase client, no local log writer).
        agent = object.__new__(M.EngineGlobalMacroAgent)
        return agent._fetch_domestic_data()
    finally:
        M.get_supabase = saved


def test_null_columns_fall_back_to_defaults_without_raising():
    data = _fetch({
        "nifty_5d_chg_pct": None, "nifty_20d_chg_pct": None,
        "above_200dma_pct": None, "advance_decline_ratio": None,
        "india_vix": None, "nifty_atr_pct": None,
    })
    assert data == {
        "nifty_5d_chg_pct": 0.0, "nifty_20d_chg_pct": 0.0,
        "above_200dma_pct": 50.0, "advance_decline_ratio": 1.0,
        "india_vix": 15.0, "nifty_atr_pct": 1.5,
    }, data


def test_a_real_zero_is_not_replaced_by_the_default():
    data = _fetch({
        "nifty_5d_chg_pct": 0, "nifty_20d_chg_pct": 0,
        "above_200dma_pct": 0, "advance_decline_ratio": 0,
        "india_vix": 0, "nifty_atr_pct": 0,
    })
    assert data["above_200dma_pct"] == 0.0, (
        "0% of names above the 200DMA is an extreme reading, not missing data")
    assert data["advance_decline_ratio"] == 0.0


TESTS = [
    ("NULL market_regime columns fall back to defaults",
     test_null_columns_fall_back_to_defaults_without_raising),
    ("a real zero is not replaced by the default",
     test_a_real_zero_is_not_replaced_by_the_default),
]
