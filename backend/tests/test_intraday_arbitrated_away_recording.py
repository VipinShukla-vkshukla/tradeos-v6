"""
ARBITRATED_AWAY recording (docs/FINDINGS.md, 10-Sep-2026) — an ACTIVE engine
that loses arbitration to a rival now gets its own row, the same way a
SHADOW-lifecycle engine already did. Without this, RNG (11 lifetime taken
trades) and PBK (5) can never accumulate the evidence that would let them
start winning: `expected_r_for()` correctly never lets an unmeasured engine
outrank a measured one (test_engine_fairness_and_bands.py already pins that
as intended behaviour) — but the LOSER of that comparison was simply
discarded, with no row, no outcome, no way to ever stop being unmeasured.

Tests `_record_setup()` directly, the same real function the live loop
calls — not a reimplementation.

WHY THESE READ THE AUDIT LOG
---------------------------
Since Option A (10-Aug-2026) `_record_setup()` inserts only TAKEN rows into
`intraday_setups`; every other verdict (ARBITRATED_AWAY, SHADOW, BLOCKED_*)
goes to logs/intraday_setups.jsonl. Asserting on a fake client's inserts
could never see the verdicts these tests are about, however correctly the
engine recorded them.
"""

from __future__ import annotations

import json
import os
import tempfile
from functools import wraps
from pathlib import Path

import pytest

from tests import cfg_ctx


class _Setup:
    def __init__(self, symbol="RELIANCE", strategy="PBK", confidence=0.60):
        self.symbol = symbol
        self.strategy = strategy
        self.confidence = confidence
        self.rr = 2.0
        self.entry, self.stop, self.target = 100.0, 99.0, 102.0
        self.risk_pct, self.reward_pct = 1.0, 2.0
        self.direction = "LONG"
        self.rationale = "test fixture"
        self.invalidation = "test"
        self.meta = {"lifecycle": "ACTIVE", "sub_engine": strategy, "family": strategy}


def _engine():
    from intraday.engine import IntradayEngine
    eng = IntradayEngine.__new__(IntradayEngine)
    eng.sb = None              # a non-TAKEN verdict never touches the database
    eng._recorded = {}
    return eng


def _rows() -> list[dict]:
    p = Path("logs/intraday_setups.jsonl")
    if not p.exists():
        return []
    return [json.loads(line) for line in
            p.read_text(encoding="utf-8").splitlines() if line.strip()]


@pytest.fixture(autouse=True)
def _isolated_logs(tmp_path, monkeypatch):
    """The audit log is written to ./logs; keep each test's out of the repo."""
    monkeypatch.chdir(tmp_path)
    yield


def _isolated(fn):
    """Run fn in a fresh temp cwd, whatever runner invoked it.

    tools.verify does not run pytest fixtures, so without this the autouse
    fixture above never chdirs and _rows() reads the repo's real,
    accumulated logs/intraday_setups.jsonl — every exact-row-count
    assertion then fails on rows written by earlier runs (proven on
    bdd7591, before these tests read the audit log). Wrapping the TESTS
    entries makes the isolation hold under both runners; under pytest the
    fixture chdirs first and the wrapper restores cwd to that tmp_path.
    """
    @wraps(fn)
    def _run():
        cwd = os.getcwd()
        with tempfile.TemporaryDirectory() as td:
            os.chdir(td)
            try:
                fn()
            finally:
                os.chdir(cwd)
    return _run


def test_record_setup_accepts_the_new_verdict_cleanly():
    """No hardcoded verdict allowlist -- ARBITRATED_AWAY flows through to
    cost_verdict exactly like any other verdict string."""
    eng = _engine()
    s = _Setup()
    with cfg_ctx({}):
        eng._record_setup(s, "OPEN", 0.0, "ARBITRATED_AWAY", 0)
    rows = _rows()
    assert len(rows) == 1
    row = rows[0]
    assert row["cost_verdict"] == "ARBITRATED_AWAY"
    assert row["strategy"] == "PBK"  # family, falls back to strategy when unset
    assert row["meta"]["qty"] == 0


def test_arbitrated_away_never_written_as_a_traded_qty():
    eng = _engine()
    s = _Setup()
    with cfg_ctx({}):
        eng._record_setup(s, "OPEN", 0.0, "ARBITRATED_AWAY", 0)
    assert _rows()[0]["meta"]["qty"] == 0


def test_dedup_still_applies_to_arbitrated_away_same_as_every_other_verdict():
    """The SAME 15s-repeat guard that stops SHADOW/BLOCKED_* from spamming
    duplicate rows must also bound ARBITRATED_AWAY -- an engine losing
    arbitration every cycle for an hour must not write an hour of rows."""
    eng = _engine()
    s = _Setup()
    with cfg_ctx({}):
        eng._record_setup(s, "OPEN", 0.0, "ARBITRATED_AWAY", 0)
        eng._record_setup(s, "OPEN", 0.0, "ARBITRATED_AWAY", 0)
        eng._record_setup(s, "OPEN", 0.0, "ARBITRATED_AWAY", 0)
    assert len(_rows()) == 1, "the same setup, same verdict, must dedup like any other"


def test_a_verdict_change_still_writes_a_fresh_row():
    """If the same setup later WINS arbitration (or gets blocked on merit),
    that is a real change and must be recorded, not swallowed by dedup."""
    eng = _engine()
    s = _Setup()
    with cfg_ctx({}):
        eng._record_setup(s, "OPEN", 0.0, "ARBITRATED_AWAY", 0)
        eng._record_setup(s, "OPEN", 0.0, "BLOCKED_STRUCTURE", 0)
    rows = _rows()
    assert len(rows) == 2
    assert [r["cost_verdict"] for r in rows] == ["ARBITRATED_AWAY", "BLOCKED_STRUCTURE"]


def test_shadow_and_arbitrated_away_are_never_the_same_verdict():
    """A SHADOW-lifecycle engine and an ACTIVE engine that lost arbitration
    are different facts (retired vs. eligible-but-beaten) -- must stay
    distinct verdicts so a reader can never conflate the two populations."""
    eng = _engine()
    shadow = _Setup(strategy="GDB")
    shadow.meta["lifecycle"] = "SHADOW"
    active = _Setup(strategy="PBK")
    with cfg_ctx({}):
        eng._record_setup(shadow, "OPEN", 0.0, "SHADOW", 0)
        eng._record_setup(active, "OPEN", 0.0, "ARBITRATED_AWAY", 0)
    verdicts = {r["strategy"]: r["cost_verdict"] for r in _rows()}
    assert verdicts["GDB"] == "SHADOW"
    assert verdicts["PBK"] == "ARBITRATED_AWAY"


TESTS = [
    ("_record_setup accepts ARBITRATED_AWAY cleanly", _isolated(test_record_setup_accepts_the_new_verdict_cleanly)),
    ("ARBITRATED_AWAY never written as a traded qty", _isolated(test_arbitrated_away_never_written_as_a_traded_qty)),
    ("dedup still applies to ARBITRATED_AWAY", _isolated(test_dedup_still_applies_to_arbitrated_away_same_as_every_other_verdict)),
    ("a verdict change still writes a fresh row", _isolated(test_a_verdict_change_still_writes_a_fresh_row)),
    ("SHADOW and ARBITRATED_AWAY are never the same verdict", _isolated(test_shadow_and_arbitrated_away_are_never_the_same_verdict)),
]
