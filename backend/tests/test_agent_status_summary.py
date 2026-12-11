"""
The continuous-agent status line (11-Dec-2026).

WHAT THIS CATCHES
-----------------
The coordinator's Telegram alert rendered every non-success status as ❌ and
showed nothing but the status word:

    ❌ kelly_sizing: dormant
    ❌ capital_recycling: dormant

Dormant is the DESIGNED state until the Phase 5 preconditions are met, so the
alert cried failure every cycle for two healthy agents. At the same time the
daemon's AgentManager discarded every successful result, so sixteen agent
threads ran all session with nothing in the log to say what they did.

These pin the shared helpers both callers now use: the right emoji per status,
and a compact detail line that keeps counts/verdicts/gaps while dropping the
bulky nested payloads that would blow past Telegram's length limit.
"""

from __future__ import annotations


def test_status_emoji_distinguishes_dormant_from_failure():
    from swing.brain.observability import agent_status_emoji
    assert agent_status_emoji("success") == "✅"
    assert agent_status_emoji("executed") == "✅"
    assert agent_status_emoji("dormant") == "⏸️", (
        "dormant is a designed state, not a failure")
    assert agent_status_emoji("disabled") == "⏸️"
    assert agent_status_emoji("no_positions") == "ℹ️"
    assert agent_status_emoji("error") == "❌"
    assert agent_status_emoji("failed") == "❌"
    assert agent_status_emoji("something_new") == "❔"
    assert agent_status_emoji(None) == "❔"


def test_success_detail_keeps_counts_and_verdicts():
    from swing.brain.observability import format_agent_result
    out = format_agent_result({
        "status": "success", "overall_pass": True, "engines_checked": 20,
        "engines_passed": 20, "engines_failed": 0,
        "details": {"ADANIGREEN": {"pass": True}, "BEML": {"pass": True}},
    })
    assert "engines_checked=20" in out
    assert "engines_failed=0" in out
    assert "overall_pass=True" in out
    assert "details" not in out, (
        "per-engine detail is too large for a one-line alert")
    assert "status" not in out


def test_dormant_detail_surfaces_the_phase5_gaps():
    from swing.brain.observability import format_agent_result
    out = format_agent_result({
        "status": "dormant",
        "gaps": {
            "allocation_decisions": "12/200",
            "closed_positions": "3/100",
            "allocator_live_beating_greedy": False,
            "capital": "₹500,000/₹500,000",
        },
    })
    assert "gaps=" in out
    assert "allocation_decisions=12/200" in out
    assert "closed_positions=3/100" in out
    assert "allocator_live_beating_greedy=False" in out


def test_error_detail_survives_but_bulky_payloads_do_not():
    from swing.brain.observability import format_agent_result
    out = format_agent_result({
        "status": "error", "error": "broker timeout",
        "kelly_fractions": {f"ENGINE_{i}": 0.1 for i in range(50)},
        "recycle": {"symbol": "X", "net_benefit_r": 0.4},
        "timestamp": "2026-12-11T10:00:00",
    })
    assert "error=broker timeout" in out
    assert "kelly_fractions" not in out
    assert "recycle" not in out
    assert "timestamp" not in out


def test_detail_is_capped_for_telegram():
    from swing.brain.observability import format_agent_result
    out = format_agent_result({"status": "error", "error": "x" * 500},
                              max_chars=80)
    assert len(out) == 80
    assert out.endswith("…")
    assert out.startswith("error=")


def test_detail_caps_item_count_and_handles_empty_results():
    from swing.brain.observability import format_agent_result
    out = format_agent_result({f"k{i}": i for i in range(20)})
    assert out.count("k") == 6, out  # six items, then the ellipsis marker
    assert out.endswith("…")
    assert format_agent_result({}) == ""
    assert format_agent_result(None) == ""


TESTS = [
    ("status emoji distinguishes dormant from failure",
     test_status_emoji_distinguishes_dormant_from_failure),
    ("success detail keeps counts and verdicts",
     test_success_detail_keeps_counts_and_verdicts),
    ("dormant detail surfaces the phase 5 gaps",
     test_dormant_detail_surfaces_the_phase5_gaps),
    ("error detail survives but bulky payloads do not",
     test_error_detail_survives_but_bulky_payloads_do_not),
    ("detail is capped for telegram", test_detail_is_capped_for_telegram),
    ("detail caps item count and handles empty results",
     test_detail_caps_item_count_and_handles_empty_results),
]
