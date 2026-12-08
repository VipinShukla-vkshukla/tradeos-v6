"""
TradeOS v7 — Local Log Writer
==============================
Drop-in replacement for Supabase logging that writes to local JSONL files.
Agents use this instead of Supabase for logging - zero external dependency,
instant writes, unlimited retention, and accessible via HTTP log server.
"""

from __future__ import annotations

import os
import sys
import json
import uuid
import traceback
import gzip
import time
from contextlib import contextmanager
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Dict, List, Optional, Union
from dataclasses import dataclass, asdict
from typing import Optional

# ─── Configuration ────────────────────────────────────────────────────────────

# Log root: overridable via TRADEOS_LOG_ROOT; defaults to /var/log/tradeos.
# Directory creation is best-effort: a permission error here must not crash
# the import (and therefore the whole pipeline step), since log writes are
# deferred to per-entry _write_jsonl calls which attempt the dir again.
LOG_ROOT = Path(os.environ.get("TRADEOS_LOG_ROOT", "/var/log/tradeos")).resolve()

try:
    LOG_ROOT.mkdir(parents=True, exist_ok=True)
except OSError as exc:  # pragma: no cover - environment-dependent
    print(f"[tradeos] WARNING: could not create log root {LOG_ROOT}: {exc}")

# Subdirectories
AGENT_LOGS_DIR = LOG_ROOT / "agents"
PIPELINE_LOGS_DIR = LOG_ROOT / "pipeline"
ERROR_LOGS_DIR = LOG_ROOT / "errors"
DECISION_LOGS_DIR = LOG_ROOT / "decisions"
MODEL_INFERENCE_DIR = LOG_ROOT / "model_inference"
PIPELINE_RUNS_DIR = LOG_ROOT / "pipeline_runs"

for d in [LOG_ROOT, AGENT_LOGS_DIR, PIPELINE_LOGS_DIR, ERROR_LOGS_DIR,
          DECISION_LOGS_DIR, MODEL_INFERENCE_DIR, PIPELINE_RUNS_DIR]:
    try:
        d.mkdir(parents=True, exist_ok=True)
    except OSError as exc:  # pragma: no cover - environment-dependent
        print(f"[tradeos] WARNING: could not create log dir {d}: {exc}")

# ─── Core Types ──────────────────────────────────────────────────────────────

@dataclass
class LogEntry:
    """Standardized log entry structure."""
    trace_id: str = ""
    timestamp: str = ""
    agent_name: str = ""
    event_type: str = ""
    level: str = "INFO"
    message: str = ""
    inputs: dict = None
    outputs: dict = None
    duration_ms: int = None
    error_type: str = None
    error_message: str = None
    stack_trace: str = None
    symbol: str = None
    signal_id: str = None
    decision_id: str = None
    confidence: float = None
    model_name: str = None
    model_provider: str = None
    prompt_tokens: int = None
    completion_tokens: int = None
    latency_ms: int = None
    metadata: dict = None
    retrain_signal: bool = False
    retrain_priority: str = None
    retrain_reason: str = None

    def __post_init__(self):
        if not self.trace_id:
            import uuid
            self.trace_id = str(uuid.uuid4())[:8]
        if not self.timestamp:
            self.timestamp = datetime.now().isoformat()
        if not self.level:
            self.level = "INFO"
        if self.inputs is None:
            self.inputs = {}
        if self.outputs is None:
            self.outputs = {}
        if self.metadata is None:
            self.metadata = {}

    def to_dict(self) -> dict:
        d = {k: v for k, v in asdict(self).items() if v is not None}
        return d


# ─── Core Log Writer ────────────────────────────────────────────────────────

