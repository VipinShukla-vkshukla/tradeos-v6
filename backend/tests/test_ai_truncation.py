"""
A truncated LLM completion must not be returned as if it were complete.

WHY THIS EXISTS
---------------
On 2026-12-10 ai_router logged three finish_reason=length completions (4,000
completion tokens, the cap) and handed the half-written text back to callers.
intraday.ai_advisor then tried to parse it and failed with "Expecting ','
delimiter" — a parser error that says nothing about the real cause: the model
was cut off. The fix raises at the router so the provider chain can try the
next model, which is the only recovery that can produce a complete answer.
"""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import patch


def _client_returning(resp):
    return SimpleNamespace(
        chat=SimpleNamespace(completions=SimpleNamespace(
            create=lambda **kwargs: resp)))


def _resp(finish_reason, content):
    return SimpleNamespace(
        choices=[SimpleNamespace(
            finish_reason=finish_reason,
            message=SimpleNamespace(content=content))],
        usage=SimpleNamespace(completion_tokens=4000, prompt_tokens=10),
    )


def test_truncated_completion_raises_instead_of_returning_half_an_answer():
    from ai.ai_router import _openai_compat_once

    with patch("ai.ai_router.emit_trace"), \
         patch("ai.usage_tracker.log_usage"):
        try:
            _openai_compat_once(
                _client_returning(_resp("length", '{"ranked": [')),
                "model", "prompt", 4000, {},
                name="openrouter", call_site="test", framework=None)
        except RuntimeError as e:
            assert "truncated" in str(e)
        else:
            raise AssertionError("a length-truncated completion must raise")


def test_complete_completion_still_returns_its_text():
    from ai.ai_router import _openai_compat_once

    with patch("ai.ai_router.emit_trace"), \
         patch("ai.usage_tracker.log_usage"):
        out = _openai_compat_once(
            _client_returning(_resp("stop", '  {"ok": true}  ')),
            "model", "prompt", 4000, {},
            name="openrouter", call_site="test", framework=None)
    assert out == '{"ok": true}'


TESTS = [
    ("truncated completion raises instead of being returned",
     test_truncated_completion_raises_instead_of_returning_half_an_answer),
    ("complete completion still returns its text",
     test_complete_completion_still_returns_its_text),
]
