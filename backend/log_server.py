"""
TradeOS v7 — Local Log Server
================================
Serves logs from local filesystem at http://140.245.218.229:8765/logs/
Supports date-based queries, tail/follow, search, and download.
Reads both JSONL agent logs AND plain text daemon logs.
"""

from __future__ import annotations

import os
import sys
import json
import gzip
import glob
import re
import uuid
import traceback
import asyncio
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Optional, List, Dict, Any
from contextlib import asynccontextmanager

from fastapi import FastAPI, Query, HTTPException, Response, Request
from fastapi.responses import PlainTextResponse, StreamingResponse, JSONResponse, FileResponse, HTMLResponse
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel, Field
import uvicorn
from loguru import logger

# ─── Configuration ────────────────────────────────────────────────────────────

LOG_ROOT = Path(os.environ.get("TRADEOS_LOG_ROOT", "/var/log/tradeos")).resolve()
LOG_ROOT.mkdir(parents=True, exist_ok=True)

# Subdirectories for different log types (JSONL format from agents)
AGENT_LOGS_DIR = LOG_ROOT / "agents"
PIPELINE_LOGS_DIR = LOG_ROOT / "pipeline"
ERROR_LOGS_DIR = LOG_ROOT / "errors"
DECISION_LOGS_DIR = LOG_ROOT / "decisions"
MODEL_INFERENCE_DIR = LOG_ROOT / "model_inference"
PIPELINE_RUNS_DIR = LOG_ROOT / "pipeline_runs"

# Plain text daemon logs directory
DAEMON_LOGS_DIR = LOG_ROOT / "logs"

for d in [LOG_ROOT, AGENT_LOGS_DIR, PIPELINE_LOGS_DIR, ERROR_LOGS_DIR,
          DECISION_LOGS_DIR, MODEL_INFERENCE_DIR, PIPELINE_RUNS_DIR,
          DAEMON_LOGS_DIR]:
    d.mkdir(parents=True, exist_ok=True)

PORT = int(os.environ.get("LOG_SERVER_PORT", "8765"))
HOST = os.environ.get("LOG_SERVER_HOST", "0.0.0.0")


def _parse_date(value: Optional[str]):
    """Parse YYYY-MM-DD, defaulting to the current IST trading date."""
    if not value:
        return datetime.now(timezone(timedelta(hours=5, minutes=30))).date()
    return datetime.strptime(value, "%Y-%m-%d").date()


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
    stack_trace: Optional[str] = None
    symbol: Optional[str] = None
    signal_id: Optional[str] = None
    decision_id: Optional[str] = None
    confidence: Optional[float] = None
    model_name: Optional[str] = None
    model_provider: Optional[str] = None
    prompt_tokens: Optional[int] = None
    completion_tokens: Optional[int] = None
    latency_ms: Optional[int] = None
    metadata: dict = {}
    retrain_signal: bool = False
    retrain_priority: Optional[str] = None
    retrain_reason: Optional[str] = None
    source: str = "local"  # "local" (JSONL agent) or "daemon" (plain text)
    source_file: Optional[str] = None
    line_number: Optional[int] = None

# ─── FastAPI App ──────────────────────────────────────────────────────────────

app = FastAPI(
    title="TradeOS Log Server",
    description="Log aggregation and query server for TradeOS",
    version="1.0.0",
)

# ─── HTML Dashboard Template ──────────────────────────────────────────────────

