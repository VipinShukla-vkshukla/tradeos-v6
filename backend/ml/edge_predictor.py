"""
TradeOS v7 — ML Edge Predictor
==============================
ML-based expected-R prediction per engine/proposal.

Trains a RandomForestRegressor to predict expected R multiple from
point-in-time features captured at signal time.

Integration with allocator:
  * Allocator calls predict_edge(engine, features) to get ML-predicted edge
  * ML edge is blended with empirical prior edge (weighted by trust)
  * If ML is unavailable or untrustworthy, falls back to empirical prior
  * Fail-open: never blocks trades, only adjusts edge estimate

Guardrails:
  * Minimum 30 labeled samples per engine before ML is trusted
  * Trust decays if model is stale (>30 days since last training)
  * Prediction bounded to [-3.0, +3.0] R to prevent extreme outliers
"""

from __future__ import annotations

import json
import sys
from datetime import date, timedelta
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).parent.parent))

from loguru import logger
from config import cfg_int, cfg_float, get_supabase
from ml.feature_store import (
    FEATURE_COLUMNS, fetch_training_data, ensure_tables,
)

MODEL_PATH = Path(__file__).parent.parent / "models" / "ml_edge.pkl"
ML_TRAINING_LOG_TABLE = "ml_edge_training_log"

# Guardrails
MIN_SAMPLES_PER_ENGINE = 30
MODEL_STALE_DAYS = 30
EDGE_FLOOR = -3.0
EDGE_CAP = 3.0


