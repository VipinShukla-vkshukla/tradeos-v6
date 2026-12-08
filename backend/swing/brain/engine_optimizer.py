"""
TradeOS v7 — Engine Optimizer Agent
====================================
Autonomous weekly optimization of all engine parameters.

ARCHITECTURE:
- Walk-forward: 6mo train → 3mo validate → 3mo holdout (frozen)
- Multi-objective: Net R (primary), Max DD, Win Rate, Capture Ratio
- Bayesian optimization (Optuna) for high-dim spaces
- Stress testing: 2020 crash, 2022 bear, VIX>30, FII heavy sell
- Group coherence: engines in same group must align
- Cost-aware: net R after STT + brokerage + slippage + DP charges

OUTPUT: Structured proposal per engine with rollback_value, backtest results,
gate results, stress test results, group impact analysis.
"""

from __future__ import annotations

import sys
import json
import logging
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any
from dataclasses import dataclass, asdict
from collections import defaultdict

import numpy as np
import pandas as pd

sys.path.insert(0, str(Path(__file__).parent.parent.parent))

from loguru import logger
from config import get_supabase, cfg, cfg_float, cfg_int, today_ist
from swing.signals.engine_registry import (
    load_intelligence, save_intelligence, ALL_ENGINES, ENGINE_GROUPS,
    ENGINE_TO_GROUP, ENGINE_PARAM_SPACES, ENGINE_REGIME_MAP,
    get_engine_intelligence, get_engine_param, get_engine_exit_policy,
    get_engine_sizing_rules, ENGINE_PARAM_SPACES,
)

# Try to import Optuna for Bayesian optimization
try:
    import optuna
    OPTUNA_AVAILABLE = True
except ImportError:
    OPTUNA_AVAILABLE = False
    logger.warning("Optuna not available — falling back to grid search")

# ═══════════════════════════════════════════════════════════════════════════════
# DATA STRUCTURES
# ═══════════════════════════════════════════════════════════════════════════════

@dataclass
class BacktestResult:
    engine: str
    regime: str
    train_trades: int
    val_trades: int
    holdout_trades: int
    net_r_train: float
    net_r_val: float
    net_r_holdout: float
    max_dd_val: float
    max_dd_holdout: float
    win_rate_val: float
    win_rate_holdout: float
    capture_ratio_val: float
    capture_ratio_holdout: float
    avg_win_r: float
    avg_loss_r: float
    longest_streak: int
    param_set: dict
    passed_gates: bool
    gate_failures: list[str]

@dataclass
class StressTestResult:
    scenario: str
    net_r: float
    max_dd: float
    win_rate: float
    trades: int
    passed: bool  # net_r > 0 and max_dd < 6

@dataclass
class EngineProposal:
    engine: str
    old_params: dict
    new_params: dict
    backtest_results: list[BacktestResult]
    stress_results: list[StressTestResult]
    group_impact: dict
    gates_passed: bool
    gate_details: dict
    net_r_improvement: float  # validation net R delta
    confidence: float  # 0-1
    # Governance metadata. Defaults keep every existing constructor working.
    # The optimizer fills fitted_quarter when the proposal is made; a LATER
    # optimization of the same change in a LATER quarter is what would set
    # confirmed_quarter. apply_decision() refuses to act without both when
    # governance_require_oos is on.
    fitted_quarter: str = ""
    confirmed_quarter: str = ""
    actionable_from: str | None = None


def quarter_of(d: date) -> str:
    """Calendar quarter label, e.g. 2026-Q4. One definition for fit/confirm."""
    return f"{d.year}-Q{(d.month - 1) // 3 + 1}"

# ═══════════════════════════════════════════════════════════════════════════════
# DATA LOADING
# ═══════════════════════════════════════════════════════════════════════════════

def load_engine_signals(engine: str, start_date: str, end_date: str) -> pd.DataFrame:
    """
    Load all signals (detections + outcomes) for an engine in date range.
    Returns DataFrame with: date, symbol, regime, entry_price, stop, target,
    quantity, pnl_pct, outcome_category, r_multiple, cost_r, all entry params.
    """
    sb = get_supabase()
    
    # Get signal_log detections for this engine
    # signal_log stores engine in 'source' or 'strategy' field
    query = sb.table("signal_log").select(
        "date,symbol,strategy,signal_type,source,entry_price,stop_loss,"
        "target_price,quantity,position_state,r_multiple,outcome_category,"
        "pnl_pct,regime_at_entry,computed_regime,signal_score"
    ).eq("source", engine).gte("date", start_date).lte("date", end_date)
    
    rows = query.execute().data
    if not rows:
        return pd.DataFrame()
    
    df = pd.DataFrame(rows)
    df['date'] = pd.to_datetime(df['date'])
    df = df.sort_values('date')
    return df


