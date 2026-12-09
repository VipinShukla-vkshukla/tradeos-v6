"""
The swing regime scale-out policy, one case per scenario.

WHY THIS EXISTS
---------------
The gate it replaces acted on every RISK OFF/RECOVERING cycle with no memory
and no R floor. Each case below is a row of the agreed matrix, and each one is
a behaviour the old path got wrong or could not express.
"""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent))

from control.swing_regime_policy import regime_scale_out_allowed as ok


def test_a_position_underwater_is_left_to_its_stop():
    # MAXHEALTH -0.27R, DATAPATTNS -0.12R, LAURUSLABS -0.01R in the live log
    v = ok(gain_r=-0.27, regime="RISK OFF", already_acted=False)
    assert not v.allow and "stop owns the loss" in v.reason


def test_a_scratch_position_below_the_floor_is_tightened_not_sold():
    # APOLLO +0.13R
    v = ok(gain_r=0.13, regime="RISK OFF", already_acted=False)
    assert not v.allow and "below the" in v.reason


def test_a_winner_above_the_floor_may_be_trimmed():
    # BIOCON +0.99R
    assert ok(gain_r=0.99, regime="RISK OFF", already_acted=False).allow


def test_the_floor_is_configurable():
    assert not ok(gain_r=0.4, regime="RISK OFF", already_acted=False, min_r=0.5).allow
    assert ok(gain_r=0.4, regime="RISK OFF", already_acted=False, min_r=0.3).allow


def test_the_same_episode_never_acts_twice():
    # the 13:06 -> 13:51 repeat
    v = ok(gain_r=1.2, regime="RISK OFF", already_acted=True)
    assert not v.allow and "episode already handled" in v.reason


def test_recovering_is_treated_as_a_regime_trigger():
    assert ok(gain_r=0.8, regime="RECOVERING", already_acted=False).allow
    assert not ok(gain_r=-0.1, regime="RECOVERING", already_acted=False).allow


def test_underscore_and_space_vocabularies_are_the_same_regime():
    assert ok(gain_r=-0.2, regime="RISK_OFF", already_acted=False).allow is False


def test_a_non_regime_day_does_not_block_the_loss_rule():
    """The loss trigger is the caller's: with no regime trigger, the policy
    must not stand in its way."""
    assert ok(gain_r=-1.1, regime="RISK ON", already_acted=False).allow


def test_a_missing_regime_is_neutral():
    assert ok(gain_r=-0.5, regime="", already_acted=False).allow


def test_a_restart_remembers_todays_trim_from_the_position_row():
    """Episode memory survives a restart: partial_booked_at is persisted."""
    from control.position_lifecycle import _episode_handled
    assert _episode_handled({"partial_booked_at": "2026-12-10T11:02:00+05:30"}, "2026-12-10")
    assert not _episode_handled({"partial_booked_at": "2026-12-09T15:02:00+05:30"}, "2026-12-10")
    assert not _episode_handled({}, "2026-12-10")
