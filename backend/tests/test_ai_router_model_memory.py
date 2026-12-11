"""
OpenRouter/OpenCode model memory and free-pool balancing (11-Dec-2026).

WHAT THIS CATCHES
-----------------
On 11-Dec the four configured free models each returned finish_reason=length
for the intraday AI call, one after another, and the call failed. The router
already moved to the next model WITHIN a call, but kept no memory BETWEEN
calls: every call started again with the same first model, paid for the same
truncated generation, and fell through again.

It also always tried the configured primary first, so with both OpenRouter and
OpenCode available, OpenCode only ever ran after OpenRouter had already spent
a full failed call. Both are free pools; the turn should alternate.

These pin: a truncated model is skipped for the rest of the run, and the two
free pools alternate first place without changing each pool's model order.
"""

from __future__ import annotations

from tests import cfg_ctx


def _with_clean_state(fn, cfg_values=None):
    from ai import ai_router
    saved = (set(ai_router._TRUNCATED_MODELS), ai_router._PROVIDER_TURN[0],
             dict(ai_router._OR_STATE["dead_until"]),
             ai_router._OR_STATE["last_good"])
    try:
        ai_router._TRUNCATED_MODELS.clear()
        ai_router._PROVIDER_TURN[0] = 0
        ai_router._OR_STATE["dead_until"].clear()
        ai_router._OR_STATE["last_good"] = None
        with cfg_ctx(cfg_values or {}):
            fn(ai_router)
    finally:
        ai_router._TRUNCATED_MODELS.clear()
        ai_router._TRUNCATED_MODELS.update(saved[0])
        ai_router._PROVIDER_TURN[0] = saved[1]
        ai_router._OR_STATE["dead_until"].clear()
        ai_router._OR_STATE["dead_until"].update(saved[2])
        ai_router._OR_STATE["last_good"] = saved[3]


def test_a_truncated_model_is_skipped_for_the_rest_of_the_run():
    def body(ai_router):
        ai_router._TRUNCATED_MODELS.add("openrouter:bad-model")
        assert ai_router._openrouter_attempt_order(
            ["bad-model", "good-model"]) == ["good-model"]

    _with_clean_state(body)


def test_all_truncated_models_leave_nothing_to_try():
    def body(ai_router):
        ai_router._TRUNCATED_MODELS.update(
            {"openrouter:a", "openrouter:b"})
        assert ai_router._openrouter_attempt_order(["a", "b"]) == []

    _with_clean_state(body)


def test_quota_exhaustion_still_wins_over_a_clean_model():
    def body(ai_router):
        ai_router._OR_STATE["dead_until"]["quota-model"] = 9e18
        assert ai_router._openrouter_attempt_order(
            ["quota-model", "good-model"]) == ["good-model"]

    _with_clean_state(body)


def test_the_two_free_pools_alternate_first_place():
    def body(ai_router):
        first = ai_router._balanced_chain(["openrouter", "opencode"])
        second = ai_router._balanced_chain(["openrouter", "opencode"])
        third = ai_router._balanced_chain(["openrouter", "opencode"])
        assert first == ["openrouter", "opencode"]
        assert second == ["opencode", "openrouter"]
        assert third == ["openrouter", "opencode"]

    _with_clean_state(body, {"ai_balance_free_providers": "true"})


def test_balancing_is_a_noop_with_one_pool_or_when_disabled():
    def one_pool(ai_router):
        assert ai_router._balanced_chain(
            ["openrouter", "deepseek"]) == ["openrouter", "deepseek"]

    def disabled(ai_router):
        assert ai_router._balanced_chain(
            ["openrouter", "opencode"]) == ["openrouter", "opencode"]

    _with_clean_state(one_pool)
    _with_clean_state(disabled, {"ai_balance_free_providers": "false"})


TESTS = [
    ("a truncated model is skipped for the rest of the run",
     test_a_truncated_model_is_skipped_for_the_rest_of_the_run),
    ("all truncated models leave nothing to try",
     test_all_truncated_models_leave_nothing_to_try),
    ("quota exhaustion still wins over a clean model",
     test_quota_exhaustion_still_wins_over_a_clean_model),
    ("the two free pools alternate first place",
     test_the_two_free_pools_alternate_first_place),
    ("balancing is a noop with one pool or when disabled",
     test_balancing_is_a_noop_with_one_pool_or_when_disabled),
]
