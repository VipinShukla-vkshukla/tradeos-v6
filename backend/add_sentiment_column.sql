-- Add sentiment column to market_news table for news sentiment analysis
-- Run this in Supabase SQL Editor

ALTER TABLE market_news 
ADD COLUMN IF NOT EXISTS sentiment NUMERIC;

-- Default existing rows to neutral (0)
UPDATE market_news 
SET sentiment = 0 
WHERE sentiment IS NULL;

-- Add index for sentiment queries
CREATE INDEX IF NOT EXISTS idx_market_news_sentiment ON market_news(sentiment);

-- Grant permissions
GRANT SELECT, UPDATE ON market_news TO anon, authenticated, service_role;