class LocalLogWriter:
    """
    Drop-in replacement for Supabase logging.
    Writes JSONL files to local disk - zero external dependency,
    instant writes, unlimited retention.
    """
    
    def __init__(self, agent_name: str, log_root: str = None):
        self.agent_name = agent_name
        self.log_root = Path(os.environ.get("TRADEOS_LOG_ROOT", "/var/log/tradeos")).resolve()
        try:
            self.log_root.mkdir(parents=True, exist_ok=True)
        except OSError as exc:  # pragma: no cover - environment-dependent
            print(f"[tradeos] WARNING: could not create log root {self.log_root}: {exc}")

        # Create subdirectories
        self.agent_dir = self.log_root / "agents"
        self.pipeline_dir = self.log_root / "pipeline"
        self.error_dir = self.log_root / "errors"
        self.decision_dir = self.log_root / "decisions"
        self.model_dir = self.log_root / "model_inference"
        self.pipeline_dir = self.log_root / "pipeline_runs"

        for d in [self.log_root, self.agent_dir, self.pipeline_dir, self.error_dir,
                  self.decision_dir, self.model_dir, self.log_root / "pipeline_runs"]:
            try:
                Path(d).mkdir(parents=True, exist_ok=True)
            except OSError as exc:  # pragma: no cover - environment-dependent
                print(f"[tradeos] WARNING: could not create log dir {d}: {exc}")
    
    def _get_agent_log_path(self, agent_name: str, dt: datetime = None) -> Path:
        """Get the log file path for an agent on a specific date."""
        if dt is None:
            dt = datetime.now()
        date_str = dt.strftime("%Y-%m-%d")
        filename = f"{agent_name}_{date_str}.jsonl"
        return Path("/var/log/tradeos/agents") / filename
    
    def _get_error_log_path(self, dt: datetime = None) -> Path:
        if dt is None:
            dt = datetime.now()
        date_str = dt.strftime("%Y-%m-%d")
        return Path(f"/var/log/tradeos/errors/errors_{date_str}.jsonl")
    
    def _get_decision_log_path(self, dt: datetime = None) -> Path:
        if dt is None:
            dt = datetime.now()
        date_str = dt.strftime("%Y-%m-%d")
        return Path(f"/var/log/tradeos/decisions/decisions_{dt.strftime('%Y-%m-%d')}.jsonl")
    
    def _get_model_log_path(self, dt: datetime = None) -> Path:
        if dt is None:
            dt = datetime.now()
        date_str = dt.strftime("%Y-%m-%d")
        return Path(f"/var/log/tradeos/model_inference/inference_{date_str}.jsonl")
    
    def _get_pipeline_log_path(self, dt: datetime = None) -> Path:
        if dt is None:
            dt = datetime.now()
        date_str = dt.strftime("%Y-%m-%d")
        return Path(f"/var/log/tradeos/pipeline/pipeline_{date_str}.jsonl")
    
    def _get_pipeline_run_log_path(self, dt: datetime = None) -> Path:
        if dt is None:
            dt = datetime.now()
        date_str = dt.strftime("%Y-%m-%d")
        return Path(f"/var/log/tradeos/pipeline_runs/pipeline_{dt.strftime('%Y-%m-%d')}.jsonl")
    
    def _get_error_log_path(self, dt: datetime = None) -> Path:
        if dt is None:
            dt = datetime.now()
        date_str = dt.strftime("%Y-%m-%d")
        return Path(f"/var/log/tradeos/errors/errors_{date_str}.jsonl")
    
    def _write_jsonl(self, filepath: Path, entry: dict) -> None:
        """Write a single JSONL entry to file."""
        filepath.parent.mkdir(parents=True, exist_ok=True)
        entry["_written_at"] = datetime.now().isoformat()
        line = json.dumps(entry, ensure_ascii=False, default=str) + "\n"
        with open(filepath, "a", encoding="utf-8") as f:
            f.write(line)
    
    def _compress_old_logs(self, days_old: int = 7) -> None:
        """Compress log files older than specified days."""
        cutoff = datetime.now() - timedelta(days=days_old)
        for log_dir in [Path("/var/log/tradeos/agents"), Path("/var/log/tradeos/pipeline"),
                        Path("/var/log/tradeos/errors"), Path("/var/log/tradeos/decisions"),
                        Path("/var/log/tradeos/model_inference"), Path("/var/log/tradeos/pipeline_runs")]:
            for filepath in log_dir.glob("*.jsonl"):
                # Extract date from filename
                try:
                    date_str = filepath.stem.split("_")[-1]
                    file_date = datetime.strptime(date_str, "%Y-%m-%d").date()
                    if file_date < cutoff.date():
                        # Compress
                        gz_path = filepath.with_suffix(".jsonl.gz")
                        with open(filepath, "rb") as f_in:
                            with gzip.open(gz_path, "wb") as f_out:
                                f_out.write(f_in.read())
                        filepath.unlink()
                except:
                    pass
    
    # ─── Public API ────────────────────────────────────────────────────────────
    
    def log(self, entry: dict) -> str:
        """Write a log entry. Returns trace_id."""
        trace_id = entry.get("trace_id", str(uuid.uuid4())[:8])
        entry["trace_id"] = entry.get("trace_id", str(uuid.uuid4())[:8])
        entry["timestamp"] = entry.get("timestamp", datetime.now().isoformat())
        entry["agent_name"] = entry.get("agent_name", "unknown")
        entry["level"] = entry.get("level", "INFO")
        
        # Route to appropriate log file
        agent_name = entry.get("agent_name", "unknown")
        event_type = entry.get("event_type", "info")
        
        if event_type in ("agent_error", "error"):
            self._write_error(entry)
        elif event_type in ("decision_made", "decision_rejected", "order_placed", "order_rejected", "position_opened", "position_closed"):
            self._write_decision(entry)
        elif event_type == "model_inference":
            self._write_model_inference(entry)
        elif "pipeline" in entry.get("event_type", "") or "pipeline" in entry.get("agent_name", ""):
            self._write_pipeline(entry)
        else:
            self._write_agent(entry)
        
        return entry.get("trace_id", str(uuid.uuid4())[:8])
    
    def _write_agent(self, entry: dict) -> None:
        agent_name = entry.get("agent_name", "unknown")
        filepath = self._get_agent_log_path(agent_name)
        self._write_jsonl(filepath, entry)
    
    def _write_error(self, entry: dict) -> None:
        filepath = Path("/var/log/tradeos/errors/errors_{}.jsonl".format(datetime.now().strftime("%Y-%m-%d")))
        self._write_jsonl(filepath, entry)
    
    def _write_decision(self, entry: dict) -> None:
        dt = datetime.now()
        date_str = dt.strftime("%Y-%m-%d")
        filepath = Path(f"/var/log/tradeos/decisions/decisions_{date_str}.jsonl")
        self._write_jsonl(filepath, entry)
    
    def _write_model_inference(self, entry: dict) -> None:
        dt = datetime.now()
        date_str = dt.strftime("%Y-%m-%d")
        filepath = Path(f"/var/log/tradeos/model_inference/inference_{date_str}.jsonl")
        self._write_jsonl(filepath, entry)
    
    def _write_pipeline(self, entry: dict) -> None:
        dt = datetime.now()
        date_str = dt.strftime("%Y-%m-%d")
        filepath = Path(f"/var/log/tradeos/pipeline/pipeline_{date_str}.jsonl")
        self._write_jsonl(filepath, entry)
    
    def _write_pipeline_run(self, entry: dict) -> None:
        dt = datetime.now()
        date_str = dt.strftime("%Y-%m-%d")
        filepath = Path(f"/var/log/tradeos/pipeline_runs/pipeline_{date_str}.jsonl")
        self._write_jsonl(filepath, entry)
    
    def _write_jsonl(self, filepath: Path, entry: dict) -> None:
        filepath.parent.mkdir(parents=True, exist_ok=True)
        entry["_written_at"] = datetime.now().isoformat()
        line = json.dumps(entry, ensure_ascii=False, default=str) + "\n"
        with open(filepath, "a", encoding="utf-8") as f:
            f.write(line)
    
    # ─── Convenience Methods ──────────────────────────────────────────────────
    
    def log_agent_start(self, trace_id: str = None, inputs: dict = None) -> str:
        """Log agent start. Returns trace_id."""
        trace_id = trace_id or str(uuid.uuid4())[:8]
        entry = {
            "trace_id": trace_id,
            "timestamp": datetime.now().isoformat(),
            "agent_name": self.agent_name,
            "event_type": "agent_start",
            "level": "INFO",
            "message": f"Starting {self.agent_name}",
            "inputs": inputs or {},
            "status": "started",
        }
        self.log(entry)
        return trace_id
    
    def log_agent_complete(self, trace_id: str, outputs: dict = None, duration_ms: int = None):
        entry = {
            "trace_id": trace_id,
            "timestamp": datetime.now().isoformat(),
            "agent_name": self.agent_name,
            "event_type": "agent_complete",
            "level": "INFO",
            "message": f"Completed {self.agent_name}",
            "outputs": outputs or {},
            "duration_ms": duration_ms,
            "status": "completed",
        }
        self.log(entry)
    
    def log_agent_error(self, trace_id: str, error: Exception, inputs: dict = None):
        entry = {
            "trace_id": trace_id,
            "timestamp": datetime.now().isoformat(),
            "agent_name": self.agent_name,
            "event_type": "agent_error",
            "level": "ERROR",
            "message": f"Error: {error}",
            "error_type": type(error).__name__,
            "error_message": str(error),
            "stack_trace": traceback.format_exc(),
            "inputs": inputs or {},
            "retrain_signal": True,
            "retrain_priority": "high",
        }
        self.log(entry)
    
    def log_decision(self, trace_id: str, decision: dict):
        entry = {
            "trace_id": trace_id,
            "timestamp": datetime.now().isoformat(),
            "agent_name": self.agent_name,
            "event_type": "decision_made",
            "level": "INFO",
            "message": f"Decision: {decision.get('action', 'unknown')}",
            "inputs": decision.get("inputs", {}),
            "outputs": decision.get("outputs", {}),
            "symbol": decision.get("symbol"),
            "decision_id": decision.get("decision_id"),
            "confidence": decision.get("confidence"),
        }
        self.log(entry)
    
    def log_model_inference(self, trace_id: str, model_name: str, provider: str,
                           prompt: str, completion: str, prompt_tokens: int,
                           completion_tokens: int, latency_ms: int):
        entry = {
            "trace_id": trace_id,
            "timestamp": datetime.now().isoformat(),
            "agent_name": self.agent_name,
            "event_type": "model_inference",
            "level": "INFO",
            "message": f"Model inference: {model_name}",
            "model_name": model_name,
            "model_provider": provider,
            "inputs": {"prompt_preview": prompt[:200]},
            "outputs": {"completion_preview": completion[:200]},
            "prompt_tokens": prompt_tokens,
            "completion_tokens": completion_tokens,
            "latency_ms": latency_ms,
        }
        self.log(entry)
    
    def log_error(self, trace_id: str, error: Exception, inputs: dict = None):
        self.log_agent_error(trace_id, error, inputs)
    
    def log_data_fetch(self, trace_id: str, table: str, filters: dict, 
                       row_count: int, duration_ms: int):
        entry = {
            "trace_id": trace_id,
            "timestamp": datetime.now().isoformat(),
            "agent_name": self.agent_name,
            "event_type": "data_fetch",
            "level": "INFO",
            "message": f"Fetched {row_count} rows from {table}",
            "inputs": {"table": table, "filters": filters},
            "outputs": {"row_count": row_count},
            "duration_ms": duration_ms,
            "metadata": {"table": table, "operation": "read"},
        }
        self.log(entry)
    
    def log_data_write(self, trace_id: str, table: str, operation: str, 
                       row_count: int, affected_ids: list = None):
        entry = {
            "trace_id": trace_id,
            "timestamp": datetime.now().isoformat(),
            "agent_name": self.agent_name,
            "event_type": "data_write",
            "level": "INFO",
            "message": f"Wrote {row_count} rows to {table} ({operation})",
            "inputs": {"table": table, "operation": operation},
            "outputs": {"rows_affected": row_count, "affected_ids": affected_ids or []},
            "metadata": {"table": table, "operation": operation},
        }
        self.log(entry)
    
    def log_pipeline_step(self, trace_id: str, step_name: str, duration_ms: int, 
                          inputs: dict = None, outputs: dict = None, 
                          status: str = "completed", error: str = None):
        entry = {
            "trace_id": trace_id,
            "timestamp": datetime.now().isoformat(),
            "agent_name": self.agent_name,
            "event_type": "pipeline_step",
            "level": "INFO" if status == "completed" else "ERROR",
            "message": f"Pipeline step {step_name} {status}",
            "inputs": inputs or {},
            "outputs": outputs or {},
            "duration_ms": duration_ms,
            "status": status,
            "pipeline_step": step_name,
            "metadata": {"step_name": step_name},
        }
        if error:
            entry["error_message"] = error
            entry["level"] = "ERROR"
        self.log(entry)
    
    def compress_old_logs(self, days_old: int = 7) -> int:
        """Compress log files older than specified days. Returns count compressed."""
        compressed = 0
        cutoff = datetime.now() - timedelta(days=days_old)
        for log_dir in [Path("/var/log/tradeos/agents"), Path("/var/log/tradeos/pipeline"),
                        Path("/var/log/tradeos/errors"), Path("/var/log/tradeos/decisions"),
                        Path("/var/log/tradeos/model_inference"), Path("/var/log/tradeos/pipeline_runs")]:
            for filepath in log_dir.glob("*.jsonl"):
                try:
                    date_str = filepath.stem.split("_")[-1]
                    file_date = datetime.strptime(date_str, "%Y-%m-%d").date()
                    if file_date < cutoff.date():
                        gz_path = filepath.with_suffix(".jsonl.gz")
                        with open(filepath, "rb") as f_in:
                            with gzip.open(gz_path, "wb") as f_out:
                                f_out.write(f_in.read())
                        filepath.unlink()
                        compressed += 1
                except:
                    pass
        return compressed
    
    def get_logs(self, date: str = None, agent: str = None, level: str = None, 
                 limit: int = 1000) -> List[dict]:
        """Query logs with filters."""
        results = []
        log_dirs = {
            "agent": Path("/var/log/tradeos/agents"),
            "pipeline": Path("/var/log/tradeos/pipeline"),
            "error": Path("/var/log/tradeos/errors"),
            "decision": Path("/var/log/tradeos/decisions"),
            "model": Path("/var/log/tradeos/model_inference"),
        }
        
        target_date = date or datetime.now().strftime("%Y-%m-%d")
        
        for log_type, log_dir in log_dirs.items():
            pattern = f"*{target_date}*.jsonl"
            for filepath in log_dir.glob(f"*{target_date}*.jsonl"):
                if not filepath.is_file():
                    continue
                try:
                    with open(filepath, "r", encoding="utf-8") as f:
                        for line in f:
                            if not line.strip():
                                continue
                            try:
                                entry = json.loads(line)
                            except json.JSONDecodeError:
                                continue
                            
                            # Apply filters
                            if agent and entry.get("agent_name") != agent:
                                continue
                            if level and entry.get("level") != level.upper():
                                continue
                            
                            results.append(entry)
                            if len(results) >= 10000:
                                return results
                except:
                    pass
        return results


