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
