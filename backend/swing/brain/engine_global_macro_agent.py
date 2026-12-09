"""
TradeOS v7 — Global Macro & Banking Monitor Agent
==================================================
15-minute agent that monitors global markets, banking sector health,
and macro indicators to adjust regime weights and risk budgets.

Tracks: US indices, USD/INR, crude, India VIX, banking indices, FII/DII flows,
bond yields, credit spreads, and news sentiment.

Outputs: Macro risk score, regime adjustment factors, sector rotation signals.
"""

from __future__ import annotations

import json
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Dict, List

import numpy as np

import sys
sys.path.insert(0, str(Path(__file__).parent.parent.parent))

from loguru import logger
from config import get_supabase, cfg_bool, cfg_float, cfg_int

from swing.brain.engine_agent_base import EngineAgentBase


class EngineGlobalMacroAgent(EngineAgentBase):
    """
    Global Macro & Banking Health Monitor.
    
    Monitors:
    - US indices (SPX, NDX, VIX) → risk-on/risk-off
    - USD/INR, crude oil → imported inflation
    - India VIX, Nifty/Bank Nifty → domestic risk
    - Banking indices (Nifty Bank, PSU Bank) → credit health
    - FII/DII flows → capital flow direction
    - 10Y bond yields (US/India) → rate expectations
    - Credit spreads → banking stress
    - News sentiment → narrative shifts
    
    Outputs macro_risk_score (0-1), regime_adjustment factors, sector_rotation signals.
    """
    
    AGENT_NAME = "engine_global_macro_agent"
    SCHEDULE_SECONDS = 900  # 15 minutes
    REQUIRES_INTELLIGENCE_ENABLED = True
    
    # Indices to track
    GLOBAL_INDICES = {
        "SPX": "^GSPC",
        "NDX": "^NDX",
        "VIX": "^VIX",
        "DXY": "DX-Y.NYB",
        "CRUDE": "CL=F",
        "GOLD": "GC=F",
    }
    
    DOMESTIC_INDICES = {
        "NIFTY": "^NSEI",
        "BANKNIFTY": "^NSEBANK",
        "PSUBANK": "NIFTY_PSU_BANK",
        "INDIA_VIX": "^INDIAVIX",
    }
    
    BOND_YIELDS = {
        "US_10Y": "^TNX",
        "US_2Y": "^IRX",
        # "INDIA_10Y": "IN10Y.BND",  # Not available on Yahoo
    }
    
    def _execute(self) -> dict:
        """Main execution: fetch global data, compute macro scores, update intelligence."""
        if not cfg_bool("global_macro_agent_enabled", True):
            return {"status": "disabled", "reason": "global_macro_agent_enabled=false"}
        
        try:
            # Fetch all market data
            global_data = self._fetch_global_data()
            domestic_data = self._fetch_domestic_data()
            bond_data = self._fetch_bond_data()
            flow_data = self._fetch_flow_data()
            news_sentiment = self._fetch_news_sentiment()
            
            # Compute macro risk score (0-1, higher = more risk-off)
            macro_risk_score = self._compute_macro_risk_score(
                global_data, domestic_data, bond_data, flow_data, news_sentiment
            )
            
            # Compute regime adjustment factors
            regime_adjustments = self._compute_regime_adjustments(
                macro_risk_score, global_data, domestic_data, flow_data
            )
            
            # Compute sector rotation signals
            sector_signals = self._compute_sector_rotation_signals(
                domestic_data, flow_data, macro_risk_score
            )
            
            # Compute banking health score
            banking_health = self._compute_banking_health(domestic_data, bond_data)
            
            # Update intelligence JSON
            self._update_intelligence(
                macro_risk_score, regime_adjustments, sector_signals, banking_health,
                global_data, domestic_data, bond_data, flow_data
            )
            
            return {
                "status": "success",
                "macro_risk_score": round(macro_risk_score, 4),
                "regime_adjustments": {k: round(v, 4) for k, v in regime_adjustments.items()},
                "sector_signals": {k: round(v, 4) for k, v in sector_signals.items()},
                "banking_health": round(banking_health, 4),
                "timestamp": datetime.now().isoformat(),
            }
            
        except Exception as e:
            logger.error(f"Global macro agent failed: {e}")
            return {"status": "error", "error": str(e)}
    
    def _fetch_global_data(self) -> Dict[str, float]:
        """Fetch global indices via yfinance."""
        try:
            import yfinance as yf
            data = {}
            for name, symbol in self.GLOBAL_INDICES.items():
                try:
                    ticker = yf.Ticker(symbol)
                    hist = ticker.history(period="2d", interval="1d")
                    if len(hist) >= 2:
                        prev_close = hist["Close"].iloc[-2]
                        curr_close = hist["Close"].iloc[-1]
                        pct_change = (curr_close - prev_close) / prev_close * 100
                        data[f"{name}_pct"] = round(pct_change, 2)
                        data[f"{name}_level"] = round(curr_close, 2)
                except Exception:
                    pass
            return data
        except Exception as e:
            logger.warning(f"Global data fetch failed: {e}")
            return {}
    
    def _fetch_domestic_data(self) -> Dict[str, float]:
        """Fetch domestic indices from Supabase (market_regime table)."""
        try:
            sb = get_supabase()
            # Get latest market_regime row
            row = sb.table("market_regime").select(
                "nifty_5d_chg_pct, nifty_20d_chg_pct, above_200dma_pct, "
                "advance_decline_ratio, india_vix, nifty_atr_pct"
            ).order("date", desc=True).limit(1).execute().data
            
            if row:
                r = row[0]

                def _num(key: str, default: float) -> float:
                    # dict.get's default only applies when the KEY is absent.
                    # These columns exist but can be NULL, and float(None)
                    # raised "float() argument must be a string or a real
                    # number, not 'NoneType'" on every run that hit one.
                    v = r.get(key)
                    return float(default if v is None else v)

                return {
                    "nifty_5d_chg_pct": _num("nifty_5d_chg_pct", 0),
                    "nifty_20d_chg_pct": _num("nifty_20d_chg_pct", 0),
                    "above_200dma_pct": _num("above_200dma_pct", 50),
                    "advance_decline_ratio": _num("advance_decline_ratio", 1),
                    "india_vix": _num("india_vix", 15),
                    "nifty_atr_pct": _num("nifty_atr_pct", 1.5),
                }
            
            # Fallback: try yfinance
            import yfinance as yf
            data = {}
            for name, symbol in self.DOMESTIC_INDICES.items():
                try:
                    ticker = yf.Ticker(symbol)
                    hist = ticker.history(period="2d", interval="1d")
                    if len(hist) >= 2:
                        prev_close = hist["Close"].iloc[-2]
                        curr_close = hist["Close"].iloc[-1]
                        pct_change = (curr_close - prev_close) / prev_close * 100
                        data[f"{name}_pct"] = round(pct_change, 2)
                        data[f"{name}_level"] = round(curr_close, 2)
                except Exception:
                    pass
            return data
        except Exception as e:
            logger.warning(f"Domestic data fetch failed: {e}")
            return {}
    
    def _fetch_bond_data(self) -> Dict[str, float]:
        """Fetch bond yields."""
        try:
            import yfinance as yf
            data = {}
            for name, symbol in self.BOND_YIELDS.items():
                try:
                    ticker = yf.Ticker(symbol)
                    hist = ticker.history(period="2d", interval="1d")
                    if len(hist) >= 1:
                        data[f"{name}_yield"] = round(hist["Close"].iloc[-1], 2)
                except Exception:
                    pass
            return data
        except Exception as e:
            logger.warning(f"Bond data fetch failed: {e}")
            return {}
    
    def _fetch_flow_data(self) -> Dict[str, float]:
        """Fetch FII/DII flows from Supabase."""
        try:
            sb = get_supabase()
            row = sb.table("fii_dii").select(
                "fii_net, fii_net_5d, fii_net_20d, dii_net, dii_net_5d, dii_net_20d"
            ).order("date", desc=True).limit(1).execute().data
            
            if row:
                r = row[0]
                return {
                    "fii_net": float(r.get("fii_net", 0)),
                    "fii_net_5d": float(r.get("fii_net_5d", 0)),
                    "fii_net_20d": float(r.get("fii_net_20d", 0)),
                    "dii_net": float(r.get("dii_net", 0)),
                    "dii_net_5d": float(r.get("dii_net_5d", 0)),
                    "dii_net_20d": float(r.get("dii_net_20d", 0)),
                }
            return {}
        except Exception as e:
            logger.warning(f"Flow data fetch failed: {e}")
            return {}
    
    def _fetch_news_sentiment(self) -> Dict[str, float]:
        """Fetch news sentiment from market_news table."""
        try:
            sb = get_supabase()
            # Get recent news (last 24h)
            since = (datetime.now() - timedelta(hours=24)).isoformat()
            # Check if sentiment_score column exists, fallback to neutral
            rows = sb.table("market_news").select("sentiment").gte("published_at", since).execute().data
            
            if rows:
                scores = [float(r.get("sentiment", 0)) for r in rows if r.get("sentiment") is not None]
                if scores:
                    return {
                        "avg_sentiment": round(np.mean(scores), 3),
                        "news_count": len(scores),
                        "positive_ratio": round(sum(1 for s in scores if s > 0) / len(scores), 3),
                    }
            return {"avg_sentiment": 0, "news_count": 0, "positive_ratio": 0.5}
        except Exception as e:
            logger.warning(f"News sentiment fetch failed: {e}")
            return {"avg_sentiment": 0, "news_count": 0, "positive_ratio": 0.5}
    
    def _compute_macro_risk_score(
        self, global_data: dict, domestic_data: dict, bond_data: dict, 
        flow_data: dict, news_sentiment: dict
    ) -> float:
        """
        Compute macro risk score (0-1).
        Higher = more risk-off (reduce exposure).
        """
        risk_factors = []
        
        # 1. VIX level (global fear gauge)
        vix = global_data.get("VIX_level", domestic_data.get("india_vix", 15))
        vix_risk = min(1.0, max(0.0, (vix - 12) / 30))  # 12=low, 42=high
        risk_factors.append(("vix", vix_risk, 0.25))
        
        # 2. US 10Y-2Y spread (recession signal)
        us_10y = bond_data.get("US_10Y_yield", 4.0)
        us_2y = bond_data.get("US_2Y_yield", 4.5)
        spread = us_10y - us_2y
        spread_risk = max(0.0, min(1.0, (0.5 - spread) / 1.5))  # inverted = bad
        risk_factors.append(("yield_spread", spread_risk, 0.20))
        
        # 3. FII flows (capital flight = risk-off)
        fii_20d = flow_data.get("fii_net_20d", 0)
        fii_risk = max(0.0, min(1.0, (-fii_20d) / 50000))  # -50k cr = max risk
        risk_factors.append(("fii_flows", fii_risk, 0.20))
        
        # 4. India VIX / domestic volatility
        domestic_vix = domestic_data.get("india_vix", global_data.get("VIX_level", 15))
        dvix_risk = min(1.0, max(0.0, (domestic_vix - 12) / 25))
        risk_factors.append(("domestic_vix", dvix_risk, 0.15))
        
        # 5. News sentiment (negative = risk-off)
        sentiment = news_sentiment.get("avg_sentiment", 0)
        sentiment_risk = max(0.0, min(1.0, (0 - sentiment) / 1.0))  # -1 to 0 = risk
        risk_factors.append(("news_sentiment", sentiment_risk, 0.10))
        
        # 6. Dollar index (strong USD = EM risk-off)
        dxy = global_data.get("DXY_level", 103)
        dxy_risk = min(1.0, max(0.0, (dxy - 100) / 15))
        risk_factors.append(("dxy", dxy_risk, 0.10))
        
        # Weighted average
        total_weight = sum(w for _, _, w in risk_factors)
        weighted_score = sum(score * weight for _, score, weight in risk_factors) / total_weight
        
        return float(np.clip(weighted_score, 0.0, 1.0))
    
    def _compute_regime_adjustments(
        self, macro_risk: float, global_data: dict, domestic_data: dict, flow_data: dict
    ) -> Dict[str, float]:
        """Compute per-regime weight adjustments based on macro conditions."""
        
        # Base adjustments: risk-off reduces TRENDING/RISK_ON, increases RISK_OFF/RECOVERING
        base_risk_off_adj = macro_risk
        
        # FII flow modifier
        fii_20d = flow_data.get("fii_net_20d", 0)
        fii_modifier = np.clip(fii_20d / 50000, -0.5, 0.5)  # positive FII = risk-on
        
        # Yield spread modifier
        us_10y = self._fetch_bond_data().get("US_10Y_yield", 4.0)
        us_2y = self._fetch_bond_data().get("US_2Y_yield", 4.5)
        spread = us_10y - us_2y
        spread_modifier = np.clip((spread - 0.5) * 2, -0.3, 0.3)  # steepening = risk-on
        
        adjustments = {
            "TRENDING": 1.0 - base_risk_off_adj * 0.5 + fii_modifier * 0.3 + spread_modifier * 0.2,
            "RISK_ON": 1.0 - base_risk_off_adj * 0.6 + fii_modifier * 0.4 + spread_modifier * 0.2,
            "NEUTRAL": 1.0,
            "RECOVERING": 1.0 + base_risk_off_adj * 0.3 - fii_modifier * 0.2,
            "RISK_OFF": 1.0 + base_risk_off_adj * 0.8 - fii_modifier * 0.3,
        }
        
        # Clamp to reasonable bounds
        for k in adjustments:
            adjustments[k] = float(np.clip(adjustments[k], 0.2, 2.0))
        
        return adjustments
    
    def _compute_sector_rotation_signals(
        self, domestic_data: dict, flow_data: dict, macro_risk: float
    ) -> Dict[str, float]:
        """Compute sector rotation signals (-1 to 1, positive = overweight)."""
        
        fii_20d = flow_data.get("fii_net_20d", 0)
        fii_momentum = np.clip(fii_20d / 30000, -1, 1)  # FII buying = positive
        
        # Macro risk shifts: risk-off → defensives, risk-on → cyclicals
        risk_off = macro_risk
        risk_on = 1 - macro_risk
        
        signals = {
            "BANKING": fii_momentum * 0.6 - risk_off * 0.4,  # FII love banks, but risk-off hurts
            "IT": -fii_momentum * 0.3 + risk_on * 0.4,      # Domestic flow + risk-on
            "PHARMA": -risk_off * 0.5,                       # Defensive
            "FMCG": -risk_off * 0.6,                         # Defensive
            "AUTO": fii_momentum * 0.5 + risk_on * 0.5,      # Cyclical
            "METALS": risk_on * 0.7 - risk_off * 0.3,        # Pure cyclical
            "REALTY": fii_momentum * 0.5 + risk_on * 0.5,    # Rate sensitive
            "ENERGY": 0.0,                                    # Neutral (crude driven)
        }
        
        # Clamp to [-1, 1]
        for k in signals:
            signals[k] = float(np.clip(signals[k], -1.0, 1.0))
        
        return signals
    
    def _compute_banking_health(self, domestic_data: dict, bond_data: dict) -> float:
        """Compute banking sector health score (0-1, higher = healthier)."""
        
        factors = []
        
        # 1. Credit spread (US 10Y-2Y as proxy)
        us_10y = bond_data.get("US_10Y_yield", 4.0)
        us_2y = bond_data.get("US_2Y_yield", 4.5)
        spread = us_10y - us_2y
        spread_health = np.clip(spread / 1.5, 0, 1)  # 1.5% steep = healthy
        factors.append(spread_health * 0.3)
        
        # 2. India 10Y yield (lower = easier credit)
        india_10y = bond_data.get("INDIA_10Y_yield", 7.0)
        india_yield_health = np.clip((8.0 - india_10y) / 3.0, 0, 1)  # 8%→0, 5%→1
        factors.append(india_yield_health * 0.2)
        
        # 3. Advance-decline ratio (market breadth)
        ad_ratio = domestic_data.get("advance_decline_ratio", 1.0)
        breadth_health = np.clip((ad_ratio - 0.5) / 1.5, 0, 1)
        factors.append(breadth_health * 0.2)
        
        # 4. Above 200DMA % (trend health)
        above_200 = domestic_data.get("above_200dma_pct", 50)
        trend_health = np.clip(above_200 / 80, 0, 1)
        factors.append(trend_health * 0.3)
        
        return float(np.clip(sum(factors), 0.0, 1.0))
    
    def _update_intelligence(
        self, macro_risk: float, regime_adj: dict, sector_sig: dict,
        banking_health: float, global_data: dict, domestic_data: dict,
        bond_data: dict, flow_data: dict
    ) -> bool:
        """Update ENGINE_INTELLIGENCE_v2 with macro signals."""
        intel = self._load_intelligence()
        
        if "meta" not in intel:
            intel["meta"] = {}
        
        intel["meta"]["global_macro"] = {
            "macro_risk_score": round(macro_risk, 4),
            "regime_adjustments": {k: round(v, 4) for k, v in regime_adj.items()},
            "sector_rotation_signals": {k: round(v, 4) for k, v in sector_sig.items()},
            "banking_health": round(banking_health, 4),
            "last_updated": datetime.now().isoformat(),
            "key_indicators": {
                "vix": global_data.get("VIX_level", domestic_data.get("india_vix")),
                "us_10y_yield": bond_data.get("US_10Y_yield"),
                "fii_20d": flow_data.get("fii_net_20d"),
                "dii_20d": flow_data.get("dii_net_20d"),
                "news_sentiment": self._fetch_news_sentiment().get("avg_sentiment"),
            }
        }
        
        # Apply regime adjustments to engine weights
        if "engines" in intel:
            for engine_name, engine_data in intel["engines"].items():
                if "regime_weights" in engine_data:
                    for regime, weight in engine_data["regime_weights"].items():
                        adj = regime_adj.get(regime, 1.0)
                        engine_data["regime_weights"][regime] = round(weight * adj, 4)
        
        intel["meta"]["global_macro_last_updated"] = datetime.now().isoformat()
        
        return self._save_intelligence(intel)


# ════════════════════════════════════════════════════════════════════════════════
# ENTRY POINT
# ════════════════════════════════════════════════════════════════════════════════

def main():
    import argparse
    parser = argparse.ArgumentParser(description="Global Macro & Banking Monitor Agent")
    parser.add_argument("--once", action="store_true", help="Run once and exit")
    args = parser.parse_args()
    
    agent = EngineGlobalMacroAgent()
    
    if args.once:
        result = agent.run_once()
        print(f"Result: {result}")
    else:
        agent.run_continuous()


if __name__ == "__main__":
    main()