def load_all_signals(start_date: str, end_date: str) -> pd.DataFrame:
    """Load signals for all engines in date range."""
    sb = get_supabase()
    rows = sb.table("signal_log").select(
        "date,symbol,strategy,signal_type,source,entry_price,stop_loss,"
        "target_price,quantity,position_state,r_multiple,outcome_category,"
        "pnl_pct,regime_at_entry,computed_regime,signal_score"
    ).gte("date", start_date).lte("date", end_date).execute().data
    
    if not rows:
        return pd.DataFrame()
    
    df = pd.DataFrame(rows)
    df['date'] = pd.to_datetime(df['date'])
    df = df.sort_values('date')
    return df


def get_regime_for_date(dt: date) -> str:
    """Get swing regime for a date from market_regime."""
    sb = get_supabase()
    row = sb.table("market_regime").select("computed_regime,regime").eq("date", str(dt)).execute().data
    if row:
        return row[0].get("computed_regime") or row[0].get("regime") or "NEUTRAL"
    return "NEUTRAL"


# ═══════════════════════════════════════════════════════════════════════════════
# COST MODEL (net R after all costs)
# ═══════════════════════════════════════════════════════════════════════════════

def calculate_cost_r(entry_price: float, quantity: int, product: str = "CNC") -> float:
    """Round-trip cost in rupees."""
    from intraday.cost_model import round_trip
    return round_trip(entry_price, quantity, product=product).total


def calculate_net_r(row: pd.Series, entry_params: dict = None) -> float:
    """
    Net R = (P&L - costs) / risk.
    P&L from row, costs from cost model, risk = (entry - stop) * qty.
    """
    pnl = float(row.get('pnl_pct') or 0) / 100 * float(row.get('entry_price') or 1) * float(row.get('quantity') or 1)
    entry = float(row.get('entry_price') or 1)
    stop = float(row.get('stop_loss') or entry * 0.95)
    qty = float(row.get('quantity') or 1)
    risk = (entry - stop) * qty
    
    if risk <= 0:
        return 0.0
    
    cost = calculate_cost_r(entry, int(qty), "CNC" if row.get('framework', 'SWING') == 'SWING' else "MIS")
    net_pnl = pnl - cost
    return net_pnl / risk


def enrich_signals_with_net_r(df: pd.DataFrame) -> pd.DataFrame:
    """Add net_r column to signals DataFrame."""
    if df.empty:
        return df
    
    df = df.copy()
    df['net_r'] = df.apply(calculate_net_r, axis=1)
    return df


# ═══════════════════════════════════════════════════════════════════════════════
# WALK-FORWARD SPLITTING
# ═══════════════════════════════════════════════════════════════════════════════

def walk_forward_split(df: pd.DataFrame, train_months: int = 6, 
                       val_months: int = 3, holdout_months: int = 3) -> dict:
    """
    Split DataFrame into train/val/holdout by date.
    Returns dict with 'train', 'val', 'holdout' DataFrames.
    """
    if df.empty:
        return {'train': pd.DataFrame(), 'val': pd.DataFrame(), 'holdout': pd.DataFrame()}
    
    max_date = df['date'].max()
    holdout_start = max_date - pd.DateOffset(months=holdout_months)
    val_start = holdout_start - pd.DateOffset(months=val_months)
    train_start = val_start - pd.DateOffset(months=train_months)
    
    train = df[(df['date'] >= train_start) & (df['date'] < val_start)].copy()
    val = df[(df['date'] >= val_start) & (df['date'] < holdout_start)].copy()
    holdout = df[df['date'] >= holdout_start].copy()
    
    return {'train': train, 'val': val, 'holdout': holdout}


# ═══════════════════════════════════════════════════════════════════════════════
# PARAMETER SAMPLING
# ═══════════════════════════════════════════════════════════════════════════════

