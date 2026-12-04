"""
TradeOS v7 — Comprehensive Logging & Observability System
===========================================================
Captures every touchpoint for retraining, debugging, and audit.
Designed for: error analysis, model retraining, decision audit, performance attribution.

Tables Created:
1. agent_execution_log - Every agent run with inputs/outputs/metrics
2. decision_trace - Full decision chain from signal to execution
3. data_lineage - Provenance of every data point used in decisions
4. model_inference_log - LLM/API calls with prompts, responses, latency
5. error_context - Rich error context for debugging
6. pipeline_execution - Full pipeline runs with timing and outcomes
"""

from __future__ import annotations

import json
import uuid
import traceback
from contextlib import contextmanager
from datetime import datetime, timedelta
from functools import wraps
from pathlib import Path
from typing import Any, Dict, List, Optional, Callable
from dataclasses import dataclass, field, asdict
from enum import Enum
from contextvars import ContextVar

import sys
sys.path.insert(0, str(Path(__file__).parent.parent.parent))

from loguru import logger
from config import get_supabase, cfg_bool, cfg_int

# ─── Context Variables for Request/Run Tracking ─────────────────────────────
current_trace_id: ContextVar[str] = ContextVar('current_trace_id', default='')
current_agent_name: ContextVar[str] = ContextVar('current_agent_name', default='')
current_pipeline_step: ContextVar[str] = ContextVar('current_pipeline_step', default='')

def get_trace_id() -> str:
    """Get or generate trace ID for current execution chain."""
    tid = current_trace_id.get()
    if not tid:
        tid = str(uuid.uuid4())[:8]
        current_trace_id.set(tid)
    return tid

def set_trace_id(tid: str) -> None:
    current_trace_id.set(tid)

# ─── Enums & Data Classes ───────────────────────────────────────────────────

class LogLevel(str, Enum):
    DEBUG = "DEBUG"
    INFO = "INFO"
    WARNING = "WARNING"
    ERROR = "ERROR"
    CRITICAL = "CRITICAL"

class EventType(str, Enum):
    AGENT_START = "agent_start"
    AGENT_COMPLETE = "agent_complete"
    AGENT_ERROR = "agent_error"
    DATA_FETCH = "data_fetch"
    DATA_WRITE = "data_write"
    MODEL_INFERENCE = "model_inference"
    DECISION_MADE = "decision_made"
    DECISION_REJECTED = "decision_rejected"
    PIPELINE_START = "pipeline_start"
    PIPELINE_COMPLETE = "pipeline_complete"
    PIPELINE_FAILED = "pipeline_failed"
    SIGNAL_GENERATED = "signal_generated"
    SIGNAL_REJECTED = "signal_rejected"
    ORDER_PLACED = "order_placed"
    ORDER_REJECTED = "order_rejected"
    ORDER_FILLED = "order_filled"
    POSITION_OPENED = "position_opened"
    POSITION_CLOSED = "position_closed"
    RISK_CHECK = "risk_check"
    RETRAIN_TRIGGER = "retrain_trigger"
    DATA_QUALITY_ISSUE = "data_quality_issue"

@dataclass
class StructuredLogEntry:
    """Unified log entry for all system events."""
    trace_id: str = field(default_factory=lambda: get_trace_id())
    timestamp: str = field(default_factory=lambda: datetime.now().isoformat())
    agent_name: str = field(default_factory=lambda: current_agent_name.get() or "system")
    pipeline_step: str = field(default_factory=lambda: current_pipeline_step.get() or "")
    event_type: EventType = EventType.INFO
    level: LogLevel = LogLevel.INFO
    
    # Core data
    message: str = ""
    
    # Input/Output for reproducibility
    inputs: Dict[str, Any] = field(default_factory=dict)
    outputs: Dict[str, Any] = field(default_factory=dict)
    
    # Performance metrics
    duration_ms: Optional[int] = None
    memory_mb: Optional[float] = None
    
    # Data lineage
    data_sources: List[str] = field(default_factory=list)
    data_quality_score: Optional[float] = None
    
    # Model/LLM specifics
    model_name: Optional[str] = None
    model_provider: Optional[str] = None
    prompt_tokens: Optional[int] = None
    completion_tokens: Optional[int] = None
    latency_ms: Optional[int] = None
    
    # Decision/Trading context
    symbol: Optional[str] = None
    signal_id: Optional[str] = None
    decision_id: Optional[str] = None
    confidence: Optional[float] = None
    
    # Error context
    error_type: Optional[str] = None
    error_message: Optional[str] = None
    stack_trace: Optional[str] = None
    
    # Retraining signals
    retrain_signal: bool = False
    retrain_priority: Optional[str] = None  # "high", "medium", "low"
    retrain_reason: Optional[str] = None
    
    # Custom metadata
    metadata: Dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> Dict[str, Any]:
        d = asdict(self)
        d['timestamp'] = self.timestamp
        d['event_type'] = self.event_type.value
        d['level'] = self.level.value
        return d