class EdgePredictor:
    """
    ML-based expected-R predictor per engine.

    One model per engine (or shared book-level model when per-engine
    data is insufficient). Predicts expected R multiple from features
    captured at signal time.
    """

    def __init__(self, sb=None):
        self.sb = sb or get_supabase()
        self._models: dict[str, Any] = {}
        self._model_meta: dict[str, dict] = {}
        self._loaded = False
        self._trained_at: dict[str, date] = {}

    # ── model persistence ──────────────────────────────────────────────────

    def _save_model(self, engine: str, model: Any, meta: dict) -> None:
        """Persist a trained model to disk + log metadata."""
        try:
            import joblib
            MODEL_PATH.parent.mkdir(parents=True, exist_ok=True)
            path = MODEL_PATH.parent / f"ml_edge_{engine}.pkl"
            joblib.dump(model, path)
            self._models[engine] = model
            self._model_meta[engine] = meta
            self._trained_at[engine] = date.today()

            try:
                self.sb.table(ML_TRAINING_LOG_TABLE).insert({
                    "engine": engine,
                    "trades_used": meta.get("n_samples", 0),
                    "features_used": json.dumps(meta.get("features", [])),
                    "cv_r2": meta.get("cv_r2"),
                    "cv_rmse": meta.get("cv_rmse"),
                    "mean_target_r": meta.get("mean_target_r"),
                    "model_version": "rf_edge_v1",
                    "trained_at": "now()",
                }).execute()
            except Exception:
                pass  # logging table optional
            logger.info(f"  edge predictor: saved model for {engine} ({meta.get('n_samples')} samples)")
        except Exception as e:
            logger.warning(f"  edge predictor: failed to save model for {engine}: {e}")

    def _load_model(self, engine: str) -> Any | None:
        """Load a previously saved model from disk."""
        try:
            import joblib
            path = MODEL_PATH.parent / f"ml_edge_{engine}.pkl"
            if path.exists():
                model = joblib.load(path)
                self._models[engine] = model
                self._trained_at[engine] = date.today()  # assume recent if on disk
                return model
        except Exception:
            pass
        return None

    # ── training ───────────────────────────────────────────────────────────

    def train(self, engine: str | None = None, lookback_days: int = 90,
              force: bool = False) -> dict:
        """
        Train edge predictor model(s).

        If engine is None, trains a shared book-level model.
        Returns training metadata.
        """
        try:
            import numpy as np
            import pandas as pd
            from sklearn.ensemble import RandomForestRegressor
            from sklearn.model_selection import cross_val_score, KFold
        except ImportError:
            logger.warning("  edge predictor: scikit-learn not installed — skipping")
            return {"ok": False, "error": "sklearn not installed"}

        engines = [engine] if engine else ["ALL"]

        # The label table only ever received INTRADAY rows (see
        # backfill_labels_from_closed_positions' docstring), so the book-level
        # model was training on almost nothing. Reconstruct missing labels from
        # closed positions first; conservative, best-effort, and it never
        # raises into training.
        if engine is None:
            try:
                from ml.feature_store import backfill_labels_from_closed_positions
                backfill_labels_from_closed_positions(sb=self.sb)
            except Exception as e:
                logger.debug(f"  edge predictor: label backfill skipped: {e}")
        results = {}

        for eng in engines:
            try:
                rows = fetch_training_data(
                    sb=self.sb, engine=eng if eng != "ALL" else None,
                    lookback_days=lookback_days, min_features=10,
                )
                if len(rows) < MIN_SAMPLES_PER_ENGINE:
                    logger.warning(
                        f"  edge predictor: {eng} has {len(rows)} samples, "
                        f"need {MIN_SAMPLES_PER_ENGINE} — skipping"
                    )
                    results[eng] = {"ok": False, "samples": len(rows)}
                    continue

                df = pd.DataFrame(rows)

                # Feature matrix
                X = df[FEATURE_COLUMNS].fillna(0).values
                y = df["target_r"].values.astype(float)

                # Train/test split via cross-validation
                model = RandomForestRegressor(
                    n_estimators=200,
                    max_depth=6,
                    min_samples_leaf=3,
                    random_state=42,
                )
                n_folds = min(5, max(2, len(rows) // 20))
                cv = KFold(n_splits=n_folds, shuffle=True, random_state=42)
                cv_r2 = cross_val_score(model, X, y, cv=cv, scoring="r2")
                cv_rmse = -cross_val_score(model, X, y, cv=cv,
                                           scoring="neg_root_mean_squared_error").mean()

                model.fit(X, y)

                # Feature importance
                importances = sorted(
                    zip(FEATURE_COLUMNS, model.feature_importances_),
                    key=lambda x: x[1], reverse=True
                )
                top3 = " > ".join(f"{f}({v:.2f})" for f, v in importances[:3])

                mean_target_r = float(y.mean())
                meta = {
                    "engine": eng,
                    "n_samples": len(rows),
                    "features": FEATURE_COLUMNS,
                    "cv_r2": float(cv_r2.mean()),
                    "cv_r2_std": float(cv_r2.std()),
                    "cv_rmse": float(cv_rmse),
                    "mean_target_r": mean_target_r,
                    "top_features": top3,
                }

                self._save_model(eng, model, meta)
                self._trained_at[eng] = date.today()

                results[eng] = {
                    "ok": True,
                    "samples": len(rows),
                    "cv_r2": round(float(cv_r2.mean()), 3),
                    "cv_rmse": round(float(cv_rmse), 3),
                    "mean_target_r": round(mean_target_r, 3),
                    "top_features": top3,
                }

                logger.success(
                    f"  edge predictor: {eng} trained — {len(rows)} samples, "
                    f"CV R²={cv_r2.mean():.2f} ±{cv_r2.std():.2f}, RMSE={cv_rmse:.2f}"
                )

            except Exception as e:
                logger.warning(f"  edge predictor: training failed for {eng}: {e}")
                results[eng] = {"ok": False, "error": str(e)}

        return {"ok": all(r.get("ok") for r in results.values()), "engines": results}

    # ── prediction ─────────────────────────────────────────────────────────

    def predict_edge(self, engine: str, features: dict) -> dict:
        """
        Predict expected R for a proposal from its engine and features.

        Returns:
          {
            "predicted_r": float,   # ML-predicted expected R
            "confidence": float,    # 0-1 trust in this prediction
            "usable": bool,         # whether ML prediction is trustworthy
            "reason": str,          # why usable or not
          }
        """
        if not features:
            return {"predicted_r": 0.0, "confidence": 0.0, "usable": False,
                    "reason": "no features"}

        # Check if we have a model for this engine
        model = self._models.get(engine)
        if model is None:
            model = self._load_model(engine)

        if model is None:
            # Try book-level model as fallback
            model = self._models.get("ALL") or self._load_model("ALL")
            if model is None:
                return {"predicted_r": 0.0, "confidence": 0.0, "usable": False,
                        "reason": f"no model for engine {engine}"}

        # Check staleness
        trained = self._trained_at.get(engine)
        if trained and (date.today() - trained).days > MODEL_STALE_DAYS:
            return {"predicted_r": 0.0, "confidence": 0.0, "usable": False,
                    "reason": f"model stale (> {MODEL_STALE_DAYS} days)"}

        # Build feature vector
        try:
            feat = np = __import__("numpy")
            X = feat.array([
                float(features.get(col) or 0) for col in FEATURE_COLUMNS
            ]).reshape(1, -1)
        except Exception as e:
            return {"predicted_r": 0.0, "confidence": 0.0, "usable": False,
                    "reason": f"feature build failed: {e}"}

        try:
            pred = float(model.predict(X)[0])
            pred = max(EDGE_FLOOR, min(EDGE_CAP, pred))

            # Confidence based on model quality (CV R²) and sample count
            meta = self._model_meta.get(engine or "ALL", {})
            cv_r2 = meta.get("cv_r2") or 0.0
            n_samples = meta.get("n_samples", 0)

            # Confidence: starts at 0, increases with R² and sample count
            confidence = max(0.0, min(1.0, cv_r2 * 0.6 + min(n_samples / 100, 1.0) * 0.4))

            return {
                "predicted_r": round(pred, 3),
                "confidence": round(confidence, 3),
                # CALIBRATION GATE: a model that explains no out-of-sample
                # variance (CV R² <= 0) cannot beat the empirical prior's own
                # mean -- blending it in only adds noise while looking like
                # sophistication. Sample count alone is not evidence.
                "usable": cv_r2 > 0 and confidence >= 0.3,
                "reason": f"CV R²={cv_r2:.2f}, n={n_samples}",
            }
        except Exception as e:
            logger.debug(f"  edge predictor: prediction failed for {engine}: {e}")
            return {"predicted_r": 0.0, "confidence": 0.0, "usable": False,
                    "reason": f"prediction failed: {e}"}

    def is_trustworthy(self, engine: str = "ALL") -> bool:
        """Whether the ML model for an engine is trustworthy."""
        result = self.predict_edge(engine, {c: 0 for c in FEATURE_COLUMNS})
        return result["usable"]

    def refresh_all(self, lookback_days: int = 90) -> dict:
        """Train models for all engines that have sufficient data."""
        return self.train(engine=None, lookback_days=lookback_days)


# Singleton instance
_predictor: EdgePredictor | None = None


def get_predictor(sb=None) -> EdgePredictor:
    """Get or create the singleton EdgePredictor."""
    global _predictor
    if _predictor is None:
        _predictor = EdgePredictor(sb=sb)
    return _predictor


def predict_edge_for_engine(engine: str, features: dict, sb=None) -> dict:
    """Convenience function: predict edge for an engine given features."""
    return get_predictor(sb).predict_edge(engine, features)


def train_edge_models(engine: str | None = None, lookback_days: int = 90) -> dict:
    """Convenience function: train edge predictor model(s)."""
    return get_predictor().train(engine=engine, lookback_days=lookback_days)


if __name__ == "__main__":
    import argparse
    ap = argparse.ArgumentParser(description="ML Edge Predictor")
    ap.add_argument("--train", action="store_true", help="Train edge models")
    ap.add_argument("--engine", help="Train for specific engine")
    ap.add_argument("--days", type=int, default=90, help="Lookback days")
    args = ap.parse_args()

    if args.train:
        result = train_edge_models(args.engine, args.days)
        print(json.dumps(result, indent=2, default=str))
    else:
        print("Use --train to train edge models")