# ─── Global Instance ────────────────────────────────────────────────────────

_local_writer: Optional["LocalLogWriter"] = None

def get_local_log_writer(agent_name: str = "system") -> "LocalLogWriter":
    """Get or create global log writer instance."""
    global _local_writer
    if _local_writer is None or _local_writer.agent_name != agent_name:
        _local_writer = LocalLogWriter(agent_name)
    return _local_writer

def set_local_log_writer(writer: "LocalLogWriter"):
    global _local_writer
    _local_writer = writer

_local_writer: Optional["LocalLogWriter"] = None


# ─── Convenience Functions ─────────────────────────────────────────────────

def log_agent_start(agent_name: str, trace_id: str = None, inputs: dict = None) -> str:
    """Log agent start. Returns trace_id."""
    writer = get_local_log_writer(agent_name)
    return writer.log_agent_start(inputs)

def log_agent_complete(agent_name: str, trace_id: str, outputs: dict = None, duration_ms: int = None):
    writer = get_local_log_writer(agent_name)
    writer.log_agent_complete(trace_id, outputs, duration_ms)

def log_agent_error(agent_name: str, trace_id: str, error: Exception, inputs: dict = None):
    writer = get_local_log_writer(agent_name)
    writer.log_error(trace_id, error, inputs)

