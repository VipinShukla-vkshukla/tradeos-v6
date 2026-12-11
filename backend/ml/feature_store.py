"""
TradeOS v7 — ML Feature Store
=============================
Point-in-time feature capture for ML edge prediction.

Features are captured at signal time (when the setup is detected) and stored
with enough context to join later with realized outcomes. This avoids temporal
leakage — the model trains on features that existed when the decision was
made, not on values that drifted afterward.

Tables:
  ml_features — one row per proposal, features at signal time
  ml_labels   — one row per resolved trade, realized R and win/loss
"""

from __future__ import annotations

import json
import sys
import time
from datetime import date, timedelta
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).parent.parent))

from loguru import logger
from config import get_supabase, cfg_int, cfg_bool, fetch_all


ML_FEATURE_TABLE = "ml_features"
ML_LABEL_TABLE = "ml_labels"

# Negative cache for the write path. record_proposal_features() is called
# per scored proposal per allocator cycle; when ml_features/ml_labels do
# not exist in the database (the tables are created by a migration that
# has not been applied to this project's Supabase — confirmed absent from
# the 2026-12-05 backup's table list), every one of those calls was a
# failing PostgREST request, thousands per session, each also writing
# error lines into the billed log stream. After a failure, writes are
# skipped for an hour; one probe per hour then retries, so applying the
# migration resumes recording within the hour without a restart.
_WRITE_SKIP_UNTIL = 0.0
_WRITE_SKIP_S = 3600.0


def ensure_tables(sb=None) -> bool:
    """
    Idempotently ensure ml_features and ml_labels tables exist.
    Called on first use; after this, inserts proceed normally.
    """
    sb = sb or get_supabase()
    try:
        # Probe tables — if they exist, SELECT returns successfully
        sb.table(ML_FEATURE_TABLE).select("id").limit(1).execute()
        sb.table(ML_LABEL_TABLE).select("id").limit(1).execute()
        return True
    except Exception:
        # Tables likely don't exist; they are created via migration
        logger.warning(
            f"ml feature/label tables not found — run migration for {ML_FEATURE_TABLE} "
            f"and {ML_LABEL_TABLE}"
        )
        return False


# ── FEATURE CAPTURE ──────────────────────────────────────────────────────────

FEATURE_COLUMNS = [
    # Stock technicals
    "rsi_daily", "rsi_weekly", "rsi_monthly", "adx", "vol_ratio",
    "delivery_pct", "atr_pct", "ret_6m", "dist_sma50", "rs_vs_nifty",
    "consol_range", "breakout_setup",
    # Signal quality
    "score_adjusted", "days_in_list", "validity_score",
    # Setup context
    "expected_r_msl", "trend_maturity", "velocity_state", "eap_action",
    # Market context at signal time
    "regime", "sector_rank", "india_vix", "nifty_5d_chg_pct",
    "above_200dma_pct", "fii_net_20d",
]


def extract_features(row: dict, context: dict | None = None) -> dict:
    """
    Extract ML features from a proposal row at signal time.
    Point-in-time correct: values are taken from the signal_log / setup row,
    never recomputed from today's data.
    """
    context = context or {}
    feats: dict[str, Any] = {}
    for col in FEATURE_COLUMNS:
        val = row.get(col)
        if val is None:
            val = context.get(col)
        feats[col] = val
    return feats


def record_proposal_features(
    symbol: str,
    framework: str,
    engine: str,
    trade_date: str,
    features: dict,
    context: dict | None = None,
    sb=None,
) -> str | None:
    """
    Record point-in-time features for a proposal.
    Returns the inserted/upserted row id, or None on failure.
    Uses upsert to handle duplicate (symbol, framework, engine, trade_date) gracefully.
    """
    global _WRITE_SKIP_UNTIL
    if time.time() < _WRITE_SKIP_UNTIL:
        return None
    sb = sb or get_supabase()
    try:
        row = {
            "symbol": symbol,
            "framework": framework,
            "engine": engine,
            "trade_date": trade_date,
            "features": json.dumps(features, default=str),
            "context": json.dumps(context or {}, default=str),
            "created_at": "now()",
        }
        # Use upsert to handle duplicates on unique constraint (symbol, framework, engine, trade_date)
        resp = sb.table(ML_FEATURE_TABLE).upsert(
            row, on_conflict="symbol,framework,engine,trade_date"
        ).execute()
        _WRITE_SKIP_UNTIL = 0.0
        data = resp.data or []
        return data[0].get("id") if data else None
    except Exception as e:
        _WRITE_SKIP_UNTIL = time.time() + _WRITE_SKIP_S
        logger.debug(f"  feature store: failed to record {symbol}/{engine}: {e}")
        return None


