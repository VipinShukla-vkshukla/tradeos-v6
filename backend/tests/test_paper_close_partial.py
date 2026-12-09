"""
execution/paper_broker.py::close_partial() — the paper half of a scale-out.

WHAT THIS COVERS
----------------
A scale-out sells part of a position and leaves the rest running. The live
path places the order through order_manager and updates the row. The paper
path called `paper_broker.close_partial(...)` at TWO call sites
(intraday.engine's exit ladder and control.position_lifecycle's shared
scale-out helper) and that function did not exist at all: every scale-out
raised AttributeError and was swallowed as a warning, so paper positions
could only ever exit in full. On 2026-12-09 the log recorded ~11k such
warnings across ten symbols.

The callers already move the quantity on open_positions themselves. What
close_partial owes them is the part they do NOT do: price the exit fill
through the same cost model as place(), record it in intraday_broker_log
tagged PAPER, and stamp the booked tranche's price so close_position() can
fold the realised part into the final outcome.
"""

from __future__ import annotations

from tests import cfg_ctx


class _FakeQuery:
    """Just enough of the Supabase query builder: select/insert/update + eq."""

    def __init__(self, db, name):
        self.db = db
        self.name = name
        self._op = None
        self._payload = None
        self.filters: list[tuple] = []

    def select(self, *a, **k):
        self._op = "select"
        return self

    def insert(self, payload):
        self._op = "insert"
        self._payload = payload
        return self

    def update(self, payload):
        self._op = "update"
        self._payload = payload
        return self

    def eq(self, field, value):
        self.filters.append((field, value))
        return self

    def execute(self):
        if self._op == "select":
            return type("R", (), {"data": list(self.db.rows)})()
        if self._op == "insert":
            self.db.inserted.append((self.name, self._payload))
        elif self._op == "update":
            self.db.updated.append((self.name, self._payload, list(self.filters)))
        return type("R", (), {"data": []})()


class _FakeDB:
    def __init__(self, rows=None):
        self.rows = rows or []
        self.inserted: list[tuple[str, dict]] = []
        self.updated: list[tuple[str, dict]] = []

    def table(self, name):
        return _FakeQuery(self, name)


def _paper_row(**overrides):
    row = {"id": "POS-1", "symbol": "X", "mode": "PAPER", "framework": "INTRADAY",
           "product": "MIS", "direction": "LONG"}
    row.update(overrides)
    return row


def test_close_partial_books_the_exit_fill_and_price():
    """The engine's six-argument call: a SELL fills at the pessimistic side,
    appears in the PAPER broker log, and the booked price is persisted."""
    from execution.paper_broker import close_partial
    db = _FakeDB([_paper_row()])
    with cfg_ctx({"cost_slippage_bps": "5.0"}):
        fill = close_partial("X", 5, 100.0, "target hit", "r=1.0", db)

    assert fill.ok, fill.message
    assert fill.quantity == 5
    # A SELL pays the spread: the fill must be BELOW the observed price.
    assert fill.fill_price is not None and fill.fill_price < 100.0

    logs = [r for (t, r) in db.inserted if t == "intraday_broker_log"]
    assert len(logs) == 1, f"expected one broker log row, got {logs}"
    assert logs[0]["channel"] == "PAPER"
    assert logs[0]["side"] == "SELL"
    assert logs[0]["quantity"] == 5
    assert "SCALE_OUT: target hit" in logs[0]["detail"]
    assert "r=1.0" in logs[0]["detail"]

    updates = [(r, flt) for (t, r, flt) in db.updated if t == "open_positions"]
    assert updates and updates[0][0]["partial_booked_price"] == fill.fill_price, (
        "close_position() folds booked P&L from partial_booked_qty AND "
        "partial_booked_price; without the price the realised tranche is "
        "valued at zero")
    assert ("id", "POS-1") in updates[0][1], (
        f"the booked price must be scoped to the row it was read from, "
        f"got filters: {updates[0][1]}")


def test_close_partial_accepts_the_position_lifecycle_call_shape():
    """position_lifecycle passes only (symbol, qty, price, reason) and no sb."""
    from execution import paper_broker
    db = _FakeDB([_paper_row(framework="SWING", product="CNC")])
    saved = paper_broker.get_supabase
    paper_broker.get_supabase = lambda: db
    try:
        with cfg_ctx({"cost_slippage_bps": "5.0"}):
            fill = paper_broker.close_partial("X", 2, 100.0, "SCALE_OUT: trail")
    finally:
        paper_broker.get_supabase = saved
    assert fill.ok, fill.message
    assert fill.quantity == 2


def test_close_partial_covers_a_short_with_a_buy():
    """The flattening leg of a short is a BUY, and the log must say so."""
    from execution.paper_broker import close_partial
    db = _FakeDB([_paper_row(direction="SHORT")])
    with cfg_ctx({"cost_slippage_bps": "5.0"}):
        fill = close_partial("X", 3, 100.0, "cover", "", db)
    assert fill.ok, fill.message
    logs = [r for (t, r) in db.inserted if t == "intraday_broker_log"]
    assert logs and logs[0]["side"] == "BUY", (
        f"a short's scale-out is a cover (BUY), got: {logs}")


def test_close_partial_refuses_a_zero_quantity_without_writing():
    from execution.paper_broker import close_partial
    db = _FakeDB([_paper_row()])
    fill = close_partial("X", 0, 100.0, "nothing to book", "", db)
    assert not fill.ok
    assert db.inserted == [] and db.updated == []


TESTS = [
    ("close_partial books the exit fill and price",
     test_close_partial_books_the_exit_fill_and_price),
    ("close_partial accepts the position_lifecycle call shape",
     test_close_partial_accepts_the_position_lifecycle_call_shape),
    ("close_partial covers a short with a buy",
     test_close_partial_covers_a_short_with_a_buy),
    ("close_partial refuses zero quantity without writing",
     test_close_partial_refuses_a_zero_quantity_without_writing),
]