def log_decision(agent_name: str, trace_id: str, decision: dict):
    writer = get_local_log_writer(agent_name)
    writer.log_decision(trace_id, decision)

def log_model_inference(agent_name: str, trace_id: str, model_name: str, provider: str,
                       prompt: str, completion: str, prompt_tokens: int,
                       completion_tokens: int, latency_ms: int):
    writer = get_local_log_writer(agent_name)
    writer.log_model_inference(trace_id, model_name, provider, 
                              prompt, completion, prompt_tokens, completion_tokens, latency_ms)

def log_error(agent_name: str, trace_id: str, error: Exception, inputs: dict = None):
    writer = get_local_log_writer(agent_name)
    writer.log_error(trace_id, error, inputs)

def log_decision(agent_name: str, trace_id: str, decision: dict):
    writer = get_local_log_writer(agent_name)
    writer.log_decision(trace_id, decision)

def log_data_fetch(trace_id: str, table: str, filters: dict, row_count: int, duration_ms: int):
    writer = get_local_log_writer("data_fetcher")
    writer.log_data_fetch(trace_id, table, filters, row_count, duration_ms)

def log_data_write(trace_id: str, table: str, operation: str, row_count: int, affected_ids: list = None):
    writer = get_local_log_writer("data_writer")
    writer.log_data_write(trace_id, table, operation, row_count, affected_ids)