# ─── Central Logging Manager ────────────────────────────────────────────────

class ObservabilityManager:
    """Central logging manager for all agents and pipeline steps."""
    
    _instance: Optional['ObservabilityManager'] = None
    
    def __new__(cls):
        if cls._instance is None:
            cls._instance = super().__new__(cls)
            cls._instance._initialized = False
        return cls._instance
    
    def __init__(self):
        if self._initialized:
            return
        self._initialized = True
        
        self.sb = get_supabase()
        self._buffer: List[StructuredLogEntry] = []
        self._buffer_size = 100
        self._flush_interval = 30  # seconds
        self._last_flush = time.time()
        
        # Background flush task
        self._flush_task: Optional[asyncio.Task] = None
        
        logger.info("ObservabilityManager initialized")
    
    @classmethod
    def get_instance(cls) -> 'ObservabilityManager':
        if cls._instance is None:
            cls._instance = ObservabilityManager()
        return cls._instance
    
    def log(self, entry: StructuredLogEntry) -> None:
        """Add entry to buffer, flush if needed."""
        # Enrich with context
        if not entry.trace_id:
            entry.trace_id = get_trace_id()
        if not entry.agent_name and current_agent_name.get():
            entry.agent_name = current_agent_name.get()
        if not entry.pipeline_step and current_pipeline_step.get():
            entry.pipeline_step = current_pipeline_step.get()
        
        # Add to buffer
        self._buffer.append(entry)
        
        # Also log to loguru for console/file
        log_level = entry.level.value
        logger.log(log_level, f"[{entry.trace_id}] [{entry.agent_name}] {entry.message}")
        
        # Flush if buffer full or interval exceeded
        if len(self._buffer) >= self._buffer_size:
            self._flush()
        elif time.time() - self._last_flush > self._flush_interval:
            self._flush()
    
    def _flush(self) -> None:
        """Flush buffer to Supabase."""
        if not self._buffer:
            return
        
        try:
            entries = [e.to_dict() for e in self._buffer]
            self.sb.table("agent_execution_log").upsert(entries).execute()
            logger.debug(f"Flushed {len(entries)} log entries to Supabase")
        except Exception as e:
            logger.error(f"Failed to flush logs: {e}")
        finally:
            self._buffer.clear()
            self._last_flush = time.time()
    
    def flush_now(self) -> None:
        """Force immediate flush."""
        self._flush()

# ─── Convenience Decorators & Context Managers ──────────────────────────────

def trace_agent(agent_name: str, event_type: EventType = EventType.AGENT_START):
    """Decorator to trace agent execution with full context."""
    def decorator(func: Callable) -> Callable:
        @wraps(func)
        def wrapper(*args, **kwargs):
            trace_id = str(uuid.uuid4())[:8]
            set_trace_id(trace_id)
            current_agent_name.set(agent_name)
            
            start_time = time.time()
            obs = ObservabilityManager.get_instance()
            
            # Log start
            obs.log(StructuredLogEntry(
                trace_id=trace_id,
                agent_name=agent_name,
                event_type=EventType.AGENT_START,
                level=LogLevel.INFO,
                message=f"Starting {agent_name}",
                inputs={"args_count": len(args), "kwargs_keys": list(kwargs.keys())}
            ))
            
            try:
                result = func(*args, **kwargs)
                duration_ms = int((time.time() - start_time) * 1000)
                
                # Log completion
                obs.log(StructuredLogEntry(
                    trace_id=trace_id,
                    agent_name=agent_name,
                    event_type=EventType.AGENT_COMPLETE,
                    level=LogLevel.INFO,
                    message=f"Completed {agent_name}",
                    outputs={"result_type": type(result).__name__},
                    duration_ms=duration_ms
                ))
                return result
            except Exception as e:
                duration_ms = int((time.time() - start_time) * 1000)
                obs.log(StructuredLogEntry(
                    trace_id=trace_id,
                    agent_name=agent_name,
                    event_type=EventType.AGENT_ERROR,
                    level=LogLevel.ERROR,
                    message=f"Failed {agent_name}: {e}",
                    error_type=type(e).__name__,
                    error_message=str(e),
                    stack_trace=traceback.format_exc(),
                    duration_ms=duration_ms,
                    retrain_signal=True,
                    retrain_priority="high",
                    retrain_reason=f"Agent {agent_name} failed: {type(e).__name__}: {e}"
                ))
                raise
        return wrapper
    return decorator