DASHBOARD_HTML = """
<!DOCTYPE html>
<html lang="en">
<head>
    <meta charset="UTF-8">
    <meta name="viewport" content="width=device-width, initial-scale=1.0">
    <title>TradeOS Logs</title>
    <style>
        * { box-sizing: border-box; margin: 0; padding: 0; }
        body {
            font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, sans-serif;
            background: #0f172a; color: #e2e8f0; line-height: 1.5;
            min-height: 100vh;
        }
        .header {
            background: #1e293b; border-bottom: 1px solid #334155;
            padding: 1rem; position: sticky; top: 0; z-index: 100;
        }
        .header h1 { font-size: 1.25rem; font-weight: 600; }
        .header .subtitle { font-size: 0.75rem; color: #94a3b8; margin-top: 0.25rem; }
        .controls {
            display: flex; flex-wrap: wrap; gap: 0.5rem; margin-top: 1rem;
            padding: 0.75rem; background: #1e293b; border-bottom: 1px solid #334155;
        }
        .control-group { display: flex; flex-direction: column; gap: 0.25rem; min-width: 120px; }
        .control-group label { font-size: 0.7rem; text-transform: uppercase; color: #64748b; letter-spacing: 0.05em; }
        .control-group select, .control-group input {
            background: #0f172a; border: 1px solid #334155; color: #e2e8f0;
            padding: 0.5rem; border-radius: 4px; font-size: 0.875rem;
        }
        .btn {
            background: #3b82f6; color: white; border: none; padding: 0.5rem 1rem;
            border-radius: 4px; font-size: 0.875rem; cursor: pointer;
            align-self: flex-end; transition: background 0.2s;
        }
        .btn:hover { background: #2563eb; }
        .stats-bar {
            display: flex; flex-wrap: wrap; gap: 0.5rem; padding: 0.75rem;
            background: #1e293b; border-bottom: 1px solid #334155;
        }
        .stat-card {
            flex: 1; min-width: 100px; background: #0f172a; border: 1px solid #334155;
            border-radius: 6px; padding: 0.75rem;
        }
        .stat-card .label { font-size: 0.7rem; color: #64748b; text-transform: uppercase; }
        .stat-card .value { font-size: 1.5rem; font-weight: 600; color: #e2e8f0; }
        .stat-card.error .value { color: #ef4444; }
        .stat-card.warn .value { color: #f59e0b; }
        .logs-container { padding: 0.75rem; }
        .log-entry {
            background: #1e293b; border: 1px solid #334155; border-radius: 6px;
            padding: 0.75rem; margin-bottom: 0.5rem; transition: border-color 0.2s;
        }
        .log-entry:hover { border-color: #475569; }
        .log-header { display: flex; flex-wrap: wrap; gap: 0.5rem; margin-bottom: 0.5rem; font-size: 0.75rem; }
        .log-time { color: #94a3b8; font-family: monospace; }
        .log-agent { color: #3b82f6; font-weight: 500; }
        .log-level { padding: 0.125rem 0.5rem; border-radius: 3px; font-size: 0.65rem; text-transform: uppercase; }
        .log-level.ERROR { background: #7f1d1d; color: #fca5a5; }
        .log-level.WARNING { background: #78350f; color: #fde68a; }
        .log-level.INFO { background: #1e3a5f; color: #93c5fd; }
        .log-level.DEBUG { background: #374151; color: #d1d5db; }
        .log-message { color: #e2e8f0; font-size: 0.875rem; font-family: monospace; white-space: pre-wrap; }
        .log-details { margin-top: 0.5rem; padding: 0.5rem; background: #0f172a; border-radius: 4px; font-size: 0.7rem; color: #94a3b8; overflow-x: auto; }
        .log-details summary { cursor: pointer; color: #64748b; }
        .loading { text-align: center; padding: 2rem; color: #64748b; }
        .empty { text-align: center; padding: 2rem; color: #64748b; }
        .trace-id { font-family: monospace; font-size: 0.7rem; color: #64748b; }
        .source-badge { font-size: 0.65rem; padding: 0.125rem 0.5rem; border-radius: 3px; font-size: 0.65rem; text-transform: uppercase; }
        .source-local { background: #1e3a5f; color: #93c5fd; }
        .source-daemon { background: #374151; color: #d1d5db; }
        .source-process { background: #78350f; color: #fde68a; }
        .source-server { background: #3b0764; color: #e9d5ff; }
        @media (max-width: 640px) {
            .controls { flex-direction: column; }
            .control-group { min-width: 100%; }
            .btn { width: 100%; }
            .stat-card { min-width: calc(50% - 0.25rem); }
        }
    </style>
</head>
<body>
    <div class="header">
        <h1>🪵 TradeOS Logs</h1>
        <div class="subtitle">Agents, daemon, pipeline, errors and process logs — stored on this VM</div>
    </div>

    <div class="controls">
        <div class="control-group">
            <label>Date</label>
            <input type="date" id="dateInput" value="">
        </div>
        <div class="control-group">
            <label>Agent</label>
            <select id="agentSelect">
                <option value="">All Agents</option>
            </select>
        </div>
        <div class="control-group">
            <label>Source</label>
            <select id="sourceSelect">
                <option value="all">All Sources</option>
                <option value="local">Agent JSONL</option>
                <option value="daemon">Daemon</option>
                <option value="process">Agent process (.out)</option>
                <option value="server">Log server</option>
            </select>
        </div>
        <div class="control-group">
            <label>Level</label>
            <select id="levelSelect">
                <option value="">All Levels</option>
                <option value="ERROR">ERROR</option>
                <option value="WARNING">WARNING</option>
                <option value="INFO">INFO</option>
                <option value="DEBUG">DEBUG</option>
            </select>
        </div>
        <div class="control-group">
            <label>Limit</label>
            <select id="limitSelect">
                <option value="50">50</option>
                <option value="100" selected>100</option>
                <option value="200">200</option>
                <option value="500">500</option>
            </select>
        </div>
        <button class="btn" id="loadBtn" onclick="loadLogs()">Load Logs</button>
        <button class="btn" id="tailBtn" onclick="tailLogs()">Tail (Live)</button>
    </div>

    <details class="log-entry" style="margin: 0.75rem;">
        <summary style="cursor: pointer; color: #94a3b8;">Log files for selected date</summary>
        <div id="filesContainer" style="margin-top: 0.5rem;">Loading file list…</div>
    </details>

    <div class="stats-bar" id="statsBar" style="display: none;">
        <div class="stat-card"><div class="label">Total</div><div class="value" id="statTotal">0</div></div>
        <div class="stat-card error"><div class="label">Errors</div><div class="value" id="statErrors">0</div></div>
        <div class="stat-card warn"><div class="label">Warnings</div><div class="value" id="statWarnings">0</div></div>
        <div class="stat-card"><div class="label">Retrain Signals</div><div class="value" id="statRetrain">0</div></div>
    </div>

    <div class="logs-container" id="logsContainer">
        <div class="loading">Select a date and click Load Logs</div>
    </div>

    <script>
        const API_BASE = '';

        // Initialize date to today
        document.getElementById('dateInput').valueAsDate = new Date();

        async function loadFiles() {
            const container = document.getElementById('filesContainer');
            const date = document.getElementById('dateInput').value;
            try {
                const res = await fetch(`${API_BASE}/logs/files?date=${encodeURIComponent(date)}`);
                if (!res.ok) throw new Error(`HTTP ${res.status}`);
                const files = await res.json();
                container.innerHTML = files.length ? files.map(file => `
                    <div style="display: flex; flex-wrap: wrap; gap: 0.5rem; justify-content: space-between; padding: 0.35rem 0; border-bottom: 1px solid #334155;">
                        <span>${escapeHtml(file.name)} <span class="source-badge source-${escapeHtml(file.kind)}">${escapeHtml(file.kind)}</span></span>
                        <span><span class="trace-id">${file.bytes} bytes</span>
                        <a href="${API_BASE}/logs/raw?path=${encodeURIComponent(file.path)}" target="_blank" rel="noopener" style="color: #93c5fd; margin-left: 0.75rem;">Open raw</a></span>
                    </div>`).join('') : '<div class="empty">No log files found for this date.</div>';
            } catch (e) {
                container.innerHTML = `<div class="empty">Could not list files: ${escapeHtml(e.message)}</div>`;
            }
        }

        // Load agents on startup
        async function loadAgents() {
            try {
                const res = await fetch(`${API_BASE}/logs/stats`);
                if (!res.ok) throw new Error(`HTTP ${res.status}`);
                const stats = await res.json();
                const select = document.getElementById('agentSelect');
                Object.keys(stats.by_agent || {}).forEach(agent => {
                    if (agent && agent !== 'unknown') {
                        const opt = document.createElement('option');
                        opt.value = agent;
                        opt.textContent = agent;
                        select.appendChild(opt);
                    }
                });
            } catch (e) {
                console.error('Failed to load agents:', e);
            }
        }
        loadAgents();
        loadFiles();
        document.getElementById('dateInput').addEventListener('change', loadFiles);

        async function loadLogs() {
            const container = document.getElementById('logsContainer');
            const statsBar = document.getElementById('statsBar');
            container.innerHTML = '<div class="loading">Loading logs...</div>';
            statsBar.style.display = 'none';

            const params = new URLSearchParams();
            const date = document.getElementById('dateInput').value;
            const agent = document.getElementById('agentSelect').value;
            const source = document.getElementById('sourceSelect').value;
            const level = document.getElementById('levelSelect').value;
            const limit = document.getElementById('limitSelect').value;

            if (date) params.set('date', date);
            if (agent) params.set('agent', agent);
            if (source) params.set('kind', source);
            if (level) params.set('level', level);
            params.set('limit', limit);
            loadFiles();

            try {
                const res = await fetch(`${API_BASE}/logs?${params}`);
                if (!res.ok) throw new Error(`HTTP ${res.status}`);
                const logs = await res.json();
                renderLogs(logs);
                renderStats(logs);
                statsBar.style.display = 'flex';
            } catch (e) {
                container.innerHTML = `<div class="empty">Error loading logs: ${e.message}</div>`;
            }
        }

        async function tailLogs() {
            const container = document.getElementById('logsContainer');
            container.innerHTML = '<div class="loading">Loading recent logs...</div>';

            const agent = document.getElementById('agentSelect').value;
            const source = document.getElementById('sourceSelect').value;
            const params = new URLSearchParams();
            if (agent) params.set('agent', agent);
            if (source) params.set('kind', source);
            params.set('lines', '100');

            try {
                const res = await fetch(`${API_BASE}/logs/tail?${params}`);
                if (!res.ok) throw new Error(`HTTP ${res.status}`);
                const logs = await res.json();
                renderLogs(logs);
            } catch (e) {
                container.innerHTML = `<div class="empty">Error: ${e.message}</div>`;
            }
        }

        function renderLogs(logs) {
            const container = document.getElementById('logsContainer');
            if (!logs || logs.length === 0) {
                container.innerHTML = '<div class="empty">No logs found for selected filters</div>';
                return;
            }

            container.innerHTML = logs.map(log => `
                <div class="log-entry">
                    <div class="log-header">
                        <span class="log-time">${formatTime(log.timestamp)}</span>
                        <span class="log-agent">${escapeHtml(log.agent_name || 'unknown')}</span>
                        <span class="log-level ${log.level || 'INFO'}">${log.level || 'INFO'}</span>
                        <span class="source-badge source-${log.source || 'local'}">${log.source || 'local'}</span>
                        <span class="trace-id">${escapeHtml(log.trace_id || '')}</span>
                    </div>
                    <div class="log-message">${escapeHtml(log.message || '')}</div>
                    ${(log.inputs || log.outputs || log.error_message || log.duration_ms || log.stack_trace) ? `
                        <details class="log-details">
                            <summary>Details</summary>
                            <pre>${escapeHtml(JSON.stringify({
                                inputs: log.inputs,
                                outputs: log.outputs,
                                duration_ms: log.duration_ms,
                                error_type: log.error_type,
                                error_message: log.error_message,
                                stack_trace: log.stack_trace,
                                symbol: log.symbol,
                                confidence: log.confidence,
                                metadata: log.metadata,
                                source_file: log.source_file,
                                line_number: log.line_number
                            }, null, 2))}</pre>
                        </details>
                    ` : ''}
                </div>
            `).join('');
        }

        function renderStats(logs) {
            const stats = { total: logs.length, errors: 0, warnings: 0, retrain: 0 };
            logs.forEach(log => {
                if (log.level === 'ERROR') stats.errors++;
                if (log.level === 'WARNING') stats.warnings++;
                if (log.retrain_signal) stats.retrain++;
            });
            document.getElementById('statTotal').textContent = stats.total;
            document.getElementById('statErrors').textContent = stats.errors;
            document.getElementById('statWarnings').textContent = stats.warnings;
            document.getElementById('statRetrain').textContent = stats.retrain;
        }

        function formatTime(iso) {
            if (!iso) return '';
            try {
                const d = new Date(iso);
                return d.toLocaleTimeString([], { hour: '2-digit', minute: '2-digit', second: '2-digit' });
            } catch { return iso; }
        }

        function escapeHtml(text) {
            const div = document.createElement('div');
            div.textContent = text;
            return div.innerHTML;
        }

        // Auto-load on page load
        loadLogs();

        // Auto-refresh every 30 seconds
        setInterval(() => {
            if (document.getElementById('tailBtn').textContent.includes('Live')) {
                tailLogs();
            }
        }, 30000);
    </script>
</body>
</html>
"""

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
            date_pattern = f"*{date_str}*.jsonl*"
            files = list(base_dir.rglob(date_pattern))

        for f in files:
            if f.is_file():
                yield f