def log_pipeline_step(trace_id: str, step_name: str, duration_ms: int, 
                      inputs: dict = None, outputs: dict = None, 
                      status: str = "completed", error: str = None):
    writer = get_local_log_writer("pipeline")
    writer.log_pipeline_step(trace_id, step_name, duration_ms, inputs, outputs, status, error)

def log_model_inference(agent_name: str, trace_id: str, model_name: str, provider: str,
                       prompt: str, completion: str, prompt_tokens: int,
                       completion_tokens: int, latency_ms: int):
    writer = get_local_log_writer(agent_name)
    writer.log_model_inference(trace_id, model_name, provider, prompt, completion, 
                              prompt_tokens, completion_tokens, latency_ms)

def log_pipeline_step(trace_id: str, step_name: str, duration_ms: int,
                      inputs: dict = None, outputs: dict = None,
                      status: str = "completed", error: str = None):
    writer = get_local_log_writer("pipeline")
    writer.log_pipeline_step(trace_id, step_name, duration_ms, inputs, outputs, status, error)

def log_error(agent_name: str, trace_id: str, error: Exception, inputs: dict = None):
    writer = get_local_log_writer(agent_name)
    writer.log_error(trace_id, error, inputs)

def log_decision(agent_name: str, trace_id: str, decision: dict):
    writer = get_local_log_writer(agent_name)
    writer.log_decision(trace_id, decision)

