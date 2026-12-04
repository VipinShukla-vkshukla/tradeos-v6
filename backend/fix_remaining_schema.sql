-- Fix remaining schema issues for Phase 5 agents
-- Run this in Supabase SQL Editor

-- 1. Create expiry_calendar table
CREATE TABLE IF NOT EXISTS expiry_calendar (
    id BIGSERIAL PRIMARY KEY,
    date DATE NOT NULL,
    type TEXT NOT NULL, -- 'WEEKLY' or 'MONTHLY'
    year INTEGER NOT NULL,
    month INTEGER NOT NULL,
    days_to_expiry INTEGER NOT NULL,
    created_at TIMESTAMPTZ DEFAULT NOW(),
    UNIQUE(date, type)
);

CREATE INDEX IF NOT EXISTS idx_expiry_calendar_date ON expiry_calendar(date);
CREATE INDEX IF NOT EXISTS idx_expiry_calendar_type ON expiry_calendar(type);

-- 2. Add missing columns to market_news
ALTER TABLE market_news 
ADD COLUMN IF NOT EXISTS published_at TIMESTAMPTZ,
ADD COLUMN IF NOT EXISTS title TEXT;

-- Update published_at from news_date if needed
UPDATE market_news 
SET published_at = news_date::timestamptz 
WHERE published_at IS NULL AND news_date IS NOT NULL;

UPDATE market_news 
SET title = headline 
WHERE title IS NULL AND headline IS NOT NULL;

-- 3. Add missing columns to allocation_decisions for execution shortfall
ALTER TABLE allocation_decisions 
ADD COLUMN IF NOT EXISTS entry_price NUMERIC,
ADD COLUMN IF NOT EXISTS decision_price NUMERIC,
ADD COLUMN IF NOT EXISTS fill_price NUMERIC,
ADD COLUMN IF NOT EXISTS fill_qty INTEGER,
ADD COLUMN IF NOT EXISTS risk_per_share NUMERIC;

-- 4. Add missing columns to open_positions for capital recycling
ALTER TABLE open_positions 
ADD COLUMN IF NOT EXISTS risk_per_share NUMERIC,
ADD COLUMN IF NOT EXISTS marginal_edge_r NUMERIC;

-- 5. Create intraday_market_context table if not exists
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
    sector_dispersion NUMERIC,
    days_to_monthly_expiry INTEGER,
    days_to_weekly_expiry INTEGER,
    is_expiry_week BOOLEAN DEFAULT FALSE,
    is_monthly_expiry_week BOOLEAN DEFAULT FALSE
);

-- Ensure missing columns exist (in case table was created before these columns were added)
ALTER TABLE intraday_market_context 
ADD COLUMN IF NOT EXISTS days_to_monthly_expiry INTEGER,
ADD COLUMN IF NOT EXISTS days_to_weekly_expiry INTEGER,
ADD COLUMN IF NOT EXISTS is_expiry_week BOOLEAN DEFAULT FALSE,
ADD COLUMN IF NOT EXISTS is_monthly_expiry_week BOOLEAN DEFAULT FALSE;

-- 6. Add missing columns to closed_positions
ALTER TABLE closed_positions 
ADD COLUMN IF NOT EXISTS entry_rank INTEGER,
ADD COLUMN IF NOT EXISTS r_multiple NUMERIC,
ADD COLUMN IF NOT EXISTS mfe NUMERIC,
ADD COLUMN IF NOT EXISTS mae NUMERIC;

-- 7. Add risk_per_share to open_positions (compute from planned_stop or planned_risk_pct)
-- This will be computed by the agent, but we add the column
ALTER TABLE open_positions 
ADD COLUMN IF NOT EXISTS risk_per_share NUMERIC;

-- Grant permissions
GRANT SELECT, INSERT, UPDATE ON expiry_calendar TO anon, authenticated, service_role;
GRANT SELECT, INSERT, UPDATE ON intraday_market_context TO anon, authenticated, service_role;

-- Create indexes
CREATE INDEX IF NOT EXISTS idx_expiry_calendar_date ON expiry_calendar(date);
CREATE INDEX IF NOT EXISTS idx_intraday_market_context_timestamp ON intraday_market_context(timestamp);

-- Seed intraday_market_context with initial data
INSERT INTO intraday_market_context (
    timestamp, regime, vix, nifty_5d_chg_pct, above_200dma_pct, 
    fii_net_20d, dii_net_20d, total_volume_ratio, delivery_pct, 
    adv_vol_ratio, sector_breadth_avg, sector_dispersion,
    days_to_monthly_expiry, days_to_weekly_expiry,
    is_expiry_week, is_monthly_expiry_week
)
VALUES (
    NOW(), 'NEUTRAL', 15.0, 0.0, 50.0, 0, 0, 1.0, 50.0, 1.0, 50.0, 10.0,
    10, 3, FALSE, FALSE
)
ON CONFLICT (timestamp) DO NOTHING;

-- Grant permissions
GRANT SELECT, INSERT, UPDATE ON expiry_calendar TO anon, authenticated, service_role;
GRANT SELECT, INSERT, UPDATE ON intraday_market_context TO anon, authenticated, service_role;