def parse_log_line(line: str, filepath: Path, line_num: int) -> Optional[dict]:
    """Parse a JSONL log line."""
    try:
        data = json.loads(line)
        data["_source_file"] = str(filepath)
        data["_line_number"] = line_num
        data["source"] = "local"
        return data
    except json.JSONDecodeError:
        # Not JSON - could be a plain text log line
        return None

def parse_plain_text_line(line: str, filepath: Path, line_num: int) -> Optional[dict]:
    """Parse a plain text log line (e.g., from daemon log file)."""
    line = line.strip()
    if not line:
        return None

    # Try to parse common log formats:
    # 14:02:47 | INFO     | TradeOS v7 config loaded | Capital=₹30,000 | DRY_RUN=False | Phase=4 | Today's date=2026-12-06
    # 14:02:58 | INFO     | intraday.engine:764 -   engine: swing stall clock calibrated per family...
    # 14:03:19 | INFO     | __main__:376 -   Outside the trading session — shutting down

    # Pattern: HH:MM:SS | LEVEL | logger:line -   message
    match = re.match(
        r'^(\d{2}:\d{2}:\d{2})\s*\|\s*([A-Z]+)\s*\|\s*(.+)$',
        line
    )
    if match:
        time_str, level, rest = match.groups()
        file_match = re.search(r"(\d{4}-\d{2}-\d{2})", filepath.name)
        if file_match:
            file_date = file_match.group(1)
        else:
            file_date = datetime.fromtimestamp(filepath.stat().st_mtime).strftime("%Y-%m-%d")
        timestamp = datetime.strptime(
            f"{file_date} {time_str}", "%Y-%m-%d %H:%M:%S"
        ).isoformat()

        # Extract agent_name from "logger:line - message"
        parts = rest.split(" - ", 1)
        if len(parts) == 2:
            logger_part, message = parts
            # Extract agent_name from logger:line
            logger_parts = logger_part.split(":")
            agent_name = logger_parts[0] if logger_parts else logger_part
        else:
            agent_name = "daemon"
            message = rest

        return {
            "trace_id": "",
            "timestamp": timestamp,
            "agent_name": agent_name.strip(),
            "event_type": "daemon_log",
            "level": level,
            "message": message.strip(),
            "inputs": {},
            "outputs": {},
            "duration_ms": None,
            "error_type": None,
            "error_message": None,
            "stack_trace": None,
            "symbol": None,
            "signal_id": None,
            "decision_id": None,
            "confidence": None,
            "metadata": {},
            "retrain_signal": False,
            "retrain_priority": None,
            "retrain_reason": None,
            "source": "daemon",
            "source_file": str(filepath),
            "line_number": line_num,
        }

    return None

