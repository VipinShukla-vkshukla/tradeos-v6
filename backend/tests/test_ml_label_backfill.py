"""
ML label backfill (11-Dec-2026).

WHY THIS EXISTS
---------------
ml_labels had ONE row against 954 closed positions and 178 captured feature
rows. The only live label writer was intraday/outcomes.py, which resolves
INTRADAY setup rows -- swing closes never wrote a label at all. So the edge
predictor's "ALL has 0 samples, need 30" was not a model problem: it was a
missing data feed.

backfill_labels_from_closed_positions() reconstructs a label by matching a
feature row to a closed position on (symbol, framework, trade_date). These
tests pin the conservative contract: an unambiguous match writes, and every
ambiguous shape is skipped rather than guessed.
"""

from __future__ import annotations

from types import SimpleNamespace


class _Q:
    def __init__(self, sb, table, op="select", payload=None):
        self.sb, self.table, self.op, self.payload = sb, table, op, payload
        self.filters = []
        self.window = None

    def select(self, *a, **k): return self
    def insert(self, row):
        self.op, self.payload = "insert", row; return self
    def gte(self, col, val):
        self.filters.append((col, val)); return self
    def order(self, *a, **k): return self
    def range(self, a, b): self.window = (a, b); return self
    def limit(self, n): self.window = (0, n - 1); return self

    def execute(self):
        if self.op == "insert":
            self.sb.inserted.append((self.table, dict(self.payload)))
            return SimpleNamespace(data=[{"id": len(self.sb.inserted)}])
        rows = list(self.sb.tables.get(self.table, []))
        for col, val in self.filters:
            rows = [r for r in rows if str(r.get(col)) >= str(val)]
        if self.window:
            a, b = self.window
            rows = rows[a:b + 1]
        return SimpleNamespace(data=rows)


class FakeSB:
    def __init__(self, tables):
        self.tables = tables
        self.inserted = []

    def table(self, name):
        return _Q(self, name)


def _sb(features, closed, labels=None):
    from ml import feature_store as fs
    fs._WRITE_SKIP_UNTIL = 0.0
    return FakeSB({
        "ml_features": features,
        "closed_positions": closed,
        "ml_labels": labels or [],
    })


_FEATURE = {"id": 1, "symbol": "AAA", "framework": "SWING",
            "engine": "TPO", "trade_date": "2026-12-01"}
_CLOSED = {"id": 1, "symbol": "AAA", "framework": "SWING",
           "entry_date": "2026-12-01", "r_multiple": 0.4,
           "pnl_pct": 1.2, "hold_days": 1}


def test_unambiguous_match_writes_a_label():
    from ml.feature_store import backfill_labels_from_closed_positions
    sb = _sb([_FEATURE], [_CLOSED])
    stats = backfill_labels_from_closed_positions(sb=sb, lookback_days=3650)
    assert stats["written"] == 1, stats
    table, row = sb.inserted[0]
    assert table == "ml_labels"
    assert row["symbol"] == "AAA" and row["engine"] == "TPO"
    assert row["trade_date"] == "2026-12-01"
    assert row["r_multiple"] == 0.4 and row["win"] == 1


def test_two_closed_positions_on_one_day_are_skipped_as_ambiguous():
    from ml.feature_store import backfill_labels_from_closed_positions
    second = dict(_CLOSED, id=2, r_multiple=-0.2)
    sb = _sb([_FEATURE], [_CLOSED, second])
    stats = backfill_labels_from_closed_positions(sb=sb, lookback_days=3650)
    assert stats["written"] == 0 and stats["ambiguous"] == 1, stats
    assert sb.inserted == []


def test_two_engines_on_one_day_are_skipped_as_ambiguous():
    from ml.feature_store import backfill_labels_from_closed_positions
    second = dict(_FEATURE, id=2, engine="CTL")
    sb = _sb([_FEATURE, second], [_CLOSED])
    stats = backfill_labels_from_closed_positions(sb=sb, lookback_days=3650)
    assert stats["written"] == 0 and stats["ambiguous"] == 1, stats


def test_existing_label_is_not_duplicated():
    from ml.feature_store import backfill_labels_from_closed_positions
    existing = {"id": 1, "symbol": "AAA", "framework": "SWING",
                "engine": "TPO", "trade_date": "2026-12-01"}
    sb = _sb([_FEATURE], [_CLOSED], [existing])
    stats = backfill_labels_from_closed_positions(sb=sb, lookback_days=3650)
    assert stats["written"] == 0 and stats["already"] == 1, stats
    assert sb.inserted == []


def test_feature_without_a_closed_position_writes_nothing():
    from ml.feature_store import backfill_labels_from_closed_positions
    sb = _sb([_FEATURE], [])
    stats = backfill_labels_from_closed_positions(sb=sb, lookback_days=3650)
    assert stats["written"] == 0 and stats["no_closed"] == 1, stats


TESTS = [
    ("unambiguous match writes a label", test_unambiguous_match_writes_a_label),
    ("two closed positions on one day are ambiguous",
     test_two_closed_positions_on_one_day_are_skipped_as_ambiguous),
    ("two engines on one day are ambiguous",
     test_two_engines_on_one_day_are_skipped_as_ambiguous),
    ("existing label is not duplicated", test_existing_label_is_not_duplicated),
    ("feature without a closed position writes nothing",
     test_feature_without_a_closed_position_writes_nothing),
]