# ── LABEL CAPTURE ────────────────────────────────────────────────────────────

def record_resolved_outcome(
    symbol: str,
    framework: str,
    engine: str,
    trade_date: str,
    r_multiple: float,
    win: bool,
    outcome_pct: float | None = None,
    hold_days: float | None = None,
    sb=None,
) -> str | None:
    """
    Record the realized outcome for a previously recorded proposal.
    Joins back to ml_features via (symbol, framework, engine, trade_date).
    """
    global _WRITE_SKIP_UNTIL
    if time.time() < _WRITE_SKIP_UNTIL:
        return None
    sb = sb or get_supabase()
    try:
        row = {
            "symbol": symbol,
            "framework": framework,
            "engine": engine,
            "trade_date": trade_date,
            "r_multiple": r_multiple,
            "win": 1 if win else 0,
            "outcome_pct": outcome_pct,
            "hold_days": hold_days,
            "resolved_at": "now()",
        }
        resp = sb.table(ML_LABEL_TABLE).insert(row).execute()
        _WRITE_SKIP_UNTIL = 0.0
        data = resp.data or []
        return data[0].get("id") if data else None
    except Exception as e:
        _WRITE_SKIP_UNTIL = time.time() + _WRITE_SKIP_S
        logger.debug(f"  feature store: failed to record label for {symbol}/{engine}: {e}")
        return None


# ── TRAINING DATA FETCH ──────────────────────────────────────────────────────

def backfill_labels_from_closed_positions(sb=None, lookback_days: int = 180) -> dict:
    """
    Rebuild the ml_labels rows the live writers never produced.

    WHY THIS EXISTS (11-Dec-2026): the only writer of ml_labels was
    intraday/outcomes.py, which resolves INTRADAY setup rows. Swing closes go
    through control/position_lifecycle and wrote nothing, so against 954
    closed positions the label table held ONE row and the edge predictor could
    never reach its 30-sample floor no matter how many trades the book made.

    Features ARE captured per proposal (allocation/allocator.py). A closed
    position carries the realized R for the same symbol/framework/entry_date,
    so the missing label can be reconstructed rather than guessed.

    CONSERVATIVE BY DESIGN: writes only when exactly one feature row and one
    closed position share a (symbol, framework, trade_date) key. Two round
    trips or two engines on one day is ambiguous, and a wrong label teaches
    the model the wrong lesson -- skipping is cheaper than being wrong.

    Returns {"written", "ambiguous", "no_closed", "already"}.
    """
    sb = sb or get_supabase()
    since = str(date.today() - timedelta(days=lookback_days))
    stats = {"written": 0, "ambiguous": 0, "no_closed": 0, "already": 0}
    try:
        features = fetch_all(lambda: sb.table(ML_FEATURE_TABLE)
                             .select("symbol,framework,engine,trade_date")
                             .gte("trade_date", since))
    except Exception as e:
        logger.warning(f"  ml label backfill: feature read failed: {e}")
        return stats
    if not features:
        return stats
    try:
        existing = fetch_all(lambda: sb.table(ML_LABEL_TABLE)
                             .select("symbol,framework,engine,trade_date")
                             .gte("trade_date", since))
    except Exception:
        existing = []
    have = {(str(r.get("symbol") or ""), str(r.get("framework") or "").upper(),
             str(r.get("engine") or "").upper(), str(r.get("trade_date") or "")[:10])
            for r in existing}
    try:
        closed = fetch_all(lambda: sb.table("closed_positions")
                           .select("symbol,framework,entry_date,r_multiple,"
                                   "pnl_pct,hold_days")
                           .gte("entry_date", since))
    except Exception as e:
        logger.warning(f"  ml label backfill: closed-position read failed: {e}")
        return stats

    def _key(row: dict, date_col: str) -> tuple:
        return (str(row.get("symbol") or ""),
                str(row.get("framework") or "").upper(),
                str(row.get(date_col) or "")[:10])

    feat_by_key, feat_dupes = {}, set()
    for r in features:
        k = _key(r, "trade_date")
        if not all(k) or not r.get("engine"):
            continue
        if k in feat_by_key:
            feat_dupes.add(k)
        else:
            feat_by_key[k] = r

    closed_by_key, closed_dupes = {}, set()
    for r in closed:
        k = _key(r, "entry_date")
        if not all(k) or r.get("r_multiple") is None:
            continue
        if k in closed_by_key:
            closed_dupes.add(k)
        else:
            closed_by_key[k] = r

    for k, f in feat_by_key.items():
        if k in feat_dupes or k in closed_dupes:
            stats["ambiguous"] += 1
            continue
        c = closed_by_key.get(k)
        if c is None:
            stats["no_closed"] += 1
            continue
        label_key = (k[0], k[1], str(f.get("engine") or "").upper(), k[2])
        if label_key in have:
            stats["already"] += 1
            continue
        try:
            r_mult = float(c["r_multiple"])
        except (TypeError, ValueError):
            continue
        if record_resolved_outcome(
                symbol=k[0], framework=k[1], engine=f["engine"],
                trade_date=k[2], r_multiple=r_mult, win=r_mult > 0,
                outcome_pct=c.get("pnl_pct"), hold_days=c.get("hold_days"),
                sb=sb):
            stats["written"] += 1
            have.add(label_key)
    if stats["written"]:
        logger.info(f"  ml label backfill: wrote {stats['written']} label(s) "
                    f"from closed positions")
    return stats


