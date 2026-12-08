"""
The joint sector cap must be measured against the money the books can deploy.

WHY THIS EXISTS
---------------
`cross_book_optimize()` and `_basket_recheck()` both enforce a portfolio
sector cap, and both read `TOTAL_CAPITAL` directly while the per-entry check
(`portfolio_constraints.check_new_entry`) sizes against
`capital_for(framework)`. Two denominators for one limit means the allocator
and the executor can disagree about whether a sector is full.

`_deployable_capital()` is the joint denominator: swing's sleeve always, plus
intraday's only while that book is LIVE (a PAPER sleeve holds no rupees).
Each case below is chosen so it fails against the old unconditional
`TOTAL_CAPITAL` read.
"""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent))

import config
from tests import cfg_ctx
from allocation import policies as P
from allocation.allocator import _deployable_capital


class _Book:
    def __init__(self, framework, value, sector="IT"):
        self.framework = framework
        self.value = value
        self.meta = {"sector": sector}

    def key(self):
        return ("X", "CNC" if self.framework == "SWING" else "MIS")


def _verdict(framework, value):
    return {"verdict": "TAKE", "proposal": _Book(framework, value)}


def test_paper_intraday_sleeve_does_not_widen_the_joint_cap(monkeypatch):
    monkeypatch.setattr(config, "TOTAL_CAPITAL", 100_000.0)
    with cfg_ctx({"intraday_trading_mode": "PAPER", "intraday_capital": "40000"}):
        assert _deployable_capital() == 100_000.0


def test_live_intraday_sleeve_is_added_to_the_swing_sleeve(monkeypatch):
    monkeypatch.setattr(config, "TOTAL_CAPITAL", 100_000.0)
    with cfg_ctx({"intraday_trading_mode": "LIVE", "intraday_capital": "40000"}):
        # swing gets the remainder in LIVE, so the two sleeves sum back to the account
        assert _deployable_capital() == 100_000.0


def test_an_explicit_swing_sleeve_narrows_the_joint_cap(monkeypatch):
    monkeypatch.setattr(config, "TOTAL_CAPITAL", 100_000.0)
    with cfg_ctx({"intraday_trading_mode": "LIVE", "intraday_capital": "40000",
                  "swing_capital": "20000"}):
        assert _deployable_capital() == 60_000.0


def test_cross_book_cap_declines_what_the_narrowed_sleeve_cannot_hold():
    with cfg_ctx({"portfolio_sector_cap_pct": "35"}):
        # 35% of 10,000 = 3,500. Under TOTAL_CAPITAL this 4,000 TAKE survived.
        swung, _ = P.cross_book_optimize([_verdict("SWING", 4_000.0)], [],
                                         10_000.0, 0.0, [], None)
        assert swung[0]["verdict"] == "DECLINE", swung[0]

        swung, _ = P.cross_book_optimize([_verdict("SWING", 3_000.0)], [],
                                         10_000.0, 0.0, [], None)
        assert swung[0]["verdict"] == "TAKE", swung[0]