JSONL_DIRS = {
    "agents": "agent",
    "pipeline": "pipeline",
    "errors": "error",
    "decisions": "decision",
    "model_inference": "model",
    "pipeline_runs": "pipeline_run",
}


def _log_roots() -> List[Path]:
    """Structured logs plus the daemon's legacy backend/logs directory."""
    legacy_override = os.environ.get("TRADEOS_LEGACY_LOG_ROOT")
    legacy = (
        Path(legacy_override)
        if legacy_override
        else Path(__file__).resolve().parent / "logs"
    )
    roots = [LOG_ROOT, legacy]
    unique: List[Path] = []
    for root in roots:
        root = root.resolve()
        if root not in unique:
            unique.append(root)
    return unique


def discover_log_files(date: Optional[str] = None) -> List[dict]:
    """Return files for a date, including JSONL, daemon, process and server logs.

    This is deliberately read-only. A file must live under a configured log root
    to be exposed by the raw-file endpoint.
    """
    target = _parse_date(date)
    found: List[dict] = []
    seen: set[str] = set()

    def add(path: Path, kind: str) -> None:
        try:
            if not path.is_file():
                return
            resolved = path.resolve()
            key = str(resolved)
            if key in seen:
                return
            seen.add(key)
            found.append({
                "path": key,
                "name": path.name,
                "kind": kind,
                "bytes": resolved.stat().st_size,
                "modified_at": datetime.fromtimestamp(
                    resolved.stat().st_mtime
                ).isoformat(),
            })
        except OSError:
            return

    for root in _log_roots():
        for dirname, kind in JSONL_DIRS.items():
            directory = root / dirname
            for path in sorted(directory.glob(f"*{target}*.jsonl*")):
                add(path, "local")
        add(root / "logs" / f"tradeos_{target}.log", "daemon")
        add(root / f"tradeos_{target}.log", "daemon")
        # Undated stdout files are attributed to their modification date.
        for path in sorted(root.glob("agent_*.out")):
            if datetime.fromtimestamp(path.stat().st_mtime).date() == target:
                add(path, "process")
        for path in sorted(root.glob("*.out")):
            if datetime.fromtimestamp(path.stat().st_mtime).date() == target:
                add(path, "process")
        server_log = root / "logs" / "log_server.log"
        if not server_log.exists():
            server_log = root / "log_server.log"
        if server_log.is_file() and datetime.fromtimestamp(
            server_log.stat().st_mtime
        ).date() == target:
            add(server_log, "server")

    return sorted(found, key=lambda item: (item["kind"], item["name"]))