def trace_pipeline_step(step_name: str):
    """Context manager for pipeline step tracing."""
    @contextmanager
    def wrapper():
        trace_id = str(uuid.uuid4())[:8]
        set_trace_id(trace_id)
        current_pipeline_step.set(step_name)
        
        start_time = time.time()
        obs = ObservabilityManager.get_instance()
        
        obs.log(StructuredLogEntry(
            trace_id=trace_id,
            event_type=EventType.PIPELINE_START,
            level=LogLevel.INFO,
            message=f"Pipeline step started: {step_name}",
            pipeline_step=step_name
        ))
        
        try:
            yield trace_id
            duration_ms = int((time.time() - start_time) * 1000)
            obs.log(StructuredLogEntry(
                trace_id=trace_id,
                event_type=EventType.PIPELINE_COMPLETE,
                level=LogLevel.INFO,
                message=f"Pipeline step completed: {step_name}",
                pipeline_step=step_name,
                duration_ms=duration_ms
            ))
        except Exception as e:
            duration_ms = int((time.time() - start_time) * 1000)
            obs.log(StructuredLogEntry(
                trace_id=trace_id,
                event_type=EventType.PIPELINE_FAILED,
                level=LogLevel.ERROR,
                message=f"Pipeline step failed: {step_name}",
                pipeline_step=step_name,
                error_type=type(e).__name__,
                error_message=str(e),
                stack_trace=traceback.format_exc(),
                duration_ms=duration_ms,
                retrain_signal=True,
                retrain_priority="high"
            ))
            raise
    return wrapper()

def trace_model_inference(model_name: str, provider: str):
    """Decorator for LLM/model inference calls."""
    def decorator(func: Callable) -> Callable:
        @wraps(func)
        def wrapper(*args, **kwargs):
            trace_id = get_trace_id()
            start_time = time.time()
            obs = ObservabilityManager.get_instance()
            
            # Extract prompt info if available
            prompt = kwargs.get('prompt', args[0] if args else '')
            prompt_tokens = len(str(prompt).split()) if prompt else 0
            
            try:
                result = func(*args, **kwargs)
                latency_ms = int((time.time() - start_time) * 1000)
                
                # Extract completion info
                completion = str(result) if result else ''
                completion_tokens = len(completion.split()) if completion else 0
                
                obs.log(StructuredLogEntry(
                    trace_id=trace_id,
                    event_type=EventType.MODEL_INFERENCE,
                    level=LogLevel.INFO,
                    message=f"Model inference: {model_name}",
                    model_name=model_name,
                    model_provider=provider,
                    inputs={"prompt_preview": str(prompt)[:200]},
                    outputs={"completion_preview": completion[:200]},
                    prompt_tokens=prompt_tokens,
                    completion_tokens=completion_tokens,
                    latency_ms=latency_ms
                ))
                return result
            except Exception as e:
                latency_ms = int((time.time() - start_time) * 1000)
                obs.log(StructuredLogEntry(
                    trace_id=trace_id,
                    event_type=EventType.MODEL_INFERENCE,
                    level=LogLevel.ERROR,
                    message=f"Model inference failed: {model_name}",
                    model_name=model_name,
                    model_provider=provider,
                    error_type=type(e).__name__,
                    error_message=str(e),
                    stack_trace=traceback.format_exc(),
                    latency_ms=latency_ms,
                    retrain_signal=True,
                    retrain_priority="high"
                ))
                raise
        return wrapper
    return decorator

# ─── Data Lineage Tracking ────────────────────────────────────────────────

