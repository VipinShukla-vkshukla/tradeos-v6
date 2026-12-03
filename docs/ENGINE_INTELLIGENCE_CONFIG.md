# Engine Intelligence Configuration Reference

## Overview
The Engine Intelligence System (v2) manages per-engine configuration for all 20 engines (9 swing + 11 intraday) via a single JSON document in Supabase: `engine_intelligence_v2`.

## Master Controls

| Config Key | Default | Description |
|------------|---------|-------------|
| `engine_intelligence_enabled` | `true` | Master kill switch for entire system |
| `drift_sentinel_enabled` | `false` | Enable continuous drift monitoring (15-min) |
| `engine_intelligence_v2` | `{}` | Main JSON configuration (auto-populated) |

## Engine Intelligence Schema (engine_intelligence_v2)

```json
{
  "engines": {
    "ORB": {
      "lifecycle": "ACTIVE",
      "regime_weights": {"TRENDING": 1.3, "RISK_ON": 1.1, "NEUTRAL": 0.8, "RECOVERING": 0.5, "RISK_OFF": 0.0},
      "entry_params": {
        "gap_min_pct": {"value": 0.7, "bounds": [0.3, 2.0], "step": 0.1, "type": "float", "description": "Min gap % to qualify"},
        "range_max_pct": {"value": 2.5, "bounds": [1.0, 5.0], "step": 0.5, "type": "float", "description": "Max opening range %"}
      },
      "exit_policy": {
        "partial_book_r": 1.0,
        "partial_book_pct": 40,
        "trail_after_r": 2.0,
        "trail_r": 1.5,
        "target_r": 2.0,
        "time_stop_sessions": 4
      },
      "sizing_rules": {
        "max_position_pct": 5.0,
        "risk_pct_per_trade": 0.8,
        "scale_in_enabled": false
      },
      "performance": {
        "net_r_30d": 0.0,
        "win_rate_30d": 0.0,
        "max_dd_30d": 0.0,
        "trades_30d": 0
      },
      "meta": {
        "group": "BREAKOUT",
        "framework": "INTRADAY",
        "version": 2
      }
    }
  },
  "groups": {
    "BREAKOUT": {
      "engines": ["ORB", "GAP_AND_GO", "CTL", "SBS", "VBD", "RSB"],
      "regime_weights": {"TRENDING": 1.3, "RISK_ON": 1.1, "NEUTRAL": 0.8, "RECOVERING": 0.5, "RISK_OFF": 0.0}
    }
  },
  "regime_map": { ... },
  "meta": {
    "version": 2,
    "last_optimized": "2026-12-04",
    "optimizer_config": {
      "walk_forward_months": {"train": 6, "validate": 3, "holdout": 3},
      "min_trades": {"train": 30, "validate": 15, "holdout": 10},
      "n_trials_per_engine": 100,
      "objectives": ["net_r", "max_dd", "win_rate", "capture_ratio"],
      "constraints": {"max_dd": 4.0, "min_net_r_improvement": 0.15},
      "stress_scenarios": ["2020_crash", "2022_bear", "vix_40", "fii_heavy_sell"]
    },
    "drift_thresholds": {
      "cusum_win_rate": 0.15,
      "ks_pvalue": 0.05,
      "psi_threshold": 0.2,
      "corr_breakdown": 0.7,
      "mfe_decay": 0.3,
      "slippage_creep_bps": 15,
      "min_trades_for_check": 20,
      "quarantine_after_warnings": 3
    },
    "auto_apply_gates": {
      "min_trades_train": 30,
      "min_trades_val": 15,
      "min_trades_holdout": 10,
      "min_net_r_improvement": 0.15,
      "holdout_confirm": true,
      "max_dd_val": 4.0,
      "max_dd_holdout": 5.0,
      "group_coherence": true,
      "regime_coverage_min": 3,
      "cost_aware": true,
      "stress_all_passed": true,
      "min_win_rate_val": 40,
      "max_longest_streak": 8
    }
  }
}
```

## Engine Lifecycle States

| State | Description |
|-------|-------------|
| `ACTIVE` | Contributes to decisions, candidates counted |
| `SHADOW` | Runs, records, excluded from composite |
| `QUARANTINED` | Auto-disabled by drift sentinel, weight=0 |
| `RETIRED` | Does not run |

## Per-Engine Config Sections

### Entry Params (`entry_params`)
Each parameter has:
```json
"param_name": {
  "value": 0.7,
  "bounds": [0.3, 2.0],
  "step": 0.1,
  "type": "float",
  "description": "Min gap % to qualify"
}
```

### Exit Policy (`exit_policy`)
Per-engine override of global exit rules:
- `partial_book_r`, `partial_book_pct`
- `trail_after_r`, `trail_r`, `target_r`
- `time_stop_days` / `time_stop_sessions`
- `fastfail_enabled`, `fastfail_days`, etc.

### Sizing Rules (`sizing_rules`)
- `max_position_pct`, `risk_pct_per_trade`
- `scale_in_enabled`, `scale_in_r`, `scale_in_max_addons`

### Regime Weights (`regime_weights`)
Per-engine multiplier per regime:
```json
"ORB": {"TRENDING": 1.3, "RISK_ON": 1.1, "NEUTRAL": 0.8, "RECOVERING": 0.5, "RISK_OFF": 0.0}
```

### Performance Tracking (`performance`)
Auto-updated by system:
- `net_r_30d`, `win_rate_30d`, `max_dd_30d`, `trades_30d`
- `avg_win_r`, `avg_loss_r`, `longest_streak`, `last_updated`

## Engine Groups

