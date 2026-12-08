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

sys.path.insert(0, str(Path(__file__).parent.parent))

from swing.brain.engine_coordinator import CoordinatorDecision, apply_decision
from swing.brain.engine_optimizer import EngineProposal


def _decision(new_params):
    prop = EngineProposal(
        engine="ORB", old_params={"gap_min_pct": 0.5}, new_params=new_params,
        backtest_results=[], stress_results=[], group_impact={},
        gates_passed=True, gate_details={}, net_r_improvement=0.2,
        confidence=0.8,
    )
    return CoordinatorDecision(engine="ORB", action="APPLY", reason="test",
                               proposal=prop)


def test_value_is_written_and_bounds_survive():
    intel = {"engines": {"ORB": {"entry_params": {
        "gap_min_pct": {"value": 0.5, "bounds": [0.3, 2.0]}}}}}
    d = _decision({"gap_min_pct": 0.9})
    assert apply_decision(d, intel) is True
    entry = intel["engines"]["ORB"]["entry_params"]["gap_min_pct"]
    assert entry["value"] == 0.9
    assert entry["bounds"] == [0.3, 2.0]


def test_rollback_value_is_recorded_before_the_change():
    intel = {"engines": {"ORB": {"entry_params": {
        "gap_min_pct": {"value": 0.5, "bounds": [0.3, 2.0]}}}}}
    d = _decision({"gap_min_pct": 0.9})
    apply_decision(d, intel)
    assert d.rollback_value == {"gap_min_pct": 0.5}


def test_a_new_param_is_created_in_the_registry_shape():
    intel = {"engines": {"ORB": {"entry_params": {}}}}
    d = _decision({"new_param": 2.0})
    assert apply_decision(d, intel) is True
    assert intel["engines"]["ORB"]["entry_params"]["new_param"] == {"value": 2.0}


def test_a_malformed_proposal_returns_false_instead_of_raising():
    d = _decision({"x": 1.0})
    d.proposal = None
    assert apply_decision(d, {}) is False


def test_an_engine_with_no_intelligence_stanza_is_created():
    intel = {}
    d = _decision({"gap_min_pct": 0.9})
    assert apply_decision(d, intel) is True
    assert intel["engines"]["ORB"]["entry_params"]["gap_min_pct"]["value"] == 0.9
