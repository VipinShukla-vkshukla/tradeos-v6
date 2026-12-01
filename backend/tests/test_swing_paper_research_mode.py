"""
swing_paper_research_mode - when enabled, allocator and market-exposure
verdicts are recorded but do not block swing entries. For paper/live parity,
this relaxation applies identically in PAPER and LIVE when the flag is on;
operators must be aware it relaxes gates in both modes.
"""

from __future__ import annotations

from tests import cfg_ctx

PAPER = {"swing_trading_mode": "PAPER", "alloc_live_swing": "true"}
LIVE = {"swing_trading_mode": "LIVE", "alloc_live_swing": "true"}
ON = {"swing_paper_research_mode": "true"}


class _Eng:
    _verdicts = {("HAL", "CNC"): {"verdict": "DECLINE", "reason": "edge -0.0104 below the bar 0"}}


def _permit(flags):
    from intraday.engine import IntradayEngine
    with cfg_ctx(flags):
        return IntradayEngine.allocator_permits(_Eng(), "HAL", "CNC", "SWING")


def test_declined_swing_entry_permitted_in_paper_research_mode():
    ok, why = _permit({**PAPER, **ON})
    assert ok and "research" in why.lower(), (ok, why)


def test_live_applies_research_mode_for_parity():
    ok, why = _permit({**LIVE, **ON})
    assert ok and "research" in why.lower(), (ok, why)


def test_paper_without_research_mode_keeps_the_veto():
    ok, _why = _permit(PAPER)
    assert not ok


def test_intraday_unaffected():
    from intraday.engine import IntradayEngine

    class E:
        _verdicts = {("HAL", "MIS"): {"verdict": "DECLINE", "reason": "x"}}
    with cfg_ctx({**PAPER, **ON, "alloc_live_intraday": "true", "intraday_trading_mode": "PAPER"}):
        ok, _ = IntradayEngine.allocator_permits(E(), "HAL", "MIS", "INTRADAY")
    assert not ok


def test_exposure_recorded_not_applied_when_research_mode_on():
    from analysis.market_exposure import Exposure, for_entries
    corr = Exposure("CORRECTION", max_new=2, size_mult=0.5, reasons=("x",))
    with cfg_ctx({**PAPER, **ON}):
        assert for_entries(corr).state == "NORMAL"
    with cfg_ctx({**LIVE, **ON}):
        assert for_entries(corr).state == "NORMAL"
    with cfg_ctx(PAPER):
        assert for_entries(corr).state == "CORRECTION"
    with cfg_ctx(LIVE):
        assert for_entries(corr).state == "CORRECTION"


def test_daemon_and_simulate_route_exposure_through_for_entries():
    import inspect
    from intraday.engine import IntradayEngine
    import tools.simulate as sim
    assert "for_entries(" in inspect.getsource(IntradayEngine._swing_exposure)
    assert "for_entries(" in inspect.getsource(sim)


def test_health_warns_when_research_mode_is_on():
    from tools.health import research_mode_problem
    with cfg_ctx({**LIVE, **ON}):
        assert research_mode_problem()
    with cfg_ctx({**PAPER, **ON}):
        assert research_mode_problem()
    with cfg_ctx(PAPER):
        assert not research_mode_problem()


TESTS = [
    ("declined swing entry permitted in paper research mode",
     test_declined_swing_entry_permitted_in_paper_research_mode),
    ("LIVE applies research mode for parity", test_live_applies_research_mode_for_parity),
    ("paper without research mode keeps the veto", test_paper_without_research_mode_keeps_the_veto),
    ("intraday allocator veto unaffected", test_intraday_unaffected),
    ("exposure recorded, not applied, when research mode on",
     test_exposure_recorded_not_applied_when_research_mode_on),
    ("daemon and simulate route exposure through for_entries",
     test_daemon_and_simulate_route_exposure_through_for_entries),
    ("health warns when research mode is on", test_health_warns_when_research_mode_is_on),
]