def _matches(entry: dict, *, agent: Optional[str], level: Optional[str],
             trace_id: Optional[str], symbol: Optional[str], kind: str) -> bool:
    if kind != "all" and entry.get("source") != kind:
        return False
    if trace_id and entry.get("trace_id") != trace_id:
        return False
    if agent and agent != "all" and entry.get("agent_name") != agent:
        return False
    if level and level != "all" and str(entry.get("level", "")).upper() != level.upper():
        return False
    if symbol and entry.get("symbol") != symbol:
        return False
    return True


def read_logs(
    date: Optional[str] = None,
    log_type: str = "all",
    agent: Optional[str] = None,
    level: Optional[str] = None,
    trace_id: Optional[str] = None,
    symbol: Optional[str] = None,
    limit: int = 1000,
    offset: int = 0,
    kind: str = "all",
) -> List[dict]:
    """Read structured JSONL and plain-text logs without blocking a writer."""
    limit = max(1, min(int(limit), 100000))
    offset = max(0, int(offset))
    results: List[dict] = []
    skipped = 0

    for info in discover_log_files(date):
        path = Path(info["path"])
        file_kind = info["kind"]
        opener = gzip.open if path.suffix == ".gz" else open
        try:
            with opener(path, "rt", encoding="utf-8", errors="replace") as handle:
                for line_num, line in enumerate(handle, 1):
                    if not line.strip():
                        continue
                    if file_kind == "local":
                        try:
                            entry = json.loads(line)
                        except json.JSONDecodeError:
                            continue
                        if not isinstance(entry, dict):
                            continue
                        entry["source"] = "local"
                    else:
                        entry = parse_plain_text_line(line, path, line_num)
                        if entry is None:
                            if file_kind not in {"process", "server"}:
                                continue
                            entry = {
                                "trace_id": "",
                                "timestamp": datetime.fromtimestamp(
                                    path.stat().st_mtime
                                ).isoformat(),
                                "agent_name": file_kind,
                                "event_type": f"{file_kind}_log",
                                "level": "ERROR" if re.search(
                                    r"traceback|exception|error|failed", line, re.I
                                ) else "INFO",
                                "message": line.rstrip(),
                                "source": file_kind,
                                "source_file": str(path),
                                "line_number": line_num,
                            }
                        entry["source"] = file_kind
                    if not _matches(entry, agent=agent, level=level,
                                    trace_id=trace_id, symbol=symbol, kind=kind):
                        continue
                    if skipped < offset:
                        skipped += 1
                        continue
                    results.append(entry)
                    if len(results) >= limit:
                        return results
        except OSError as exc:
            logger.warning(f"Could not read log file {path}: {exc}")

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

