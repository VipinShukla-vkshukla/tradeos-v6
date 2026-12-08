"""
The allocator promotion gate must ask a question the data can answer.

WHY THIS EXISTS
---------------
`_check_allocator_beats_greedy()` selected a `greedy_edge` column that no
migration ever created and no code ever wrote. The select failed, the
exception was swallowed, and the answer was False forever. `outcome_r` is
written for both TAKE and DECLINE by allocation.outcomes.resolve(), so the
gate can compare what taking earned against what declining would have earned.

Each case below fails against the old implementation.
"""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent))

from tests import cfg_ctx
from allocation.outcomes import allocator_beats_greedy


class _Resp:
    def __init__(self, data):
        self.data = data


class _Query:
    """Just enough of the PostgREST fluent chain for this one query."""

    def __init__(self, rows):
        self._rows = rows
        self._start, self._end = 0, 999

    def select(self, *a, **k): return self
    def in_(self, *a, **k): return self
    def gte(self, *a, **k): return self
    def order(self, *a, **k): return self
    def is_(self, *a, **k): return self

    @property
    def not_(self): return self

    def range(self, start, end):
        self._start, self._end = start, end
        return self

    def execute(self):
        return _Resp(self._rows[self._start:self._end + 1])


class _SB:
    def __init__(self, rows):
        self.rows = rows

    def table(self, name):
        assert name == "allocation_decisions", name
        return _Query(self.rows)


def _rows(verdict, values):
    return [{"verdict": verdict, "outcome_r": v} for v in values]


def test_too_few_scored_rows_is_not_evidence():
    with cfg_ctx({"alloc_promotion_min_scored": "3"}):
        rows = _rows("TAKE", [1.0]) + _rows("DECLINE", [-1.0])
        assert allocator_beats_greedy(_SB(rows)) is False


def test_taking_better_than_declining_promotes():
    with cfg_ctx({"alloc_promotion_min_scored": "3"}):
        rows = _rows("TAKE", [1.0, 1.2, 0.8]) + _rows("DECLINE", [-1.0, -0.5, 0.0])
        assert allocator_beats_greedy(_SB(rows)) is True


def test_taking_worse_than_declining_does_not_promote():
    with cfg_ctx({"alloc_promotion_min_scored": "3"}):
        rows = _rows("TAKE", [-1.0, -0.5, 0.0]) + _rows("DECLINE", [1.0, 1.2, 0.8])
        assert allocator_beats_greedy(_SB(rows)) is False
