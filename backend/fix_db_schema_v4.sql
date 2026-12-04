-- ============================================================================
-- TradeOS v7 — Complete Database Schema Migration (v4)
-- ============================================================================
-- Run this in Supabase SQL Editor to add all missing columns and tables
-- required by the Engine Intelligence System agents.
-- Idempotent: safe to run multiple times.
-- ============================================================================

-- ══════════════════════════════════════════════════════════════════════════════
-- 1. closed_positions — add missing columns
--    Needed by: EngineExitAgent, EngineDriftSentinel, EngineParamAdapter,
--               EngineDataQualityAgent
-- ══════════════════════════════════════════════════════════════════════════════

ALTER TABLE closed_positions ADD COLUMN IF NOT EXISTS engine TEXT;
ALTER TABLE closed_positions ADD COLUMN IF NOT EXISTS source TEXT;
ALTER TABLE closed_positions ADD COLUMN IF NOT EXISTS mfe NUMERIC;
ALTER TABLE closed_positions ADD COLUMN IF NOT EXISTS mae NUMERIC;
ALTER TABLE closed_positions ADD COLUMN IF NOT EXISTS fastfail_triggered BOOLEAN;
ALTER TABLE closed_positions ADD COLUMN IF NOT EXISTS atr_at_entry NUMERIC;
ALTER TABLE closed_positions ADD COLUMN IF NOT EXISTS regime_at_entry TEXT;
ALTER TABLE closed_positions ADD COLUMN IF NOT EXISTS vol_bucket_at_entry TEXT;
ALTER TABLE closed_positions ADD COLUMN IF NOT EXISTS slippage_bps NUMERIC;
ALTER TABLE closed_positions ADD COLUMN IF NOT EXISTS expected_slippage_bps NUMERIC;
ALTER TABLE closed_positions ADD COLUMN IF NOT EXISTS actual_qty INTEGER;
ALTER TABLE closed_positions ADD COLUMN IF NOT EXISTS partial_exits JSONB;

-- Backfill source from engine where null
UPDATE closed_positions SET source = engine WHERE source IS NULL AND engine IS NOT NULL;

-- ══════════════════════════════════════════════════════════════════════════════
-- 2. signal_log — add missing columns
--    Needed by: EngineOptimizer, DataQuality, DriftSentinel, Coordinator
-- ══════════════════════════════════════════════════════════════════════════════

ALTER TABLE signal_log ADD COLUMN IF NOT EXISTS engine TEXT;
ALTER TABLE signal_log ADD COLUMN IF NOT EXISTS regime_at_entry TEXT;
ALTER TABLE signal_log ADD COLUMN IF NOT EXISTS mfe NUMERIC;
ALTER TABLE signal_log ADD COLUMN IF NOT EXISTS mae NUMERIC;
ALTER TABLE signal_log ADD COLUMN IF NOT EXISTS outcome_category TEXT;
ALTER TABLE signal_log ADD COLUMN IF NOT EXISTS outcome_return_pct NUMERIC;
ALTER TABLE signal_log ADD COLUMN IF NOT EXISTS stop_loss NUMERIC;
ALTER TABLE signal_log ADD COLUMN IF NOT EXISTS take_profit NUMERIC;
ALTER TABLE signal_log ADD COLUMN IF NOT EXISTS computed_regime TEXT;
ALTER TABLE signal_log ADD COLUMN IF NOT EXISTS signal_score NUMERIC;
ALTER TABLE signal_log ADD COLUMN IF NOT EXISTS position_state TEXT;
ALTER TABLE signal_log ADD COLUMN IF NOT EXISTS pnl_pct NUMERIC;
ALTER TABLE signal_log ADD COLUMN IF NOT EXISTS zone_high NUMERIC;
ALTER TABLE signal_log ADD COLUMN IF NOT EXISTS zone_low NUMERIC;
ALTER TABLE signal_log ADD COLUMN IF NOT EXISTS confidence NUMERIC;

-- Backfill engine from strategy where null
UPDATE signal_log SET engine = strategy WHERE engine IS NULL AND strategy IS NOT NULL;

-- ══════════════════════════════════════════════════════════════════════════════
-- 3. open_positions — add missing columns
--    Needed by: EnginePortfolioConstraintsAgent, EngineRiskBudgetAgent
-- ══════════════════════════════════════════════════════════════════════════════

ALTER TABLE open_positions ADD COLUMN IF NOT EXISTS engine TEXT;
ALTER TABLE open_positions ADD COLUMN IF NOT EXISTS industry TEXT;
ALTER TABLE open_positions ADD COLUMN IF NOT EXISTS liquidity_score NUMERIC;
ALTER TABLE open_positions ADD COLUMN IF NOT EXISTS days_held INTEGER;
ALTER TABLE open_positions ADD COLUMN IF NOT EXISTS entry_date DATE;
ALTER TABLE open_positions ADD COLUMN IF NOT EXISTS exit_date DATE;
ALTER TABLE open_positions ADD COLUMN IF NOT EXISTS direction TEXT;
ALTER TABLE open_positions ADD COLUMN IF NOT EXISTS correlation_cluster TEXT;