app.router.lifespan_context = None  # Will be set below

@asynccontextmanager
async def lifespan(app: FastAPI):
    # Startup
    logger.info(f"Log server starting on {HOST}:{PORT}")
    logger.info(f"Log root: {LOG_ROOT}")
    yield
    # Shutdown
    logger.info("Log server shutting down")

app.router.lifespan_context = lifespan

@app.get("/", response_class=HTMLResponse)
async def dashboard():
    """Serve the log dashboard HTML."""
    return HTMLResponse(DASHBOARD_HTML)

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
    kind: str = Query("all", pattern="^(all|local|daemon|process|server)$"),
    format: str = Query("json", pattern="^(json|jsonl|txt|gz)$"),
):
    """Query and retrieve log entries."""
    logs = read_logs(
        date=date,
        agent=agent,
        level=level,
        trace_id=trace_id,
        limit=limit,
        offset=offset,
        kind=kind,
    )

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
        payload = "".join(
            json.dumps(entry, ensure_ascii=False) + "\n" for entry in logs
        ).encode("utf-8")
        return PlainTextResponse(gzip.compress(payload), media_type="application/gzip")
    elif format == "json":
        return JSONResponse(logs)

    return JSONResponse(logs)

@app.get("/logs/", response_class=HTMLResponse)
async def logs_dashboard():
    """Serve the same dashboard at the URL operators already use."""
    return HTMLResponse(DASHBOARD_HTML)

@app.get("/logs/files")
async def list_log_files(
    date: Optional[str] = Query(None, description="Date in YYYY-MM-DD format"),
):
    """List every discoverable file so coverage is auditable."""
    return JSONResponse(discover_log_files(date))

