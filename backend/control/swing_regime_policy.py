"""
The swing regime scale-out policy: when may a regime signal cut a position?

WHY THIS EXISTS
---------------
`evaluate_scale_out()` triggers a 50% partial on ANY RISK OFF / RECOVERING
cycle. Nothing remembers that it already acted, and nothing asks whether there
was a profit to protect. The operator's own log shows the same four positions
trimmed twice in 45 minutes, and five of nine trims at or below +0.17R.

This is the one place that answers both questions, as a pure function, so every
case can be tested without a database.

It does NOT decide hard exits (stop, target, invalidation, giveback). Those run
first, unchanged, in the exit ladder -- and the LOSS trigger
(`gain_r <= scale_out_min_r`) stays the caller's business, because that one is
a stop-like rule, not a regime opinion.
"""
from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class Verdict:
    allow: bool
    reason: str


def regime_scale_out_allowed(*, gain_r: float, regime: str,
                             already_acted: bool,
                             min_r: float = 0.5) -> Verdict:
    """
    May a REGIME-triggered partial proceed?

    Three refusals, each from an observed failure:
      · the episode was already handled -- stops the 45-minute repeat;
      · R is negative                -- the stop owns the loss, not the regime;
      · R is below the floor         -- tighten the stop, do not sell the position.
    """
    regime_u = (regime or "NEUTRAL").upper().replace("_", " ")
    if already_acted:
        return Verdict(False, "episode already handled today")
    if regime_u in ("RISK OFF", "RECOVERING"):
        if gain_r < 0:
            return Verdict(False, f"{gain_r:+.2f}R -- the stop owns the loss")
        if gain_r < min_r:
            return Verdict(False, f"{gain_r:+.2f}R below the {min_r:g}R floor "
                                  f"-- tighten, do not sell")
        return Verdict(True, f"{gain_r:+.2f}R in {regime_u} -- winner protection")
    return Verdict(True, "no regime trigger")
