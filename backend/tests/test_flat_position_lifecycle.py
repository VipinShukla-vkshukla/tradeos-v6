"""
A position sold down to zero shares must stop being an open position.

WHAT THIS CATCHES (2026-12-10)
-----------------------------
The SCALE_OUT / BOOK_PARTIAL branches shrank current_qty/actual_qty/kite_qty
but never checked whether anything was left. Once a row reached zero it stayed
status='ACTIVE', so every guard cycle watched it, the exit ladder re-derived
the same EXIT_STOP, and _auto_exit refused it on qty<=0. Nothing could clear
it. One session produced 9,754 EXIT_STOP lines for five rows and an
"Exit all 0" alert every fifteen minutes per name.

It surfaced only after 6e62367 added paper_broker.close_partial(): the day
before, every paper scale-out raised AttributeError and no quantity moved. The
first session it could execute drained eleven positions to zero.

These tests pin the two halves of the fix:
  · the write path finalizes the row when a partial sells the remainder
    (paper closes it through close_position; live moves it to CLOSING), and
  · the read path never treats a zero-quantity ACTIVE row as an open position,
    so a legacy row cannot restart the loop.
"""

from __future__ import annotations

from unittest.mock import patch

from tests import cfg_ctx


class _Query:
    """Just enough Supabase builder for load_state(): select/order/limit/eq."""

    def __init__(self, db, name):
        self.db, self.name = db, name

    def select(self, *a, **k):
        return self

    def order(self, *a, **k):
        return self

    def limit(self, *a, **k):
        return self

    def eq(self, *a, **k):
        return self

    def in_(self, *a, **k):
        return self

    def execute(self):
        rows = self.db.rows if self.name == "open_positions" else []
        return type("R", (), {"data": list(rows)})()


class _DB:
    def __init__(self, rows=None):
        self.rows = rows or []

    def table(self, name):
        return _Query(self, name)


def _load_engine(rows):
    from intraday.engine import IntradayEngine
    eng = IntradayEngine(sb=_DB(rows))
    eng._policy = {}          # skip the live policy/regime reads
    eng.load_state()
    return eng


def _bare_engine():
    """IntradayEngine without the constructor's live dependencies."""
    from intraday.engine import IntradayEngine
    eng = IntradayEngine.__new__(IntradayEngine)
    eng.captured_updates = []
    eng.load_calls = []
    eng._update_position = lambda p, upd: eng.captured_updates.append(upd)
    eng.load_state = lambda: eng.load_calls.append(1)
    eng._log_decision_trace = lambda *a, **k: None
    eng._runner_stop_update = lambda d: None
    eng.sb = None
    eng.notifier = None
    return eng


def _position(**overrides):
    row = {"symbol": "X", "framework": "SWING", "mode": "PAPER",
           "product": "CNC", "direction": "LONG", "status": "ACTIVE",
           "entry_price": 100.0, "active_sl": 90.0,
           "current_qty": 3, "actual_qty": 3, "kite_qty": 3,
           "partial_booked_qty": 0}
    row.update(overrides)
    return row


# ── read path ───────────────────────────────────────────────────────────────

def test_load_state_excludes_zero_qty_active_rows():
    eng = _load_engine([
        {"symbol": "HEALTHY", "status": "ACTIVE", "current_qty": 5, "actual_qty": 5},
        {"symbol": "ZOMBIE", "status": "ACTIVE", "current_qty": 0, "actual_qty": 0},
    ])
    assert [p["symbol"] for p in eng.positions] == ["HEALTHY"], (
        f"a zero-qty ACTIVE row must not be watched as open, got: "
        f"{[p['symbol'] for p in eng.positions]}")


def test_load_state_with_only_zero_qty_rows_watches_nothing():
    eng = _load_engine([
        {"symbol": "ZOMBIE", "status": "ACTIVE", "current_qty": 0, "actual_qty": 0},
    ])
    assert eng.positions == [], (
        "the status-vocabulary fallback must not re-admit the flat row")


def test_exit_ladder_does_not_fire_on_a_zero_qty_row():
    eng = _bare_engine()
    eng.positions = [_position(current_qty=0, actual_qty=0, active_sl=110.0)]
    with patch("control.position_lifecycle.evaluate_exit") as evaluate:
        actions = eng.evaluate_positions({"X": 90.0})
    assert actions == []
    assert not evaluate.called, (
        "nothing is left to sell, so the ladder must not even be consulted")


# ── write path ─────────────────────────────────────────────────────────────

def test_paper_partial_that_sells_the_remainder_closes_the_row():
    eng = _bare_engine()
    pos = _position(current_qty=3, actual_qty=3)
    d = {"action": "BOOK_PARTIAL", "book_qty": 3,
         "reason": "PARTIAL_TARGET", "detail": "1.2R >= target"}
    closed = []
    with patch("execution.gates.is_paper", return_value=True), \
         patch("execution.paper_broker.close_position",
               side_effect=lambda *a, **k: closed.append((a, k)) or True), \
         cfg_ctx({}):
        eng._auto_exit(pos, d, ltp=110.0)

    assert closed, ("the last share must close the row through "
                    "close_position(), not leave an ACTIVE zero-qty row")
    upd = eng.captured_updates[0]
    assert upd["current_qty"] == 0 and upd["actual_qty"] == 0
    assert "status" not in upd or upd["status"] != "ACTIVE"