@app.get("/logs/raw")
async def raw_log_file(path: str = Query(..., description="Absolute path under a log root")):
    """Serve an unmodified daemon/process/JSONL file from an allowed root."""
    candidate = Path(path).resolve()
    allowed = any(candidate.is_relative_to(root) for root in _log_roots())
    if not allowed or not candidate.is_file():
        raise HTTPException(404, "Log file not found")
    return FileResponse(candidate, media_type="text/plain; charset=utf-8")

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
    date: Optional[str] = Query(None, description="Date in YYYY-MM-DD format"),
    agent: Optional[str] = None,
    lines: int = Query(100, le=1000),
    kind: str = Query("all", pattern="^(all|local|daemon|process|server)$"),
    follow: bool = False,
):
    """Return the newest parsed entries, newest last for terminal tailing."""
    logs = read_logs(date=date, agent=agent, limit=10000, kind=kind)
    logs.sort(key=lambda entry: str(entry.get("timestamp") or ""))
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

# Keep this AFTER /logs/stats, /logs/tail, /logs/files and /logs/raw.
# Otherwise /logs/{trace_id} captures those static paths as a trace ID.
@app.get("/logs/{trace_id}")
async def get_trace(
    trace_id: str,
    date: Optional[str] = Query(None, description="Date in YYYY-MM-DD format"),
):
    """Get all log entries for a specific trace."""
    logs = read_logs(date=date, trace_id=trace_id, limit=10000)
    if not logs:
        raise HTTPException(404, f"Trace {trace_id} not found")
    return JSONResponse(logs)

# ─── Log Writer Integration ──────────────────────────────────────────────────

class LocalLogWriter:
    """Drop-in replacement for Supabase logging - writes to local files."""

    def __init__(self, agent_name: str, log_root: str = None):
        self.agent_name = agent_name
        self.log_root = Path(os.environ.get("TRADEOS_LOG_ROOT", "/var/log/tradeos")).resolve()
        self.log_root.mkdir(parents=True, exist_ok=True)

        # Create subdirectories
        self.agent_dir = LOG_ROOT / "agents"
        self.pipeline_dir = LOG_ROOT / "pipeline"
        self.error_dir = LOG_ROOT / "errors"
        self.decision_dir = LOG_ROOT / "decisions"
        self.model_dir = LOG_ROOT / "model_inference"
        self.pipeline_dir = LOG_ROOT / "pipeline_runs"

        for d in [self.log_root, self.agent_dir, self.pipeline_dir,
                  self.error_dir, self.decision_dir, self.model_dir,
                  self.pipeline_dir]:
            d.mkdir(parents=True, exist_ok=True)

    def _get_agent_log_path(self, agent_name: str, dt: datetime = None) -> Path:
        """Get the log file path for an agent on a specific date."""
        if dt is None:
            dt = datetime.now()
        date_str = dt.strftime("%Y-%m-%d")
        filename = f"{agent_name}_{date_str}.jsonl"
        return LOG_ROOT / "agents" / filename

    def _get_error_log_path(self, dt: datetime = None) -> Path:
        if dt is None:
            dt = datetime.now()
        date_str = dt.strftime("%Y-%m-%d")
        return LOG_ROOT / "errors" / f"errors_{date_str}.jsonl"

    def _get_decision_log_path(self, dt: datetime = None) -> Path:
        if dt is None:
            dt = datetime.now()
        date_str = dt.strftime("%Y-%m-%d")
        return LOG_ROOT / "decisions" / f"decisions_{date_str}.jsonl"

    def _get_model_log_path(self, dt: datetime = None) -> Path:
        if dt is None:
            dt = datetime.now()
        date_str = dt.strftime("%Y-%m-%d")
        return LOG_ROOT / "model_inference" / f"inference_{date_str}.jsonl"

    def _get_pipeline_log_path(self, dt: datetime = None) -> Path:
        if dt is None:
            dt = datetime.now()
        date_str = dt.strftime("%Y-%m-%d")
        return LOG_ROOT / "pipeline" / f"pipeline_{date_str}.jsonl"

    def _get_pipeline_run_log_path(self, dt: datetime = None) -> Path:
        if dt is None:
            dt = datetime.now()
        date_str = dt.strftime("%Y-%m-%d")
        return LOG_ROOT / "pipeline_runs" / f"pipeline_{date_str}.jsonl"

    def _write_jsonl(self, filepath: Path, entry: dict) -> None:
        """Write a single JSONL entry to file."""
        filepath.parent.mkdir(parents=True, exist_ok=True)
        entry["_written_at"] = datetime.now().isoformat()
        line = json.dumps(entry, ensure_ascii=False, default=str) + "\n"
        with open(filepath, "a", encoding="utf-8") as f:
            f.write(line)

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
        filepath = self.error_dir / f"errors_{datetime.now():%Y-%m-%d}.jsonl"
        self._write_jsonl(filepath, entry)

    def _write_decision(self, entry: dict) -> None:
        dt = datetime.now()
        date_str = dt.strftime("%Y-%m-%d")
        filepath = LOG_ROOT / "decisions" / f"decisions_{date_str}.jsonl"
        self._write_jsonl(filepath, entry)

    def _write_model_inference(self, entry: dict) -> None:
        dt = datetime.now()
        date_str = dt.strftime("%Y-%m-%d")
        filepath = LOG_ROOT / "model_inference" / f"inference_{date_str}.jsonl"
        self._write_jsonl(filepath, entry)

    def _write_pipeline(self, entry: dict) -> None:
        dt = datetime.now()
        date_str = dt.strftime("%Y-%m-%d")
        filepath = LOG_ROOT / "pipeline" / f"pipeline_{date_str}.jsonl"
        self._write_jsonl(filepath, entry)

    def _write_pipeline_run(self, entry: dict) -> None:
        dt = datetime.now()
        date_str = dt.strftime("%Y-%m-%d")
        filepath = LOG_ROOT / "pipeline_runs" / f"pipeline_{date_str}.jsonl"
        self._write_jsonl(filepath, entry)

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
        for log_dir in [LOG_ROOT / "agents", LOG_ROOT / "pipeline",
                        LOG_ROOT / "errors", LOG_ROOT / "decisions",
                        LOG_ROOT / "model_inference", LOG_ROOT / "pipeline_runs"]:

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


