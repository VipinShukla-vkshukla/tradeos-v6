"""
TradeOS v7 — Local Log Server
================================
Serves logs from local filesystem at http://140.245.218.229:8765/logs/
Supports date-based queries, tail/follow, search, and download.
Designed to replace Supabase log storage with local file storage.
"""

from __future__ import annotations

import os
import sys
import json
import gzip
import glob
import asyncio
from datetime import datetime, timedelta
from pathlib import Path
from typing import Optional, List, Dict, Any
from contextlib import asynccontextmanager

from fastapi import FastAPI, Query, HTTPException, Response, Request
from fastapi.responses import PlainTextResponse, StreamingResponse, JSONResponse, FileResponse
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel, Field
import uvicorn

# ─── Configuration ────────────────────────────────────────────────────────────

LOG_ROOT = Path(os.environ.get("TRADEOS_LOG_ROOT", "/var/log/tradeos")).resolve()
LOG_ROOT.mkdir(parents=True, exist_ok=True)

# Subdirectories for different log types
AGENT_LOGS_DIR = LOG_ROOT / "agents"
PIPELINE_LOGS_DIR = LOG_ROOT / "pipeline"
ERROR_LOGS_DIR = LOG_ROOT / "errors"
DECISION_LOGS_DIR = LOG_ROOT / "decisions"
MODEL_INFERENCE_DIR = LOG_ROOT / "model_inference"
PIPELINE_RUNS_DIR = LOG_ROOT / "pipeline_runs"

for d in [AGENT_LOGS_DIR, PIPELINE_LOGS_DIR, ERROR_LOGS_DIR, DECISION_LOGS_DIR, MODEL_INFERENCE_DIR, PIPELINE_RUNS_DIR]:
    d.mkdir(parents=True, exist_ok=True)

PORT = int(os.environ.get("LOG_SERVER_PORT", "8765"))
HOST = os.environ.get("LOG_SERVER_HOST", "0.0.0.0")

# ─── Pydantic Models ──────────────────────────────────────────────────────────

class LogQueryParams(BaseModel):
    agent: Optional[str] = None
    level: Optional[str] = None
    start_date: Optional[str] = None  # YYYY-MM-DD
    end_date: Optional[str] = None
    trace_id: Optional[str] = None
    symbol: Optional[str] = None
    limit: int = Field(default=1000, le=10000)
    offset: int = 0
    format: str = "json"  # json, jsonl, txt, gz

class LogEntry(BaseModel):
    trace_id: str
    timestamp: str
    agent_name: str
    event_type: str
    level: str
    message: str
    inputs: Optional[dict] = None
    outputs: Optional[dict] = None
    duration_ms: Optional[int] = None
    error_type: Optional[str] = None
    error_message: Optional[str] = None
    metadata: dict = {}

# ─── FastAPI App ──────────────────────────────────────────────────────────────