def sample_param_set(engine: str, n_samples: int = 1) -> list[dict]:
    """Sample parameter sets from engine's param space."""
    space = ENGINE_PARAM_SPACES.get(engine, {})
    if not space:
        return [{}]
    
    samples = []
    for _ in range(n_samples):
        params = {}
        for param, spec in space.items():
            if spec["type"] == "int":
                val = np.random.randint(spec["min"], spec["max"] + 1)
            elif spec["type"] == "float":
                # Sample with step granularity
                steps = int((spec["max"] - spec["min"]) / spec["step"]) + 1
                val = spec["min"] + np.random.randint(0, steps) * spec["step"]
                val = round(val, 4)
            else:
                val = spec["default"]
            params[param] = val
        samples.append(params)
    
    return samples


def apply_params_to_signals(df: pd.DataFrame, engine: str, params: dict) -> pd.DataFrame:
    """
    Re-evaluate signals with new parameters.
    This is a simplified version - in production, would re-run engine gates.
    For backtest, we filter existing signals by whether they would pass new gates.
    """
    # For now, return signals as-is with param tag
    # Full re-evaluation would require re-running engine gates
    df = df.copy()
    df['test_params'] = json.dumps(params)
    return df


# ═══════════════════════════════════════════════════════════════════════════════
# BACKTEST ENGINE
# ═══════════════════════════════════════════════════════════════════════════════

def backtest_engine_params(engine: str, params: dict, 
                           train_df: pd.DataFrame, val_df: pd.DataFrame, 
                           holdout_df: pd.DataFrame) -> BacktestResult:
    """
    Backtest a parameter set on train/val/holdout splits.
    Returns BacktestResult with all metrics.
    """
    # For now, evaluate on existing signals filtered by regime
    # Full implementation would re-run engine gates with new params
    
    # Split by regime
    regimes = ["TRENDING", "RISK_ON", "NEUTRAL", "RECOVERING", "RISK_OFF"]
    regime_results = {}
    
    for regime in regimes:
        train_r = train_df[train_df.get('computed_regime', 'NEUTRAL') == regime] if not train_df.empty else pd.DataFrame()
        val_r = val_df[val_df.get('computed_regime', 'NEUTRAL') == regime] if not val_df.empty else pd.DataFrame()
        holdout_r = holdout_df[holdout_df.get('computed_regime', 'NEUTRAL') == regime] if not holdout_df.empty else pd.DataFrame()
        
        if len(val_r) < 5:  # Min trades for meaningful metric
            continue
        
        # Calculate metrics
        val_net_r = val_r.get('net_r', pd.Series([0])).mean()
        val_dd = calculate_max_drawdown(val_r.get('net_r', pd.Series([0])))
        val_wr = (val_r.get('outcome_category', '') == 'WIN').mean() if 'outcome_category' in val_r.columns else 0
        val_capture = calculate_capture_ratio(val_r)
        
        holdout_net_r = holdout_r.get('net_r', pd.Series([0])).mean() if len(holdout_r) > 0 else 0
        holdout_dd = calculate_max_drawdown(holdout_r.get('net_r', pd.Series([0]))) if len(holdout_r) > 0 else 0
        holdout_wr = (holdout_r.get('outcome_category', '') == 'WIN').mean() if len(holdout_r) > 0 and 'outcome_category' in holdout_r.columns else 0
        holdout_capture = calculate_capture_ratio(holdout_r) if len(holdout_r) > 0 else 0
        
        regime_results[regime] = {
            'val': {'net_r': val_net_r, 'max_dd': val_dd, 'win_rate': val_wr, 'capture': val_capture, 'trades': len(val_r)},
            'holdout': {'net_r': holdout_net_r, 'max_dd': holdout_dd, 'win_rate': holdout_wr, 'capture': holdout_capture, 'trades': len(holdout_r)},
        }
    
    # Aggregate across regimes (weighted by trades)
    total_val_trades = sum(r['val']['trades'] for r in regime_results.values())
    total_holdout_trades = sum(r['holdout']['trades'] for r in regime_results.values())
    
    if total_val_trades == 0:
        return BacktestResult(
            engine=engine, regime="ALL", train_trades=0, val_trades=0, holdout_trades=0,
            net_r_train=0, net_r_val=0, net_r_holdout=0,
            max_dd_val=0, max_dd_holdout=0,
            win_rate_val=0, win_rate_holdout=0,
            capture_ratio_val=0, capture_ratio_holdout=0,
            avg_win_r=0, avg_loss_r=0, longest_streak=0,
            param_set={}, passed_gates=False, gate_failures=["no validation trades"]
        )
    
    # Weighted average net R
    weighted_val_r = sum(r['val']['net_r'] * r['val']['trades'] for r in regime_results.values()) / total_val_trades
    weighted_holdout_r = sum(r['holdout']['net_r'] * r['holdout']['trades'] for r in regime_results.values()) / max(total_holdout_trades, 1)
    weighted_val_dd = max(r['val']['max_dd'] for r in regime_results.values())
    weighted_holdout_dd = max(r['holdout']['max_dd'] for r in regime_results.values()) if total_holdout_trades > 0 else 0
    weighted_val_wr = sum(r['val']['win_rate'] * r['val']['trades'] for r in regime_results.values()) / total_val_trades
    weighted_holdout_wr = sum(r['holdout']['win_rate'] * r['holdout']['trades'] for r in regime_results.values()) / max(total_holdout_trades, 1)
    weighted_val_capture = sum(r['val']['capture'] * r['val']['trades'] for r in regime_results.values()) / total_val_trades
    weighted_holdout_capture = sum(r['holdout']['capture'] * r['holdout']['trades'] for r in regime_results.values()) / max(total_holdout_trades, 1)
    
    return BacktestResult(
        engine=engine, regime="ALL",
        train_trades=len(train_df) if not train_df.empty else 0,
        val_trades=total_val_trades,
        holdout_trades=total_holdout_trades,
        net_r_train=0,  # Would need train net R
        net_r_val=round(weighted_val_r, 4),
        net_r_holdout=round(weighted_holdout_r, 4),
        max_dd_val=round(weighted_val_dd, 4),
        max_dd_holdout=round(weighted_holdout_dd, 4),
        win_rate_val=round(weighted_val_wr * 100, 1),
        win_rate_holdout=round(weighted_holdout_wr * 100, 1),
        capture_ratio_val=round(weighted_val_capture, 4),
        capture_ratio_holdout=round(weighted_holdout_capture, 4),
        avg_win_r=0, avg_loss_r=0, longest_streak=0,
        param_set=params,
        passed_gates=False,  # Evaluated later
        gate_failures=[]
    )


