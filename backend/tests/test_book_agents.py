"""
Each book answers its own three questions: bucket, clock, policy.

WHY THIS EXISTS
---------------
Both books once read each other's values: the swing bar was bucketed from
intraday's 15-second tick regime, and it loosened as intraday's square-off
approached. Fixing those two incidents left the branch that allowed them.
These pin the interface that replaced it, so a future edit to one book cannot
silently change the other.
"""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent))

from tests import cfg_ctx
from allocation.agents import agent_for
from allocation.proposal import Proposal


def test_the_books_never_share_a_bucket():
    swing, intraday = agent_for("SWING"), agent_for("INTRADAY")
    assert swing.bucket("NEUTRAL", "TRENDING") == "TRENDING"
    assert intraday.bucket("NEUTRAL", "TRENDING") == "NEUTRAL"


def test_the_intraday_clock_never_reaches_the_swing_bar():
    swing, intraday = agent_for("SWING"), agent_for("INTRADAY")
    # swing: its own minutes_left wins, 0 neutralises the time term, None keeps
    # the shared clock (the old behaviour the caller may still rely on)
    assert swing.minutes_left(90, 0) == 0
    assert swing.minutes_left(90, 45) == 45
    assert swing.minutes_left(90, None) == 90
    # intraday: always its own session clock, whatever swing is passed
    assert intraday.minutes_left(90, 0) == 90
    assert intraday.minutes_left(90, 45) == 90


def test_only_the_swing_agent_may_reserve_a_slot():
    """DEFER is meaningful only when the whole field is visible."""
    assert agent_for("SWING").uses_defer is True
    assert agent_for("INTRADAY").uses_defer is False


def _defer(entry=100.0):
    p = Proposal(symbol="X", framework="SWING", product="CNC", entry=entry,
                 stop=95.0, target=110.0, quantity=10, source="CTL",
                 native_rank=50.0)
    return [{"verdict": "DEFER", "proposal": p}]


def test_a_deferral_is_recorded_then_invalidated_by_drift():
    book = {}
    with cfg_ctx({"alloc_defer_max_drift_pct": "0.75"}):
        first = _defer(100.0)
        agent_for("SWING").age_deferrals(book, first)
        assert first[0]["verdict"] == "DEFER" and book
        moved = _defer(101.0)                   # 1% away, past the 0.75% bound
        agent_for("SWING").age_deferrals(book, moved)
    assert moved[0]["verdict"] == "DECLINE"
    assert not book


def test_a_stable_deferral_stays_and_updates_its_anchor():
    book = {}
    with cfg_ctx({"alloc_defer_max_drift_pct": "0.75"}):
        agent_for("SWING").age_deferrals(book, _defer(100.0))
        steady = _defer(100.2)                  # 0.2% away, still the same idea
        agent_for("SWING").age_deferrals(book, steady)
    assert steady[0]["verdict"] == "DEFER"
    assert book[("X", "CNC")]["entry"] == 100.2