-- ══════════════════════════════════════════════════════════════════════════════
-- 4. intraday_setups — add missing columns
--    Needed by: EngineEntryAgent, EngineDriftSentinel, EngineParamAdapter
-- ══════════════════════════════════════════════════════════════════════════════

ALTER TABLE intraday_setups ADD COLUMN IF NOT EXISTS engine TEXT;
ALTER TABLE intraday_setups ADD COLUMN IF NOT EXISTS zone_high NUMERIC;
ALTER TABLE intraday_setups ADD COLUMN IF NOT EXISTS zone_low NUMERIC;
ALTER TABLE intraday_setups ADD COLUMN IF NOT EXISTS outcome_pct NUMERIC;
ALTER TABLE intraday_setups ADD COLUMN IF NOT EXISTS p_trigger NUMERIC;
ALTER TABLE intraday_setups ADD COLUMN IF NOT EXISTS regime_at_detection TEXT;
ALTER TABLE intraday_setups ADD COLUMN IF NOT EXISTS vol_bucket TEXT;
ALTER TABLE intraday_setups ADD COLUMN IF NOT EXISTS atr_pct NUMERIC;
ALTER TABLE intraday_setups ADD COLUMN IF NOT EXISTS confidence NUMERIC;
ALTER TABLE intraday_setups ADD COLUMN IF NOT EXISTS mfe NUMERIC;
ALTER TABLE intraday_setups ADD COLUMN IF NOT EXISTS mae NUMERIC;
ALTER TABLE intraday_setups ADD COLUMN IF NOT EXISTS entry_params JSONB;

-- Backfill engine from strategy where null
UPDATE intraday_setups SET engine = strategy WHERE engine IS NULL AND strategy IS NOT NULL;

-- ══════════════════════════════════════════════════════════════════════════════
-- 5. Create missing tables
-- ══════════════════════════════════════════════════════════════════════════════

-- 5a. portfolio_metrics — referenced by risk_budget and portfolio_constraints
CREATE TABLE IF NOT EXISTS portfolio_metrics (
    id BIGSERIAL PRIMARY KEY,
    date DATE NOT NULL,
    total_capital NUMERIC NOT NULL,
    swing_capital NUMERIC,
    intraday_capital NUMERIC,
    current_drawdown NUMERIC,
    max_drawdown NUMERIC,
    net_r_30d NUMERIC,
    win_rate_30d NUMERIC,
    total_trades_30d INTEGER,
    current_dd NUMERIC,
    max_dd NUMERIC,
    created_at TIMESTAMPTZ DEFAULT NOW()
);
CREATE INDEX IF NOT EXISTS idx_portfolio_metrics_date ON portfolio_metrics(date);

-- 5b. intraday_market_context — referenced by risk_budget and regime_embedding
CREATE TABLE IF NOT EXISTS intraday_market_context (
    id BIGSERIAL PRIMARY KEY,
    timestamp TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    regime TEXT,
    vix NUMERIC,
    nifty_5d_chg_pct NUMERIC,
    above_200dma_pct NUMERIC,
    fii_net_20d NUMERIC,
    dii_net_20d NUMERIC,
    total_volume_ratio NUMERIC,
    delivery_pct NUMERIC,
    adv_vol_ratio NUMERIC,
    sector_breadth_avg NUMERIC,
    sector_dispersion NUMERIC
);
CREATE INDEX IF NOT EXISTS idx_intraday_market_context_timestamp ON intraday_market_context(timestamp);

-- 5c. data_quality_reports — referenced by data_quality agent
CREATE TABLE IF NOT EXISTS data_quality_reports (
    id BIGSERIAL PRIMARY KEY,
    report_date DATE NOT NULL,
    overall_pass BOOLEAN NOT NULL,
    engines_checked INTEGER,
    engines_passed INTEGER,
    engines_failed INTEGER,
    details JSONB,
    created_at TIMESTAMPTZ DEFAULT NOW()
);
CREATE INDEX IF NOT EXISTS idx_data_quality_reports_date ON data_quality_reports(report_date);

-- 5d. data_anomalies — referenced by data_quality agent
CREATE TABLE IF NOT EXISTS data_anomalies (
    id BIGSERIAL PRIMARY KEY,
    detected_at TIMESTAMPTZ DEFAULT NOW(),
    table_name TEXT NOT NULL,
    column_name TEXT,
    anomaly_type TEXT,
    details JSONB,
    severity TEXT
);
CREATE INDEX IF NOT EXISTS idx_data_anomalies_detected_at ON data_anomalies(detected_at);