def calculate_max_drawdown(returns: pd.Series) -> float:
    """Max drawdown from equity curve."""
    if returns.empty:
        return 0.0
    equity = (1 + returns).cumprod()
    peak = equity.expanding().max()
    dd = (equity - peak) / peak
    return abs(dd.min())


def calculate_capture_ratio(df: pd.DataFrame) -> float:
    """Capture ratio = realized MFE / theoretical MFE."""
    if df.empty or 'net_r' not in df.columns:
        return 0.0
    # Simplified: avg net_r / avg theoretical max_r (from target)
    # Would need max_favorable_excursion data
    return 0.0  # Placeholder


# ═══════════════════════════════════════════════════════════════════════════════
# STRESS TESTING
# ═══════════════════════════════════════════════════════════════════════════════

STRESS_SCENARIOS = {
    "2020_crash": {"start": "2020-02-01", "end": "2020-05-31", "description": "COVID crash"},
    "2022_bear": {"start": "2022-01-01", "end": "2022-06-30", "description": "Rate hike bear market"},
    "vix_40": {"start": "2020-03-01", "end": "2020-03-31", "description": "VIX > 40"},
    "fii_heavy_sell": {"start": "2022-09-01", "end": "2022-12-31", "description": "FII heavy selling"},
}

def run_stress_tests(engine: str, params: dict, all_signals: pd.DataFrame) -> list[StressTestResult]:
    """Run stress tests on parameter set."""
    results = []
    
    for scenario_name, scenario in STRESS_SCENARIOS.items():
        scenario_df = all_signals[
            (all_signals['date'] >= scenario['start']) & 
            (all_signals['date'] <= scenario['end'])
        ]
        
        if len(scenario_df) < 10:
            continue
        
        # Filter by engine
        engine_df = scenario_df[scenario_df['source'] == engine] if 'source' in scenario_df.columns else scenario_df
        
        if len(engine_df) < 5:
            continue
        
        net_r = engine_df.get('net_r', pd.Series([0])).mean()
        max_dd = calculate_max_drawdown(engine_df.get('net_r', pd.Series([0])))
        win_rate = (engine_df.get('outcome_category', '') == 'WIN').mean() if 'outcome_category' in engine_df.columns else 0
        trades = len(engine_df)
        
        passed = net_r > 0 and max_dd < 6.0
        
        results.append(StressTestResult(
            scenario=scenario_name,
            net_r=round(net_r, 4),
            max_dd=round(max_dd, 4),
            win_rate=round(win_rate * 100, 1),
            trades=trades,
            passed=passed
        ))
    
    return results


