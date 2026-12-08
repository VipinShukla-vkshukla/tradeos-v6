from __future__ import annotations

import json
from unittest.mock import patch

import pytest

import run_pipeline
from ai import ai_decision_engine
from ai.ai_router import _call_with_timeout
import pipeline_trace
from tests import cfg_ctx


def _events(path) -> list[dict]:
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]


def test_success_emits_started_and_finished_without_changing_result(tmp_path, monkeypatch):
    trace = tmp_path / "pipeline.jsonl"
    monkeypatch.setenv("PIPELINE_TRACE_FILE", str(trace))

    original_result = {"ok": True, "value": 123}
    result = run_pipeline.run_step("test_step", lambda: original_result, fatal=False)

    assert result["ok"] is True
    assert result["result"] == original_result
    assert result["elapsed"] >= 0

    events = _events(trace)
    assert [e["event"] for e in events] == ["started", "finished"]
    assert all(e["name"] == "test_step" for e in events)
    assert events[0]["fatal"] is False
    assert events[1]["ok"] is True
    assert events[1]["fatal"] is False
    assert events[1]["elapsed_s"] >= 0


def test_failure_nonfatal_preserves_existing_return_and_emits_failed(tmp_path, monkeypatch):
    trace = tmp_path / "pipeline.jsonl"
    monkeypatch.setenv("PIPELINE_TRACE_FILE", str(trace))

    def explode():
        raise RuntimeError("secret response body must not enter trace")

    result = run_pipeline.run_step("bad_step", explode, fatal=False)

    assert result["ok"] is False
    assert result["error"] == "secret response body must not enter trace"
    assert result["elapsed"] >= 0

    events = _events(trace)
    assert [e["event"] for e in events] == ["started", "failed"]
    assert events[1]["ok"] is False
    assert events[1]["error_type"] == "RuntimeError"
    assert events[1]["fatal"] is False
    assert events[1]["elapsed_s"] >= 0
    serialized = trace.read_text(encoding="utf-8")
    assert "secret response body must not enter trace" not in serialized


def test_failure_fatal_rethrows_after_emitting_failed(tmp_path, monkeypatch):
    trace = tmp_path / "pipeline.jsonl"
    monkeypatch.setenv("PIPELINE_TRACE_FILE", str(trace))

    def explode():
        raise ValueError("boom")

    with pytest.raises(ValueError, match="boom"):
        run_pipeline.run_step("fatal_step", explode, fatal=True)

    events = _events(trace)
    assert [e["event"] for e in events] == ["started", "failed"]
    assert events[1]["error_type"] == "ValueError"
    assert events[1]["fatal"] is True


def test_started_without_closed_event_represents_external_cancellation(tmp_path, monkeypatch):
    trace = tmp_path / "pipeline.jsonl"
    monkeypatch.setenv("PIPELINE_TRACE_FILE", str(trace))

    pipeline_trace.emit_trace("started", "24_ai_decision_engine")
    events = _events(trace)
    closed = {e["name"] for e in events if e["event"] in ("finished", "failed")}
    incomplete = [e for e in events if e["event"] == "started" and e["name"] not in closed]

    assert [e["name"] for e in incomplete] == ["24_ai_decision_engine"]


def test_trace_write_failure_cannot_change_pipeline_result(monkeypatch):
    def fail_trace(*args, **kwargs):
        raise OSError("trace volume unavailable")

    monkeypatch.setattr(pipeline_trace, "trace_path", fail_trace)
    assert pipeline_trace.emit_trace("started", "x") is None

    monkeypatch.setenv("PIPELINE_TRACE_FILE", "")
    result = run_pipeline.run_step("test_step", lambda: {"value": 42})
    assert result["ok"] is True
    assert result["result"] == {"value": 42}


def test_provider_timing_is_recorded_without_payloads(tmp_path, monkeypatch):
    trace = tmp_path / "pipeline.jsonl"
    monkeypatch.setenv("PIPELINE_TRACE_FILE", str(trace))

    def fake_provider(provider, prompt, *rest):
        return "response"

    args = ("openrouter", object(), "sensitive prompt", 1000, "ai_decision_engine", "SWING")
    # _call_with_timeout receives provider, provider_obj, prompt, max_tokens, call_site, framework.
    # Use the real arg shape; fn receives provider_obj as args[1], not prompt in args[2].
    result = _call_with_timeout(lambda *a: "response", args, timeout_sec=1)
    assert result == "response"

    events = _events(trace)
    assert [e["event"] for e in events] == ["provider_started", "provider_finished"]
    assert events[0]["name"] == "openrouter"
    assert events[0]["call_site"] == "ai_decision_engine"
    assert events[0]["max_tokens"] == 1000
    assert events[1]["elapsed_s"] >= 0
    serialized = trace.read_text(encoding="utf-8")
    assert "sensitive prompt" not in serialized
    assert "response" not in serialized


def test_batch_counts_and_b20_n20_single_call(tmp_path, monkeypatch):
    trace_file = tmp_path / "pipeline.jsonl"
    monkeypatch.setenv("PIPELINE_TRACE_FILE", str(trace_file))

    captured = []
    monkeypatch.setattr(ai_decision_engine, "emit_trace",
                        lambda event, name, **fields: captured.append((event, name, fields)))

    ctx = {"candidates": [{"symbol": f"SYM{i}"} for i in range(20)]}
    with cfg_ctx({"ai_decision_batch_size": "20"}), \
         patch("ai.ai_decision_engine.call_ai",
               return_value={"ranked_candidates": []}) as call_ai, \
         patch("ai.ai_decision_engine.build_prompt", return_value="prompt"):
        ai_decision_engine.call_ai_batched(ctx, "2026-12-09")

    assert call_ai.call_count == 1
    prepared = [fields for event, _, fields in captured if event == "candidates_prepared"]
    assert prepared == [{
        "candidate_count": 20,
        "symbols_to_rank": 20,
        "batch_size": 20,
        "batches": 1,
    }]
    started = [fields for event, _, fields in captured if event == "batch_started"]
    assert started[0]["batches"] == 1
    assert started[0]["requested_count"] == 20
    assert all(name == "24_ai_decision_engine" for _, name, _ in captured)


def test_batch_counts_b15_n20_two_calls(tmp_path, monkeypatch):
    monkeypatch.setenv("PIPELINE_TRACE_FILE", str(tmp_path / "pipeline.jsonl"))
    captured = []
    monkeypatch.setattr(ai_decision_engine, "emit_trace",
                        lambda event, name, **fields: captured.append((event, name, fields)))

    ctx = {"candidates": [{"symbol": f"SYM{i}"} for i in range(20)]}
    with cfg_ctx({"ai_decision_batch_size": "15"}), \
         patch("ai.ai_decision_engine.call_ai",
               return_value={"ranked_candidates": []}) as call_ai, \
         patch("ai.ai_decision_engine.build_prompt", return_value="prompt"):
        ai_decision_engine.call_ai_batched(ctx, "2026-12-09")

    assert call_ai.call_count == 2
    prepared = [fields for event, _, fields in captured if event == "candidates_prepared"]
    assert prepared[0]["batch_size"] == 15
    assert prepared[0]["batches"] == 2
