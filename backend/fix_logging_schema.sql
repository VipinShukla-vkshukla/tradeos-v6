-- TradeOS v7 — Logging & Observability Schema
-- Run this in Supabase SQL Editor to create the new logging tables
-- v2: Fixed duplicate trace_id in model_inference_log, cleaned up data_lineage

-- 1. Agent Execution Log - Every agent run with inputs/outputs/metrics
CREATE TABLE IF NOT EXISTS agent_execution_log (
    id BIGSERIAL PRIMARY KEY,
    trace_id TEXT NOT NULL,
    timestamp TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    agent_name TEXT NOT NULL,
    pipeline_step TEXT,
    event_type TEXT NOT NULL,
    level TEXT NOT NULL,
    message TEXT,
    
    -- Inputs/Outputs for reproducibility
    inputs JSONB,
    outputs JSONB,
    
    -- Performance metrics
    duration_ms INTEGER,
    memory_mb NUMERIC,
    
    -- Model/LLM specifics
    model_name TEXT,
    model_provider TEXT,
    prompt_tokens INTEGER,
    completion_tokens INTEGER,
    latency_ms INTEGER,
    
    -- Decision/Trading context
    symbol TEXT,
    signal_id TEXT,
    decision_id TEXT,
    confidence NUMERIC,
    
    -- Error context
    error_type TEXT,
    error_message TEXT,
    stack_trace TEXT,
    
    -- Retraining signals
    retrain_signal BOOLEAN DEFAULT FALSE,
    retrain_priority TEXT,
    retrain_reason TEXT,
    
    -- Custom metadata
    metadata JSONB,
    
    -- Data lineage (single column, not duplicated)
    data_sources JSONB,
    data_quality_score NUMERIC
);

CREATE INDEX IF NOT EXISTS idx_agent_execution_log_trace_id ON agent_execution_log(trace_id);
CREATE INDEX IF NOT EXISTS idx_agent_execution_log_agent ON agent_execution_log(agent_name);
CREATE INDEX IF NOT EXISTS idx_agent_execution_log_timestamp ON agent_execution_log(timestamp);
CREATE INDEX IF NOT EXISTS idx_agent_execution_log_event_type ON agent_execution_log(event_type);
CREATE INDEX IF NOT EXISTS idx_agent_execution_log_level ON agent_execution_log(level);
CREATE INDEX IF NOT EXISTS idx_agent_execution_log_symbol ON agent_execution_log(symbol);
CREATE INDEX IF NOT EXISTS idx_agent_execution_log_retrain ON agent_execution_log(retrain_signal) WHERE retrain_signal = true;

-- ═════════════════════════════════════════════════════════════════════════════════════════════════
-- Decision Trace - Full decision chain from signal to execution
-- ═══════════════════════════════════════════════════════════════════════════════════════════════════