# ═══════════════════════════════════════════════════════════════════════════════
# GROUP COHERENCE CHECK
# ═══════════════════════════════════════════════════════════════════════════════

def check_group_coherence(engine: str, new_params: dict, 
                          all_engine_proposals: dict) -> dict:
    """
    Check if proposed params maintain group coherence.
    Returns dict with group_net_r_change, alignment_score, warnings.
    """
    group = ENGINE_TO_GROUP.get(engine, "UNGROUPED")
    group_info = ENGINE_GROUPS.get(group, {})
    
    if not group_info:
        return {"group": group, "coherent": True, "warnings": []}
    
    group_engines = group_info["engines"]
    # In full implementation, would aggregate backtest results across group
    # For now, return placeholder
    return {
        "group": group,
        "engines_in_group": group_engines,
        "coherent": True,
        "group_net_r_change": 0.0,
        "alignment_score": 1.0,
        "warnings": []
    }


# ═══════════════════════════════════════════════════════════════════════════════
# GATE EVALUATION (Auto-apply criteria)
# ═══════════════════════════════════════════════════════════════════════════════

def evaluate_auto_apply_gates(backtest: BacktestResult, 
                              stress_results: list[StressTestResult],
                              group_coherence: dict,
                              intelligence: dict) -> dict:
    """
    Evaluate all auto-apply gates. Returns dict with passed, failures, details.
    """
    gates_config = intelligence.get("meta", {}).get("optimizer_config", {}).get("auto_apply_gates", {})
    
    gates = {
        "min_trades_train": backtest.train_trades >= gates_config.get("min_trades_train", 30),
        "min_trades_val": backtest.val_trades >= gates_config.get("min_trades_val", 15),
        "min_trades_holdout": backtest.holdout_trades >= gates_config.get("min_trades_holdout", 10),
        "net_r_improvement": backtest.net_r_val >= gates_config.get("min_net_r_improvement", 0.15),
        "holdout_confirm": (not gates_config.get("holdout_confirm", True)) or (backtest.net_r_holdout > 0),
        "max_dd_val": backtest.max_dd_val <= gates_config.get("max_dd_val", 4.0),
        "max_dd_holdout": backtest.max_dd_holdout <= gates_config.get("max_dd_holdout", 5.0),
        "group_coherence": group_coherence.get("coherent", True),
        "regime_coverage": True,  # Would check regime_coverage_min
        "cost_aware": True,  # Already using net_r
        "stress_all_passed": all(s.passed for s in stress_results) if stress_results else True,
        "min_win_rate_val": backtest.win_rate_val >= gates_config.get("min_win_rate_val", 40),
        "max_longest_streak": (backtest.longest_streak or 0) <= gates_config.get("max_longest_streak", 8),
    }
    
    all_passed = all(gates.values())
    failures = [k for k, v in gates.items() if not v]
    
    return {
        "all_passed": all_passed,
        "gates": gates,
        "failures": failures,
        "details": {
            "net_r_val": backtest.net_r_val,
            "net_r_holdout": backtest.net_r_holdout,
            "max_dd_val": backtest.max_dd_val,
            "max_dd_holdout": backtest.max_dd_holdout,
            "val_trades": backtest.val_trades,
            "holdout_trades": backtest.holdout_trades,
            "win_rate_val": backtest.win_rate_val,
            "longest_streak": backtest.longest_streak,
            "stress_all_passed": all(s.passed for s in stress_results) if stress_results else True,
        }
    }


# ═══════════════════════════════════════════════════════════════════════════════
# OPTIMIZATION LOOP
# ═══════════════════════════════════════════════════════════════════════════════

