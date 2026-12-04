"""
PREFER/NEUTRAL/AVOID now persist per setup (30-Aug-2026, migration 128).

WHAT THIS CATCHES
-----------------
Before this, only AVOID was ever recoverable (as cost_verdict='VETOED_AI').
PREFER/NEUTRAL only nudged confidence in memory and, at best, survived in
one ai_context row per DAY (upserted, overwritten every slow tick) --
reconstructing from that gave 76 verdicts across 23 days, too thin to
measure anything. `_record_setup` now takes the real ai_advisor.Advice and
writes `ai_verdict`/`ai_source` on every row reached AFTER apply() ran.
"""

from __future__ import annotations

from intraday.ai_advisor import Advice


class _RecordingSB:
    def __init__(self):
        self.inserted: list[dict] = []

    def table(self, name):
        assert name == "intraday_setups"
        return self

    def insert(self, row):
        self.inserted.append(row)
        return self

    def execute(self):
        return self


class _FakeSetup:
    symbol = "TCS"
    strategy = "ORB"
    direction = "LONG"
    entry = 100.0
    stop = 99.0
    target = 102.0
    confidence = 0.6
    rationale = ""
    invalidation = ""
    risk_pct = 1.0
    reward_pct = 2.0
    rr = 2.0
    meta: dict = {}


def _engine(sb=None):
    from intraday.engine import IntradayEngine
    eng = IntradayEngine.__new__(IntradayEngine)
    eng.sb = sb or _RecordingSB()
    eng._recorded = {}
    return eng


def test_advice_writes_verdict_and_source():
    sb = _RecordingSB()
    eng = _engine(sb)
    advice = Advice("TCS", "ORB", "PREFER", 0.10, "strong RS", "ai")
    eng._record_setup(_FakeSetup(), "PRIME", 0.0, "TAKEN", 10, advice=advice)
    row = sb.inserted[0]
    assert row["ai_verdict"] == "PREFER"
    assert row["ai_source"] == "ai"


def test_no_advice_writes_null_not_a_missing_key():
    """Absent must be a recorded None, not an omitted key -- the same rule
    ATR/regime_at_detection instrumentation already follows.
    
    With Option A (only TAKEN to Supabase), this tests TAKEN verdict with no advice.
    """
    sb = _RecordingSB()
    eng = _engine(sb)
    # Use TAKEN verdict (only verdict that writes to Supabase under Option A)
    eng._record_setup(_FakeSetup(), "PRIME", 0.0, "TAKEN", 0)
    row = sb.inserted[0]
    assert "ai_verdict" in row and row["ai_verdict"] is None
    assert "ai_source" in row and row["ai_source"] is None


def test_blocked_verdicts_do_not_write_to_supabase():
    """Option A: blocked verdicts (BLOCKED_STRUCTURE, VETOED_AI, etc.)
    are logged locally in JSONL but NOT written to Supabase."""
    sb = _RecordingSB()
    eng = _engine(sb)
    eng._record_setup(_FakeSetup(), "PRIME", 0.0, "BLOCKED_STRUCTURE", 0)
    eng._record_setup(_FakeSetup(), "PRIME", 0.0, "VETOED_AI", 0)
    eng._record_setup(_FakeSetup(), "PRIME", 0.0, "BELOW_CONVICTION", 0)
    # No rows should be inserted for blocked verdicts
    assert len(sb.inserted) == 0


def test_prior_only_advice_is_distinguishable_from_a_real_ai_call():
    """source='prior' must survive -- collapsing it into 'ai' would dilute
    the NEUTRAL bucket with rows the LLM never actually reviewed."""
    sb = _RecordingSB()
    eng = _engine(sb)
    advice = Advice("TCS", "ORB", "NEUTRAL", 0.05, "ORB has resolved 40 at 55% hit", "prior")
    eng._record_setup(_FakeSetup(), "PRIME", 0.0, "TAKEN", 10, advice=advice)
    assert sb.inserted[0]["ai_source"] == "prior"


def test_every_post_ai_review_call_site_passes_advice():
    """
    Asserted against the source, not by eye -- the same discipline
    test_sdn_confidence_cap.py's test_every_sdn_setup_path_consults_it uses.
    Six call sites sit after ai_advisor.apply() (VETOED_AI,
    BELOW_CONVICTION, BLOCKED_SIZING, BLOCKED_LIQUIDITY, BLOCKED_DEPTH,
    TAKEN/REJECTED_COST) and must all pass advice=advice, so a seventh site
    added later without it fails this rather than silently staying NULL.
    BLOCKED_SIZING added 09-Sep-2026 alongside the fix that stopped a
    RISK_OFF-zeroed budget refusing a candidate with no row at all (see
    docs/FINDINGS.md, 09-Sep-2026) -- the count here is the reason that fix
    could not silently omit advice the way the original bug omitted a row.

    Points at _evaluate_one_intraday_candidate(), not evaluate_intraday_
    setups() itself -- 08-Sep-2026, the per-symbol decision body (including
    all five of these call sites) was factored out into that method so
    IGN's fast-entry path (event_core.py) could reuse the exact same
    pipeline for one candidate. Re-pointed here rather than widening the
    source scan to both methods, so this stays a check on the ONE place
    these call sites actually live, not a check that could pass by summing
    across two functions.
    """
    import inspect
    from intraday import engine as M
    src = inspect.getsource(M.IntradayEngine._evaluate_one_intraday_candidate)
    assert src.count("advice=advice") == 6, (
        f"expected exactly 6 call sites passing advice=advice, "
        f"found {src.count('advice=advice')}")


def test_qty_zero_is_recorded_as_blocked_sizing_not_a_bare_return():
    """
    09-Sep-2026. `if qty <= 0:` used to be a BARE `return None` -- the one
    gate in this function that could refuse a candidate with NO row in
    intraday_setups at all, found while investigating why a RISK_OFF day's
    real gainers/losers were not caught: mc.size_multiplier is 0.0 for a
    LONG in RISK_OFF (market_context.py), which zeroes `budget` here for
    EVERY long candidate rather than refusing it with a name. Source-pinned
    like the advice=advice count above, for the same reason -- exercising
    this branch end to end needs a live stock row, AI advisor state and
    depth data this file's own tests already avoid reconstructing from
    scratch.
    """
    import inspect
    from intraday import engine as M
    src = inspect.getsource(M.IntradayEngine._evaluate_one_intraday_candidate)
    i = src.find("if qty <= 0:")
    assert i != -1, "the qty<=0 sizing gate must still exist"
    window = src[i:i + 1300]
    ret_pos = window.find("return None")
    assert ret_pos != -1, "the gate must still return None"
    rec_pos = window.find("_record_setup(")
    assert rec_pos != -1 and "BLOCKED_SIZING" in window[:ret_pos], (
        "a qty<=0 refusal must be recorded, not a bare return -- the exact "
        "gap this fix closed")
    assert rec_pos < ret_pos, (
        "the row must be recorded BEFORE returning, not after (dead code)")


TESTS = [
    ("advice writes ai_verdict and ai_source", test_advice_writes_verdict_and_source),
    ("no advice writes NULL, not a missing key",
     test_no_advice_writes_null_not_a_missing_key),
    ("prior-only advice keeps ai_source='prior', not collapsed into 'ai'",
     test_prior_only_advice_is_distinguishable_from_a_real_ai_call),
    ("every post-AI-review call site passes advice=advice",
     test_every_post_ai_review_call_site_passes_advice),
    ("qty<=0 is recorded as BLOCKED_SIZING, not a bare return",
     test_qty_zero_is_recorded_as_blocked_sizing_not_a_bare_return),
]