def test_live_partial_that_sells_the_remainder_moves_to_closing():
    from execution.order_manager import OrderResult
    eng = _bare_engine()
    pos = _position(mode="LIVE", framework="INTRADAY", product="MIS",
                    current_qty=3, actual_qty=3)
    d = {"action": "BOOK_PARTIAL", "book_qty": 3,
         "reason": "PARTIAL_TARGET", "detail": "1.2R >= target"}
    with patch("execution.order_manager.place",
               return_value=OrderResult(ok=True, order_id="1", message="ok")), \
         patch("execution.gates.is_paper", return_value=False), \
         cfg_ctx({}):
        eng._auto_exit(pos, d, ltp=110.0)

    last = eng.captured_updates[-1]
    assert last["current_qty"] == 0
    assert last["status"] == "CLOSING", (
        f"a live row sold to zero must leave ACTIVE, got: {last}")
    assert last["exit_signal"] == "PARTIAL_TARGET"


def test_scale_out_that_sells_the_remainder_closes_the_row():
    """The exact 2026-12-10 shape: SCALE_OUT repeated until 1 of 1."""
    eng = _bare_engine()
    eng.notifier = type("N", (), {"send": lambda self, a: None})()
    pos = _position(current_qty=1, actual_qty=1)
    d = {"action": "SCALE_OUT", "book_qty": 1,
         "reason": "regime deterioration", "detail": "-0.2R, regime=RISK OFF"}
    closed = []
    with patch("execution.gates.auto_exit_enabled", return_value=True), \
         patch("execution.gates.is_paper", return_value=True), \
         patch("execution.paper_broker.close_partial",
               return_value=type("F", (), {"ok": True})()), \
         patch("execution.paper_broker.close_position",
               side_effect=lambda *a, **k: closed.append((a, k)) or True), \
         cfg_ctx({}):
        eng.act_on_positions([{"position": pos, "decision": d, "ltp": 110.0}])

    assert closed, ("the scale-out that sells the last share must close the "
                    "row, otherwise the exit ladder re-fires it forever")
    assert eng._scale_out_episode_done(pos), (
        "a successful scale-out must be remembered so the next guard cycle "
        "cannot trim the same position again")


def test_scale_out_is_one_episode_per_position_per_day():
    """Nine shares went to zero in six trims 35 seconds apart on 2026-12-10."""
    eng = _bare_engine()
    eng._policy = {}
    eng._sessions_held = lambda d: 1
    eng._track_excursion = lambda p, l: None
    eng._track_trend_quality = lambda p: None
    eng._shadow_scale_in = lambda p, l: None
    pos = _position()
    eng.positions = [pos]
    so = {"action": "SCALE_OUT", "reason": "regime deterioration",
          "detail": "x", "new_sl": None, "book_qty": 1}
    with patch("control.position_lifecycle.evaluate_exit",
               return_value={"action": "HOLD"}), \
         patch("control.position_lifecycle.evaluate_scale_out", return_value=so), \
         cfg_ctx({}):
        first = eng.evaluate_positions({"X": 100.0})
        eng._record_scale_out(pos)
        second = eng.evaluate_positions({"X": 100.0})

    assert len(first) == 1, f"expected the one trim, got {first}"
    assert second == [], (
        "the same position must not be trimmed again the same session")


def test_scale_out_episode_survives_a_restart():
    """partial_booked_at is persisted, so a new process remembers the trim."""
    from config import IST
    from datetime import datetime
    eng = _bare_engine()
    today = datetime.now(IST).date().isoformat()
    pos = _position(partial_booked_at=f"{today}T11:02:00+05:30")
    assert eng._scale_out_episode_done(pos)
    pos_old = _position(partial_booked_at="2020-01-01T11:02:00+05:30")
    assert not eng._scale_out_episode_done(pos_old)



TESTS = [
    ("load_state excludes zero-qty ACTIVE rows",
     test_load_state_excludes_zero_qty_active_rows),
    ("load_state with only zero-qty rows watches nothing",
     test_load_state_with_only_zero_qty_rows_watches_nothing),
    ("exit ladder does not fire on a zero-qty row",
     test_exit_ladder_does_not_fire_on_a_zero_qty_row),
    ("paper partial selling the remainder closes the row",
     test_paper_partial_that_sells_the_remainder_closes_the_row),
    ("live partial selling the remainder moves to CLOSING",
     test_live_partial_that_sells_the_remainder_moves_to_closing),
    ("scale-out selling the remainder closes the row",
     test_scale_out_that_sells_the_remainder_closes_the_row),
    ("scale-out is one episode per position per day",
     test_scale_out_is_one_episode_per_position_per_day),
    ("scale-out episode memory survives a restart",
     test_scale_out_episode_survives_a_restart),
]