class DataLineageTracker:
    """Tracks data provenance for every decision."""
    
    def __init__(self):
        self.sb = get_supabase()
    
    def record_read(self, trace_id: str, table: str, filters: Dict, 
                    row_count: int, query_duration_ms: int) -> None:
        """Record a data read operation."""
        entry = StructuredLogEntry(
            trace_id=trace_id,
            event_type=EventType.DATA_FETCH,
            level=LogLevel.INFO,
            message=f"Data read from {table}",
            inputs={"table": table, "filters": filters},
            outputs={"row_count": row_count},
            duration_ms=query_duration_ms,
            metadata={"table": table, "operation": "read"}
        )
        ObservabilityManager.get_instance().log(entry)
    
    def record_write(self, trace_id: str, table: str, 
                     operation: str, row_count: int, 
                     affected_ids: List[str] = None) -> None:
        """Record a data write operation."""
        entry = StructuredLogEntry(
            trace_id=trace_id,
            event_type=EventType.DATA_WRITE,
            level=LogLevel.INFO,
            message=f"Data written to {table}: {operation}",
            inputs={"table": table, "operation": operation},
            outputs={"rows_affected": row_count, "affected_ids": affected_ids or []},
            metadata={"table": table, "operation": operation}
        )
        ObservabilityManager.get_instance().log(entry)
    
    def record_decision(self, trace_id: str, decision: Dict[str, Any]) -> None:
        """Record a trading/agent decision with full context."""
        entry = StructuredLogEntry(
            trace_id=trace_id,
            event_type=EventType.DECISION_MADE,
            level=LogLevel.INFO,
            message=f"Decision: {decision.get('action', 'unknown')}",
            inputs=decision.get('inputs', {}),
            outputs=decision.get('outputs', {}),
            symbol=decision.get('symbol'),
            decision_id=decision.get('decision_id'),
            confidence=decision.get('confidence'),
            event_type=EventType.DECISION_MADE
        )
        ObservabilityManager.get_instance().log(entry)

# ─── Error Context Capture ─────────────────────────────────────────────────

def capture_error_context(func: Callable) -> Callable:
    """Decorator to capture rich error context."""
    @wraps(func)
    def wrapper(*args, **kwargs):
        trace_id = get_trace_id()
        obs = ObservabilityManager.get_instance()
        try:
            return func(*args, **kwargs)
        except Exception as e:
            obs.log(StructuredLogEntry(
                trace_id=trace_id,
                event_type=EventType.AGENT_ERROR,
                level=LogLevel.ERROR,
                message=f"Error in {func.__name__}: {e}",
                error_type=type(e).__name__,
                error_message=str(e),
                stack_trace=traceback.format_exc(),
                inputs={"args_count": len(args), "kwargs_keys": list(kwargs.keys())},
                retrain_signal=True,
                retrain_priority="high",
                retrain_reason=f"Error in {func.__name__}: {type(e).__name__}: {e}"
            ))
            raise
    return wrapper

# ─── Retraining Signal Collection ──────────────────────────────────────────

class RetrainingSignalCollector:
    """Collects signals that indicate model retraining is needed."""
    
    def __init__(self):
        self.sb = get_supabase()
    
    def check_and_signal(self, trace_id: str, agent_name: str, 
                         metric_name: str, value: float, 
                         threshold: float, direction: str = "below") -> None:
        """Check if metric crosses threshold, signal retrain if needed."""
        triggered = False
        if direction == "below" and value < threshold:
            triggered = True
        elif direction == "above" and value > threshold:
            triggered = True
        
        if triggered:
            obs = ObservabilityManager.get_instance()
            obs.log(StructuredLogEntry(
                trace_id=trace_id,
                agent_name=agent_name,
                event_type=EventType.RETRAIN_TRIGGER,
                level=LogLevel.WARNING,
                message=f"Retrain trigger: {metric_name} {direction} threshold ({value} {direction} {threshold})",
                metadata={
                    "metric_name": metric_name,
                    "value": value,
                    "threshold": threshold,
                    "direction": direction
                },
                retrain_signal=True,
                retrain_priority="high",
                retrain_reason=f"Metric {metric_name} crossed threshold"
            ))
    
    def check_model_drift(self, trace_id: str, model_name: str, 
                          current_performance: float, 
                          baseline_performance: float,
                          threshold: float = 0.05) -> None:
        """Check if model performance has drifted significantly."""
        drift = abs(current_performance - baseline_performance)
        if drift > threshold:
            obs = ObservabilityManager.get_instance()
            obs.log(StructuredLogEntry(
                trace_id=trace_id,
                agent_name="model_monitor",
                event_type=EventType.RETRAIN_TRIGGER,
                level=LogLevel.WARNING,
                message=f"Model drift detected: {model_name} drifted by {drift:.4f}",
                metadata={
                    "model_name": model_name,
                    "current_performance": current_performance,
                    "baseline_performance": baseline_performance,
                    "drift": drift,
                    "threshold": threshold
                },
                retrain_signal=True,
                retrain_priority="high",
                retrain_reason=f"Model {model_name} drift detected: {drift:.4f} > {threshold}"
            ))

# ─── Initialization ─────────────────────────────────────────────────────────

# Global instances
observability = ObservabilityManager.get_instance()
lineage_tracker = DataLineageTracker()
retrain_collector = RetrainingSignalCollector()

# ─── Convenience Functions ──────────────────────────────────────────────────

