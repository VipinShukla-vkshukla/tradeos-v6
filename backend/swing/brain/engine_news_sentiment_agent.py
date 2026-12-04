"""
TradeOS v7 — News & Sentiment Agent
====================================
15-minute agent that monitors news feeds, social sentiment, and event-driven signals
to detect regime shifts and catalyst-driven opportunities.

Monitors:
- market_news table (ingested from RSS/Telegram)
- Corporate action calendars
- Earnings announcements
- F&O ban/ASM/GSM lists
- Insider trading disclosures
- Shareholding pattern changes

Outputs: Sentiment scores per symbol/sector, event flags, regime shift probabilities.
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
    
    Monitors news flow and sentiment to:
    1. Detect regime shifts before price confirms
    2. Flag catalyst-driven opportunities (earnings, corporate actions)
    3. Track sector rotation via news volume/sentiment
    4. Identify event-driven setups (mergers, buybacks, splits)
    
    Outputs: per-symbol sentiment, sector sentiment, event flags, regime shift probability.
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
    
    # Sentiment lexicon (simple rule-based)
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
        """Main execution: fetch news, analyze sentiment, detect events, update intelligence."""
        if not cfg_bool("news_sentiment_agent_enabled", True):
            return {"status": "disabled", "reason": "news_sentiment_agent_enabled=false"}
        
        try:
            # Fetch recent news (last 4 hours)
            news = self._fetch_recent_news(hours=4)
            
            if not news:
                return {"status": "no_news", "message": "No recent news found"}
            
            # Analyze sentiment per article
            analyzed = [self._analyze_article(n) for n in news]
            
            # Aggregate by symbol
            symbol_sentiment = self._aggregate_by_symbol(analyzed)
            
            # Aggregate by sector
            sector_sentiment = self._aggregate_by_sector(analyzed)
            
            # Detect events
            events = self._detect_events(analyzed)
            
            # Compute regime shift probability
            regime_shift_prob = self._compute_regime_shift_prob(symbol_sentiment, sector_sentiment, events)
            
            # Update intelligence
            self._update_intelligence(
                symbol_sentiment, sector_sentiment, events, regime_shift_prob
            )
            
            return {
                "status": "success",
                "articles_processed": len(news),
                "symbols_with_sentiment": len(symbol_sentiment),
                "sectors_with_sentiment": len(sector_sentiment),
                "events_detected": len(events),
                "regime_shift_probability": round(regime_shift_prob, 4),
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
            since = (datetime.now() - timedelta(hours=hours)).isoformat()
            
            rows = sb.table("market_news").select(
                "id,title,summary,source,published_at,symbol,sector,sentiment"
            ).gte("published_at", since).order("published_at", desc=True).limit(200).execute().data or []
            
            return rows
        except Exception as e:
            logger.warning(f"News fetch failed: {e}")
            return []
    
    def _analyze_article(self, article: Dict) -> Dict:
        """Analyze single article for sentiment and events."""
        title = (article.get("title") or "").lower()
        summary = (article.get("summary") or "").lower()
        text = f"{title} {summary}"
        
        # Rule-based sentiment
        pos_count = sum(1 for w in self.POSITIVE_WORDS if w in text)
        neg_count = sum(1 for w in self.NEGATIVE_WORDS if w in text)
        
        # Use stored sentiment if available, else compute
        stored_sentiment = article.get("sentiment")
        if stored_sentiment is not None:
            computed_sentiment = float(stored_sentiment)
        else:
            total = pos_count + neg_count
            computed_sentiment = (pos_count - neg_count) / total if total > 0 else 0.0
        
        # Detect event types
        detected_events = {}
        for event_type, keywords in self.EVENT_KEYWORDS.items():
            if any(kw in text for kw in keywords):
                detected_events[event_type] = True
        
        # Extract symbols from title/summary (simple pattern)
        symbols = self._extract_symbols(text, article.get("symbol"))
        
        return {
            "id": article.get("id"),
            "title": article.get("title"),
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
        
        # Common NSE symbols pattern (simple approach)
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
        
        # Compute aggregates
        result = {}
        for sym, data in by_symbol.items():
            if data["articles"] >= 2:  # Minimum articles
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
        
        # Filter significant events (>= 2 articles)
        events = []
        for event_type, data in event_counts.items():
            if data["count"] >= 2:
                events.append({
                    "type": event_type,
                    "article_count": data["count"],
                    "affected_symbols": list(data["symbols"])[:10],
                    "sample_titles": data["articles"][:3],
                })
        
        # Sort by count
        events.sort(key=lambda x: x["article_count"], reverse=True)
        return events
    
    def _compute_regime_shift_prob(
        self, symbol_sentiment: Dict, sector_sentiment: Dict, events: List[Dict]
    ) -> float:
        """Compute probability of regime shift based on news sentiment."""
        factors = []
        
        # 1. Market-wide sentiment
        if symbol_sentiment:
            avg_sent = np.mean([s["avg_sentiment"] for s in symbol_sentiment.values()])
            # Very negative = risk-off shift likely
            if avg_sent < -0.3:
                factors.append(0.7)
            elif avg_sent < -0.1:
                factors.append(0.4)
            elif avg_sent > 0.3:
                factors.append(0.2)  # Very positive = risk-on
            else:
                factors.append(0.1)
        
        # 2. Sector divergence
        if len(sector_sentiment) >= 3:
            sector_sents = [s["avg_sentiment"] for s in sector_sentiment.values()]
            spread = max(sector_sents) - min(sector_sents)
            if spread > 0.5:  # High divergence = rotation
                factors.append(0.5)
        
        # 3. Event-driven shifts
        event_types = {e["type"] for e in events}
        high_impact_events = {"earnings", "regulatory", "corporate_action", "management"}
        if event_types & high_impact_events:
            factors.append(0.4)
        
        if not factors:
            return 0.1
        
        return float(np.clip(np.mean(factors), 0.0, 1.0))
    
    def _update_intelligence(
        self, symbol_sentiment: Dict, sector_sentiment: Dict,
        events: List[Dict], regime_shift_prob: float
    ) -> bool:
        """Update ENGINE_INTELLIGENCE_v2 with news sentiment signals."""
        intel = self._load_intelligence()
        
        if "meta" not in intel:
            intel["meta"] = {}
        
        intel["meta"]["news_sentiment"] = {
            "symbol_sentiment": {k: v for k, v in list(symbol_sentiment.items())[:50]},
            "sector_sentiment": sector_sentiment,
            "events": events[:20],
            "regime_shift_probability": round(regime_shift_prob, 4),
            "last_updated": datetime.now().isoformat(),
        }
        
        return self._save_intelligence(intel)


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