# ─── Global Instance ─────────────────────────────────────────────────────────

_local_writer: Optional[LocalLogWriter] = None

def get_local_log_writer(agent_name: str = "system") -> LocalLogWriter:
    """Get or create global log writer instance."""
    global _local_writer
    if _local_writer is None or _local_writer.agent_name != agent_name:
        _local_writer = LocalLogWriter(agent_name)
    return _local_writer

def set_local_log_writer(writer: LocalLogWriter):
    global _local_writer
    _local_writer = writer

_local_writer: Optional[LocalLogWriter] = None


# ─── Convenience Functions ─────────────────────────────────────────────────

def log_agent_start(agent_name: str, trace_id: str = None, inputs: dict = None) -> str:
    """Log agent start. Returns trace_id."""
    writer = get_local_log_writer(agent_name)
    return writer.log_agent_start(trace_id, inputs)

def log_agent_complete(agent_name: str, trace_id: str, outputs: dict = None, duration_ms: int = None):
    writer = get_local_log_writer(agent_name)
    writer.log_agent_complete(trace_id, outputs, duration_ms)

def log_agent_error(agent_name: str, trace_id: str, error: Exception, inputs: dict = None):
    writer = get_local_log_writer(agent_name)
    writer.log_agent_error(trace_id, error, inputs)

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
    writer.log_agent_error(trace_id, error, inputs)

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
    writer.log_model_inference(trace_id, model_name, provider,
                               prompt, completion, prompt_tokens, completion_tokens, latency_ms)

def log_pipeline_step(trace_id: str, step_name: str, duration_ms: int,
                      inputs: dict = None, outputs: dict = None,
                      status: str = "completed", error: str = None):
    writer = get_local_log_writer("pipeline")
    writer.log_pipeline_step(trace_id, step_name, duration_ms, inputs, outputs, status, error)

def log_error(agent_name: str, trace_id: str, error: Exception, inputs: dict = None):
    writer = get_local_log_writer(agent_name)
    writer.log_agent_error(trace_id, error, inputs)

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
    parser = argparse.ArgumentParser(description="TradeOS Log Server")
    parser.add_argument("--host", default=HOST)
    parser.add_argument("--port", type=int, default=PORT)
    parser.add_argument("--log-root", default=str(LOG_ROOT))
    args = parser.parse_args()

    if args.log_root:
        LOG_ROOT = Path(args.log_root).resolve()
        LOG_ROOT.mkdir(parents=True, exist_ok=True)

    uvicorn.run(app, host=args.host, port=args.port, log_level="info")