def log_agent_start(agent_name: str, trace_id: str = None, inputs: dict = None) -> str:
    writer = get_local_log_writer(agent_name)
    return writer.log_agent_start(trace_id, inputs)

def log_agent_complete(agent_name: str, trace_id: str, outputs: dict = None, duration_ms: int = None):
    writer = get_local_log_writer(agent_name)
    writer.log_agent_complete(trace_id, outputs, duration_ms)

def log_agent_error(agent_name: str, trace_id: str, error: Exception, inputs: dict = None):
    writer = get_local_log_writer(agent_name)
    writer.log_agent_error(trace_id, error, inputs)

# ─── Context Managers ──────────────────────────────────────────────────────

@contextmanager
def trace_agent(agent_name: str, inputs: dict = None):
    """Context manager for tracing agent execution."""
    trace_id = log_agent_start(agent_name, inputs=inputs)
    start_time = time.time()
    try:
        yield trace_id
    except Exception as e:
        log_agent_error(agent_name, trace_id, e)
        raise
    finally:
        duration_ms = int((time.time() - start_time) * 1000)
        log_agent_complete(agent_name, trace_id, duration_ms=duration_ms)

@contextmanager
def trace_pipeline_step(step_name: str, trace_id: str = None):
    trace_id = trace_id or str(uuid.uuid4())[:8]
    start_time = time.time()
    try:
        log_pipeline_step(trace_id, step_name, 0, status="started")
        yield trace_id
    except Exception as e:
        log_pipeline_step(trace_id, step_name, int((time.time() - start_time) * 1000), 
                          status="failed", error=str(e))
        raise
    else:
        log_pipeline_step(trace_id, step_name, int((time.time() - start_time) * 1000), status="completed")

