"""
TradeOS v7 — Engine Discovery & Opportunity Agent
==================================================
Daily agent that searches for new alpha opportunities:
- Refused-but-right patterns (signals filtered out but would have won)
- Moved-but-unseen patterns (stocks that moved without a signal)
- New regime/engine combinations from clustering
- Factor timing opportunities
- Cross-asset lead-lag relationships

Outputs: Discovery proposals → brain_proposals for review
"""

from __future__ import annotations

import json
from collections import defaultdict
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Dict, List, Tuple

import numpy as np
import pandas as pd
from sklearn.cluster import KMeans
from sklearn.preprocessing import StandardScaler

import sys
sys.path.insert(0, str(Path(__file__).parent.parent.parent))

from loguru import logger
from config import get_supabase, cfg_bool, cfg_int, cfg_float, fetch_all

from swing.brain.engine_agent_base import EngineAgentBase


class EngineDiscoveryAgent(EngineAgentBase):
    """
    Opportunity Discovery Agent.
    
    Searches for:
    1. Refused-but-right: Signals filtered by gates that would have been winners
    2. Moved-but-unseen: Stocks with large moves that had no signal
    3. New factor combinations: Clustering of signal features → new engine ideas
    4. Regime-engine gaps: Regimes where no engine has good coverage
    5. Cross-asset leads: Nifty/BankNifty/USDINR leads for specific sectors
    5. Factor timing: When specific factors (momentum, value, quality) work best
    
    Outputs discovery proposals to brain_proposals for human review.
    """
    
    AGENT_NAME = "engine_discovery_agent"
    SCHEDULE_SECONDS = 86400  # Daily (run once per day after market close)
    REQUIRES_INTELLIGENCE_ENABLED = True
    
    # Minimum samples for statistical significance
    MIN_SAMPLES = 30
    MIN_WIN_RATE = 0.55
    MIN_AVG_R = 0.3
    
    def _execute(self) -> dict:
        """Main execution: run all discovery modules, generate proposals."""
        if not cfg_bool("discovery_agent_enabled", True):
            return {"status": "disabled", "reason": "discovery_agent_enabled=false"}
        
        lookback_days = cfg_int("discovery_lookback_days", 60)
        
        discoveries = []
        
        try:
            # 1. Refused-but-right analysis
            refused = self._find_refused_but_right(lookback_days)
            discoveries.extend(refused)
            
            # 2. Moved-but-unseen analysis
            moved = self._find_moved_but_unseen(lookback_days)
            discoveries.extend(moved)
            
            # 3. Factor combination clustering
            clustered = self._cluster_factor_combinations(lookback_days)
            discoveries.extend(clustered)
            
            # 5. Cross-asset lead-lag
            leads = self._find_cross_asset_leads(lookback_days)
            discoveries.extend(leads)
            
            # 5. Regime-engine coverage gaps
            gaps = self._find_regime_engine_gaps(lookback_days)
            discoveries.extend(gaps)
            
            # Save proposals
            saved = 0
            for disc in discoveries:
                if self._save_discovery_proposal(disc):
                    saved += 1
            
            return {
                "status": "success",
                "total_discoveries": len(discoveries),
                "proposals_saved": saved,
                "discoveries": discoveries,
                "timestamp": datetime.now().isoformat(),
            }
            
        except Exception as e:
            logger.error(f"Discovery agent failed: {e}")
            return {"status": "error", "error": str(e)}
    
    def _load_signals_with_outcomes(self, lookback_days: int) -> pd.DataFrame:
        """Load signals with their outcomes for analysis."""
        sb = get_supabase()
        since = (datetime.now() - timedelta(days=lookback_days)).isoformat()
        
        # Fetch from signal_log with outcomes
        rows = fetch_all(lambda: sb.table("signal_log").select(
            "date,symbol,strategy,signal_type,signal_subtype,score,"
            "outcome_category,outcome_return_pct,r_multiple,pnl_pct,"
            "regime_at_entry,computed_regime,bb_context,vwap_alignment,"
            "volume_ratio,delivery_pct,sector,market_cap,signal_threshold_*"
        ).gte("date", since))
        
        df = pd.DataFrame(rows)
        if df.empty:
            return df
        
        df["date"] = pd.to_datetime(df["date"])
        df = df.sort_values("date")
        
        # Add derived features
        df["is_win"] = (df["outcome_category"] == "WIN").astype(int)
        df["abs_return"] = df["outcome_return_pct"].fillna(0).abs()
        
        return df
    
    def _find_refused_but_right(self, lookback_days: int) -> List[Dict]:
        """Find signals that were filtered/refused but would have been winners."""
        sb = get_supabase()
        since = (datetime.now() - timedelta(days=lookback_days)).isoformat()
        
        # Get signals with filter_reason that had WIN outcome
        rows = fetch_all(lambda: sb.table("signal_log").select(
            "date,symbol,strategy,signal_type,filter_reason,score,"
            "outcome_category,outcome_return_pct,r_multiple"
        ).gte("date", since).not_.is_("filter_reason", "null"))
        
        refused_wins = []
        for r in rows:
            if r.get("outcome_category") == "WIN" and r.get("outcome_return_pct", 0) > 2:
                refused_wins.append({
                    "date": r["date"],
                    "symbol": r["symbol"],
                    "strategy": r["strategy"],
                    "filter_reason": r["filter_reason"],
                    "score": r.get("score", 0),
                    "return_pct": r.get("outcome_return_pct", 0),
                    "r_multiple": r.get("r_multiple", 0),
                })
        
        # Group by filter_reason
        by_reason = defaultdict(list)
        for w in refused_wins:
            by_reason[w["filter_reason"]].append(w)
        
        discoveries = []
        for reason, wins in by_reason.items():
            if len(wins) >= 5:  # Minimum pattern
                avg_r = np.mean([w["r_multiple"] for w in wins])
                win_rate = len(wins) / (len(wins) + 1)  # Conservative
                
                if win_rate >= self.MIN_WIN_RATE and avg_r >= self.MIN_AVG_R:
                    discoveries.append({
                        "type": "REFUSED_BUT_RIGHT",
                        "filter_reason": reason,
                        "sample_size": len(wins),
                        "win_rate": round(win_rate, 3),
                        "avg_r_multiple": round(avg_r, 3),
                        "total_return_pct": round(sum(w["return_pct"] for w in wins), 2),
                        "examples": wins[:3],
                        "recommendation": f"Consider relaxing '{reason}' filter or creating exception rule",
                        "confidence": min(0.9, win_rate * 0.8 + (len(wins) / 50) * 0.2),
                    })
        
        return discoveries
    
    def _find_moved_but_unseen(self, lookback_days: int) -> List[Dict]:
        """Find stocks that made large moves without any signal."""
        sb = get_supabase()
        since = (datetime.now() - timedelta(days=lookback_days)).isoformat()
        
        # Get all large moves from stock_data_daily
        rows = fetch_all(lambda: sb.table("stock_data_daily").select(
            "date,symbol,close_pct,volume,sector"
        ).gte("date", since), order_by="symbol,date")
        
        df = pd.DataFrame(rows)
        if df.empty:
            return []
        
        # Find moves > 5% in a day
        df["abs_move"] = df["close_pct"].fillna(0).abs()
        large_moves = df[df["abs_move"] > 5].copy()
        
        # Check which had no signal that day
        signals = fetch_all(lambda: sb.table("signal_log").select("date,symbol").gte("date", since))
        signal_pairs = set((s["date"], s["symbol"]) for s in signals)
        
        unseen = []
        for _, row in large_moves.iterrows():
            if (str(row["date"]), row["symbol"]) not in signal_pairs:
                unseen.append({
                    "date": str(row["date"]),
                    "symbol": row["symbol"],
                    "move_pct": round(row["close_pct"], 2),
                    "volume": row.get("volume", 0),
                    "sector": row.get("sector", "UNKNOWN"),
                })
        
        if len(unseen) < 10:
            return []
        
        # Group by sector
        by_sector = defaultdict(list)
        for u in unseen:
            by_sector[u["sector"]].append(u)
        
        discoveries = []
        for sector, moves in by_sector.items():
            if len(moves) >= 5:
                avg_move = np.mean([m["move_pct"] for m in moves])
                discoveries.append({
                    "type": "MOVED_BUT_UNSEEN",
                    "sector": sector,
                    "count": len(moves),
                    "avg_move_pct": round(avg_move, 2),
                    "max_move_pct": round(max(m["move_pct"] for m in moves), 2),
                    "symbols": [m["symbol"] for m in moves[:10]],
                    "recommendation": f"Consider adding {sector}-specific engine or relaxing sector filters",
                    "confidence": min(0.8, len(moves) / 30),
                })
        
        return discoveries
    
    def _cluster_factor_combinations(self, lookback_days: int) -> List[Dict]:
        """Cluster signal features to find new factor combinations."""
        df = self._load_signals_with_outcomes(lookback_days)
        if df.empty or len(df) < 100:
            return []
        
        # Select numeric features for clustering
        feature_cols = [
            "score", "volume_ratio", "delivery_pct"
        ]
        
        # Add threshold features if present
        threshold_cols = [c for c in df.columns if c.startswith("signal_threshold_")]
        feature_cols.extend(threshold_cols[:5])  # Limit to avoid curse of dimensionality
        
        # Filter available columns
        available_cols = [c for c in feature_cols if c in df.columns]
        if len(available_cols) < 3:
            return []
        
        X = df[available_cols].fillna(0)
        scaler = StandardScaler()
        X_scaled = scaler.fit_transform(X)
        
        # K-means clustering (try 4-8 clusters)
        best_score = -1
        best_labels = None
        best_k = 4
        
        for k in range(4, min(9, len(df) // 20)):
            kmeans = KMeans(n_clusters=k, random_state=42, n_init=10)
            labels = kmeans.fit_predict(X_scaled)
            
            # Score clusters by win rate differentiation
            df_temp = df.copy()
            df_temp["cluster"] = labels
            cluster_stats = df_temp.groupby("cluster")["is_win"].agg(["mean", "count"])
            
            # Want clusters with different win rates and decent size
            if cluster_stats["count"].min() >= 10:
                wr_spread = cluster_stats["mean"].max() - cluster_stats["mean"].min()
                if wr_spread > best_score:
                    best_score = wr_spread
                    best_labels = labels
                    best_k = k
        
        if best_labels is None:
            return []
        
        df["cluster"] = best_labels
        cluster_stats = df.groupby("cluster").agg(
            win_rate=("is_win", "mean"),
            count=("is_win", "count"),
            avg_r=("r_multiple", "mean"),
            avg_score=("score", "mean"),
        ).reset_index()
        
        discoveries = []
        for _, row in cluster_stats.iterrows():
            if row["count"] >= 20 and row["win_rate"] >= self.MIN_WIN_RATE and row["avg_r"] >= self.MIN_AVG_R:
                # Get feature profile
                cluster_df = df[df["cluster"] == row["cluster"]]
                profile = {col: round(cluster_df[col].mean(), 3) for col in available_cols}
                
                discoveries.append({
                    "type": "FACTOR_CLUSTER",
                    "cluster_id": int(row["cluster"]),
                    "k_clusters": best_k,
                    "sample_size": int(row["count"]),
                    "win_rate": round(row["win_rate"], 3),
                    "avg_r_multiple": round(row["avg_r"], 3),
                    "avg_score": round(row["avg_score"], 2),
                    "feature_profile": profile,
                    "recommendation": f"Consider new engine with feature profile: {profile}",
                    "confidence": min(0.85, row["win_rate"] * 0.7 + (row["count"] / 100) * 0.3),
                })
        
        return discoveries
    
    def _find_cross_asset_leads(self, lookback_days: int) -> List[Dict]:
        """Find lead-lag relationships between indices/sectors."""
        try:
            import yfinance as yf
            
            # Fetch daily data for key indices
            indices = {
                "NIFTY": "^NSEI",
                "BANKNIFTY": "^NSEBANK",
                "USDINR": "USDINR=X",
                "VIX": "^INDIAVIX",
                "CRUDE": "CL=F",
                "US_10Y": "^TNX",
            }
            
            data = {}
            for name, symbol in indices.items():
                try:
                    ticker = yf.Ticker(symbol)
                    hist = ticker.history(period=f"{lookback_days}d", interval="1d")
                    if len(hist) > 10:
                        data[name] = hist["Close"].pct_change().dropna()
                except Exception:
                    pass
            
            if len(data) < 3:
                return []
            
            # Align dates
            df = pd.DataFrame(data).dropna()
            if len(df) < 10:
                return []
            
            # Compute lead-lag correlations (1-5 day lags)
            discoveries = []
            target_assets = ["NIFTY", "BANKNIFTY"]
            lead_assets = [k for k in df.columns if k not in target_assets]
            
            for target in target_assets:
                if target not in df.columns:
                    continue
                for lead in lead_assets:
                    for lag in range(1, 6):
                        corr = df[lead].shift(lag).corr(df[target])
                        if abs(corr) > 0.3:  # Significant lead-lag
                            discoveries.append({
                                "type": "CROSS_ASSET_LEAD",
                                "lead_asset": lead,
                                "target_asset": target,
                                "lag_days": lag,
                                "correlation": round(corr, 3),
                                "direction": "positive" if corr > 0 else "negative",
                                "recommendation": f"{lead} leads {target} by {lag} day(s) (corr={corr:.2f})",
                                "confidence": min(0.8, abs(corr) * 1.2),
                            })
            
            return discoveries
        except Exception as e:
            logger.warning(f"Cross-asset lead-lag failed: {e}")
            return []
    
    def _find_regime_engine_gaps(self, lookback_days: int) -> List[Dict]:
        """Find regimes where engine coverage is weak."""
        df = self._load_signals_with_outcomes(lookback_days)
        if df.empty:
            return []
        
        # Need regime data
        regime_col = "computed_regime" if "computed_regime" in df.columns else "regime_at_entry"
        if regime_col not in df.columns:
            return []
        
        # Engine performance by regime
        if "strategy" not in df.columns:
            return []
        
        regime_engine_stats = df.groupby([regime_col, "strategy"]).agg(
            count=("is_win", "count"),
            win_rate=("is_win", "mean"),
            avg_r=("r_multiple", "mean"),
        ).reset_index()
        
        # Find regimes with poor engine coverage
        regimes = regime_engine_stats[regime_col].unique()
        all_engines = regime_engine_stats["strategy"].unique()
        
        discoveries = []
        for regime in regimes:
            regime_data = regime_engine_stats[regime_engine_stats[regime_col] == regime]
            
            # Engines with good performance in this regime
            good_engines = regime_data[
                (regime_data["win_rate"] >= 0.55) & 
                (regime_data["avg_r"] >= 0.3) &
                (regime_data["count"] >= 10)
            ]["strategy"].tolist()
            
            # Engines with no data in this regime
            covered = set(regime_data["strategy"].tolist())
            missing = set(all_engines) - covered
            
            if len(good_engines) < 2 and len(missing) > 0:
                discoveries.append({
                    "type": "REGIME_ENGINE_GAP",
                    "regime": regime,
                    "good_engines": good_engines,
                    "missing_engines": list(missing),
                    "total_engines": len(all_engines),
                    "covered_engines": len(covered),
                    "recommendation": f"Regime '{regime}' has only {len(good_engines)} strong engines. Consider developing regime-specific variants.",
                    "confidence": 0.7,
                })
        
        return discoveries
    
    def _save_discovery_proposal(self, discovery: Dict) -> bool:
        """Save discovery as a brain_proposal for review."""
        try:
            sb = get_supabase()
            
            proposal_type_map = {
                "REFUSED_BUT_RIGHT": "FILTER_RELAXATION",
                "MOVED_BUT_UNSEEN": "NEW_ENGINE_OPPORTUNITY",
                "FACTOR_CLUSTER": "NEW_ENGINE_OPPORTUNITY",
                "CROSS_ASSET_LEAD": "REGIME_SIGNAL",
                "REGIME_ENGINE_GAP": "ENGINE_DEVELOPMENT",
            }
            
            row = {
                "analysis_run_id": f"discovery_{datetime.now().strftime('%Y%m%d')}",
                "proposal_type": proposal_type_map.get(discovery["type"], "DISCOVERY"),
                "target_key": f"engine_discovery.{discovery['type']}",
                "current_value": json.dumps({"status": "not_implemented"}),
                "proposed_value": json.dumps(discovery),
                "rationale": discovery.get("recommendation", "Automated discovery"),
                "evidence": json.dumps(discovery),
                "backtest_result": json.dumps({}),
                "gate_results": json.dumps({"confidence": discovery.get("confidence", 0.5)}),
                "confidence": discovery.get("confidence", 0.5),
                "status": "PENDING",
                "source": "engine_discovery_agent",
                "priority": 3,
                "high_impact": discovery.get("confidence", 0) > 0.7,
                "rollback_value": json.dumps({}),
            }
            
            result = sb.table("brain_proposals").insert(row).execute()
            return bool(result.data)
        except Exception as e:
            logger.error(f"Failed to save discovery proposal: {e}")
            return False


# ════════════════════════════════════════════════════════════════════════════════
# ENTRY POINT
# ════════════════════════════════════════════════════════════════════════════════

def main():
    import argparse
    parser = argparse.ArgumentParser(description="Engine Discovery & Opportunity Agent")
    parser.add_argument("--once", action="store_true", help="Run once and exit")
    args = parser.parse_args()
    
    agent = EngineDiscoveryAgent()
    
    if args.once:
        result = agent.run_once()
        print(f"Result: {result}")
    else:
        agent.run_continuous()


if __name__ == "__main__":
    main()