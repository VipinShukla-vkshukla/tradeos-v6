"""
TradeOS v7 — Engine Agent Base Class
=====================================
Base class for all engine intelligence agents.
Provides common functionality: config, Supabase, logging, health tracking.
"""

from __future__ import annotations

import copy
import hashlib
import json
import time
import uuid
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from datetime import datetime, time as dt_time
from pathlib import Path
from typing import Any, Optional

from loguru import logger

import sys
sys.path.insert(0, str(Path(__file__).parent.parent.parent))

from config import get_supabase, cfg_bool, cfg_int, cfg, cfg_float

# Import local log writer for structured logging to files
try:
    from swing.brain.local_log_writer import LocalLogWriter, get_local_log_writer
    LOCAL_LOGGING_AVAILABLE = True
except ImportError:
    LOCAL_LOGGING_AVAILABLE = False


# Process-local cache for the engine_intelligence_v2 blob, shared by every
# agent thread in this process (AgentManager runs them as daemon threads).
# See EngineAgentBase._load_intelligence for why this exists.
_INTEL_TTL_S = 300
_INTEL_CACHE: dict = {"data": None, "at": 0.0, "hash": None}


def _intel_hash(intelligence: dict) -> str:
    canonical = json.dumps(intelligence, sort_keys=True, default=str)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


@dataclass
class AgentHealth:
    """Agent health status."""
    agent_name: str
    status: str = "healthy"  # "healthy", "degraded", "unhealthy", "disabled"
    last_run: float = 0
    last_success: float = 0
    consecutive_failures: int = 0
    total_runs: int = 0
    total_successes: int = 0
    avg_duration_ms: float = 0
    last_error: str = ""
    metadata: dict = field(default_factory=dict)


