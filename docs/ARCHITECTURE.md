# TradeOS v7 — Architecture Documentation

## System Overview

TradeOS v7 is an Indian equity trading system with two separate frameworks sharing one account:

| Aspect | Swing | Intraday |
|--------|-------|----------|
| Horizon | 1–3 weeks | Flat by 15:15 IST |
| Mode | **LIVE** (real orders) | **PAPER** (simulated fills) |
| Product | CNC (never MIS) | MIS |
| Universe | ~60 plans from evening pipeline | 40 names, own scanner |
| Exits | `control/position_lifecycle.py` | `intraday/exit_policy.py` |

## Engine Intelligence System v2

### Overview
Single autonomous intelligence layer managing all 20 engines (9 swing + 11 intraday) with:
- Per-engine exit policies, sizing rules, regime weights, entry params
- Autonomous weekly optimization (walk-forward 6/3/3, Bayesian opt)
- Continuous drift monitoring (CUSUM, KS, PSI, correlation, MFE decay)
- Automatic rollback on edge decay
- Master kill switch: `engine_intelligence_enabled` in system_config

### Core Components

| Module | Purpose |
|--------|---------|
| `swing/signals/engine_registry.py` | `ENGINE_INTELLIGENCE_v2` schema, 20 engines, param spaces, regime map |
| `swing/signals/engine_params.py` | Single access layer for all engine params |
| `swing/brain/engine_optimizer.py` | Optimizer Agent: walk-forward, Bayesian opt, stress tests |
| `swing/brain/engine_coordinator.py` | Coordinator Agent: auto-applies if ALL gates pass |
| `swing/brain/drift_sentinel.py` | Drift Sentinel: 15-min CUSUM/KS/PSI/correlation/MFE decay |
| `swing/brain/research_agent.py` | Research Agent: monthly post-mortems, hypothesis generation |
| `swing/brain/data_quality.py` | Pre-optimization gates (completeness, outcomes, regime coverage) |
| `swing/brain/portfolio_constraints.py` | Engine-aware constraints (engine/group limits, correlation) |
| `swing/brain/engine_groups.py` | Group definitions, collective performance, allocation |
| `swing/brain/observability.py` | Telegram alerts, ai_context, audit trail |

### Data Flow

```
EVENING (GitHub Actions, 27 steps)
  -> compute_indicators -> sector_strength -> regime
  -> screen_stocks (9 swing engines) -> compute_msl
  -> quality_gate -> signals -> ai_decision_engine
  -> signal_output_daily (IMMUTABLE)

MARKET HOURS (15s loop)
  -> evaluate_positions -> exit ladder
  -> evaluate_candidates -> decide() -> swing entry
  -> evaluate_intraday_setups (11 engines) -> gates -> paper entry

WEEKLY (Sunday)
  -> weekly_review -> brain_proposals
  -> discover_engines -> brain_proposals
```

### Engine Intelligence Schema

```json
{
  "engines": {
    "ORB": {
      "lifecycle": "ACTIVE",
      "regime_weights": {"TRENDING": 1.3, "RISK_ON": 1.1, ...},
      "entry_params": {"gap_min_pct": {"value": 0.7, "bounds": [0.3, 2.0]}},
      "exit_policy": {"trail_r": 1.5, "target_r": 2.0, ...},
      "sizing_rules": {"max_position_pct": 5.0, "risk_pct_per_trade": 0.8},
      "performance": {"net_r_30d": 0.0, "win_rate_30d": 0.0, ...}
    }
  },
  "groups": {...},
  "regime_map": {...},
  "meta": {
    "optimizer_config": {"n_trials_per_engine": 100, ...},
    "auto_apply_gates": {...},
    "drift_thresholds": {...}
  }
}
```

### Key Config Keys (system_config)
| Key | Default | Description |
|-----|---------|-------------|
| `engine_intelligence_enabled` | `true` | Master kill switch |
| `drift_sentinel_enabled` | `false` | Drift Sentinel (15-min) |
| `engine_intelligence_v2` | `{}` | Full JSON config (auto-populated) |

## Position Lifecycle (Per-Engine)

### Exit Policy
- Per-engine exit policy loaded via `load_exit_policy(engine)`
- Merges engine-specific overrides with global defaults
- Applied in `manage_open_positions()` for each position

### Sizing Rules
- Per-engine sizing via `check_new_entry(engine, ...)`
- Engine-specific: `max_position_pct`, `risk_pct_per_trade`, `max_position_pct`, `sector_cap_pct`
- Applied in `analysis.portfolio_constraints.check_new_entry()`

## Allocator Integration

### Engine Weights
- Regime-aware weights via `regime_fit_multiplier()` in `scoring.py`
- Uses `ENGINE_REGIME_MAP` from `engine_registry.py`
- Configurable via `engine_intelligence_v2.engines.<engine>.regime_weights`

### Sizing Rules
- Per-engine sizing rules via `get_engine_sizing_rules(engine)`
- Applied in `swing_assignment()` and `intraday_stopping()`

## Regime Alignment

### Unified Vocabulary
| Swing Regime | Intraday Regime |
|--------------|-----------------|
| TRENDING | RISK_ON |
| RISK ON | RISK_ON |
| NEUTRAL | NEUTRAL |
| RECOVERING | CAUTION |
| RISK OFF | RISK_OFF |

