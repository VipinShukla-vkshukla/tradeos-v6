"""
BAR rows are hurdle snapshots, not decisions, and must collapse.

WHY THIS EXISTS
---------------
`record_bar()` appended a full allocation_decisions row on every 15-second
cycle for BOTH books. The rows carry entry=stop=target=0, so
`allocation.outcomes` can never resolve them -- they were permanent by
construction. Measured shape: two rows every 15 s across a whole session.

They now go through the same anchor/repeat_count bookkeeping as a real
verdict, unconditionally (this is not gated by the swing-only collapse
switch, because a BAR row has no decision content to preserve per
observation). These pin that behaviour for both books.
"""
from __future__ import annotations

import sys
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).parent.parent))

from tests import cfg_ctx
from allocation.allocator import Allocator


def _allocator():
    a = Allocator.__new__(Allocator)
    a.sb = None
    a._buffer = []
    a._collapse_state = {}
    a._pending_updates = {}
    a._collapse_day = None
    return a


def _record(a, framework, bucket, slots, minutes, max_slots):
    with patch("allocation.allocator.H.hurdle", return_value=(0.5, {"base": 0.5})):
        return a.record_bar(framework, bucket, slots, minutes, max_slots=max_slots)


def test_repeated_identical_bars_collapse_into_one_row():
    a = _allocator()
    with cfg_ctx({}):
        _record(a, "SWING", "STRONG", 2, 0, 2)
        _record(a, "SWING", "STRONG", 2, 0, 2)
        _record(a, "SWING", "STRONG", 2, 0, 2)
    assert len(a._buffer) == 1
    assert a._buffer[0]["repeat_count"] == 3


def test_a_bucket_change_is_a_new_anchor():
    a = _allocator()
    with cfg_ctx({}):
        _record(a, "SWING", "STRONG", 2, 0, 2)
        _record(a, "SWING", "WEAK", 2, 0, 2)
    assert len(a._buffer) == 2


def test_intraday_bars_collapse_too_not_only_swing():
    """The swing-only collapse switch must not apply to snapshots."""
    a = _allocator()
    with cfg_ctx({"alloc_write_collapse_swing_enabled": "false"}):
        _record(a, "INTRADAY", "STRONG", 4, 90, 4)
        _record(a, "INTRADAY", "STRONG", 4, 90, 4)
    assert len(a._buffer) == 1
    assert a._buffer[0]["repeat_count"] == 2


def test_a_new_day_prunes_yesterdays_anchors():
    a = _allocator()
    a._collapse_day = "2026-01-01"
    a._collapse_state = {("OLD", " SWING", "BAR", "2026-01-01"): {"row_id": 1}}
    a._pending_updates = {1: {"repeat_count": 2}}
    with cfg_ctx({}):
        _record(a, "SWING", "STRONG", 2, 0, 2)
    assert not any(k[3] == "2026-01-01" for k in a._collapse_state)
    assert a._pending_updates == {}
