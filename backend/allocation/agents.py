"""
One interface per book.

WHY THIS EXISTS
---------------
`select()` branched on `fw == "SWING"` for three different questions: which
regime bucket, which clock, which policy. Each branch was a place where one
book could silently inherit the other's values -- and both did. The swing bar
was bucketed from intraday's 15-second tick regime, and it loosened as
intraday's 15:15 square-off approached, on a plan held for one to three weeks.

Each agent answers those three questions for its own book and nothing else.
It does not score, size, rank or write: those stay in `Allocator`, which
remains the one place a verdict is produced. This is a strategy object, not a
second decision maker.
"""
from __future__ import annotations

from datetime import datetime

from config import IST, cfg_float
from allocation import policies as P


class BookAgent:
    framework: str = ""
    uses_defer: bool = False

    def bucket(self, shared: str, swing: str) -> str:
        raise NotImplementedError

    def minutes_left(self, intraday_min: float, swing_min: float | None) -> float:
        raise NotImplementedError

    def policy(self, scored: list[dict], bar: float, slots: int,
               field: list[dict] | None, bar_before_floor: float | None,
               priority: dict | None) -> list[dict]:
        raise NotImplementedError


class SwingAgent(BookAgent):
    """CNC, LONG-only, 1-3 week horizon. Assigns slots and may reserve them."""
    framework = "SWING"
    uses_defer = True

    def bucket(self, shared: str, swing: str) -> str:
        return swing

    def minutes_left(self, intraday_min: float, swing_min: float | None) -> float:
        # The caller may pass 0 to neutralise the time term entirely; None means
        # "not supplied" and keeps the old shared-clock behaviour.
        return swing_min if swing_min is not None else intraday_min

    def policy(self, scored, bar, slots, field, bar_before_floor, priority):
        return P.swing_assignment(scored, bar, slots, field,
                                 bar_before_floor=bar_before_floor)

    def age_deferrals(self, book: dict, verdicts: list[dict]) -> None:
        """
        DEFER has a defined lifecycle, not an implicit one.

        Re-arms on a cadence, is invalidated by a bounded drift from the price
        it was deferred at, and expires at a stated time. Without all three a
        deferral is a leak: the proposal is neither taken nor refused, it simply
        stops being anybody's problem, and it never resolves into evidence.

        `book` is passed in rather than held here: this agent is a stateless
        singleton, and per-session state on it would leak between processes and
        between tests.
        """
        drift_pct = cfg_float("alloc_defer_max_drift_pct", 0.75)
        now = datetime.now(IST)
        for v in verdicts:
            if v["verdict"] != P.DEFER:
                continue
            p = v["proposal"]
            prev = book.get(p.key())
            if prev:
                moved = abs(p.entry - prev["entry"]) / prev["entry"] * 100.0
                if moved > drift_pct:
                    v["verdict"] = P.DECLINE
                    v["reason"] = (f"deferred at {prev['entry']:.2f}, now {p.entry:.2f} "
                                   f"({moved:.2f}% away) — this is no longer the "
                                   f"proposal that was deferred")
                    book.pop(p.key(), None)
                    continue
            book[p.key()] = {"entry": p.entry, "at": now}


class IntradayAgent(BookAgent):
    """MIS, LONG and SHORT, flat by 15:15. A stopping rule: take or decline."""
    framework = "INTRADAY"
    uses_defer = False

    def bucket(self, shared: str, swing: str) -> str:
        return shared

    def minutes_left(self, intraday_min: float, swing_min: float | None) -> float:
        return intraday_min

    def policy(self, scored, bar, slots, field, bar_before_floor, priority):
        return P.intraday_stopping(scored, bar, slots, bar_before_floor, priority)


_AGENTS: dict[str, BookAgent] = {"SWING": SwingAgent(), "INTRADAY": IntradayAgent()}


def agent_for(framework: str) -> BookAgent:
    """The stateless agent for a book. One instance per book, shared safely."""
    return _AGENTS[(framework or "").upper()]