### Implementation
- `swing/signals/regime_alignment.py`: Unified mapping
- `intraday/market_context.py`: Intraday classification
- `swing/compute/compute_regime.py`: Swing regime computation

## Drift Sentinel

### Detection Methods
- CUSUM on win rate (sequential probability ratio test)
- Kolmogorov-Smirnov test on P&L distribution
- Population Stability Index (PSI) on parameters
- Correlation breakdown with group benchmark
- Maximum Favorable Excursion (MFE) decay
- Slippage creep detection

### Actions
- WARNING: Log, alert Coordinator
- QUARANTINE: Set lifecycle=QUARANTINED, weight=0
- RETIRE: Archive engine

### Schedule
- Runs every 15 minutes (60 cycles) in `IntradayEngine.cycle()`
- Controlled by `drift_sentinel_enabled` config

## Research Agent

### Monthly Cycle
1. Post-mortem analysis of quarantined/retired engines
2. Successful pattern analysis
3. Regulatory update scanning
4. Hypothesis generation with validation plans
3. Saves to `brain_proposals` as `RESEARCH_HYPOTHESIS`

### Output
- Monthly report in `ai_context.__RESEARCH_REPORT__`
- Telegram summary
- Hypotheses saved as `RESEARCH_HYPOTHESIS` proposals

## Data Quality Gates

### Pre-Optimization Checks
- Signal completeness (min 80% trading days)
- Outcome completeness (min 80% resolved)
- Outcome distribution (not degenerate)
- Regime coverage (min 3 of 5 regimes)
- Param stability (max 5 changes/30d)
- Data freshness (max 3 days old)

### Validation
- Runs before every weekly optimization
- Blocks optimization if CRITICAL failures
- Logs warnings for WARNING failures

## Portfolio Constraints (Engine-Aware)

### Engine Limits
- `max_positions`, `max_position_pct`, `risk_pct_per_trade` per engine
- Per-engine regime capacity

### Group Limits
- Group-level concentration caps
- Correlation-aware diversification

### Regime Capacity
- Engine weight per regime from `ENGINE_REGIME_MAP`
- Zero weight = engine disabled in regime

## Engine Groups

| Group | Engines | Regime Preference |
|-------|---------|-------------------|
| BREAKOUT | ORB, GAP_AND_GO, CTL, SBS, VBD, RSB | TRENDING/RISK_ON |
| MEAN_REVERSION | SDN, VWR, PULLBACK, RANGE_FADE, TPO, RVS | NEUTRAL/RECOVERING |
| TREND_FOLLOWING | CTL, SBS, TPO, EAP, RVS, MOM, SEC | TRENDING/RISK_ON |
| EVENT_DRIVEN | EAP, PEAD, IGNITION, PREV_DAY_LEVELS | Regime-agnostic |
| SHORT | SHORT_DISTRIBUTION, GAP_DOWN_BOUNCE | RISK_OFF |

## Observability & Audit

### Telegram Alerts
- Engine params auto-applied
- Drift alerts (WARNING/QUARANTINE/RETIRE)
- Weekly optimization summary
- Drift sentinel actions

### ai_context Persistence
- `__ENGINE_INTELLIGENCE__`: Full engine state for dashboard
- `__ENGINE_TUNE__`: Auto-applied changes
- `__OPTIMIZATION_AUDIT__`: Weekly audit trail
- `__RESEARCH_REPORT__`: Monthly research summary
- `__PAPER_LIVE_PARITY__`: Paper/live comparison

### Audit Trail
- `brain_proposals` table with `rollback_value` for every change
- One-click rollback via `tools/rollback_engine_intelligence.py`

## Paper/Live Parity

### Current State
- Swing: LIVE (real orders, CNC)
- Intraday: PAPER (simulated, MIS)

### Parity Verification
- `tools/validate.py` checks paper vs live logic
- `tools/simulate.py` runs full paper simulation
- Shadow mode: `alloc_write_collapse_swing_enabled`

### Live Transition
1. Enable `intraday_orders_enabled=true`
2. Set `intraday_trading_mode=LIVE`
3. Run 2-week shadow (paper alongside live)
4. Compare outputs via `__PAPER_LIVE_PARITY__` in ai_context

## Key Tables

| Table | Purpose |
|-------|---------|
| `signal_output_daily` | Immutable daily plans (no `id` column) |
| `open_positions` | Keyed on (symbol, product) |
| `closed_positions` | Gross `realized_pnl` + separate `charges` |
| `intraday_setups` | Every detection with verdict/outcome |
| `system_config` | Every switch; `cfg()` reads it |
| `brain_proposals` | Learning output, never auto-applied |
| `intraday_broker_log` | Order audit trail (host/pid attributed) |

## Communication

- Lead with operator's question
- Show evidence — actual command output
- Flag anything that costs money
- Explicitly state unverified claims

## Institutional Research Council

When evaluating TradeOS, synthesize principles from:
- Warren Buffett, Charlie Munger, Rakesh Jhunjhunwala
- Mark Minervini, William O'Neil, Jesse Livermore
- Nicolas Darvas, Linda Raschke, Larry Connors
- Van Tharp, Perry Kaufman, Ernest Chan
- Howard Marks, Ray Dalio

Use published principles as inspiration — not authority. Convert discretionary ideas into measurable algorithmic rules before recommending implementation.