class EngineAgentBase(ABC):
    """
    Base class for all engine intelligence agents.
    
    Provides:
    - Configuration management
    - Supabase connection
    - Health tracking
    - Kill switch compliance
    - Structured logging
    - Heartbeat reporting
    """
    
    # Override in subclass
    AGENT_NAME: str = "base_agent"
    SCHEDULE_SECONDS: int = 300  # Default 5 minutes
    REQUIRES_INTELLIGENCE_ENABLED: bool = True
    
    def __init__(self, sb=None):
        self.sb = sb or get_supabase()
        self._health = AgentHealth(agent_name=self.AGENT_NAME)
        self._running = False
        self._last_run_start = 0
        
        # Initialize local log writer for structured logging
        self._local_log = None
        if LOCAL_LOGGING_AVAILABLE:
            try:
                self._local_log = get_local_log_writer(self.AGENT_NAME)
            except Exception as e:
                logger.debug(f"{self.AGENT_NAME}: Local logging init failed: {e}")
        
    # ══════════════════════════════════════════════════════════════════════════════
    # KILL SWITCH & CONFIG
    # ══════════════════════════════════════════════════════════════════════════════
    
    def _is_enabled(self) -> bool:
        """Check if intelligence system is enabled."""
        if not self.REQUIRES_INTELLIGENCE_ENABLED:
            return True
        # Fail-open: default to True when Supabase is unavailable
        return cfg_bool("engine_intelligence_enabled", True)
    
    def _get_config(self, key: str, default: Any = None) -> Any:
        """Get agent-specific config with fallback."""
        # Try agent-specific config first
        agent_key = f"{self.AGENT_NAME}_{key}"
        val = cfg_float(agent_key, cfg_int(agent_key, cfg_bool(agent_key, default)))
        if val != default:
            return val
        return default
    
    def _is_trading_time(self) -> bool:
        """
        Check if we're within NSE trading hours on a valid trading day.
        Returns False on weekends, holidays, and outside 09:15-15:30 IST.
        Uses nse_holidays table for holiday calendar.
        """
        try:
            from config import today_ist, IST
            now = datetime.now(IST)
            
            # Weekend check
            if now.weekday() >= 5:  # Saturday=5, Sunday=6
                return False
            
            # Holiday check via nse_holidays table
            today_str = today_ist().isoformat()
            holiday = self.sb.table("nse_holidays").select("date").eq("date", today_str).execute().data
            if holiday:
                return False
            
            # Trading hours: 09:15 - 15:30 IST
            market_open = dt_time(9, 15)
            market_close = dt_time(15, 30)
            current_time = now.time()
            
            if current_time < market_open or current_time > market_close:
                return False
            
            return True
        except Exception:
            # Fail open - if we can't determine, allow run (safer for debugging)
            return True
    
    def _should_run_now(self) -> bool:
        """Combined check: enabled + trading time."""
        if not self._is_enabled():
            return False
        return self._is_trading_time()
    
    # ══════════════════════════════════════════════════════════════════════════════
    # HEALTH TRACKING
    # ═════════════════════════════════════════════════════════════════════════════
    
    def _start_run(self) -> None:
        """Mark run start."""
        self._last_run_start = time.time()
        self._health.total_runs += 1
        self._running = True
    
    def _end_run(self, success: bool, error: str = "",
                 metadata: dict | None = None) -> None:
        """Mark run end and update health. `metadata` is merged into the
        heartbeat record the dashboard reads, so a caller can surface one
        fact (e.g. intelligence_changed) without a new column."""
        duration_ms = (time.time() - self._last_run_start) * 1000
        self._running = False
        self._health.last_run = time.time()
        if metadata:
            self._health.metadata.update(metadata)
        
        if success:
            self._health.total_successes += 1
            self._health.consecutive_failures = 0
            self._health.last_success = time.time()
            self._health.last_error = ""
        else:
            self._health.consecutive_failures += 1
            self._health.last_error = error
        
        # Update average duration
        n = self._health.total_runs
        self._health.avg_duration_ms = (
            (self._health.avg_duration_ms * (n - 1) + duration_ms) / n
        )
        
        # Update status
        if self._health.consecutive_failures >= 3:
            self._health.status = "degraded"
        elif self._health.consecutive_failures >= 5:
            self._health.status = "unhealthy"
        else:
            self._health.status = "healthy"
        
        # Persist health
        self._persist_health()
    
    def _persist_health(self) -> None:
        """Persist health to Supabase."""
        try:
            self.sb.table("agent_heartbeats").upsert({
                "agent_name": self.AGENT_NAME,
                "status": self._health.status,
                "last_run": datetime.fromtimestamp(self._health.last_run).isoformat() if self._health.last_run else None,
                "last_success": datetime.fromtimestamp(self._health.last_success).isoformat() if self._health.last_success else None,
                "consecutive_failures": self._health.consecutive_failures,
                "total_runs": self._health.total_runs,
                "total_successes": self._health.total_successes,
                "avg_duration_ms": round(self._health.avg_duration_ms, 2),
                "last_error": self._health.last_error,
                "metadata": self._health.metadata,
                "updated_at": "now()",
            }).execute()
        except Exception as e:
            logger.debug(f"Failed to persist health for {self.AGENT_NAME}: {e}")
    
    def get_health(self) -> AgentHealth:
        """Get current health status."""
        return self._health
    
    # ══════════════════════════════════════════════════════════════════════════════
    # INTELLIGENCE JSON MANAGEMENT
    # ═══════════════════════════════════════════════════════════════════════════════
    
    def _load_intelligence(self) -> dict:
        """Load ENGINE_INTELLIGENCE_v2, through a process-local cache.

        This blob is the whole 20-engine intelligence document (~35-135KB
        depending on regime-embedding weights). Before this cache, every
        agent run loaded it fresh one to four times, and saved it back one
        to two times, across sixteen threads on 60s-3600s schedules — the
        single largest Supabase egress source in the daemon (the registry's
        own load_intelligence() was already cached in-process; this base
        class bypassed that cache with a direct select on every call).
        Loads now serve a deepcopy of the cached document for _INTEL_TTL_S;
        saves update the cache and are skipped entirely when the document
        is unchanged (the regime-embedding agent, the most frequent writer,
        recomputes identical weights whenever its EOD inputs have not moved).
        A failed load still returns the empty skeleton and is NOT cached,
        so a transient failure cannot poison the cache with an empty blob.
        """
        cached = _INTEL_CACHE.get("data")
        if cached is not None and time.time() - _INTEL_CACHE["at"] < _INTEL_TTL_S:
            return copy.deepcopy(cached)
        try:
            row = self.sb.table("system_config").select("value").eq("key", "engine_intelligence_v2").execute().data
            if row and row[0].get("value"):
                val = row[0]["value"]
                data = json.loads(val) if isinstance(val, str) else val
                _INTEL_CACHE.update(
                    data=copy.deepcopy(data), at=time.time(),
                    hash=_intel_hash(data))
                return copy.deepcopy(data)
        except Exception as e:
            logger.warning(f"{self.AGENT_NAME}: Failed to load intelligence: {e}")
        return {"engines": {}, "groups": {}, "regime_map": {}, "meta": {}}

    def _save_intelligence(self, intelligence: dict) -> bool:
        """Save ENGINE_INTELLIGENCE_v2 to Supabase (skipped if unchanged)."""
        payload_hash = _intel_hash(intelligence)
        if (_INTEL_CACHE.get("data") is not None
                and _INTEL_CACHE.get("hash") == payload_hash):
            _INTEL_CACHE["at"] = time.time()
            return True
        try:
            from config import db_retry
            # One dropped connection used to lose this run's intelligence
            # update outright (49 such losses on 11-Dec). Three bounded
            # retries turn a transport blip into a delayed save, not a lost
            # one; a non-transient error still fails loudly and immediately.
            db_retry(
                lambda: self.sb.table("system_config").upsert({
                    "key": "engine_intelligence_v2",
                    "value": json.dumps(intelligence),
                    "updated_at": "now()",
                }).execute(),
                what=f"{self.AGENT_NAME} intelligence save")
            _INTEL_CACHE.update(
                data=copy.deepcopy(intelligence), at=time.time(),
                hash=payload_hash)
            return True
        except Exception as e:
            logger.error(f"{self.AGENT_NAME}: Failed to save intelligence: {e}")
            return False
    
    def _get_engine_intel(self, engine: str) -> dict:
        """Get intelligence for specific engine."""
        intel = self._load_intelligence()
        return intel.get("engines", {}).get(engine, {})
    
    def _update_engine_intel(self, engine: str, updates: dict) -> bool:
        """Update specific engine's intelligence."""
        intel = self._load_intelligence()
        if "engines" not in intel:
            intel["engines"] = {}
        if engine not in intel["engines"]:
            intel["engines"][engine] = {}
        
        # Deep merge
        self._deep_merge(intel["engines"][engine], updates)
        intel["engines"][engine]["last_updated"] = datetime.now().isoformat()
        
        return self._save_intelligence(intel)
    
    def _deep_merge(self, target: dict, source: dict) -> None:
        """Deep merge source into target."""
        for key, value in source.items():
            if key in target and isinstance(target[key], dict) and isinstance(value, dict):
                self._deep_merge(target[key], value)
            else:
                target[key] = value
    
    # ══════════════════════════════════════════════════════════════════════════════
    # MAIN RUN LOOP
    # ══════════════════════════════════════════════════════════════════════════════
    
    def run_once(self) -> dict:
        """
        Execute one agent run.
        Returns result dict with success status and metadata.
        """
        if not self._is_enabled():
            return {"status": "disabled", "reason": "engine_intelligence_enabled=false"}
        
        # Local logging: agent start
        trace_id = self._log_agent_start()
        
        self._start_run()
        # Did this run actually change anything? The intelligence cache carries
        # a hash of the document it last read/wrote, so comparing it across the
        # run gives a first observable answer. It is a FALSE NEGATIVE by design
        # for an agent that writes straight to Supabase without touching the
        # cache -- so it is recorded on the result as evidence, not asserted as
        # a failure. A caller (or tools/health) can decide how loud to be.
        before_hash = _INTEL_CACHE.get("hash")
        try:
            result = self._execute()
            changed = _INTEL_CACHE.get("hash") != before_hash
            duration_ms = int((time.time() - self._last_run_start) * 1000)
            self._end_run(success=True, metadata={"intelligence_changed": changed})
            # Local logging: agent complete
            self._log_agent_complete(trace_id, outputs=result, duration_ms=duration_ms)
            return {"status": "success", **result, "intelligence_changed": changed}
        except Exception as e:
            duration_ms = int((time.time() - self._last_run_start) * 1000)
            error_msg = f"{type(e).__name__}: {e}"
            logger.error(f"{self.AGENT_NAME} failed: {error_msg}")
            self._end_run(success=False, error=error_msg)
            # Local logging: agent error
            self._log_agent_error(trace_id, e)
            return {"status": "error", "error": error_msg}
    
    @abstractmethod
    def _execute(self) -> dict:
        """
        Execute agent logic.
        Must be implemented by subclass.
        Returns dict with result metadata.
        """
        pass
    
    def run_continuous(self) -> None:
        """Run agent continuously on schedule, only during trading hours."""
        logger.info(f"{self.AGENT_NAME} starting continuous run (every {self.SCHEDULE_SECONDS}s, trading hours only)")
        while True:
            try:
                if self._should_run_now():
                    self.run_once()
                else:
                    logger.debug(f"{self.AGENT_NAME}: outside trading hours, sleeping")
            except KeyboardInterrupt:
                logger.info(f"{self.AGENT_NAME} stopped by user")
                break
            except Exception as e:
                logger.error(f"{self.AGENT_NAME} unexpected error: {e}")
            
            time.sleep(self.SCHEDULE_SECONDS)