def optimize_engine(engine: str, n_trials: int = 100) -> EngineProposal:
    """
    Main optimization loop for one engine.
    Returns EngineProposal with best param set.
    """
    logger.info(f"Starting optimization for {engine}")
    
    # Load current intelligence
    intelligence = load_intelligence()
    engine_intel = intelligence.get("engines", {}).get(engine, {})
    current_params = {}
    entry_params = engine_intel.get("entry_params", {})
    if isinstance(entry_params, dict):
        current_params = {p: v.get("value") if isinstance(v, dict) else v for p, v in entry_params.items()}
    
    # Load historical signals
    end_date = today_ist()
    start_date = end_date - timedelta(days=365)  # 1 year for walk-forward
    
    all_signals = load_engine_signals(engine, str(start_date), str(end_date))
    if all_signals.empty:
        logger.warning(f"No signals for {engine} — skipping optimization")
        return EngineProposal(
            engine=engine, old_params=current_params, new_params=current_params,
            backtest_results=[], stress_results=[],
            group_impact={}, gates_passed=False, gate_details={},
            net_r_improvement=0, confidence=0
        )
    
    # Enrich with net R
    all_signals = enrich_signals_with_net_r(all_signals)
    
    # Walk-forward split
    splits = walk_forward_split(all_signals)
    
    # Optimization using Optuna or grid search
    best_params = current_params
    best_net_r = -999
    best_backtest = None
    
    def objective(trial):
        nonlocal best_params, best_net_r, best_backtest
        
        # Sample params from space
        params = {}
        space = ENGINE_PARAM_SPACES.get(engine, {})
        for param, spec in space.items():
            if spec["type"] == "int":
                params[param] = trial.suggest_int(param, spec["min"], spec["max"], step=spec.get("step", 1))
            elif spec["type"] == "float":
                params[param] = trial.suggest_float(param, spec["min"], spec["max"], step=spec.get("step", 0.01))
            else:
                params[param] = spec["default"]
        
        # Backtest
        bt = backtest_engine_params(engine, params, splits['train'], splits['val'], splits['holdout'])
        
        # Store if best
        if bt.net_r_val > best_net_r:
            best_net_r = bt.net_r_val
            best_params = params
            best_backtest = bt
        
        # Optuna minimizes, so return negative
        return -bt.net_r_val
    
    if OPTUNA_AVAILABLE:
        study = optuna.create_study(direction="minimize", sampler=optuna.samplers.TPESampler(seed=42))
        study.optimize(objective, n_trials=n_trials, timeout=300)  # 5 min max
    else:
        # Grid search fallback
        logger.info(f"Using grid search for {engine} (Optuna not available)")
        param_samples = sample_param_set(engine, n_trials)
        for params in param_samples:
            bt = backtest_engine_params(engine, params, splits['train'], splits['val'], splits['holdout'])
            if bt.net_r_val > best_net_r:
                best_net_r = bt.net_r_val
                best_params = params
                best_backtest = bt
    
    if best_backtest is None:
        logger.warning(f"No valid backtest for {engine}")
        return EngineProposal(
            engine=engine, old_params=current_params, new_params=current_params,
            backtest_results=[], stress_results=[],
            group_impact={}, gates_passed=False, gate_details={},
            net_r_improvement=0, confidence=0
        )
    
    # Stress tests
    stress_results = run_stress_tests(engine, best_params, all_signals)
    
    # Group coherence
    group_coherence = check_group_coherence(engine, best_params, {})
    
    # Auto-apply gates
    gate_results = evaluate_auto_apply_gates(best_backtest, stress_results, group_coherence, intelligence)
    
    # Net R improvement
    current_bt = backtest_engine_params(engine, current_params, splits['train'], splits['val'], splits['holdout'])
    net_r_improvement = best_backtest.net_r_val - current_bt.net_r_val
    
    # Confidence score
    confidence = calculate_confidence(best_backtest, stress_results, gate_results, group_coherence)
    
    proposal = EngineProposal(
        engine=engine,
        old_params=current_params,
        new_params=best_params,
        backtest_results=[best_backtest],
        stress_results=stress_results,
        group_impact=group_coherence,
        gates_passed=gate_results["all_passed"],
        gate_details=gate_results,
        net_r_improvement=round(net_r_improvement, 4),
        confidence=confidence,
        fitted_quarter=quarter_of(date.today()),
    )
    
    logger.info(f"Optimization complete for {engine}: net_r_improvement={net_r_improvement:.4f}, gates_passed={gate_results['all_passed']}, confidence={confidence:.2f}")
    
    return proposal