def fetch_training_data(
    sb=None,
    engine: str | None = None,
    lookback_days: int = 90,
    min_features: int = 1,
) -> list[dict]:
    """
    Fetch joined feature+label rows for training.
    Each row has all FEATURE_COLUMNS plus target fields: r_multiple, win.
    """
    sb = sb or get_supabase()
    try:
        since = None
        if lookback_days > 0:
            since = str(date.today() - timedelta(days=lookback_days))

        # Query labels joined to features
        q = (
            sb.table(ML_LABEL_TABLE)
            .select(
                "symbol, framework, engine, trade_date, r_multiple, win, "
                "outcome_pct, hold_days, resolved_at,"
                + ML_FEATURE_TABLE + "("
                + ",".join(FEATURE_COLUMNS + ["features", "context"])
                + ")"
            )
        )
        if since:
            q = q.gte("trade_date", since)
        if engine:
            q = q.eq("engine", engine)

        rows = q.execute().data or []

        # Flatten: features jsonb column is a dict; merge into top-level
        flat = []
        for r in rows:
            feat = r.get(ML_FEATURE_TABLE)
            if isinstance(feat, str):
                try:
                    feat = json.loads(feat)
                except Exception:
                    feat = {}
            if not isinstance(feat, dict):
                feat = {}
            merged = {**feat}
            merged.update({
                "symbol": r.get("symbol"),
                "framework": r.get("framework"),
                "engine": r.get("engine"),
                "trade_date": r.get("trade_date"),
                "target_r": r.get("r_multiple"),
                "target_win": r.get("win"),
                "outcome_pct": r.get("outcome_pct"),
                "hold_days": r.get("hold_days"),
            })
            flat.append(merged)

        # Filter rows with minimum feature coverage
        valid = [
            row for row in flat
            if sum(1 for c in FEATURE_COLUMNS if row.get(c) is not None) >= min_features
            and row.get("target_r") is not None
        ]

        logger.info(
            f"  feature store: fetched {len(flat)} labeled rows, "
            f"{len(valid)} with sufficient features (engine={engine or 'all'})"
        )
        return valid

    except Exception as e:
        logger.warning(f"  feature store: training data fetch failed: {e}")
        return []


def feature_coverage(engine: str | None = None, lookback_days: int = 30) -> dict:
    """
    Report feature coverage stats — how many rows have each feature populated.
    Useful for monitoring data quality before training.
    """
    sb = get_supabase()
    try:
        since = str(date.today() - timedelta(days=lookback_days))
        rows = (
            sb.table(ML_FEATURE_TABLE)
            .select("engine," + ",".join(FEATURE_COLUMNS))
            .gte("trade_date", since)
            .execute()
            .data or []
        )
        if engine:
            rows = [r for r in rows if r.get("engine") == engine]

        total = len(rows)
        if total == 0:
            return {"total": 0, "coverage": {}}

        coverage = {}
        for col in FEATURE_COLUMNS:
            non_null = sum(1 for r in rows if r.get(col) is not None)
            coverage[col] = round(non_null / total * 100, 1)

        return {"total": total, "coverage": coverage}

    except Exception as e:
        logger.warning(f"  feature store: coverage report failed: {e}")
        return {"total": 0, "coverage": {}, "error": str(e)}


if __name__ == "__main__":
    import argparse
    ap = argparse.ArgumentParser(description="ML Feature Store")
    ap.add_argument("--coverage", action="store_true", help="Show feature coverage")
    ap.add_argument("--engine", help="Filter by engine")
    ap.add_argument("--days", type=int, default=30, help="Lookback days")
    args = ap.parse_args()

    if args.coverage:
        cov = feature_coverage(args.engine, args.days)
        print(f"Total rows: {cov['total']}")
        for col, pct in sorted(cov.get("coverage", {}).items()):
            print(f"  {col:<25} {pct}%")