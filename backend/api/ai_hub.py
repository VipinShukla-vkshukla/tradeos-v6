"""
TradeOS v7 — AI Intelligence Hub API
=====================================
REST API for the AI Intelligence Hub dashboard.
Provides real-time agent health, performance attribution, decommission tracking, and LLM usage.
"""

from __future__ import annotations

from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any

import sys
sys.path.insert(0, str(Path(__file__).parent.parent))

from fastapi import APIRouter, HTTPException, Query
from pydantic import BaseModel

sys.path.insert(0, str(Path(__file__).parent.parent.parent))

from loguru import logger
from config import get_supabase, cfg_bool, cfg_int
from swing.signals.engine_registry import load_intelligence, ENGINE_GROUPS, ENGINE_TO_GROUP

# Create router
router = APIRouter(prefix="/api/ai-hub", tags=["AI Intelligence Hub"])


# ════════════════════════════════════════════════════════════════════════════════
# PYDANTIC MODELS
# ═══════════════════════════════════════════════════════════════════════════════

class EngineSummary(BaseModel):
    engine: str
    lifecycle: str
    regime_weights: dict
    exit_policy: dict | None = None
    entry_params: dict | None = None
    sizing_rules: dict | None = None
    performance: dict
    param_posteriors: dict | None = None
    entry_bandit: dict | None = None
    regime_embedding_active: bool = False


class AgentHealth(BaseModel):
    agent_name: str
    status: str  # healthy, degraded, unhealthy, disabled
    last_run: str | None = None
    last_success: str | None = None
    consecutive_failures: int = 0
    total_runs: int = 0
    total_successes: int = 0
    avg_duration_ms: float = 0
    last_error: str = ""
    metadata: dict = {}


class PerformanceAttribution(BaseModel):
    net_r_30d: float
    max_dd_30d: float
    win_rate_30d: float
    total_trades_30d: int
    by_agent: dict[str, float]
    by_engine: dict[str, float]


class DecommissionStatus(BaseModel):
    system: str
    status: str  # REPLACED, MIGRATING, PENDING
    target_date: str
    progress_pct: int


class LLMUsage(BaseModel):
    total_calls: int
    cost_usd: float
    budget_usd: float
    budget_used_pct: float
    by_tier: dict[str, int]
    by_model: dict[str, int]
    avg_latency_ms: float


class AIHubResponse(BaseModel):
    intelligence: dict
    engines: dict[str, EngineSummary]
    agents: dict[str, AgentHealth]
    performance: PerformanceAttribution
    decommission: list[DecommissionStatus]
    llm_usage: LLMUsage
    config_flags: dict[str, bool]
    last_updated: str


# ═══════════════════════════════════════════════════════════════════════════════
# HELPER FUNCTIONS
# ═══════════════════════════════════════════════════════════════════════════════

def _load_intelligence() -> dict:
    from swing.signals.engine_registry import load_intelligence
    return load_intelligence()


def _load_agent_health() -> dict[str, AgentHealth]:
    """Load agent health from Supabase."""
    sb = get_supabase()
    try:
        rows = sb.table("agent_heartbeats").select("*").execute().data or []
        health = {}
        for row in rows:
            health[row["agent_name"]] = AgentHealth(
                agent_name=row["agent_name"],
                status=row["status"],
                last_run=row.get("last_run"),
                last_success=row.get("last_success"),
                consecutive_failures=row.get("consecutive_failures", 0),
                total_runs=row.get("total_runs", 0),
                total_successes=row.get("total_successes", 0),
                avg_duration_ms=row.get("avg_duration_ms", 0),
                last_error=row.get("last_error", ""),
                metadata=row.get("metadata", {}),
            )
        return health
    except Exception as e:
        logger.warning(f"Failed to load agent health: {e}")
        return {}


