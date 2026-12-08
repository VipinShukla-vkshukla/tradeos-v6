"""
The decisions a single book cannot make alone.

WHY THIS MODULE EXISTS
----------------------
`Allocator.select()` did everything: scored each book, then applied a
cross-book sector cap, then a basket recheck, then wrote. The two joint
checks had no home of their own, so they read whatever capital number was
nearest at the time -- which is how one sector limit ended up measured
against `TOTAL_CAPITAL` in the allocator and against `capital_for()` in the
per-entry check.

`PortfolioTruth` is the one read of the shared facts (positions, per-book
capital, whether the intraday sleeve is real money). `Arbiter` is the one
place the joint checks run. Neither scores a proposal -- if the Arbiter ever
starts ranking, this decomposition has failed.

Nothing here places an order or imports `execution`; the structural
prohibition that makes shadow mode safe still holds.
"""
from __future__ import annotations

from dataclasses import dataclass

from loguru import logger

from config import cfg_bool


@dataclass
class PortfolioTruth:
    """One read of everything both books share, taken once per cycle."""
    open_positions: list
    capital_swing: float
    capital_intraday: float
    intraday_live: bool

    @classmethod
    def read(cls, open_positions: list | None = None) -> "PortfolioTruth":
        from config import capital_for, cfg
        # Same conditional as config.capital_for(): a PAPER intraday sleeve is
        # a simulation budget, not rupees, so it is not part of the real pool.
        live = ((cfg("intraday_trading_mode", "PAPER") or "PAPER").upper()
                == "LIVE")
        return cls(
            open_positions=list(open_positions or []),
            capital_swing=capital_for("SWING"),
            capital_intraday=capital_for("INTRADAY") if live else 0.0,
            intraday_live=live,
        )

    @property
    def deployable(self) -> float:
        """Real capital the two books may commit together."""
        return self.capital_swing + self.capital_intraday


class Arbiter:
    """Settles cross-book conflicts. Never scores, never ranks, never orders."""

    def settle(self, swing_verdicts: list[dict], intraday_verdicts: list[dict], *,
               truth: PortfolioTruth,
               field: list[dict] | None = None,
               regime: str = "NEUTRAL",
               swing_regime: str | None = None,
               basket_check=None) -> list[dict]:
        """
        Apply the joint constraints and return every verdict, both books.

        Order is deliberate and unchanged from the original inline code:
        cross-book sector cap first (it can flip a TAKE to DECLINE), then the
        basket recheck over what is left (it can drop the weakest of two that
        each passed alone but breach together).

        `basket_check` is injected rather than imported so `Allocator` keeps
        exposing `_basket_recheck` as a method -- existing callers and tests
        that stub it must keep binding to the same name.
        """
        from allocation.policies import cross_book_optimize

        if (cfg_bool("alloc_cross_book_optimization", True)
                and (swing_verdicts or intraday_verdicts)):
            swing_verdicts, intraday_verdicts = cross_book_optimize(
                swing_verdicts, intraday_verdicts,
                truth.capital_swing, truth.capital_intraday,
                truth.open_positions, field, regime,
                swing_regime or regime,
            )

        out = list(swing_verdicts) + list(intraday_verdicts)
        if basket_check is not None:
            out = basket_check(out, truth.open_positions)
        return out