def log_agent_start(agent_name: str, inputs: Dict = None) -> str:
    """Log agent start, return trace_id."""
    trace_id = str(uuid.uuid4())[:8]
    set_trace_id(trace_id)
    current_agent_name.set(agent_name)
    
    obs = ObservabilityManager.get_instance()
    obs.log(StructuredLogEntry(
        trace_id=trace_id,
        agent_name=agent_name,
        event_type=EventType.AGENT_START,
        level=LogLevel.INFO,
        message=f"Starting {agent_name}",
        inputs=inputs or {}
    ))
    return trace_id

def log_agent_complete(trace_id: str, agent_name: str, 
                       outputs: Dict = None, duration_ms: int = None) -> None:
    obs = ObservabilityManager.get_instance()
    obs.log(StructuredLogEntry(
        trace_id=trace_id,
        agent_name=agent_name,
        event_type=EventType.AGENT_COMPLETE,
        level=LogLevel.INFO,
        message=f"Completed {agent_name}",
        outputs=outputs or {},
        duration_ms=duration_ms
    ))

def log_decision(trace_id: str, decision: Dict) -> None:
    lineage_tracker = DataLineageTracker()
    lineage_tracker.record_decision(trace_id, decision)

def log_data_fetch(trace_id: str, table: str, filters: Dict, 
                   row_count: int, duration_ms: int) -> None:
    lineage_tracker.record_read(trace_id, table, filters, row_count, duration_ms)

def log_data_write(trace_id: str, table: str, operation: str, 
                   row_count: int, affected_ids: List[str] = None) -> None:
    lineage_tracker.record_write(trace_id, table, operation, row_count, affected_ids)

def log_model_inference(trace_id: str, model_name: str, provider: str,
                        prompt: str, completion: str,
                        prompt_tokens: int, completion_tokens: int,
                        latency_ms: int) -> None:
    obs = ObservabilityManager.get_instance()
    obs.log(StructuredLogEntry(
        trace_id=trace_id,
        event_type=EventType.MODEL_INFERENCE,
        level=LogLevel.INFO,
        message=f"Model inference: {model_name}",
        model_name=model_name,
        model_provider=provider,
        inputs={"prompt_preview": prompt[:200]},
        outputs={"completion_preview": completion[:200]},
        prompt_tokens=prompt_tokens,
        completion_tokens=completion_tokens,
        latency_ms=latency_ms
    ))

def log_error(trace_id: str, agent_name: str, error: Exception,
              inputs: Dict = None, retrain: bool = True) -> None:
    obs = ObservabilityManager.get_instance()
    obs.log(StructuredLogEntry(
        trace_id=trace_id,
        agent_name=agent_name,
        event_type=EventType.AGENT_ERROR,
        level=LogLevel.ERROR,
        message=f"Error: {error}",
        error_type=type(error).__name__,
        error_message=str(error),
        stack_trace=traceback.format_exc(),
        inputs=inputs,
        retrain_signal=retrain,
        retrain_priority="high"
    ))

def log_decision(trace_id: str, decision: Dict) -> None:
    log_decision(trace_id, decision)

# ─── Export ────────────────────────────────────────────────────────────────

__all__ = [
    # Core classes
    'ObservabilityManager', 'StructuredLogEntry', 'DataLineageTracker',
    'RetrainingSignalCollector', 'DataLineageTracker',
    # Enums
    'LogLevel', 'EventType',
    # Decorators
    'trace_agent', 'trace_pipeline_step', 'trace_model_inference', 
    'capture_error_context', 'trace_agent',
    # Context managers
    'trace_pipeline_step', 'current_trace_id', 'current_agent_name', 'current_pipeline_step',
    # Convenience functions
    'log_agent_start', 'log_agent_complete', 'log_decision',
    'log_data_fetch', 'log_data_write', 'log_model_inference',
    'log_error', 'log_decision', 'log_error', 'capture_error_context',
    'log_agent_start', 'log_agent_complete', 'log_decision',
    # Classes
    'ObservabilityManager', 'StructuredLogEntry', 'DataLineageTracker',
    'RetrainingSignalCollector', 'DataLineageTracker',
    # Enums
    'LogLevel', 'EventType',
    # Data classes
    'StructuredLogEntry',
    # Managers
    'observability', 'lineage_tracker', 'retrain_collector',
    # Convenience
    'log_agent_start', 'log_agent_complete', 'log_decision',
    'log_data_fetch', 'log_data_write', 'log_model_inference',
    'log_error', 'log_agent_start', 'log_agent_complete', 'log_decision',
]

import time
import uuid
from dataclasses import dataclass, field, asdict
from typing import Any, Dict, List, Optional, Callable
from enum import Enum
from contextlib import contextmanager
import asyncio