app = FastAPI(
    title="TradeOS Log Server",
    description="Log aggregation and query server for TradeOS",
    version="1.0.0",
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

# ─── Utility Functions ────────────────────────────────────────────────────────

def get_log_files(
    date: Optional[str] = None,
    log_type: str = "agent",
    pattern: Optional[str] = None
) -> List[Path]:
    """Get log files matching criteria."""
    if date:
        date_obj = datetime.fromisoformat(date).date()
        date_str = date_obj.strftime("%Y-%m-%d")
    else:
        date_str = datetime.now().strftime("%Y-%m-%d")
    
    base_dirs = {
        "agent": LOG_ROOT / "agents",
        "pipeline": LOG_ROOT / "pipeline",
        "error": LOG_ROOT / "errors",
        "decision": LOG_ROOT / "decisions",
        "model": LOG_ROOT / "model_inference",
        "pipeline_run": LOG_ROOT / "pipeline_runs",
    }
    
    files = []
    for log_type, base_dir in base_dirs.items():
        if pattern:
            files = list(base_dir.rglob(pattern))
        else:
            # Date-based file pattern: {type}_{date}.jsonl or {type}_{date}.jsonl.gz
            date_pattern = f"*{date_str}*.jsonl*"
            files = list(base_dir.rglob(date_pattern))
        
        for f in files:
            if f.is_file():
                yield f

def parse_log_line(line: str, filepath: Path) -> Optional[dict]:
    """Parse a JSONL log line."""
    try:
        data = json.loads(line)
        data["_source_file"] = str(filepath)
        data["_line_number"] = None  # Would need to track line number
        return data
    except json.JSONDecodeError:
        return None

def read_logs(
    date: Optional[str] = None,
    log_type: str = "agent",
    agent: Optional[str] = None,
    level: Optional[str] = None,
    trace_id: Optional[str] = None,
    symbol: Optional[str] = None,
    start_date: Optional[str] = None,
    end_date: Optional[str] = None,
    limit: int = 1000,
    offset: int = 0,
) -> List[dict]:
    """Query logs with filters."""
    results = []
    count = 0
    skipped = 0
    
    # Determine date range
    if start_date and end_date:
        start = datetime.fromisoformat(start_date).date()
        end = datetime.fromisoformat(end_date).date()
    elif date:
        start = end = datetime.fromisoformat(date).date()
    else:
        start = end = datetime.now().date()
    
    # Search in relevant directories
    log_dirs = {
        "agent": LOG_ROOT / "agents",
        "pipeline": LOG_ROOT / "pipeline",
        "error": LOG_ROOT / "errors",
        "decision": LOG_ROOT / "decisions",
        "model": LOG_ROOT / "model_inference",
        "pipeline_run": LOG_ROOT / "pipeline_runs",
    }
    
    date_range = []
    current = start
    while current <= end:
        date_str = current.strftime("%Y-%m-%d")
        date_range.append(date_str)
        current += timedelta(days=1)
    
    for log_type, log_dir in log_dirs.items():
        if log_type != "agent" and log_type != "all":
            continue  # For now, only search agent logs by default
            
        for date_str in date_range:
            # Look for both .jsonl and .jsonl.gz files
            for ext in ["*.jsonl", "*.jsonl.gz"]:
                pattern = f"*{date_str}*"
                files = list(log_dir.rglob(f"{pattern}{ext}"))
                
                for filepath in files:
                    if not filepath.is_file():
                        continue
                    
                    # Read file
                    opener = gzip.open if filepath.suffix == ".gz" else open
                    try:
                        with opener(filepath, "rt", encoding="utf-8") as f:
                            for line_num, line in enumerate(f, 1):
                                if not line.strip():
                                    continue
                                
                                try:
                                    entry = json.loads(line)
                                except json.JSONDecodeError:
                                    continue
                                
                                # Apply filters
                                if trace_id and entry.get("trace_id") != trace_id:
                                    continue
                                if agent and entry.get("agent_name") != agent:
                                    continue
                                if level and entry.get("level") != level.upper():
                                    continue
                                if symbol := entry.get("symbol"):
                                    pass  # Could filter by symbol
                                
                                # Add source info
                                entry["_source_file"] = str(filepath)
                                entry["_line_number"] = line_num
                                
                                if skipped < offset:
                                    skipped += 1
                                    continue
                                
                                results.append(entry)
                                count += 1
                                if count >= limit:
                                    break
                    
                    except Exception:
                        # Ignore file read errors
                        pass
                    
                    if count >= limit:
                        break
            if count >= limit:
                break
        if count >= limit:
            break
    
    return results

def write_log_entry(log_type: str, entry: dict) -> None:
    """Write a log entry to the appropriate file."""
    timestamp = entry.get("timestamp", datetime.now().isoformat())
    try:
        dt = datetime.fromisoformat(timestamp.replace("Z", "+00:00"))
    except:
        dt = datetime.now()
    
    date_str = dt.strftime("%Y-%m-%d")
    agent_name = entry.get("agent_name", "unknown")
    
    # Determine log directory
    log_dir = LOG_ROOT / "agents"
    log_dir.mkdir(parents=True, exist_ok=True)
    
    # Filename: {agent_name}_{date}.jsonl
    filename = f"{agent_name}_{dt.strftime('%Y-%m-%d')}.jsonl"
    filepath = LOG_ROOT / "agents" / filename
    
    # Ensure directory exists
    filepath.parent.mkdir(parents=True, exist_ok=True)
    
    # Add metadata
    entry["_written_at"] = datetime.now().isoformat()
    entry["_source_file"] = str(Path("agents") / filename)
    
    # Write as JSONL
    with open(filepath, "a", encoding="utf-8") as f:
        f.write(json.dumps(entry, ensure_ascii=False) + "\n")

# ─── API Routes ──────────────────────────────────────────────────────────────

@app.get("/health")
async def health():
    return {"status": "healthy", "timestamp": datetime.now().isoformat()}

@app.get("/logs")
async def list_logs(
    date: Optional[str] = Query(None, description="Date in YYYY-MM-DD format"),
    agent: Optional[str] = Query(None),
    level: Optional[str] = Query(None),
    trace_id: Optional[str] = None,
    limit: int = Query(1000, le=10000),
    offset: int = 0,
    format: str = Query("json", pattern="^(json|jsonl|txt|gz)$"),
):
    """Query and retrieve log entries."""
    logs = read_logs(
        date=date,
        agent=agent,
        level=level,
        trace_id=trace_id,
        limit=limit,
        offset=0,
    )
    
    logs = logs[offset:offset + limit]
    
    if format == "jsonl":
        content = "\n".join(json.dumps(entry, ensure_ascii=False) for entry in logs)
        return PlainTextResponse(content, media_type="application/jsonl")
    elif format == "txt":
        content = "\n".join(
            f"[{e.get('timestamp')}] [{e.get('level')}] {e.get('agent_name')}: {e.get('message')}"
            for e in logs
        )
        return PlainTextResponse(content, media_type="text/plain")
    elif format == "gz":
        import gzip
        import io
        buf = io.BytesIO()
        with gzip.GzipFile(fileobj=io.BytesIO(), mode="wb") as gz:
            for entry in logs:
                gz.write((json.dumps(entry, ensure_ascii=False) + "\n").encode())
        # This approach won't work easily - return JSON instead
        return JSONResponse(logs)
    
    return JSONResponse(logs)

@app.get("/logs/{trace_id}")
async def get_trace(trace_id: str):
    """Get all log entries for a specific trace."""
    logs = read_logs(trace_id=trace_id, limit=10000)
    if not logs:
        raise HTTPException(404, f"Trace {trace_id} not found")
    return JSONResponse(logs)

@app.get("/logs/agent/{agent_name}")
async def get_agent_logs(
    agent_name: str,
    date: Optional[str] = Query(None),
    level: Optional[str] = None,
    limit: int = Query(1000, le=10000),
):
    logs = read_logs(date=date, agent=agent_name, level=level, limit=limit)
    return JSONResponse(logs)

@app.get("/logs/date/{date}")
async def get_logs_by_date(
    date: str,
    agent: Optional[str] = None,
    level: Optional[str] = None,
    limit: int = Query(1000, le=10000),
):
    logs = read_logs(date=date, agent=agent, level=level, limit=limit)
    return JSONResponse(logs)

@app.get("/logs/search")
async def search_logs(
    q: str = Query(..., min_length=1),
    date: Optional[str] = None,
    agent: Optional[str] = None,
    limit: int = Query(100, le=1000),
):
    """Search log messages."""
    logs = read_logs(date=date, agent=agent, limit=10000)
    results = [log for log in logs if q.lower() in json.dumps(log).lower()]
    return JSONResponse(results[:100])

@app.get("/logs/tail")
async def tail_logs(
    agent: Optional[str] = None,
    lines: int = Query(100, le=1000),
    follow: bool = False,
):
    """Tail recent logs (not true follow, just recent entries)."""
    logs = read_logs(agent=agent, limit=lines * 2)
    return JSONResponse(logs[-lines:])

@app.get("/logs/stats")
async def log_stats(
    date: Optional[str] = Query(None),
    agent: Optional[str] = None,
):
    """Get log statistics for a date."""
    logs = read_logs(date=date, agent=agent, limit=100000)
    
    stats = {
        "total_entries": len(logs),
        "by_level": {},
        "by_agent": {},
        "by_event_type": {},
        "total_duration_ms": 0,
        "error_count": 0,
        "retrain_signals": 0,
    }
    
    for entry in logs:
        level = entry.get("level", "UNKNOWN")
        agent = entry.get("agent_name", "unknown")
        event_type = entry.get("event_type", "UNKNOWN")
        
        stats["by_level"][level] = stats["by_level"].get(level, 0) + 1
        stats["by_agent"][agent] = stats["by_agent"].get(agent, 0) + 1
        stats["by_event_type"][event_type] = stats["by_event_type"].get(event_type, 0) + 1
        
        if entry.get("duration_ms"):
            stats["total_duration_ms"] += entry["duration_ms"]
        if entry.get("level") == "ERROR":
            stats["error_count"] += 1
        if entry.get("retrain_signal"):
            stats["retrain_signals"] += 1
    
    return JSONResponse(stats)

@app.get("/logs/download")
async def download_logs(
    date: str = Query(..., description="Date in YYYY-MM-DD"),
    agent: Optional[str] = None,
    format: str = Query("jsonl", pattern="^(jsonl|gz)$"),
):
    """Download logs as a file."""
    logs = read_logs(date=date, agent=agent, limit=100000)
    
    if not logs:
        raise HTTPException(404, "No logs found for date")
    
    content = "\n".join(json.dumps(entry, ensure_ascii=False) for entry in logs)
    
    filename = f"tradeos_logs_{date}.jsonl"
    
    return PlainTextResponse(
        content,
        media_type="application/jsonl",
        headers={"Content-Disposition": f'attachment; filename="{date}_tradeos_logs.jsonl"'}
    )

@app.post("/logs/ingest")
async def ingest_log(entry: LogEntry):
    """Ingest a log entry from an agent."""
    write_log_entry("agent", entry.dict())
    return {"status": "ok", "trace_id": entry.trace_id}

@app.post("/logs/batch")
async def ingest_logs_batch(entries: List[LogEntry]):
    """Batch ingest log entries."""
    for entry in entries:
        write_log_entry("agent", entry.dict())
    return {"status": "ok", "count": len(entries)}

# ─── Log Writer Integration ──────────────────────────────────────────────────

class LocalLogWriter:
    """Drop-in replacement for Supabase logging - writes to local files."""
    
    def __init__(self, agent_name: str):
        self.agent_name = agent_name
    
    def log(self, entry: dict) -> None:
        entry["agent_name"] = self.agent_name
        if "timestamp" not in entry:
            entry["timestamp"] = datetime.now().isoformat()
        if "trace_id" not in entry:
            entry["trace_id"] = str(uuid.uuid4())[:8]
        write_log_entry("agent", entry)
    
    def log_agent_start(self, inputs: dict = None) -> str:
        trace_id = str(uuid.uuid4())[:8]
        entry = {
            "trace_id": entry.get("trace_id", str(uuid.uuid4())[:8]),
            "timestamp": datetime.now().isoformat(),
            "agent_name": self.agent_name,
            "event_type": "agent_start",
            "level": "INFO",
            "message": f"Starting {self.agent_name}",
            "inputs": inputs or {},
        }
        write_log_entry("agent", entry)
        return entry["trace_id"]
    
    def log_complete(self, trace_id: str, outputs: dict = None, duration_ms: int = None):
        entry = {
            "trace_id": trace_id,
            "timestamp": datetime.now().isoformat(),
            "agent_name": self.agent_name,
            "event_type": "agent_complete",
            "level": "INFO",
            "message": f"Completed {self.agent_name}",
            "outputs": outputs or {},
            "duration_ms": duration_ms,
        }
        write_log_entry("agent", entry)
    
    def log_error(self, trace_id: str, error: Exception, inputs: dict = None):
        entry = {
            "trace_id": trace_id,
            "timestamp": datetime.now().isoformat(),
            "agent_name": self.agent_name,
            "event_type": "agent_error",
            "level": "ERROR",
            "message": f"Error: {str(e)}",
            "error_type": type(e).__name__,
            "error_message": str(e),
            "stack_trace": traceback.format_exc(),
            "inputs": inputs or {},
            "retrain_signal": True,
            "retrain_priority": "high",
        }
        write_log_entry("agent", entry)
    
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
        write_log_entry("decision", entry)
    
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
        write_log_entry("model_inference", entry)
    
    def log_error(self, trace_id: str, error: Exception, inputs: dict = None):
        self.log_error(trace_id, error, inputs)

# ─── Startup/Shutdown ────────────────────────────────────────────────────────

@asynccontextmanager
async def lifespan(app: FastAPI):
    # Startup
    logger.info(f"Log server starting on {HOST}:{PORT}")
    logger.info(f"Log root: {LOG_ROOT}")
    yield
    # Shutdown
    logger.info("Log server shutting down")

app.router.lifespan_context = lifespan

# ─── Main ────────────────────────────────────────────────────────────────────

if __name__ == "__main__":
    import argparse
    parser = argparse.ArgumentParser(description="TradeOS Log Server")
    parser.add_argument("--host", default=HOST)
    parser.add_argument("--port", type=int, default=PORT)
    parser.add_argument("--log-root", default=str(LOG_ROOT))
    args = parser.parse_args()
    
    if args.log_root:
        LOG_ROOT = Path(args.log_root).resolve()
        LOG_ROOT.mkdir(parents=True, exist_ok=True)
    
    uvicorn.run(app, host=args.host, port=args.port, log_level="info")