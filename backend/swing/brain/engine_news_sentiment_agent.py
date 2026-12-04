"""
TradeOS v7 — News & Sentiment Agent (Phase 5 Readiness)
============================================================
15-minute agent that monitors news feeds, market regime, FII flows, and 
recent trade outcomes to detect regime shifts and catalyst-driven opportunities.

This agent does NOT just read news — it combines multiple data sources into
actionable intelligence:

1. News sentiment from market_news table
2. Market regime from market_regime table (trend context)
3. FII/DII flows from fii_dii table (capital flow direction)
4. Recent trade outcomes from closed_positions (recent performance context)

Outputs: per-symbol sentiment, sector sentiment, regime shift probability, 
and actionable trading bias (RISK_ON / RISK_OFF / NEUTRAL).
"""

from __future__ import annotations

import json
import re
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Dict, List

import numpy as np

import sys
sys.path.insert(0, str(Path(__file__).parent.parent.parent))

from loguru import logger
from config import get_supabase, cfg_bool, cfg_int, cfg_float

from swing.brain.engine_agent_base import EngineAgentBase


class EngineNewsSentimentAgent(EngineAgentBase):
    """
    News & Sentiment Intelligence Agent.
    
    Combines multiple data sources into actionable intelligence:
    
    1. News sentiment from market_news
    2. Market regime from market_regime (trend context)
    3. FII/DII flows from fii_dii (capital flow direction)
    4. Recent trade outcomes from closed_positions (recent performance)
    
    Outputs: per-symbol sentiment, sector sentiment, regime shift probability,
    and actionable trading bias (RISK_ON / RISK_OFF / NEUTRAL).
    """
    
    AGENT_NAME = "engine_news_sentiment_agent"
    SCHEDULE_SECONDS = 900  # 15 minutes
    REQUIRES_INTELLIGENCE_ENABLED = True
    
    # Keywords for event classification
    EVENT_KEYWORDS = {
        "earnings": ["earnings", "quarterly results", "q1", "q2", "q3", "q4", "fy24", "fy25", "profit", "revenue", "eps"],
        "corporate_action": ["dividend", "bonus", "split", "buyback", "rights issue", "merger", "acquisition", "demerger"],
        "regulatory": ["sebi", "rbi", "income tax", "gst", "insolvency", "nclt", "probe", "investigation"],
        "management": ["ceo", "cfo", "resign", "appoint", "board meeting", "agm", "egm"],
        "sector_news": ["budget", "policy", "scheme", "pl", "production linked", "capex", "expansion"],
        "fno": ["ban", "f&o", "futures", "options", "open interest", "rollover"],
    }
    
    # Sentiment lexicon
    POSITIVE_WORDS = [
        "surge", "jump", "rally", "gain", "rise", "up", "bullish", "positive", "strong",
        "beat", "exceed", "outperform", "upgrade", "buy", "recommend", "target raised",
        "dividend", "bonus", "buyback", "expansion", "growth", "record", "high", "all-time",
    ]
    
    NEGATIVE_WORDS = [
        "fall", "drop", "decline", "crash", "plunge", "bearish", "negative", "weak",
        "miss", "disappoint", "underperform", "downgrade", "sell", "target cut",
        "loss", "debt", "default", "probe", "investigation", "fraud", "scam",
        "resign", "quit", "exit", "closure", "shutdown", "layoff", "cut",
    ]
    
    def _execute(self) -> dict:
        """Main execution: combine multiple data sources into actionable intelligence."""
        if not cfg_bool("news_sentiment_agent_enabled", True):
            return {"status": "disabled", "reason": "news_sentiment_agent_enabled=false"}
        
        try:
            # 1. Fetch recent news
            news = self._fetch_recent_news(hours=4)
            
            # 2. Fetch market regime context
            regime_context = self._fetch_market_regime()
            
            # 3. Fetch FII/DII flows
            fii_dii_flow = self._fetch_fii_dii_flow()
            
            # 4. Fetch recent trade outcomes
            recent_outcomes = self._fetch_recent_trade_outcomes()
            
            # 5. Analyze each article with full context
            analyzed = [self._analyze_article(n) for n in news]
            
            # 6. Aggregate by symbol and sector
            symbol_sentiment = self._aggregate_by_symbol(analyzed)
            sector_sentiment = self._aggregate_by_sector(analyzed)
            
            # 7. Detect events
            events = self._detect_events(analyzed)
            
            # 8. Compute regime shift probability using ALL data sources
            regime_shift_prob = self._compute_regime_shift_prob(
                symbol_sentiment, sector_sentiment, events, regime_context, fii_dii_flow, recent_outcomes
            )
            
            # 9. Compute actionable trading bias
            trading_bias = self._compute_trading_bias(
                regime_shift_prob, symbol_sentiment, sector_sentiment, regime_context, fii_dii_flow
            )
            
            # 10. Update intelligence with full context
            self._update_intelligence(
                symbol_sentiment, sector_sentiment, events, regime_shift_prob,
                trading_bias, regime_context, fii_dii_flow, recent_outcomes
            )
            
            return {
                "status": "success",
                "articles_processed": len(news),
                "symbols_with_sentiment": len(symbol_sentiment),
                "sectors_with_sentiment": len(sector_sentiment),
                "events_detected": len(events),
                "regime_shift_probability": round(regime_shift_prob, 4),
                "trading_bias": trading_bias,
                "market_regime": regime_context.get("computed_regime", "UNKNOWN"),
                "fii_flow_20d": fii_dii_flow.get("fii_net_20d", 0),
                "recent_trades_analyzed": len(recent_outcomes),
                "top_events": events[:5],
                "timestamp": datetime.now().isoformat(),
            }
        
        except Exception as e:
            logger.error(f"News sentiment agent failed: {e}")
            return {"status": "error", "error": str(e)}
        
    def _fetch_recent_news(self, hours: int = 4) -> List[Dict]:
        """Fetch recent news from market_news table."""
        try:
            sb = get_supabase()
            # Use date comparison instead of timestamp to avoid timezone issues
            # Get news from the last N hours by using news_date (date field) and ingested_at
            since_dt = datetime.now() - timedelta(hours=hours)
            since_date = since_dt.date().isoformat()
            
            # market_news has: id, news_date, headline, source, category, impact_type, 
            # parsed_sectors, parsed_symbols, magnitude, raw_url, ingested_at, sentiment, published_at, title
            try:
                rows = sb.table("market_news").select(
                    "id,headline,source,published_at,parsed_symbols,category,sentiment"
                ).gte("news_date", since_date).order("published_at", desc=True).limit(200).execute().data or []
            except Exception:
                # Fallback to ingested_at
                rows = sb.table("market_news").select(
                    "id,headline,source,ingested_at,parsed_symbols,category,sentiment"
                ).gte("ingested_at", (datetime.now() - timedelta(hours=hours)).isoformat()).order("ingested_at", desc=True).limit(200).execute().data or []
                for r in rows:
                    if "ingested_at" in r and "published_at" not in r:
                        r["published_at"] = r["ingested_at"]
                    if "headline" in r and "title" not in r:
                        r["title"] = r["headline"]
            
            return rows
        except Exception as e:
            logger.warning(f"News fetch failed: {e}")
            return []
    
    def _fetch_market_regime(self) -> Dict:
        """Fetch current market regime context."""
        try:
            sb = get_supabase()
            row = sb.table("market_regime").select("*").order("date", desc=True).limit(1).execute().data
            if row:
                r = row[0]
                return {
                    "computed_regime": r.get("computed_regime", "NEUTRAL"),
                    "india_vix": float(r.get("india_vix", 15) or 15),
                    "nifty_5d_chg_pct": float(r.get("nifty_5d_chg_pct", 0) or 0),
                    "above_200dma_pct": float(r.get("above_200dma_pct", 50) or 50),
                    "advance_decline_ratio": float(r.get("advance_decline_ratio", 1) or 1),
                }
        except Exception as e:
            logger.warning(f"Market regime fetch failed: {e}")
        return {"computed_regime": "UNKNOWN", "india_vix": 15, "nifty_5d_chg_pct": 0, "above_200dma_pct": 50, "advance_decline_ratio": 1}
    
    def _fetch_fii_dii_flow(self) -> Dict:
        """Fetch FII/DII flow data."""
        try:
            sb = get_supabase()
            row = sb.table("fii_dii").select("*").order("date", desc=True).limit(1).execute().data
            if row:
                r = row[0]
                return {
                    "fii_net": float(r.get("fii_net", 0) or 0),
                    "fii_net_5d": float(r.get("fii_net_5d", 0) or 0),
                    "fii_net_20d": float(r.get("fii_net_20d", 0) or 0),
                    "dii_net": float(r.get("dii_net", 0) or 0),
                    "dii_net_5d": float(r.get("dii_net_5d", 0) or 0),
                    "dii_net_20d": float(r.get("dii_net_20d", 0) or 0),
                }
        except Exception as e:
            logger.warning(f"FII/DII fetch failed: {e}")
        return {"fii_net": 0, "fii_net_5d": 0, "fii_net_20d": 0, "dii_net": 0, "dii_net_5d": 0, "dii_net_20d": 0}
    
    def _fetch_recent_trade_outcomes(self) -> List[Dict]:
        """Fetch recent trade outcomes for context."""
        try:
            sb = get_supabase()
            since = (datetime.now() - timedelta(days=7)).isoformat()
            rows = sb.table("closed_positions").select(
                "symbol, r_multiple, exit_date, source"
            ).gte("exit_date", since).order("exit_date", desc=True).limit(50).execute().data or []
            return rows
        except Exception as e:
            logger.warning(f"Recent trades fetch failed: {e}")
            return []
    
    def _analyze_article(self, article: Dict) -> Dict:
        """Analyze single article for sentiment and events."""
        # market_news uses 'headline' instead of 'title', no 'summary' field
        title = (article.get("headline") or article.get("title") or "").lower()
        summary = (article.get("summary") or article.get("description") or "").lower()
        text = f"{title} {summary}"
        
        # Rule-based sentiment
        pos_count = sum(1 for w in self.POSITIVE_WORDS if w in text)
        neg_count = sum(1 for w in self.NEGATIVE_WORDS if w in text)
        
        # Use stored sentiment if available, else compute
        stored_sentiment = article.get("sentiment")
        if stored_sentiment is not None:
            try:
                computed_sentiment = float(stored_sentiment)
            except (ValueError, TypeError):
                total = pos_count + neg_count
                computed_sentiment = (pos_count - neg_count) / total if total > 0 else 0.0
        else:
            total = pos_count + neg_count
            computed_sentiment = (pos_count - neg_count) / total if total > 0 else 0.0
        
        # Detect event types
        detected_events = {}
        for event_type, keywords in self.EVENT_KEYWORDS.items():
            if any(kw in text for kw in keywords):
                detected_events[event_type] = True
        
        # Extract symbols from title/summary
        symbols = self._extract_symbols(text, article.get("symbol"))
        
        return {
            "id": article.get("id"),
            "title": article.get("headline") or article.get("title"),
            "source": article.get("source"),
            "published_at": article.get("published_at"),
            "symbols": symbols,
            "sector": article.get("sector"),
            "sentiment": computed_sentiment,
            "events": detected_events,
            "raw_text": text[:500],
        }
    
    def _extract_symbols(self, text: str, explicit_symbol: str = None) -> List[str]:
        """Extract stock symbols from text."""
        symbols = []
        if explicit_symbol:
            symbols.append(explicit_symbol.upper())
        
        known_symbols = [
            "RELIANCE", "TCS", "HDFCBANK", "ICICIBANK", "INFY", "HINDUNILVR",
            "ITC", "SBIN", "BHARTIARTL", "KOTAKBANK", "LT", "AXISBANK",
            "MARUTI", "SUNPHARMA", "TITAN", "BAJFINANCE", "ASIANPAINT",
        ]
        
        for sym in known_symbols:
            if sym.lower() in text:
                symbols.append(sym)
        
        return list(set(symbols))
    
    def _aggregate_by_symbol(self, analyzed: List[Dict]) -> Dict[str, Dict]:
        """Aggregate sentiment by symbol."""
        by_symbol = {}
        
        for a in analyzed:
            for sym in a["symbols"]:
                if sym not in by_symbol:
                    by_symbol[sym] = {
                        "articles": 0,
                        "sentiments": [],
                        "events": set(),
                        "sectors": set(),
                    }
                by_symbol[sym]["articles"] += 1
                by_symbol[sym]["sentiments"].append(a["sentiment"])
                by_symbol[sym]["events"].update(a["events"].keys())
                if a["sector"]:
                    by_symbol[sym]["sectors"].add(a["sector"])
        
        result = {}
        for sym, data in by_symbol.items():
            if data["articles"] >= 2:
                avg_sentiment = np.mean(data["sentiments"])
                result[sym] = {
                    "avg_sentiment": round(float(avg_sentiment), 4),
                    "article_count": data["articles"],
                    "events": list(data["events"]),
                    "sectors": list(data["sectors"]),
                    "sentiment_trend": "positive" if avg_sentiment > 0.1 else "negative" if avg_sentiment < -0.1 else "neutral",
                }
        
        return result
    
    def _aggregate_by_sector(self, analyzed: List[Dict]) -> Dict[str, Dict]:
        """Aggregate sentiment by sector."""
        by_sector = {}
        
        for a in analyzed:
            sector = a.get("sector") or "UNKNOWN"
            if sector not in by_sector:
                by_sector[sector] = {"sentiments": [], "articles": 0, "events": set()}
            by_sector[sector]["sentiments"].append(a["sentiment"])
            by_sector[sector]["articles"] += 1
            by_sector[sector]["events"].update(a["events"].keys())
        
        result = {}
        for sector, data in by_sector.items():
            if data["articles"] >= 3:
                avg_sentiment = np.mean(data["sentiments"])
                result[sector] = {
                    "avg_sentiment": round(float(avg_sentiment), 4),
                    "article_count": data["articles"],
                    "events": list(data["events"]),
                    "sentiment_trend": "positive" if avg_sentiment > 0.1 else "negative" if avg_sentiment < -0.1 else "neutral",
                }
        
        return result
    
    def _detect_events(self, analyzed: List[Dict]) -> List[Dict]:
        """Detect significant events from news."""
        event_counts = {}
        
        for a in analyzed:
            for event_type in a["events"]:
                if event_type not in event_counts:
                    event_counts[event_type] = {"count": 0, "symbols": set(), "articles": []}
                event_counts[event_type]["count"] += 1
                event_counts[event_type]["symbols"].update(a["symbols"])
                event_counts[event_type]["articles"].append(a["title"])
        
        events = []
        for event_type, data in event_counts.items():
            if data["count"] >= 2:
                events.append({
                    "type": event_type,
                    "article_count": data["count"],
                    "affected_symbols": list(data["symbols"])[:10],
                    "sample_titles": data["articles"][:3],
                })
        
        events.sort(key=lambda x: x["article_count"], reverse=True)
        return events
    
    def _compute_regime_shift_prob(
        self, symbol_sentiment: Dict, sector_sentiment: Dict,
        events: List[Dict], regime_context: Dict, fii_dii_flow: Dict,
        recent_outcomes: List[Dict]
    ) -> float:
        """
        Compute probability of regime shift based on ALL available data.
        
        Combines:
        - News sentiment (market sentiment)
        - Market regime (trend context)
        - FII/DII flows (capital flow direction)
        - Recent trade outcomes (realized performance)
        """
        factors = []
        
        # 1. Market-wide news sentiment
        if symbol_sentiment:
            avg_sent = np.mean([s["avg_sentiment"] for s in symbol_sentiment.values()])
            if avg_sent < -0.3:
                factors.append(0.7)  # Very negative = strong risk-off signal
            elif avg_sent < -0.1:
                factors.append(0.4)
            elif avg_sent > 0.3:
                factors.append(0.2)  # Very positive = risk-on
            else:
                factors.append(0.1)
        
        # 2. Market regime context
        regime = regime_context.get("computed_regime", "NEUTRAL")
        if regime in ("RISK_OFF", "RECOVERING"):
            factors.append(0.6)  # Already in risk-off regime
        elif regime in ("TRENDING", "RISK_ON"):
            factors.append(0.1)  # Already in risk-on regime
        else:
            factors.append(0.3)  # NEUTRAL - uncertain
        
        # 3. VIX level
        vix = regime_context.get("india_vix", 15)
        if vix > 25:
            factors.append(0.7)  # High VIX = fear
        elif vix > 20:
            factors.append(0.5)
        elif vix < 12:
            factors.append(0.2)  # Low VIX = complacency
        else:
            factors.append(0.3)
        
        # 4. FII flows (capital flight = risk-off)
        fii_20d = fii_dii_flow.get("fii_net_20d", 0)
        if fii_20d < -10000:
            factors.append(0.7)  # Heavy FII selling
        elif fii_20d < -5000:
            factors.append(0.5)
        elif fii_20d > 5000:
            factors.append(0.2)  # FII buying = risk-on
        else:
            factors.append(0.3)
        
        # 5. Recent trade outcomes (realized performance)
        if recent_outcomes:
            avg_r = np.mean([float(t.get("r_multiple", 0) or 0) for t in recent_outcomes])
            if avg_r < -0.5:
                factors.append(0.6)  # Recent trades losing
            elif avg_r > 0.5:
                factors.append(0.2)  # Recent trades winning
            else:
                factors.append(0.4)
        
        # 6. Event-driven shifts
        event_types = {e["type"] for e in events}
        high_impact_events = {"earnings", "regulatory", "corporate_action", "management"}
        if event_types & high_impact_events:
            factors.append(0.4)
        
        if not factors:
            return 0.1
        
        return float(np.clip(np.mean(factors), 0.0, 1.0))
    
    def _compute_trading_bias(
        self, regime_shift_prob: float, symbol_sentiment: Dict,
        sector_sentiment: Dict, regime_context: Dict, fii_dii_flow: Dict
    ) -> Dict:
        """
        Compute actionable trading bias based on all available data.
        
        Returns: bias (RISK_ON / RISK_OFF / NEUTRAL), confidence, reasoning
        """
        bias = "NEUTRAL"
        confidence = 0.0
        reasons = []
        
        # Regime shift probability drives bias
        if regime_shift_prob > 0.7:
            bias = "RISK_OFF"
            confidence = regime_shift_prob
            reasons.append(f"High regime shift probability ({regime_shift_prob:.0%})")
        elif regime_shift_prob > 0.5:
            bias = "RISK_OFF"
            confidence = regime_shift_prob * 0.8
            reasons.append(f"Moderate regime shift probability ({regime_shift_prob:.0%})")
        elif regime_shift_prob < 0.3:
            bias = "RISK_ON"
            confidence = (1 - regime_shift_prob) * 0.9
            reasons.append(f"Low regime shift probability ({regime_shift_prob:.0%})")
        
        # FII flow confirmation
        fii_20d = fii_dii_flow.get("fii_net_20d", 0)
        if fii_20d > 10000 and bias == "RISK_ON":
            confidence = min(confidence + 0.1, 0.95)
            reasons.append(f"FII buying ₹{fii_20d:,.0f} Cr (20d) confirms risk-on")
        elif fii_20d < -10000 and bias == "RISK_OFF":
            confidence = min(confidence + 0.1, 0.95)
            reasons.append(f"FII selling ₹{abs(fii_20d):,.0f} Cr (20d) confirms risk-off")
        elif fii_20d > 5000 and bias == "RISK_OFF":
            confidence = max(confidence - 0.1, 0.1)
            reasons.append("FII buying contradicts risk-off bias")
        elif fii_20d < -5000 and bias == "RISK_ON":
            confidence = max(confidence - 0.1, 0.1)
            reasons.append("FII selling contradicts risk-on bias")
        
        # Market regime confirmation
        regime = regime_context.get("computed_regime", "NEUTRAL")
        if regime == "RISK_OFF" and bias == "RISK_OFF":
            confidence = min(confidence + 0.1, 0.95)
            reasons.append("Market regime confirms RISK_OFF")
        elif regime == "RISK_ON" and bias == "RISK_ON":
            confidence = min(confidence + 0.1, 0.95)
            reasons.append("Market regime confirms RISK_ON")
        elif regime == "RISK_OFF" and bias == "RISK_ON":
            confidence = max(confidence - 0.15, 0.1)
            reasons.append("Market regime is RISK_OFF - caution on RISK_ON bias")
        elif regime == "RISK_ON" and bias == "RISK_OFF":
            confidence = max(confidence - 0.15, 0.1)
            reasons.append("Market regime is RISK_ON - caution on RISK_OFF bias")
        
        # VIX confirmation
        vix = regime_context.get("india_vix", 15)
        if vix > 25 and bias == "RISK_OFF":
            confidence = min(confidence + 0.05, 0.95)
            reasons.append(f"VIX at {vix} supports risk-off")
        elif vix < 12 and bias == "RISK_ON":
            confidence = min(confidence + 0.05, 0.95)
            reasons.append(f"VIX at {vix} supports risk-on")
        
        # Sector sentiment confirmation
        if sector_sentiment:
            negative_sectors = sum(1 for s in sector_sentiment.values() if s.get("sentiment_trend") == "negative")
            positive_sectors = sum(1 for s in sector_sentiment.values() if s.get("sentiment_trend") == "positive")
            if negative_sectors > positive_sectors and bias == "RISK_OFF":
                confidence = min(confidence + 0.05, 0.95)
                reasons.append(f"{negative_sectors} sectors negative vs {positive_sectors} positive")
            elif positive_sectors > negative_sectors and bias == "RISK_ON":
                confidence = min(confidence + 0.05, 0.95)
                reasons.append(f"{positive_sectors} sectors positive vs {negative_sectors} negative")
        
        return {
            "bias": bias,
            "confidence": round(confidence, 4),
            "regime_shift_probability": round(regime_shift_prob, 4),
            "reasons": reasons,
            "market_regime": regime_context.get("computed_regime", "UNKNOWN"),
            "fii_net_20d": fii_dii_flow.get("fii_net_20d", 0),
            "vix": regime_context.get("india_vix", 15),
        }
    
    def _update_intelligence(
        self, symbol_sentiment: Dict, sector_sentiment: Dict,
        events: List[Dict], regime_shift_prob: float,
        trading_bias: Dict, regime_context: Dict,
        fii_dii_flow: Dict, recent_outcomes: List[Dict]
    ) -> bool:
        """Update ENGINE_INTELLIGENCE_v2 with news sentiment signals."""
        try:
            intel = self._load_intelligence()
            
            if "meta" not in intel:
                intel["meta"] = {}
            
            intel["meta"]["news_sentiment"] = {
                "symbol_sentiment": {k: v for k, v in list(symbol_sentiment.items())[:50]},
                "sector_sentiment": sector_sentiment,
                "events": events[:20],
                "regime_shift_probability": round(regime_shift_prob, 4),
                "trading_bias": trading_bias,
                "market_regime": regime_context.get("computed_regime", "UNKNOWN"),
                "fii_net_20d": fii_dii_flow.get("fii_net_20d", 0),
                "vix": regime_context.get("india_vix", 15),
                "recent_trades_analyzed": len(recent_outcomes),
                "last_updated": datetime.now().isoformat(),
            }
            
            return self._save_intelligence(intel)
        except Exception as e:
            logger.error(f"Failed to update intelligence: {e}")
            return False


# ════════════════════════════════════════════════════════════════════════════════
# ENTRY POINT
# ════════════════════════════════════════════════════════════════════════════════

def main():
    import argparse
    parser = argparse.ArgumentParser(description="News & Sentiment Agent")
    parser.add_argument("--once", action="store_true", help="Run once and exit")
    args = parser.parse_args()
    
    agent = EngineNewsSentimentAgent()
    
    if args.once:
        result = agent.run_once()
        print(f"Result: {result}")
    else:
        agent.run_continuous()


if __name__ == "__main__":
    main()