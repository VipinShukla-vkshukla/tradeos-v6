"""
apply_decision() writes an approved proposal into ENGINE_INTELLIGENCE_v2.

WHY THIS EXISTS
---------------
The coordinator's gate loop called `apply_decision()` from the day it was
written, but the function did not exist anywhere in the repository, and the
loop never received a proposal, so the NameError was unreachable. Wiring
`run_weekly_optimization()` into Phase 4 makes it reachable: the first
approved proposal would have crashed the cycle after the gates had already
said yes.

These pin the three properties the caller depends on: the value is written,
the bounds survive, and the old value is kept for rollback.
"""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent))

from swing.brain.engine_coordinator import CoordinatorDecision, apply_decision
from swing.brain.engine_optimizer import EngineProposal, quarter_of


@pytest.fixture
def allow_governance(monkeypatch):
    """The live config has governance enabled; tests that expect an apply opt in."""
    import swing.brain.backtester_and_change_manager as cm
    monkeypatch.setattr(cm, "governance_allows", lambda proposal, sb=None: (True, "ok"))


def _decision(new_params):
    prop = EngineProposal(
        engine="ORB", old_params={"gap_min_pct": 0.5}, new_params=new_params,
        backtest_results=[], stress_results=[], group_impact={},
        gates_passed=True, gate_details={}, net_r_improvement=0.2,
        confidence=0.8,
    )
    return CoordinatorDecision(engine="ORB", action="APPLY", reason="test",
                               proposal=prop)


def test_value_is_written_and_bounds_survive(allow_governance):
    intel = {"engines": {"ORB": {"entry_params": {
        "gap_min_pct": {"value": 0.5, "bounds": [0.3, 2.0]}}}}}
    d = _decision({"gap_min_pct": 0.9})
    assert apply_decision(d, intel) is True
    entry = intel["engines"]["ORB"]["entry_params"]["gap_min_pct"]
    assert entry["value"] == 0.9
    assert entry["bounds"] == [0.3, 2.0]


def test_rollback_value_is_recorded_before_the_change(allow_governance):
    intel = {"engines": {"ORB": {"entry_params": {
        "gap_min_pct": {"value": 0.5, "bounds": [0.3, 2.0]}}}}}
    d = _decision({"gap_min_pct": 0.9})
    apply_decision(d, intel)
    assert d.rollback_value == {"gap_min_pct": 0.5}


def test_a_new_param_is_created_in_the_registry_shape(allow_governance):
    intel = {"engines": {"ORB": {"entry_params": {}}}}
    d = _decision({"new_param": 2.0})
    assert apply_decision(d, intel) is True
    assert intel["engines"]["ORB"]["entry_params"]["new_param"] == {"value": 2.0}


def test_a_malformed_proposal_returns_false_instead_of_raising():
    d = _decision({"x": 1.0})
    d.proposal = None
    assert apply_decision(d, {}) is False


def test_an_engine_with_no_intelligence_stanza_is_created(allow_governance):
    intel = {}
    d = _decision({"gap_min_pct": 0.9})
    assert apply_decision(d, intel) is True
    assert intel["engines"]["ORB"]["entry_params"]["gap_min_pct"]["value"] == 0.9


def test_governance_refusal_leaves_intelligence_untouched(monkeypatch):
    import swing.brain.backtester_and_change_manager as cm
    monkeypatch.setattr(cm, "governance_allows",
                        lambda proposal, sb=None: (False, "no out-of-sample confirmation"))
    intel = {"engines": {"ORB": {"entry_params": {
        "gap_min_pct": {"value": 0.5, "bounds": [0.3, 2.0]}}}}}
    d = _decision({"gap_min_pct": 0.9})
    assert apply_decision(d, intel) is False
    assert intel["engines"]["ORB"]["entry_params"]["gap_min_pct"]["value"] == 0.5
    assert d.rollback_value is None


def test_governance_approval_still_applies(monkeypatch):
    import swing.brain.backtester_and_change_manager as cm
    monkeypatch.setattr(cm, "governance_allows", lambda proposal, sb=None: (True, "ok"))
    intel = {"engines": {"ORB": {"entry_params": {}}}}
    d = _decision({"gap_min_pct": 0.9})
    assert apply_decision(d, intel) is True
    assert intel["engines"]["ORB"]["entry_params"]["gap_min_pct"]["value"] == 0.9


def test_quarter_labels_are_the_ones_governance_compares():
    from datetime import date
    assert quarter_of(date(2026, 1, 15)) == "2026-Q1"
    assert quarter_of(date(2026, 4, 1)) == "2026-Q2"
    assert quarter_of(date(2026, 7, 31)) == "2026-Q3"
    assert quarter_of(date(2026, 12, 8)) == "2026-Q4"
    # string comparison is what governance uses: a later quarter must sort later
    assert quarter_of(date(2026, 12, 8)) > quarter_of(date(2026, 1, 15))