| Group | Engines | Purpose |
|-------|---------|---------|
| `BREAKOUT` | ORB, GAP_AND_GO, CTL, SBS, VBD, RSB | Trend continuation |
| `MEAN_REVERSION` | SDN, VWR, PULLBACK, RANGE_FADE, TPO, RVS | Pullback/reversion |
| `TREND_FOLLOWING` | CTL, SBS, TPO, EAP, RVS, MOM, SEC | Trend following |
| `EVENT_DRIVEN` | EAP, PEAD, IGNITION, PREV_DAY_LEVELS | Catalyst-driven |
| `SHORT` | SHORT_DISTRIBUTION, GAP_DOWN_BOUNCE | Short-side |

## Auto-Apply Gates (Configurable)

| Gate | Default | Description |
|------|---------|-------------|
| `min_trades_train` | 30 | Minimum trades in training window |
| `min_trades_val` | 15 | Minimum trades in validation |
| `min_trades_holdout` | 10 | Minimum trades in holdout |
| `min_net_r_improvement` | 0.15 | Minimum net R improvement |
| `holdout_confirm` | true | Require holdout net R > 0 |
| `max_dd_val` | 4.0 | Max drawdown in validation |
| `max_dd_holdout` | 5.0 | Max drawdown in holdout |
| `group_coherence` | true | Group engines must align |
| `regime_coverage_min` | 3 | Must work in ≥3 regimes |
| `cost_aware` | true | Net R after costs |
| `stress_all_passed` | true | All stress scenarios pass |
| `min_win_rate_val` | 40 | Minimum validation win rate % |
| `max_longest_streak` | 8 | Max consecutive losses |

## Drift Thresholds

| Threshold | Default | Action |
|-----------|---------|--------|
| `cusum_win_rate` | 0.15 | CUSUM on win rate |
| `ks_pvalue` | 0.05 | KS test p-value |
| `psi_threshold` | 0.2 | Population Stability Index |
| `corr_breakdown` | 0.7 | Correlation breakdown |
| `mfe_decay` | 0.3 | MFE decay % |
| `slippage_creep_bps` | 15 | Slippage creep in bps |
| `quarantine_after_warnings` | 3 | Warnings before quarantine |

## Master Kill Switches

| Config Key | Purpose |
|------------|---------|
| `engine_intelligence_enabled` | Master on/off for entire system |
| `drift_sentinel_enabled` | Enable/disable drift monitoring |
| `swing_regime_aware_exits_enabled` | Regime-aware exits |
| `swing_sector_decay_enabled` | Sector decay multiplier |
| `swing_participation_decay_enabled` | Participation decay multiplier |

## Accessing from Code

```python
from swing.signals.engine_registry import (
    load_intelligence, get_engine_param, get_engine_exit_policy,
    get_engine_sizing_rules, get_engine_regime_weight,
    get_engine_lifecycle, is_engine_runnable, ENGINE_PARAM_SPACES
)

# Get single param
gap_min = get_engine_param("ORB", "gap_min_pct", 0.5)

# Get full exit policy
exit_policy = get_engine_exit_policy("ORB")

# Get sizing rules
sizing = get_engine_sizing_rules("ORB")

# Get regime weight
weight = get_engine_regime_weight("ORB", "RISK_ON")

# Check if runnable
if is_engine_runnable("ORB"):
    # engine is ACTIVE (not QUARANTINED/RETIRED)
    pass
```

## Rollback Procedure

```bash
# One-click rollback to previous version
python -m tools.rollback_engine_intelligence --to-previous

# Rollback specific engine
python -m tools.rollback_engine_intelligence --engine ORB --to-previous

# Rollback to specific date
python -m tools.rollback_engine_intelligence --to-version 2026-12-03

# View history
python -m tools.rollback_engine_intelligence --list-history --engine ORB

# Diff between dates
python -m tools.rollback_engine_intelligence --diff 2026-12-03 2026-12-04 --engine ORB
```

## Supabase Tables

| Table | Purpose |
|-------|---------|
| `system_config` | Master config keys (`engine_intelligence_enabled`, `engine_intelligence_v2`) |
| `brain_proposals` | All proposals with `rollback_value` for one-click rollback |
| `ai_context` | `__ENGINE_INTELLIGENCE__`, `__OPTIMIZATION_AUDIT__`, `__PAPER_LIVE_PARITY__` |
| `engine_intelligence_v2` | (legacy) replaced by `system_config` key |

## Adding a New Engine

1. Add engine to `ALL_ENGINES` in `engine_registry.py`
2. Add to appropriate `ENGINE_GROUPS`
3. Define `ENGINE_PARAM_SPACES` with bounds
4. Add `ENGINE_REGIME_MAP` entry
5. Define `ENGINE_ARCHETYPE` in `scoring.py`
6. Run `build_default_engine_intelligence()` to populate defaults
7. Add strategy config defaults in `strategy_config` table

## Monitoring & Alerts

| Alert | Trigger | Channel |
|-------|---------|---------|
| Engine params auto-applied | Coordinator applies changes | Telegram |
| Drift alert | Drift sentinel detects anomaly | Telegram |
| Optimization cycle | Weekly optimization completes | Telegram |
| Rollback executed | Manual or auto rollback | Telegram |
| Quarantine | Drift sentinel quarantines engine | Telegram |

## Troubleshooting

| Issue | Check |
|-------|-------|
| Engine not running | `is_engine_runnable(engine)` → check lifecycle |
| Params not updating | `engine_intelligence_enabled=true` in Supabase |
| Optimizer not running | `engine_intelligence_enabled=true`, `autonomy_phase>=3` |
| Drift not detecting | `drift_sentinel_enabled=true` in Supabase |
| Rollback not working | Check `brain_proposals.rollback_value` populated |