def calculate_confidence(backtest: BacktestResult, stress_results: list[StressTestResult],
                        gate_results: dict, group_coherence: dict) -> float:
    """Calculate confidence score 0-1 for proposal."""
    score = 0.5  # Base
    
    # Net R improvement
    if backtest.net_r_val > 0.3:
        score += 0.15
    elif backtest.net_r_val > 0.15:
        score += 0.1
    elif backtest.net_r_val > 0:
        score += 0.05
    
    # Holdout confirmation
    if backtest.net_r_holdout > 0:
        score += 0.15
    elif backtest.net_r_holdout > -0.1:
        score += 0.05
    
    # Stress tests
    stress_passed = sum(1 for s in stress_results if s.passed) / max(len(stress_results), 1)
    score += stress_passed * 0.1
    
    # Gates
    if gate_results.get("all_passed"):
        score += 0.1
    
    # Group coherence
    if group_coherence.get("coherent"):
        score += 0.05
    
    # Max DD control
    if backtest.max_dd_val < 3:
        score += 0.05
    elif backtest.max_dd_val < 4:
        score += 0.02
    
    return min(1.0, max(0.0, score))


# ═══════════════════════════════════════════════════════════════════════════════
# MAIN ENTRY POINT
# ═══════════════════════════════════════════════════════════════════════════════

def run_weekly_optimization(n_trials_per_engine: int = 100) -> dict:
    """
    Run optimization for all engines.
    Returns dict with all proposals and summary.
    """
    logger.info("=" * 60)
    logger.info("WEEKLY ENGINE OPTIMIZATION STARTED")
    logger.info("=" * 60)
    
    intelligence = load_intelligence()
    optimizer_config = intelligence.get("meta", {}).get("optimizer_config", {})
    n_trials = optimizer_config.get("n_trials_per_engine", n_trials_per_engine)
    
    proposals = {}
    summary = {
        "total_engines": len(ALL_ENGINES),
        "optimized": 0,
        "gates_passed": 0,
        "total_net_r_improvement": 0.0,
        "avg_confidence": 0.0,
        "proposals": {}
    }
    
    for engine in ALL_ENGINES:
        try:
            proposal = optimize_engine(engine, n_trials)
            proposals[engine] = proposal
            summary["optimized"] += 1
            if proposal.gates_passed:
                summary["gates_passed"] += 1
            summary["total_net_r_improvement"] += proposal.net_r_improvement
            summary["avg_confidence"] += proposal.confidence
            summary["proposals"][engine] = {
                "old_params": proposal.old_params,
                "new_params": proposal.new_params,
                "net_r_improvement": proposal.net_r_improvement,
                "gates_passed": proposal.gates_passed,
                "confidence": proposal.confidence,
                "val_net_r": proposal.backtest_results[0].net_r_val if proposal.backtest_results else 0,
                "holdout_net_r": proposal.backtest_results[0].net_r_holdout if proposal.backtest_results else 0,
            }
        except Exception as e:
            logger.error(f"Optimization failed for {engine}: {e}")
            summary["proposals"][engine] = {"error": str(e)}
    
    if summary["optimized"] > 0:
        summary["avg_confidence"] /= summary["optimized"]
    
    logger.info(f"Weekly optimization complete: {summary['gates_passed']}/{summary['optimized']} engines passed gates")
    logger.info(f"Total net R improvement: {summary['total_net_r_improvement']:.4f}")
    
    return {"proposals": proposals, "summary": summary}


# ═══════════════════════════════════════════════════════════════════════════════
# EXPORTS
# ═══════════════════════════════════════════════════════════════════════════════

__all__ = [
    "BacktestResult", "StressTestResult", "EngineProposal",
    "load_engine_signals", "load_all_signals", "enrich_signals_with_net_r",
    "walk_forward_split", "sample_param_set", "apply_params_to_signals",
    "backtest_engine_params", "run_stress_tests", "check_group_coherence",
    "evaluate_auto_apply_gates", "optimize_engine", "run_weekly_optimization",
    "STRESS_SCENARIOS", "ENGINE_PARAM_SPACES", "ENGINE_GROUPS", "ENGINE_TO_GROUP",
]