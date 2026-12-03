"""
TradeOS v7 — ML Edge Prediction Layer
=====================================
ML-based expected-R prediction per engine/proposal.

Enhancement 4: ML-based edge prediction
- FeatureStore: captures point-in-time features for each proposal/engine
- EdgePredictor: trains RandomForestRegressor to predict expected R
- Integration: allocator uses ML-predicted edge as an additional input

Design principles:
  * Point-in-time correct features — captured at signal time, not today
  * Regression target: expected R multiple (not just win/loss)
  * Per-engine models with book-level fallback
  * Minimum samples guardrail (30+) before ML is trusted
  * Fail-open: existing empirical prior always works if ML is unavailable
"""
