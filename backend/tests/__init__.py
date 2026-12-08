"""
Offline verification — the checks that would otherwise be rewritten every session.

WHY THIS DIRECTORY EXISTS
-------------------------
Every defect fixed in the shorting, allocator and terminology work was verified
by a script written in a scratch directory and thrown away when the session
ended. The next session that touched the same code rewrote them from scratch —
several hundred lines each time, with the same correction rounds — and in
between there was no regression net at all. Two defects shipped through that
gap: `getattr(st, "minutes_to_close")` in the short runway gate, and the same
pattern preserved in the allocator's own call.

So these are the same checks, kept.

WHAT MAKES THEM CHEAP ENOUGH TO RUN EVERY TIME
-----------------------------------------------
No database, no broker session, no network, no clock dependence. Every test
here is pure arithmetic over in-memory objects, which is possible because the
decision logic in this system is already written that way — `evaluate_exit`,
`score`, `is_worth_taking`, `classify`, `regime_bucket` and the engines are all
pure functions over data. That is not luck; it is the property that made them
testable in the first place, and it is worth protecting.

A test that needs the live book is NOT welcome here. It belongs in
`tools/health.py`, which is the thing that asks the database questions.
The division is: health checks the RUNNING SYSTEM, tests check the LOGIC.

HOW TO ADD ONE
--------------
Expose a module-level `TESTS` list of `(name, fn)`. `fn` takes no arguments and
raises `AssertionError` (or anything) on failure; returning normally is a pass.
Register the module in `tools/verify.py::MODULES`.

Use `cfg_ctx()` for anything that reads `system_config` — it saves and restores
the process-wide cache, so one test's configuration cannot leak into the next.
That leak is a real hazard here: `config._sys_config` is a module global and
several of these tests deliberately set switches the others assume are off.
"""

from __future__ import annotations

import sys
from contextlib import contextmanager
from pathlib import Path

# tests/ -> backend/. Resolved from this file rather than hardcoded, so the
# suite runs from any working directory and on any machine.
BACKEND = Path(__file__).resolve().parent.parent
if str(BACKEND) not in sys.path:
    sys.path.insert(0, str(BACKEND))


@contextmanager
def cfg_ctx(values: dict | None = None):
    """
    Run with a known system_config, then put back whatever was there.

    `config._sys_config` is a process-wide cache. Setting it in one test and
    not restoring it silently changes what every later test reads — and the
    tests here deliberately disagree about switches (one asserts shorts are OFF
    by default, another needs them ON to exercise the engine). Without this,
    the suite's result would depend on the order it happened to run in.
    """
    import config
    saved = config._sys_config
    config._sys_config = dict(values or {})
    try:
        yield
    finally:
        config._sys_config = saved


@contextmanager
def engine_param_ctx(values: dict, engine: str = "IGNITION"):
    """
    Set engine-related keys in BOTH parameter stores for one test.

    The IGN feature reads some keys through `get_param()` (ENGINE_INTELLIGENCE_v2)
    and others through `cfg_bool`/`cfg_int`/`cfg_float` (plain system_config) --
    gate_cfg() reads the former store, the confidence weight the latter. Writing
    both means a test states the value it means, and a later refactor that moves
    a key from one store to the other cannot silently turn the test into a test
    of the default.
    """
    as_cfg = {}
    for k, v in values.items():
        if isinstance(v, bool):
            as_cfg[k] = "true" if v else "false"
        else:
            as_cfg[k] = str(v)
    with engine_intel_ctx(values, engine), cfg_ctx(as_cfg):
        yield


@contextmanager
def engine_intel_ctx(entry_params: dict, engine: str = "IGNITION"):
    """
    Override ENGINE_INTELLIGENCE_v2 for one test, then restore it.

    `cfg_ctx()` writes `config._sys_config`, but engine parameters are read
    from `engine_registry._intelligence_cache` -- a module-level cache loaded
    once from Supabase -- so a cfg_ctx entry for an engine parameter has no
    effect at all. A test that means to tighten `ign_stop_lookback_bars` must
    set this cache directly, or it silently tests the default.
    """
    import copy
    import swing.signals.engine_registry as R
    saved = R._intelligence_cache
    intel = copy.deepcopy(saved) if saved else R.build_default_engine_intelligence()
    eng = intel.setdefault("engines", {}).setdefault(engine, {})
    ep = eng.setdefault("entry_params", {})
    for k, v in entry_params.items():
        # The old cfg_ctx style passed strings; engine params are used
        # numerically and for slicing, so coerce the same way cfg_* did:
        # "true"/"false" -> bool, integer strings -> int, other numbers -> float.
        if isinstance(v, str):
            low = v.strip().lower()
            if low in ("true", "false"):
                v = low == "true"
            else:
                try:
                    v = int(v)
                except ValueError:
                    try:
                        v = float(v)
                    except ValueError:
                        pass
        cur = ep.get(k)
        if isinstance(cur, dict):
            cur["value"] = v
        else:
            ep[k] = {"value": v}
    R._intelligence_cache = intel
    try:
        yield
    finally:
        R._intelligence_cache = saved


def approx(a: float, b: float, tol: float = 1e-12) -> bool:
    """Float equality with an explicit tolerance, so a failure names the bound."""
    return abs(a - b) <= tol
