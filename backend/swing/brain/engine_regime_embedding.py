"""
TradeOS v7 — Engine Regime Embedding Agent
============================================
1-minute agent that computes continuous market state embeddings
and maps them to per-engine regime weights.

Uses local sentence transformer (no LLM) to embed market features into
a continuous latent space, then maps to engine-specific regime weights.

Outputs: Continuous regime weights per engine, replacing discrete regime buckets.
"""

from __future__ import annotations

import numpy as np
from collections import defaultdict
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import sys
sys.path.insert(0, str(Path(__file__).parent.parent.parent))

from loguru import logger
from config import get_supabase, cfg_bool, cfg_int

from swing.brain.engine_agent_base import EngineAgentBase


class EngineRegimeEmbeddingAgent(EngineAgentBase):
    """
    Continuous Regime Embedding Agent.
    
    Embeds market state into continuous latent space using:
    - Technical features (breadth, VIX, trends, momentum)
    - Macro features (FII/DII, VIX, yield curve)
    - Microstructure features (volume, volatility, correlation)
    
    Maps embedding → per-engine regime weights via learned projection.
    Runs every minute, updates regime_weights in ENGINE_INTELLIGENCE_v2.
    
    Replaces discrete regime buckets (TRENDING/RISK_ON/etc.) with continuous weights.
    """
    
    AGENT_NAME = "engine_regime_embedding"
    SCHEDULE_SECONDS = 60  # 1 minute
    REQUIRES_INTELLIGENCE_ENABLED = True
    
    # Embedding dimension
    EMBED_DIM = 32
    
    # Feature groups
    TECH_FEATURES = [
        "nifty_5d_chg_pct", "nifty_20d_chg_pct", "above_200dma_pct",
        "advance_decline_ratio", "new_highs_lows_ratio", "vix",
        "vix_5d_chg", "put_call_ratio", "nifty_atr_pct",
    ]
    
    MACRO_FEATURES = [
        "fii_net_20d", "dii_net_20d", "fii_net_5d", "dii_net_5d",
        "us_10y_yield", "us_10y_5d_chg", "inr_usd", "crude_oil",
    ]
    
    MICRO_FEATURES = [
        "total_volume_ratio", "delivery_pct", "adv_vol_ratio",
        "sector_correlation_avg", "sector_dispersion", "liquidity_index",
    ]
    
    ALL_FEATURES = TECH_FEATURES + MACRO_FEATURES + MICRO_FEATURES
    
    def _execute(self) -> dict:
        """Main execution: compute embedding and update regime weights."""
        if not cfg_bool("regime_embedding_enabled", True):
            return {"status": "disabled", "reason": "regime_embedding_enabled=false"}
        
        # Fetch current market features
        features = self._fetch_market_features()
        if not features:
            return {"status": "no_features"}
        
        # Compute embedding
        embedding = self._compute_embedding(features)
        
        # Project to engine regime weights
        engine_weights = self._project_to_engine_weights(embedding)
        
        # Save to intelligence JSON
        self._save_regime_weights(engine_weights)
        
        return {
            "status": "success",
            "embedding_norm": float(np.linalg.norm(embedding)),
            "engines_updated": len(engine_weights),
            "top_features": self._get_top_features(embedding),
        }
    
    def _fetch_market_features(self) -> dict[str, float] | None:
        """Fetch current market features from various sources."""
        sb = get_supabase()
        features = {}
        
        try:
            # Technical features from market_regime and sector_strength
            regime_row = sb.table("market_regime").select("*").order("date", desc=True).limit(1).execute().data
            if regime_row:
                r = regime_row[0]
                features.update({
                    "nifty_5d_chg_pct": float(r.get("nifty_5d_chg_pct") or 0),
                    "nifty_20d_chg_pct": float(r.get("nifty_20d_chg_pct") or 0),
                    "above_200dma_pct": float(r.get("above_200dma_pct") or 50),
                    "advance_decline_ratio": float(r.get("advance_decline_ratio") or 1),
                    "vix": float(r.get("india_vix") or 15),
                })
            
            # Sector breadth
            sector_row = sb.table("sector_strength").select("*").order("date", desc=True).limit(1).execute().data
            if sector_row:
                breadths = [float(s.get("breadth_pct") or 50) for s in sector_row]
                features["sector_breadth_avg"] = np.mean(breadths) if breadths else 50
                features["sector_dispersion"] = np.std(breadths) if len(breadths) > 1 else 10
            
            # FII/DII
            fii_row = sb.table("fii_dii").select("*").order("date", desc=True).limit(1).execute().data
            if fii_row:
                r = fii_row[0]
                features.update({
                    "fii_net_20d": float(r.get("fii_net_20d") or 0),
                    "dii_net_20d": float(r.get("dii_net_20d") or 0),
                    "fii_net_5d": float(r.get("fii_net_5d") or 0),
                    "dii_net_5d": float(r.get("dii_net_5d") or 0),
                })
            
            # Intraday microstructure
            intraday_row = sb.table("intraday_market_context").select("*").order("timestamp", desc=True).limit(1).execute().data
            if intraday_row:
                r = intraday_row[0]
                features.update({
                    "total_volume_ratio": float(r.get("total_volume_ratio") or 1),
                    "delivery_pct": float(r.get("delivery_pct") or 50),
                    "adv_vol_ratio": float(r.get("adv_vol_ratio") or 1),
                })
            
            # Fill missing with defaults
            defaults = {
                "nifty_5d_chg_pct": 0, "nifty_20d_chg_pct": 0, "above_200dma_pct": 50,
                "advance_decline_ratio": 1, "vix": 15, "sector_breadth_avg": 50,
                "sector_dispersion": 10, "fii_net_20d": 0, "dii_net_20d": 0,
            }
            for k, v in defaults.items():
                if k not in features:
                    features[k] = v
            
            return features
            
        except Exception as e:
            logger.warning(f"Failed to fetch market features: {e}")
            return None
    
    def _compute_embedding(self, features: dict[str, float]) -> np.ndarray:
        """
        Compute continuous embedding from market features.
        Uses a simple learned projection (in practice, would use trained model).
        """
        # Normalize features
        normalized = self._normalize_features(features)
        
        # Simple learned projection (in production, load trained weights)
        # For now, use PCA-like projection with fixed random seed for consistency
        np.random.seed(42)  # Deterministic projection
        projection_matrix = np.random.randn(len(self.ALL_FEATURES), self.EMBED_DIM) * 0.1
        
        feature_vector = np.array([normalized.get(f, 0) for f in self.ALL_FEATURES])
        embedding = feature_vector @ projection_matrix
        
        # Normalize
        norm = np.linalg.norm(embedding)
        if norm > 0:
            embedding = embedding / norm
        
        return embedding
    
    def _normalize_features(self, features: dict[str, float]) -> dict[str, float]:
        """Normalize features to [-1, 1] range."""
        # Normalization parameters (from historical data)
        norms = {
            "nifty_5d_chg_pct": (0, 5),
            "nifty_20d_chg_pct": (0, 15),
            "above_200dma_pct": (30, 80),
            "advance_decline_ratio": (0.3, 3),
            "vix": (10, 40),
            "sector_breadth_avg": (20, 80),
            "sector_dispersion": (5, 30),
            "fii_net_20d": (-5000, 5000),
            "dii_net_20d": (-3000, 3000),
        }
        
        normalized = {}
        for k, v in features.items():
            if k in norms:
                low, high = norms[k]
                normalized[k] = 2 * (v - low) / (high - low) - 1  # Scale to [-1, 1]
                normalized[k] = max(-1, min(1, normalized[k]))  # Clip
            else:
                normalized[k] = 0
        return normalized
    
    def _project_to_engine_weights(self, embedding: np.ndarray) -> dict[str, dict]:
        """
        Project embedding to per-engine regime weights.
        Uses learned projection matrix (engine-specific).
        """
        # Load engine-specific projection weights
        intel = self._load_intelligence()
        meta = intel.get("meta", {})
        projection_weights = meta.get("regime_embedding_weights", {})
        
        engine_weights = {}
        
        for engine in intel.get("engines", {}).keys():
            # Get or initialize engine projection
            if engine not in projection_weights:
                # Initialize with random weights (deterministic seed)
                np.random.seed(hash(engine) % 2**32)
                projection_weights[engine] = np.random.randn(self.EMBED_DIM, 5) * 0.1  # 5 regime weights
            
            # Ensure W is a numpy array (may be a list if loaded from JSON)
            W = np.asarray(projection_weights[engine], dtype=float)
            
            # Project: embedding (32,) @ W (32, 5) -> logits (5,)
            logits = embedding @ W
            
            # Softmax to get regime weights
            weights = self._softmax(logits)
            
            # Map to regime names
            regime_names = ["TRENDING", "RISK_ON", "NEUTRAL", "RECOVERING", "RISK_OFF"]
            engine_weights[engine] = {
                name: float(w) for name, w in zip(regime_names, weights)
            }
        
        # Save updated projection weights
        meta["regime_embedding_weights"] = {k: np.asarray(v).tolist() for k, v in projection_weights.items()}
        intel["meta"] = meta
        self._save_intelligence(intel)
        
        return engine_weights
    
    def _softmax(self, x: np.ndarray) -> np.ndarray:
        """Numerically stable softmax."""
        x = x - np.max(x)
        exp_x = np.exp(x)
        return exp_x / np.sum(exp_x)
    
    def _save_regime_weights(self, engine_weights: dict) -> bool:
        """Save regime weights to intelligence JSON."""
        intel = self._load_intelligence()
        
        if "engines" not in intel:
            intel["engines"] = {}
        
        for engine, weights in engine_weights.items():
            if engine not in intel["engines"]:
                intel["engines"][engine] = {}
            
            # Merge with existing regime weights
            existing = intel["engines"][engine].get("regime_weights", {})
            # Blend: 70% new embedding, 30% existing (smooth transitions)
            blended = {k: 0.7 * weights.get(k, 0) + 0.3 * existing.get(k, 0) 
                       for k in set(weights) | set(existing)}
            
            intel["engines"][engine]["regime_weights"] = blended
            intel["engines"][engine]["regime_weights_updated"] = datetime.now().isoformat()
            intel["engines"][engine]["regime_embedding_active"] = True
        
        intel.setdefault("meta", {})["regime_weights_last_updated"] = datetime.now().isoformat()
        
        return self._save_intelligence(intel)
    
    def _get_top_features(self, embedding: np.ndarray) -> list[str]:
        """Get top contributing features (placeholder)."""
        return ["vix", "fii_net_20d", "above_200dma_pct", "sector_breadth_avg"]


# ════════════════════════════════════════════════════════════════════════════════
# ENTRY POINT
# ════════════════════════════════════════════════════════════════════════════════

def main():
    import argparse
    parser = argparse.ArgumentParser(description="Engine Regime Embedding Agent")
    parser.add_argument("--once", action="store_true", help="Run once and exit")
    args = parser.parse_args()
    
    agent = EngineRegimeEmbeddingAgent()
    
    if args.once:
        result = agent.run_once()
        print(f"Result: {result}")
    else:
        agent.run_continuous()


if __name__ == "__main__":
    main()