CREATE TABLE IF NOT EXISTS decision_trace (
    id BIGSERIAL PRIMARY KEY,
    trace_id TEXT NOT NULL,
    timestamp TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    agent_name TEXT NOT NULL,
    
    -- Decision details
    decision_type TEXT NOT NULL,  -- 'signal', 'entry', 'exit', 'sizing', 'risk', 'recycle'
    action TEXT NOT NULL,         -- 'TAKE', 'REJECT', 'DEFER', 'CLOSE', 'RECYCLE'
    reason TEXT,
    
    -- Inputs that led to decision
    inputs JSONB NOT NULL,
    
    -- Outputs of decision
    outputs JSONB NOT NULL,
    
    -- Context
    symbol TEXT,
    framework TEXT,  -- 'SWING' | 'INTRADAY'
    regime TEXT,
    confidence NUMERIC,
    
    -- Outcome (filled later)
    outcome VARCHAR(20),  -- 'SUCCESS', 'FAILED', 'PENDING', 'CANCELLED'
    outcome_details JSONB,
    
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS idx_decision_trace_trace_id ON decision_trace(trace_id);
CREATE INDEX IF NOT EXISTS idx_decision_trace_symbol ON decision_trace(symbol);
CREATE INDEX IF NOT EXISTS idx_decision_trace_timestamp ON decision_trace(timestamp);
CREATE INDEX IF NOT EXISTS idx_decision_trace_action ON decision_trace(action);

-- ═══════════════════════════════════════════════════════════════════════════════════════════════════
-- Data Lineage - Provenance of every data point
-- ════════════════════════════════════════════════════════════════════════════════════════════════════

CREATE TABLE IF NOT EXISTS data_lineage (
    id BIGSERIAL PRIMARY KEY,
    trace_id TEXT NOT NULL,
    timestamp TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    
    operation TEXT NOT NULL,  -- 'read', 'write', 'transform', 'aggregate'
    table_name TEXT NOT NULL,
    column_name TEXT,
    
    -- Query/Write details
    query_hash TEXT,
    filters JSONB,
    rows_affected INTEGER,
    
    -- Data quality
    null_count INTEGER,
    duplicate_count INTEGER,
    quality_score NUMERIC,
    
    -- Performance
    duration_ms INTEGER,
    
    -- Context (trace_id is NOT NULL at table level, not duplicated in context)
    agent_name TEXT,
    pipeline_step TEXT
);

CREATE INDEX IF NOT EXISTS idx_data_lineage_trace_id ON data_lineage(trace_id);
CREATE INDEX IF NOT EXISTS idx_data_lineage_table ON data_lineage(table_name);
CREATE INDEX IF NOT EXISTS idx_data_lineage_timestamp ON data_lineage(timestamp);
CREATE INDEX IF NOT EXISTS idx_data_lineage_table_name ON data_lineage(table_name);
CREATE INDEX IF NOT EXISTS idx_data_lineage_agent ON data_lineage(agent_name);

-- ═══════════════════════════════════════════════════════════════════════════════════════════════════════
-- Model Inference Log - LLM/API calls
-- ══════════════════════════════════════════════════════════════════════════════════════════════════════

CREATE TABLE IF NOT EXISTS model_inference_log (
    id BIGSERIAL PRIMARY KEY,
    trace_id TEXT NOT NULL,
    timestamp TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    
    model_name TEXT NOT NULL,
    model_provider TEXT NOT NULL,
    
    -- Input/Output
    prompt_preview TEXT,
    completion_preview TEXT,
    
    -- Token usage
    prompt_tokens INTEGER,
    completion_tokens INTEGER,
    total_tokens INTEGER,
    
    -- Performance
    latency_ms INTEGER,
    
    -- Quality
    confidence_score NUMERIC,
    
    -- Cost
    estimated_cost_usd NUMERIC,
    
    -- Context
    agent_name TEXT,
    model_version TEXT,
    
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS idx_model_inference_trace_id ON model_inference_log(trace_id);
CREATE INDEX IF NOT EXISTS idx_model_inference_timestamp ON model_inference_log(timestamp);
CREATE INDEX IF NOT EXISTS idx_model_inference_model ON model_inference_log(model_name);
CREATE INDEX IF NOT EXISTS idx_model_inference_provider ON model_inference_log(model_provider);

-- ═════════════════════════════════════════════════════════════════════════════════════════════════════════
-- Error Context - Rich error context for debugging
-- ═══════════════════════════════════════════════════════════════════════════════════════════════════════

CREATE TABLE IF NOT EXISTS error_context (
    id BIGSERIAL PRIMARY KEY,
    trace_id TEXT NOT NULL,
    timestamp TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    
    agent_name TEXT NOT NULL,
    pipeline_step TEXT,
    
    error_type TEXT NOT NULL,
    error_message TEXT NOT NULL,
    stack_trace TEXT,
    
    -- Context
    inputs JSONB,
    error_code TEXT,
    severity TEXT DEFAULT 'ERROR',
    
    -- Resolution
    resolved BOOLEAN DEFAULT FALSE,
    resolved_at TIMESTAMPTZ,
    resolution_notes TEXT,
    
    -- Retraining signal
    retrain_signal BOOLEAN DEFAULT FALSE,
    retrain_priority TEXT,
    retrain_reason TEXT,
    
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS idx_error_context_trace_id ON error_context(trace_id);
CREATE INDEX IF NOT EXISTS idx_error_context_agent ON error_context(agent_name);
CREATE INDEX IF NOT EXISTS idx_error_context_timestamp ON error_context(timestamp);
CREATE INDEX IF NOT EXISTS idx_error_context_retrain ON error_context(retrain_signal) WHERE retrain_signal = true;

-- ════════════════════════════════════════════════════════════════════════════════════════════════════════
-- Pipeline Execution - Full pipeline runs
-- ════════════════════════════════════════════════════════════════════════════════════════════════════════

CREATE TABLE IF NOT EXISTS pipeline_execution (
    id BIGSERIAL PRIMARY KEY,
    trace_id TEXT NOT NULL,
    timestamp TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    
    pipeline_name TEXT NOT NULL,
    phase TEXT,
    
    status VARCHAR(20) NOT NULL,  -- 'started', 'completed', 'failed', 'partial'
    
    -- Steps
    steps_completed JSONB,
    steps_failed JSONB,
    
    -- Timing
    duration_ms INTEGER,
    started_at TIMESTAMPTZ,
    completed_at TIMESTAMPTZ,
    
    -- Results
    steps_ok INTEGER,
    steps_failed_count INTEGER,
    total_steps INTEGER,
    
    -- Errors
    error_message TEXT,
    stack_trace TEXT,
    
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS idx_pipeline_execution_trace_id ON pipeline_execution(trace_id);
CREATE INDEX IF NOT EXISTS idx_pipeline_execution_timestamp ON pipeline_execution(timestamp);
CREATE INDEX IF NOT EXISTS idx_pipeline_execution_status ON pipeline_execution(status);

-- ════════════════════════════════════════════════════════════════════════════════════════════════════════════
-- Retraining Signals - Track when models need retraining
-- ════════════════════════════════════════════════════════════════════════════════════════════════════════════

CREATE TABLE IF NOT EXISTS retraining_signals (
    id BIGSERIAL PRIMARY KEY,
    trace_id TEXT NOT NULL,
    timestamp TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    
    trigger_type TEXT NOT NULL,  -- 'drift', 'threshold', 'error_rate', 'performance_drop', 'data_quality'
    metric_name TEXT NOT NULL,
    current_value NUMERIC,
    threshold_value NUMERIC,
    direction TEXT,  -- 'above', 'below'
    
    agent_name TEXT,
    model_name TEXT,
    
    priority TEXT DEFAULT 'medium',  -- 'low', 'medium', 'high', 'critical'
    reason TEXT,
    
    status TEXT DEFAULT 'pending',  -- 'pending', 'acknowledged', 'in_progress', 'completed', 'dismissed'
    acknowledged_at TIMESTAMPTZ,
    acknowledged_by TEXT,
    
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS idx_retraining_signals_timestamp ON retraining_signals(timestamp);
CREATE INDEX IF NOT EXISTS idx_retraining_signals_status ON retraining_signals(status);
CREATE INDEX IF NOT EXISTS idx_retraining_signals_priority ON retraining_signals(priority);
CREATE INDEX IF NOT EXISTS idx_retraining_signals_agent ON retraining_signals(agent_name);

-- ════════════════════════════════════════════════════════════════════════════════════════════════════════════
-- GRANT PERMISSIONS
-- ═════════════════════════════════════════════════════════════════════════════════════════════════════════════

GRANT SELECT, INSERT, UPDATE ON agent_execution_log TO anon, authenticated, service_role;
GRANT SELECT, INSERT, UPDATE ON decision_trace TO anon, authenticated, service_role;
GRANT SELECT, INSERT, UPDATE ON data_lineage TO anon, authenticated, service_role;
GRANT SELECT, INSERT, UPDATE ON model_inference_log TO anon, authenticated, service_role;
GRANT SELECT, INSERT, UPDATE ON error_context TO anon, authenticated, service_role;
GRANT SELECT, INSERT, UPDATE ON pipeline_execution TO anon, authenticated, service_role;
GRANT SELECT, INSERT, UPDATE ON retraining_signals TO anon, authenticated, service_role;

GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA public TO anon, authenticated, service_role;