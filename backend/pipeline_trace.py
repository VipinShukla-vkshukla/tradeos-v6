"""Best-effort JSONL timing trace for pipeline diagnostics.

This module deliberately records no prompts, responses, credentials, or error
bodies.  Trace failures must never change pipeline behavior.
"""
from __future__ import annotations

import json
import os
import threading
from datetime import datetime, timezone
from pathlib import Path

_TRACE_LOCK = threading.Lock()


def trace_path() -> Path:
    run_id = os.environ.get("GITHUB_RUN_ID", "local")
    backend_dir = Path(__file__).resolve().parent
    default = backend_dir / "logs" / f"pipeline_trace_{run_id}.jsonl"
    return Path(os.environ.get("PIPELINE_TRACE_FILE", str(default)))


def emit_trace(event: str, name: str, **fields) -> None:
    """Append one event, returning silently if tracing itself fails."""
    try:
        record = {
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "event": event,
            "name": name,
            "run_id": os.environ.get("GITHUB_RUN_ID", "local"),
            "run_attempt": os.environ.get("GITHUB_RUN_ATTEMPT", "1"),
            "sha": os.environ.get("GITHUB_SHA"),
            **fields,
        }
        path = trace_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        serialized = json.dumps(record, default=str, ensure_ascii=False) + "\n"
        with _TRACE_LOCK:
            with path.open("a", encoding="utf-8") as f:
                f.write(serialized)
                f.flush()
    except Exception:
        # Diagnostics must never affect trading output or pipeline completion.
        return