@contextmanager
def trace_model_inference(agent_name: str, model_name: str, provider: str, trace_id: str = None):
    trace_id = trace_id or str(uuid.uuid4())[:8]
    start_time = time.time()
    try:
        yield trace_id
    except Exception as e:
        log_model_inference(agent_name, trace_id, model_name, "unknown", "", "", 0, 0, 
                           int((time.time() - start_time) * 1000))
        raise
    else:
        # Completion is logged by the caller with actual results
        pass


# ─── Compression Utility ──────────────────────────────────────────────────

def compress_old_logs(days_old: int = 7) -> int:
    """Compress log files older than specified days."""
    writer = LocalLogWriter("compressor")
    return writer.compress_old_logs(days_old)

def query_logs(date: str = None, agent: str = None, level: str = None, limit: int = 1000) -> List[dict]:
    """Query logs with filters."""
    writer = LocalLogWriter("query")
    return writer.get_logs(date, agent, level, limit)


# ─── Main ──────────────────────────────────────────────────────────────────

if __name__ == "__main__":
    import argparse
    parser = argparse.ArgumentParser(description="TradeOS Local Log Writer")
    parser.add_argument("--compress", type=int, help="Compress logs older than N days")
    parser.add_argument("--query-date", help="Query logs for date (YYYY-MM-DD)")
    parser.add_argument("--agent", help="Filter by agent")
    parser.add_argument("--level", help="Filter by level")
    parser.add_argument("--limit", type=int, default=100)
    args = parser.parse_args()
    
    if args.compress:
        compressed = compress_old_logs(args.compress)
        print(f"Compressed {compressed} log files")
    elif args.query_date:
        logs = query_logs(args.query_date, args.agent, args.level, args.limit)
        for entry in logs:
            print(json.dumps(entry, ensure_ascii=False))
    else:
        print("Usage: python local_log_writer.py [--compress DAYS] [--query-date DATE] [--agent AGENT] [--level LEVEL] [--limit N]")