# ═══════════════════════════════════════════════════════════════════════════════

    def _log_health(self) -> None:
        """Log health status to local files."""
        if not self._local_log:
            return
        try:
            self._local_log.log({
                "trace_id": str(uuid.uuid4())[:8],
                "timestamp": datetime.now().isoformat(),
                "agent_name": self.AGENT_NAME,
                "event_type": "health_update",
                "level": "INFO",
                "message": f"Health: {self._health.status}",
                "outputs": {
                    "status": self._health.status,
                    "total_runs": self._health.total_runs,
                    "total_successes": self._health.total_successes,
                    "consecutive_failures": self._health.consecutive_failures,
                    "avg_duration_ms": round(self._health.avg_duration_ms, 2),
                },
                "metadata": self._health.metadata,
            })
        except Exception:
            pass
    
    def _log_agent_start(self, inputs: dict = None) -> str:
        """Log agent run start. Returns trace_id."""
        if not self._local_log:
            return ""
        try:
            trace_id = str(uuid.uuid4())[:8]
            self._local_log.log_agent_start(inputs=inputs or {})
            return trace_id
        except Exception:
            return ""
    
    def _log_agent_complete(self, trace_id: str, outputs: dict = None, duration_ms: int = None) -> None:
        """Log agent run completion."""
        if not self._local_log or not trace_id:
            return
        try:
            self._local_log.log_agent_complete(trace_id, outputs=outputs or {}, duration_ms=duration_ms)
        except Exception:
            pass
    
    def _log_agent_error(self, trace_id: str, error: Exception, inputs: dict = None) -> None:
        """Log agent error."""
        if not self._local_log or not trace_id:
            return
        try:
            self._local_log.log_agent_error(trace_id, error, inputs=inputs or {})
        except Exception:
            pass
    
    def _log_decision(self, trace_id: str, decision: dict) -> None:
        """Log a trading/agent decision."""
        if not self._local_log or not trace_id:
            return
        try:
            self._local_log.log_decision(trace_id, decision)
        except Exception:
            pass
    
    def _log_model_inference(self, trace_id: str, model_name: str, provider: str,
                             prompt: str, completion: str, prompt_tokens: int,
                             completion_tokens: int, latency_ms: int) -> None:
        """Log LLM/model inference call."""
        if not self._local_log or not trace_id:
            return
        try:
            self._local_log.log_model_inference(
                trace_id, model_name, provider, prompt, completion,
                prompt_tokens, completion_tokens, latency_ms
            )
        except Exception:
            pass
    
    def _log_data_fetch(self, trace_id: str, table: str, filters: dict,
                        row_count: int, duration_ms: int) -> None:
        """Log data fetch operation."""
        if not self._local_log or not trace_id:
            return
        try:
            self._local_log.log_data_fetch(trace_id, table, filters, row_count, duration_ms)
        except Exception:
            pass
    
    def _log_data_write(self, trace_id: str, table: str, operation: str,
                        row_count: int, affected_ids: list = None) -> None:
        """Log data write operation."""
        if not self._local_log or not trace_id:
            return
        try:
            self._local_log.log_data_write(trace_id, table, operation, row_count, affected_ids)
        except Exception:
            pass
    
    def _log_pipeline_step(self, trace_id: str, step_name: str, duration_ms: int,
                           inputs: dict = None, outputs: dict = None,
                           status: str = "completed", error: str = None) -> None:
        """Log pipeline step."""
        if not self._local_log or not trace_id:
            return
        try:
            self._local_log.log_pipeline_step(trace_id, step_name, duration_ms, inputs, outputs, status, error)
        except Exception:
            pass

# EXPORTS
# ═══════════════════════════════════════════════════════════════════════════════

__all__ = [
    "EngineAgentBase",
    "AgentHealth",
]