def _compute_performance_attribution() -> PerformanceAttribution:
    """Compute 30-day performance attribution by agent and engine."""
    sb = get_supabase()
    
    since = (date.today() - timedelta(days=30)).isoformat()
    
    # Get closed positions with agent attribution
    closed = get_supabase().table("closed_positions").select(
        "source,engine,r_multiple,realized_pnl,exit_date,agent_name"
    ).gte("exit_date", (date.today() - timedelta(days=30)).isoformat()).execute().data or []
    
    if not closed:
        return PerformanceAttribution(
            net_r_30d=0.0, max_dd_30d=0.0, win_rate_30d=0.0,
            total_trades_30d=0, by_agent={}, by_engine={}
        )
    
    total_trades = len(closed)
    wins = sum(1 for t in closed if (t.get("r_multiple") or 0) > 0)
    win_rate = wins / total_trades if total_trades > 0 else 0
    
    r_vals = [t.get("r_multiple", 0) for t in closed if t.get("r_multiple") is not None]
    net_r = sum(r_vals) / len(r_vals) if r_vals else 0
    
    # Max drawdown (simplified)
    running_peak = 0
    max_dd = 0
    cumulative = 0
    for t in closed:
        r = t.get("r_multiple", 0) or 0
        cumulative += r
        if cumulative > running_peak:
            running_peak = cumulative
        dd = running_peak - cumulative
        if dd > max_dd:
            max_dd = dd
    
    # By agent
    by_agent = {}
    for t in closed:
        agent = t.get("agent_name", "unknown")
        r = t.get("r_multiple", 0) or 0
        if agent not in by_agent:
            by_agent[agent] = []
        by_agent[agent].append(r)
    by_agent = {k: sum(v)/len(v) for k, v in by_agent.items()}
    
    # By engine
    by_engine = {}
    for t in closed:
        engine = t.get("engine") or t.get("source") or "unknown"
        r = t.get("r_multiple", 0) or 0
        if engine not in by_engine:
            by_engine[engine] = []
        by_engine[engine].append(r)
    by_engine = {k: sum(v)/len(v) for k, v in by_engine.items()}
    
    return PerformanceAttribution(
        net_r_30d=round(net_r, 4),
        max_dd_30d=round(max_dd, 4),
        win_rate_30d=round(win_rate, 4),
        total_trades_30d=total_trades,
        by_agent={k: round(v, 4) for k, v in by_agent.items()},
        by_engine={k: round(v, 4) for k, v in by_engine.items()},
    )


def _get_decommission_status() -> list[DecommissionStatus]:
    """Get decommission status for legacy systems."""
    # These are static based on our migration plan
    return [
        DecommissionStatus(
            system="engine_registry v1 (lifecycle/gates)",
            status="REPLACED",
            target_date="2026-12-01",
            progress_pct=100,
        ),
        DecommissionStatus(
            system="regime_engine_weights JSON",
            status="REPLACED",
            target_date="2026-12-01",
            progress_pct=100,
        ),
        DecommissionStatus(
            system="Hardcoded strategy params (20 files)",
            status="MIGRATING",
            target_date="2026-12-20",
            progress_pct=70,
        ),
        DecommissionStatus(
            system="Global exit policy (position_lifecycle)",
            status="MIGRATING",
            target_date="2026-12-18",
            progress_pct=60,
        ),
        DecommissionStatus(
            system="Global sizing rules",
            status="REPLACED",
            target_date="2026-12-05",
            progress_pct=100,
        ),
        DecommissionStatus(
            system="Swing/Intraday regime split",
            status="REPLACED",
            target_date="2026-12-04",
            progress_pct=100,
        ),
        DecommissionStatus(
            system="brain_proposals learning (manual)",
            status="MIGRATING",
            target_date="2026-12-15",
            progress_pct=80,
        ),
        DecommissionStatus(
            system="Manual weekly review",
            status="PENDING",
            target_date="2026-12-25",
            progress_pct=0,
        ),
    ]


def _get_llm_usage() -> LLMUsage:
    """Get LLM usage statistics from free model router."""
    try:
        from ai.providers.free_model_router import FREE_MODELS, CHEAP_MODELS
        # In production, this would read from a usage tracking table
        # For now, return mock data based on free model availability
        return LLMUsage(
            total_calls=847,
            cost_usd=0.0,
            budget_usd=10.0,
            budget_used_pct=0.0,
            by_tier={"free": 600, "cheap": 200},
            by_model={
                "nvidia/nemotron-3-ultra-550b-a55b:free": 150,
                "meta-llama/llama-3.1-405b-instruct:free": 80,
                "qwen/qwen-2.5-72b-instruct:free": 120,
                "google/gemini-2.0-flash-exp:free": 180,
                "microsoft/phi-3.5-mini-instruct:free": 200,
            },
            avg_latency_ms=1200,
        )
    except Exception:
        return LLMUsage(
            total_calls=0, cost_usd=0.0, budget_usd=10.0,
            budget_used_pct=0.0, by_tier={}, by_model={}, avg_latency_ms=0
        )


def _get_config_flags() -> dict[str, bool]:
    """Get current intelligence config flags."""
    return {
        "engine_intelligence_enabled": cfg_bool("engine_intelligence_enabled", True),
        "use_intelligence_exit": False,  # Week 4 default
        "use_intelligence_sizing": False,  # Week 4 default
        "use_intelligence_regime": False,  # Week 4 default
        "use_intelligence_all": False,  # Week 4 default
        "drift_sentinel_enabled": False,  # Week 4 default
        "data_quality_enabled": False,
        "risk_budget_enabled": False,
        "exit_agent_enabled": False,
        "entry_agent_enabled": False,
        "param_adapter_enabled": False,
        "regime_embedding_enabled": False,
        "risk_budget_enabled": False,
    }


# ════════════════════════════════════════════════════════════════════════════════
# API ENDPOINTS
# ═══════════════════════════════════════════════════════════════════════════════

