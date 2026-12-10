"""
intraday_market_context is upserted without touching its GENERATED timestamp.

WHAT THIS CATCHES (2026-12-10)
-----------------------------
EngineExpiryCalendarAgent._update_expiry_features() wrote `timestamp` into the
upsert payload on the belief it was merely DEFAULT NOW(). The column is a
GENERATED column, so Postgres rejects the whole statement:

    428C9: cannot insert a non-DEFAULT value into column "timestamp"

The expiry features silently never updated (twice in the 2026-12-10 log).
The payload must let the database fill the column itself.
"""

from __future__ import annotations

from datetime import date, timedelta
from types import SimpleNamespace
from unittest.mock import patch


class _SB:
    def __init__(self):
        self.payloads: list[tuple[str, dict]] = []

    def table(self, name):
        self._name = name
        return self

    def upsert(self, payload, **kwargs):
        self.payloads.append((self._name, payload))
        return self

    def execute(self):
        return SimpleNamespace(data=[])


def test_expiry_context_upsert_does_not_write_the_generated_timestamp():
    from swing.brain.engine_expiry_calendar import EngineExpiryCalendarAgent

    today = date.today()
    expiries = [
        {"date": (today + timedelta(days=3)).isoformat(), "type": "WEEKLY",
         "year": today.year, "month": today.month, "days_to_expiry": 3},
        {"date": (today + timedelta(days=10)).isoformat(), "type": "MONTHLY",
         "year": today.year, "month": today.month, "days_to_expiry": 10},
    ]
    sb = _SB()
    agent = EngineExpiryCalendarAgent.__new__(EngineExpiryCalendarAgent)
    with patch("swing.brain.engine_expiry_calendar.get_supabase",
               return_value=sb):
        assert agent._update_expiry_features(expiries) == 1

    assert sb.payloads, "the context upsert must still happen"
    table, payload = sb.payloads[0]
    assert table == "intraday_market_context"
    assert "timestamp" not in payload, (
        "timestamp is a GENERATED column: sending any value fails the whole "
        f"upsert (428C9). payload keys: {sorted(payload)}")
    assert payload["days_to_weekly_expiry"] == 3
    assert payload["days_to_monthly_expiry"] == 10


TESTS = [
    ("expiry context write omits the generated timestamp",
     test_expiry_context_upsert_does_not_write_the_generated_timestamp),
]
