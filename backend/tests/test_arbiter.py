"""
The Arbiter owns the joint checks; it must never score or reorder.

WHY THIS EXISTS
---------------
Cross-book sector capping and the basket recheck were inline in
`Allocator.select()`, reading whatever capital number was nearest. Moving
them must be behaviour-preserving, and the one thing that must stay true is
the boundary: the Arbiter settles conflicts between books, it does not form
an opinion about a proposal.
"""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent))

from tests import cfg_ctx
from allocation.arbiter import Arbiter, PortfolioTruth


class _Book:
    def __init__(self, framework, value, sector="IT"):
        self.framework = framework
        self.value = value
        self.meta = {"sector": sector}

    def key(self):
        return ("X", "CNC" if self.framework == "SWING" else "MIS")


def test_truth_exposes_only_real_capital(monkeypatch):
    import config
    monkeypatch.setattr(config, "TOTAL_CAPITAL", 100_000.0)
    with cfg_ctx({"intraday_trading_mode": "PAPER", "intraday_capital": "40000"}):
        t = PortfolioTruth.read()
    assert t.deployable == 100_000.0
    assert t.intraday_live is False


def test_settle_returns_both_books_and_hands_the_basket_the_shared_positions():
    truth = PortfolioTruth(
        open_positions=[{"symbol": "H", "sector": "IT", "invested_value": 10.0}],
        capital_swing=100_000.0, capital_intraday=0.0, intraday_live=False)
    seen = {}

    def basket(out, positions):
        seen["n"], seen["pos"] = len(out), positions
        return out

    swing = [{"verdict": "TAKE", "proposal": _Book("SWING", 1_000.0)}]
    intra = [{"verdict": "DECLINE", "proposal": _Book("INTRADAY", 1_000.0)}]
    with cfg_ctx({"alloc_cross_book_optimization": "false"}):
        out = Arbiter().settle(swing, intra, truth=truth, basket_check=basket)

    assert len(out) == 2
    assert seen["n"] == 2
    assert seen["pos"] is truth.open_positions


def test_settle_does_not_reorder_verdicts():
    """No scoring, no ranking: order in == order out."""
    truth = PortfolioTruth([], 10.0, 0.0, False)
    swing = [{"verdict": "DECLINE", "proposal": _Book("SWING", 1.0)},
             {"verdict": "TAKE", "proposal": _Book("SWING", 2.0)}]
    with cfg_ctx({"alloc_cross_book_optimization": "false"}):
        out = Arbiter().settle(swing, [], truth=truth)
    assert [v["verdict"] for v in out] == ["DECLINE", "TAKE"]


def test_settle_enforces_the_joint_sector_cap_through_the_arbiter():
    truth = PortfolioTruth([], 10_000.0, 0.0, False)
    v = {"verdict": "TAKE", "proposal": _Book("SWING", 4_000.0)}
    with cfg_ctx({"portfolio_sector_cap_pct": "35"}):
        out = Arbiter().settle([v], [], truth=truth)
    # 35% of 10,000 = 3,500 < 4,000
    assert out[0]["verdict"] == "DECLINE", out[0]