-- 5e. intraday_strategy_config — referenced by regime_embedding agent
CREATE TABLE IF NOT EXISTS intraday_strategy_config (
    id BIGSERIAL PRIMARY KEY,
    engine TEXT NOT NULL,
    param_name TEXT NOT NULL,
    param_value TEXT,
    param_type TEXT,
    description TEXT,
    is_active BOOLEAN DEFAULT true,
    created_at TIMESTAMPTZ DEFAULT NOW(),
    updated_at TIMESTAMPTZ DEFAULT NOW()
);
CREATE INDEX IF NOT EXISTS idx_intraday_strategy_config_engine ON intraday_strategy_config(engine);

-- 5f. agent_heartbeats — referenced by EngineAgentBase
CREATE TABLE IF NOT EXISTS agent_heartbeats (
    id BIGSERIAL PRIMARY KEY,
    agent_name TEXT NOT NULL UNIQUE,
    status TEXT DEFAULT 'healthy',
    last_run TIMESTAMPTZ,
    last_success TIMESTAMPTZ,
    consecutive_failures INTEGER DEFAULT 0,
    total_runs INTEGER DEFAULT 0,
    total_successes INTEGER DEFAULT 0,
    avg_duration_ms NUMERIC DEFAULT 0,
    last_error TEXT,
    metadata JSONB,
    updated_at TIMESTAMPTZ DEFAULT NOW()
);
CREATE INDEX IF NOT EXISTS idx_agent_heartbeats_agent_name ON agent_heartbeats(agent_name);

-- ══════════════════════════════════════════════════════════════════════════════
-- 6. Seed intraday_market_context with initial data
-- ══════════════════════════════════════════════════════════════════════════════

-- timestamp is a generated column, don't include it in INSERT
INSERT INTO intraday_market_context (regime, vix, nifty_5d_chg_pct, above_200dma_pct, fii_net_20d, dii_net_20d, total_volume_ratio, delivery_pct, adv_vol_ratio, sector_breadth_avg, sector_dispersion)
VALUES ('NEUTRAL', 15.0, 0.0, 50.0, 0, 0, 1.0, 50.0, 1.0, 50.0, 10.0)
ON CONFLICT DO NOTHING;

-- ══════════════════════════════════════════════════════════════════════════════
-- 7. Grant permissions on new/modified tables
-- ══════════════════════════════════════════════════════════════════════════════

GRANT SELECT, INSERT, UPDATE, DELETE ON closed_positions TO anon, authenticated, service_role;
GRANT SELECT, INSERT, UPDATE, DELETE ON signal_log TO anon, authenticated, service_role;
GRANT SELECT, INSERT, UPDATE, DELETE ON open_positions TO anon, authenticated, service_role;
GRANT SELECT, INSERT, UPDATE, DELETE ON intraday_setups TO anon, authenticated, service_role;
GRANT SELECT, INSERT, UPDATE, DELETE ON portfolio_metrics TO anon, authenticated, service_role;
GRANT SELECT, INSERT, UPDATE, DELETE ON intraday_market_context TO anon, authenticated, service_role;
GRANT SELECT, INSERT, UPDATE, DELETE ON data_quality_reports TO anon, authenticated, service_role;
GRANT SELECT, INSERT, UPDATE, DELETE ON data_anomalies TO anon, authenticated, service_role;
GRANT SELECT, INSERT, UPDATE, DELETE ON intraday_strategy_config TO anon, authenticated, service_role;
GRANT SELECT, INSERT, UPDATE, DELETE ON agent_heartbeats TO anon, authenticated, service_role;

GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA public TO anon, authenticated, service_role;

-- ══════════════════════════════════════════════════════════════════════════════
-- 8. Indexes for query performance
-- ══════════════════════════════════════════════════════════════════════════════

CREATE INDEX IF NOT EXISTS idx_closed_positions_engine ON closed_positions(engine);
CREATE INDEX IF NOT EXISTS idx_closed_positions_source ON closed_positions(source);
CREATE INDEX IF NOT EXISTS idx_closed_positions_exit_date ON closed_positions(exit_date);
CREATE INDEX IF NOT EXISTS idx_signal_log_engine ON signal_log(engine);
CREATE INDEX IF NOT EXISTS idx_signal_log_source ON signal_log(source);
CREATE INDEX IF NOT EXISTS idx_signal_log_date ON signal_log(date);
CREATE INDEX IF NOT EXISTS idx_open_positions_engine ON open_positions(engine);
CREATE INDEX IF NOT EXISTS idx_intraday_setups_engine ON intraday_setups(engine);
CREATE INDEX IF NOT EXISTS idx_intraday_setups_strategy ON intraday_setups(strategy);
CREATE INDEX IF NOT EXISTS idx_intraday_setups_trade_date ON intraday_setups(trade_date);

-- ============================================================================
-- END OF MIGRATION
-- ============================================================================
