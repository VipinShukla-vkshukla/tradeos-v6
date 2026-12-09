"""
The intraday -> swing regime mapping is total, conservative, and single-sourced.

WHY THIS EXISTS
---------------
The same mapping was defined twice (engine_registry and regime_alignment) and
one copy shadowed the other. Two dicts that agree today are one edit away from
disagreeing, and the disagreement is invisible: a regime weight simply looks up
the wrong key. These pin the properties that must hold no matter which copy a
future edit touches.

The mapping itself uses the registry's underscore vocabulary; the display layer
(swing_market_regime, the EOD market_regime table) uses spaces. The last test
pins that the two are the same word after the normalisation the frontend does.
"""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent))

from swing.signals.engine_registry import INTRADAY_TO_SWING_REGIME

INTRADAY_STATES = {"RISK_ON", "NEUTRAL", "CAUTION", "RISK_OFF"}
SWING_STATES = {"TRENDING", "RISK_ON", "NEUTRAL", "RECOVERING", "RISK_OFF"}
SWING_DISPLAY = {"TRENDING", "RISK ON", "NEUTRAL", "RECOVERING", "RISK OFF"}


def test_every_intraday_state_is_mapped():
    """A missing key silently becomes the caller's default -- NEUTRAL."""
    assert INTRADAY_STATES <= set(INTRADAY_TO_SWING_REGIME)


def test_every_mapped_value_is_a_swing_state():
    assert set(INTRADAY_TO_SWING_REGIME.values()) <= SWING_STATES


def test_caution_is_never_neutral():
    """CAUTION is a deteriorating tape. Mapping it to NEUTRAL hides that."""
    assert INTRADAY_TO_SWING_REGIME["CAUTION"] == "RECOVERING"


def test_every_value_normalises_to_the_display_vocabulary():
    """The badge normalises '_' to ' '; the result must be a real swing state."""
    assert {v.replace("_", " ") for v in INTRADAY_TO_SWING_REGIME.values()} <= SWING_DISPLAY