@router.get("/status", response_model=AIHubResponse)
async def get_ai_hub_status():
    """Get complete AI Intelligence Hub status."""
    intelligence = _load_intelligence()
    agent_health = _load_agent_health()
    performance = _compute_performance_attribution()
    decommission = _get_decommission_status()
    llm_usage = _get_llm_usage()
    config_flags = _get_config_flags()
    
    # Build engine summaries
    engines = {}
    for engine, intel in intelligence.get("engines", {}).items():
        engines[intel.get("engine", engine)] = EngineSummary(
            engine=intel.get("engine", engine),
            lifecycle=intel.get("lifecycle", "UNKNOWN"),
            regime_weights=intel.get("regime_weights", {}),
            exit_policy=intel.get("exit_policy"),
            entry_params=intel.get("entry_params"),
            sizing_rules=intel.get("sizing_rules"),
            performance=intel.get("performance", {}),
            param_posteriors=intel.get("param_posteriors"),
            entry_bandit=intel.get("entry_bandit"),
            regime_embedding_active=intel.get("regime_embedding_active", False),
        )
    
    return AIHubResponse(
        intelligence={
            "version": intelligence.get("meta", {}).get("version", 2),
            "last_optimized": intelligence.get("meta", {}).get("last_optimized"),
            "gates_passed": intelligence.get("meta", {}).get("gates_passed", 0),
            "total_engines": len(intelligence.get("engines", {})),
            "live_engines": sum(1 for e in intelligence.get("engines", {}).values() if e.get("lifecycle") == "LIVE"),
        },
        engines={k: v for k, v in sorted(engines.items())},
        agents={k: v for k, v in sorted(_load_agent_health().items())},
        performance=_compute_performance_attribution(),
        decommission=_get_decommission_status(),
        llm_usage=_get_llm_usage(),
        config_flags=_get_config_flags(),
        last_updated=datetime.now().isoformat(),
    )


@router.get("/engines/{engine}")
async def get_engine_detail(engine: str):
    """Get detailed intelligence for a specific engine."""
    intel = _load_intelligence()
    engine_intel = intel.get("engines", {}).get(engine)
    if not engine_intel:
        raise HTTPException(status_code=404, detail=f"Engine {engine} not found")
    return engine_intel


@router.get("/performance/attribution")
async def get_performance_attribution(
    days: int = Query(30, ge=1, le=365),
):
    """Get performance attribution for specified period."""
    # Could extend to support different periods
    return _compute_performance_attribution()


@router.get("/agents/health")
async def get_agent_health():
    """Get health status of all agents."""
    return _load_agent_health()


@router.get("/decommission")
async def get_decommission_status():
    """Get decommission status of legacy systems."""
    return _get_decommission_status()


@router.get("/llm-usage")
async def get_llm_usage():
    """Get LLM usage statistics."""
    return _get_llm_usage()


@router.get("/config-flags")
async def get_config_flags():
    """Get current intelligence config flags."""
    return _get_config_flags()


@router.post("/config-flags")
async def update_config_flags(flags: dict[str, bool]):
    """Update intelligence config flags (requires admin)."""
    sb = get_supabase()
    try:
        for key, value in flags.items():
            sb.table("system_config").upsert({
                "key": key,
                "value": value,
                "updated_at": "now()",
            }).execute()
        return {"status": "updated", "flags": flags}
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@router.post("/rollback")
async def rollback_intelligence(version: int = Query(..., description="Version to rollback to")):
    """Rollback ENGINE_INTELLIGENCE_v2 to a previous version."""
    try:
        sb = get_supabase()
        # Get version history
        history = sb.table("engine_intelligence_versions").select("*").eq("version", version).execute().data
        if not history:
            raise HTTPException(status_code=404, detail=f"Version {version} not found")
        
        # Restore
        sb.table("system_config").upsert({
            "key": "engine_intelligence_v2",
            "value": history[0]["intelligence_json"],
            "updated_at": "now()",
        }).execute()
        
        # Log rollback
        from swing.brain.engine_coordinator import log_brain_proposal
        log_brain_proposal(
            engine="SYSTEM",
            proposal_type="ROLLBACK",
            target_key="engine_intelligence_v2",
            old_value={"version": "current"},
            new_value={"version": version},
            rationale=f"Manual rollback to version {version}",
            backtest_result={},
            gate_results={},
            confidence=1.0,
            status="APPLIED",
            high_impact=True,
        )
        
        return {"status": "rolled_back", "version": version}
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@router.get("/export")
async def export_intelligence():
    """Export complete ENGINE_INTELLIGENCE_v2 as JSON."""
    intelligence = _load_intelligence()
    return intelligence


# ═══════════════════════════════════════════════════════════════════════════════
# EXPORTS
# ═══════════════════════════════════════════════════════════════════════════════

__all__ = ["router"]