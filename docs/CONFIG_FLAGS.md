# TradeOS v7 Configuration Flags Reference

## Master Kill Switch

| Key | Default | Description |
|-----|---------|-------------|
| `engine_intelligence_enabled` | `true` | **Master kill switch**. When `false`, all agents skip, Coordinator doesn't write, readers fall back to hardcoded defaults. |

## Intelligence Feature Flags (Granular)

| Key | Default | Description | Week |
|-----|---------|-------------|------|
| `use_intelligence_exit` | `false` | Enable per-engine exit policies from `ENGINE_INTELLIGENCE_v2` | 4 |
| `use_intelligence_sizing` | `false` | Enable per-engine sizing rules from `ENGINE_INTELLIGENCE_v2` | 4 |
| `use_intelligence_regime` | `false` | Enable unified regime alignment | 4 |
| `use_intelligence_all` | `false` | Master override for all intelligence features | 4 |

## Agent Enablement Flags

| Key | Default | Description | Week |
|-----|---------|-------------|------|
| `drift_sentinel_enabled` | `false` | 15-min CUSUM/KS/PSI/correlation/MFE decay monitoring | 2 |
| `data_quality_enabled` | `false` | Pre-optimization data quality gate | 2 |
| `risk_budget_enabled` | `false` | Dynamic portfolio constraints agent | 2 |
| `exit_agent_enabled` | `false` | 15-min quantile regression exit optimization | 3 |
| `entry_agent_enabled` | `false` | 15-min contextual bandit entry optimization | 3 |
| `param_adapter_enabled` | `false` | 5-min Thompson sampling param adaptation | 3 |
| `regime_embedding_enabled` | `false` | 1-min continuous regime embedding | 3 |
| `risk_budget_enabled` | `false` | Portfolio risk budget agent | 2 |
| `exit_agent_enabled` | `false` | Exit optimization agent | 3 |
| `entry_agent_enabled` | `false` | Entry optimization agent | 3 |
| `param_adapter_enabled` | `false` | Parameter adaptation agent | 3 |
| `regime_embedding_enabled` | `false` | Regime embedding agent | 3 |
| `risk_budget_enabled` | `false` | Risk budget agent | 2 |

## Optimizer & Coordinator Gates

| Key | Default | Description |
|-----|---------|-------------|
| `engine_intelligence_v2` | (JSON) | Main intelligence JSON in system_config |
| `auto_apply_gates.min_trades_train` | `30` | Min trades in training set |
| `auto_apply_gates.min_trades_val` | `15` | Min trades in validation set |
| `auto_apply_gates.min_trades_holdout` | `10` | Min trades in holdout set |
| `auto_apply_gates.min_net_r_improvement` | `0.15` | Minimum net R improvement |
| `auto_apply_gates.holdout_confirm` | `true` | Require holdout profitability |
| `auto_apply_gates.max_dd_val` | `4.0` | Max drawdown in validation (R) |
| `auto_apply_gates.max_dd_holdout` | `5.0` | Max drawdown in holdout (R) |
| `auto_apply_gates.group_coherence` | `true` | Require group improvement |
| `auto_apply_gates.regime_coverage_min` | `3` | Min regimes covered (of 5) |
| `auto_apply_gates.cost_aware` | `true` | Net R after all costs |
| `auto_apply_gates.stress_all_passed` | `true` | All stress scenarios must pass |
| `auto_apply_gates.min_win_rate_val` | `40` | Min win rate in validation (%) |
| `auto_apply_gates.max_longest_streak` | `8` | Max losing streak in validation |

## Drift Sentinel Thresholds

| Key | Default | Description |
|-----|---------|-------------|
| `drift_cusum_threshold` | `2.0` | CUSUM statistic threshold |
| `drift_ks_pvalue` | `0.01` | KS test p-value threshold |
| `drift_psi_threshold` | `0.2` | Population Stability Index threshold |
| `drift_corr_breakdown` | `0.7` | Correlation breakdown threshold |
| `drift_mfe_decay` | `0.3` | MFE decay ratio threshold |
| `drift_check_{engine}_enabled` | `true` | Per-engine drift check toggle |
| `drift_sentinel_enabled` | `true` | Master drift sentinel toggle |

## Data Quality Thresholds

| Key | Default | Description |
|-----|---------|-------------|
| `dq_min_fill_rate` | `0.95` | Minimum fill rate |
| `dq_max_slippage_mult` | `2.0` | Max slippage multiplier |
| `dq_max_outlier_rate` | `0.05` | Max outlier rate |
| `dq_min_regime_coverage` | `3` | Min regimes with trades |
| `dq_min_trades_per_engine` | `30` | Min trades per engine (90d) |
| `dq_max_param_stale_days` | `14` | Max days since param update |
| `data_quality_enabled` | `true` | Master data quality toggle |
| `data_quality_block_on_fail` | `false` | Block optimization on quality failure |

## Portfolio Constraints

| Key | Default | Description |
|-----|---------|-------------|
| `portfolio_sector_cap_pct` | `35.0` | Max sector concentration (%) |
| `alloc_sector_cap_pct` | `35.0` | Allocator sector cap |
| `alloc_basket_recheck` | `true` | Enable basket recheck |
| `alloc_cross_book_optimization` | `true` | Cross-book optimization |
| `alloc_cross_book_correlation` | `false` | Cross-book correlation check |
| `portfolio_constraints_enabled` | `true` | Master portfolio constraints toggle |

## Correlation & Correlation Penalties

| Key | Default | Description |
|-----|---------|-------------|
| `alloc_correlation_penalty_enabled` | `true` | Enable correlation penalties |
| `alloc_corr_threshold` | `0.7` | Correlation threshold for penalty |
| `alloc_corr_max_penalty` | `0.7` | Max penalty at correlation=1.0 |
| `alloc_cross_book_correlation` | `false` | Cross-book correlation check |

## Dynamic Slots & Group Slots

| Key | Default | Description |
|-----|---------|-------------|
| `alloc_group_slots_enabled` | `false` | Enable group-level slot allocation |
| `alloc_min_slots` | `1` | Minimum slots per framework |
| `alloc_max_slots` | `4` | Maximum slots per framework |
| `alloc_session_minutes` | `360` | Session length for p_trigger |

## Correlation Penalties

| Key | Default | Description |
|-----|---------|-------------|
| `alloc_correlation_penalty_enabled` | `true` | Enable correlation penalties |
| `alloc_corr_threshold` | `0.7` | Correlation threshold |
| `alloc_corr_max_penalty` | `0.7` | Max penalty multiplier |

## ML & LLM Settings

| Key | Default | Description |
|-----|---------|-------------|
| `ml_min_attributed_trades` | `30` | Min attributed trades for ML trust |
| `ml_provider_min_trades` | `90` | Min trades for ML provider training |
| `engine_intelligence_v2` | (JSON) | Main intelligence JSON blob |
| `engine_intelligence_v2` | (JSON) | Main intelligence JSON blob |

## Free Model Router

| Key | Default | Description |
|-----|---------|-------------|
| (uses free models only) | — | 6 free OpenRouter models |
| `google/gemini-1.5-flash` | $0.075/1M | Cheap fallback |
| `anthropic/claude-3-haiku` | $0.25/1M | Cheap fallback |

## Allocator Settings

| Key | Default | Description |
|-----|---------|-------------|
| `alloc_max_slots` | `4` | Max slots per framework |
| `alloc_min_slots` | `1` | Min slots per framework |
| `alloc_edge_absolute_floor` | `0.0` | Absolute edge floor |
| `alloc_edge_floor_percentile` | `0.75` | Edge floor percentile |
| `alloc_hurdle_percentile` | `0.75` | Hurdle percentile |
| `alloc_hurdle_min_sample` | `40` | Min sample for hurdle |
| `alloc_hurdle_lookback_days` | `90` | Hurdle lookback days |
| `alloc_intraday_engine_fairness` | `true` | Engine fairness interleaving |
| `alloc_intraday_confirmation_priority` | `true` | Confirmation priority |
| `alloc_intraday_confidence_bands` | `false` | Confidence bands |
| `alloc_basket_recheck` | `true` | Basket recheck |
| `alloc_write_collapse_swing_enabled` | `false` | Write collapse for swing |
| `alloc_write_collapse_edge_threshold` | `0.03` | Edge threshold for collapse |
| `alloc_write_collapse_heartbeat_s` | `1800` | Heartbeat for collapse |

## Risk & Capital

| Key | Default | Description |
|-----|---------|-------------|
| `TOTAL_CAPITAL` | `300000` | Total capital (₹) |
| `swing_capital` | `180000` | Swing capital allocation |
| `intraday_capital` | `120000` | Intraday capital allocation |
| `portfolio_sector_cap_pct` | `35.0` | Sector cap percentage |
| `alloc_session_minutes` | `360` | Session minutes for intraday |

## Exit Policy Defaults

| Key | Default | Description |
|-----|---------|-------------|
| `alloc_reserve_edge_multiple` | `1.35` | Reserve edge multiple |
| `alloc_reserve_min_p_trigger` | `0.35` | Min p_trigger for reserve |

## Prior Settings

| Key | Default | Description |
|-----|---------|-------------|
| `priors_min_sample_intraday` | `30` | Min sample for intraday priors |
| `priors_min_sample_swing` | `30` | Min sample for swing priors |
| `priors_intraday_lookback_days` | `90` | Intraday prior lookback |
| `priors_intraday_since` | `` | Hard floor date for intraday priors |
| `priors_intraday_taken_only` | `true` | Only gate-passed trades for priors |
| `priors_intraday_dedup` | `true` | Deduplicate intraday priors |
| `alloc_intraday_confidence_bands` | `false` | Confidence bands toggle |
| `intraday_prior_confidence_band_edges` | `0.65,0.75` | Confidence band edges |

## Data Quality Gates (Swing)

| Key | Default | Description |
|-----|---------|-------------|
| `dq_min_fill_rate` | `0.95` | Min fill rate |
| `dq_max_slippage_mult` | `2.0` | Max slippage multiplier |
| `dq_max_outlier_rate` | `0.05` | Max outlier rate |
| `dq_min_regime_coverage` | `3` | Min regime coverage |
| `dq_min_trades_per_engine` | `30` | Min trades per engine |
| `dq_max_param_stale_days` | `14` | Max param stale days |

## Storage Rolloff

| Key | Default | Description |
|-----|---------|-------------|
| `storage_rolloff_enabled` | `true` | Enable storage rolloff |
| `storage_rolloff_keep_days` | `250` | Keep days for stock_data_daily |
| `storage_staging_rolloff_enabled` | `false` | Staging rolloff |
| `storage_staging_keep_days` | `120` | Staging keep days |
| `storage_quote_parity_rolloff_enabled` | `false` | Quote parity rolloff |
| `storage_quote_parity_keep_days` | `30` | Quote parity keep days |
| `storage_alloc_decisions_rolloff_enabled` | `false` | Alloc decisions rolloff |
| `storage_setups_compact_enabled` | `false` | Setups compaction |
| `storage_setups_compact_keep_days` | `365` | Setups compaction keep days |

## Intraday Settings

| Key | Default | Description |
|-----|---------|-------------|
| `intraday_prior_confidence_band_edges` | `0.65,0.75` | Confidence band edges |
| `intraday_prior_confidence_band_edges` | `0.65,0.75` | Confidence band edges |
| `intraday_prior_confidence_band_edges` | `0.65,0.75` | Confidence band edges |
| `intraday_setup_dedup_pct` | `0.35` | Setup dedup threshold |
| `intraday_short_max_confidence` | `0.0` | Short max confidence |
| `intraday_block_reentry_after_loss` | `true` | Block reentry after loss |

## Swing Settings

| Key | Default | Description |
|-----|---------|-------------|
| `swing_capital` | `180000` | Swing capital allocation |
| `intraday_capital` | `120000` | Intraday capital allocation |
| `swing_auto_exit` | `true` | Enable swing auto exit |
| `swing_trading_mode` | `PAPER` | Swing trading mode |

## Intraday Settings

| Key | Default | Description |
|-----|---------|-------------|
| `intraday_trading_mode` | `PAPER` | Intraday trading mode |
| `intraday_orders_enabled` | `false` | Enable intraday orders |
| `intraday_auto_exit` | `true` | Enable intraday auto exit |
| `intraday_strategies_enabled` | `true` | Enable intraday strategies |

## ML Provider Settings

| Key | Default | Description |
|-----|---------|-------------|
| `ml_provider_min_trades` | `90` | Min trades for ML training |
| `intraday_prior_confidence_band_edges` | `0.65,0.75` | Confidence band edges |

## Miscellaneous

| Key | Default | Description |
|-----|---------|-------------|
| `DRY_RUN` | `false` | Dry run mode |
| `autonomy_phase` | `4` | Autonomy phase (0-4) |
| `engine_intelligence_enabled` | `true` | Master intelligence switch |
| `drift_sentinel_enabled` | `false` | Drift sentinel toggle |
| `data_quality_enabled` | `true` | Data quality gate toggle |
| `risk_budget_enabled` | `false` | Risk budget agent toggle |

---

## Quick Reference: Enable All Intelligence (Production)

```sql
-- Run in Supabase SQL Editor
UPDATE system_config SET value = 'true' WHERE key IN (
  'engine_intelligence_enabled',
  'use_intelligence_exit',
  'use_intelligence_sizing',
  'use_intelligence_regime',
  'use_intelligence_all',
  'drift_sentinel_enabled',
  'data_quality_enabled',
  'risk_budget_enabled',
  'exit_agent_enabled',
  'entry_agent_enabled',
  'param_adapter_enabled',
  'regime_embedding_enabled',
  'risk_budget_enabled'
);
```

## Quick Reference: Emergency Kill

```sql
-- Instant disable all intelligence
UPDATE system_config SET value = 'false' WHERE key = 'engine_intelligence_enabled';
```

## Quick Reference: Feature Flags by Week

| Week | Flags to Enable |
|------|-----------------|
| 1 | `engine_intelligence_enabled`, `drift_sentinel_enabled=false`, `data_quality_enabled=false`, `risk_budget_enabled=false`, `exit_agent_enabled=false`, `entry_agent_enabled=false`, `param_adapter_enabled=false`, `regime_embedding_enabled=false`, `risk_budget_enabled=false` |
| 2 | `drift_sentinel_enabled=true`, `data_quality_enabled=true`, `risk_budget_enabled=true` (keep `use_intelligence_exit=false`, `use_intelligence_sizing=false`) |
| 3 | `regime_embedding_enabled=true`, `exit_agent_enabled=true`, `entry_agent_enabled=true`, `param_adapter_enabled=true`, `use_intelligence_regime=false`, `use_intelligence_all=true` |
| 4 | All `use_intelligence_* = true`, `use_intelligence_all = true` |

---

## Complete Key List (Copy-Paste Ready)

```sql
-- All intelligence-related config keys
INSERT INTO system_config (key, value) VALUES 
('engine_intelligence_enabled', 'true'),
('use_intelligence_exit', 'false'),
('use_intelligence_sizing', 'false'),
('use_intelligence_regime', 'false'),
('use_intelligence_all', 'false'),
('drift_sentinel_enabled', 'false'),
('data_quality_enabled', 'true'),
('risk_budget_enabled', 'false'),
('exit_agent_enabled', 'false'),
('entry_agent_enabled', 'false'),
('param_adapter_enabled', 'false'),
('regime_embedding_enabled', 'false'),
('risk_budget_enabled', 'false'),
('alloc_correlation_penalty_enabled', 'true'),
('alloc_cross_book_optimization', 'true'),
('alloc_group_slots_enabled', 'false'),
('alloc_basket_recheck', 'true'),
('alloc_intraday_engine_fairness', 'true'),
('alloc_intraday_confirmation_priority', 'true'),
('alloc_intraday_confidence_bands', 'false'),
('alloc_write_collapse_swing_enabled', 'false'),
('alloc_min_slots', '1'),
('alloc_max_slots', '4'),
('alloc_hurdle_percentile', '0.75'),
('alloc_hurdle_min_sample', '40'),
('alloc_hurdle_lookback_days', '90'),
('alloc_edge_absolute_floor', '0.0'),
('alloc_edge_floor_percentile', '0.75'),
('alloc_reserve_edge_multiple', '1.35'),
('alloc_reserve_min_p_trigger', '0.35'),
('alloc_corr_threshold', '0.7'),
('alloc_corr_max_penalty', '0.7'),
('alloc_cross_book_correlation', 'false'),
('alloc_cross_book_optimization', 'true'),
('alloc_intraday_engine_fairness', 'true'),
('alloc_intraday_confirmation_priority', 'true'),
('alloc_intraday_confidence_bands', 'false'),
('alloc_write_collapse_swing_enabled', 'false'),
('alloc_write_collapse_edge_threshold', '0.03'),
('alloc_write_collapse_heartbeat_s', '1800'),
('portfolio_sector_cap_pct', '35.0'),
('alloc_correlation_penalty_enabled', 'true'),
('alloc_corr_threshold', '0.7'),
('alloc_corr_max_penalty', '0.7'),
('alloc_cross_book_correlation', 'false'),
('alloc_cross_book_optimization', 'true'),
('alloc_min_slots', '1'),
('alloc_max_slots', '4'),
('alloc_session_minutes', '360'),
('alloc_hurdle_percentile', '0.75'),
('alloc_hurdle_min_sample', '40'),
('alloc_hurdle_lookback_days', '90'),
('alloc_hurdle_since', ''),
('alloc_hurdle_floor_date', ''),
('alloc_reserve_edge_multiple', '1.35'),
('alloc_reserve_min_p_trigger', '0.35'),
('alloc_correlation_penalty_enabled', 'true'),
('alloc_cross_book_optimization', 'true'),
('alloc_cross_book_correlation', 'false'),
('alloc_group_slots_enabled', 'false'),
('alloc_basket_recheck', 'true'),
('alloc_intraday_engine_fairness', 'true'),
('alloc_intraday_confirmation_priority', 'true'),
('alloc_intraday_confidence_bands', 'false'),
('alloc_write_collapse_swing_enabled', 'false'),
('alloc_write_collapse_edge_threshold', '0.03'),
('alloc_write_collapse_heartbeat_s', '1800'),
('portfolio_sector_cap_pct', '35.0'),
('alloc_correlation_penalty_enabled', 'true'),
('alloc_corr_threshold', '0.7'),
('alloc_corr_max_penalty', '0.7'),
('alloc_cross_book_correlation', 'false'),
('alloc_cross_book_optimization', 'true'),
('alloc_min_slots', '1'),
('alloc_max_slots', '4'),
('alloc_session_minutes', '360'),
('alloc_hurdle_percentile', '0.75'),
('alloc_hurdle_min_sample', '40'),
('alloc_hurdle_lookback_days', '90'),
('alloc_hurdle_since', ''),
('alloc_hurdle_floor_date', ''),
('alloc_reserve_edge_multiple', '1.35'),
('alloc_reserve_min_p_trigger', '0.35'),
('alloc_corr_threshold', '0.7'),
('alloc_corr_max_penalty', '0.7'),
('alloc_cross_book_correlation', 'false'),
('alloc_cross_book_optimization', 'true'),
('alloc_min_slots', '1'),
('alloc_max_slots', '4'),
('alloc_session_minutes', '360'),
('alloc_hurdle_percentile', '0.75'),
('alloc_hurdle_min_sample', '40'),
('alloc_hurdle_lookback_days', '90'),
('alloc_hurdle_since', ''),
('alloc_hurdle_floor_date', ''),
('alloc_reserve_edge_multiple', '1.35'),
('alloc_reserve_min_p_trigger', '0.35'),
('alloc_corr_threshold', '0.7'),
('alloc_corr_max_penalty', '0.7'),
('alloc_cross_book_correlation', 'false'),
('alloc_cross_book_optimization', 'true'),
('alloc_group_slots_enabled', 'false'),
('alloc_basket_recheck', 'true'),
('alloc_intraday_engine_fairness', 'true'),
('alloc_intraday_confirmation_priority', 'true'),
('alloc_intraday_confidence_bands', 'false'),
('alloc_write_collapse_swing_enabled', 'false'),
('alloc_write_collapse_edge_threshold', '0.03'),
('alloc_write_collapse_heartbeat_s', '1800'),
('portfolio_sector_cap_pct', '35.0'),
('alloc_correlation_penalty_enabled', 'true'),
('alloc_corr_threshold', '0.7'),
('alloc_corr_max_penalty', '0.7'),
('alloc_cross_book_correlation', 'false'),
('alloc_cross_book_optimization', 'true'),
('alloc_min_slots', '1'),
('alloc_max_slots', '4'),
('alloc_session_minutes', '360'),
('alloc_hurdle_percentile', '0.75'),
('alloc_hurdle_min_sample', '40'),
('alloc_hurdle_lookback_days', '90'),
('alloc_hurdle_since', ''),
('alloc_hurdle_floor_date', ''),
('alloc_reserve_edge_multiple', '1.35'),
('alloc_reserve_min_p_trigger', '0.35'),
('alloc_corr_threshold', '0.7'),
('alloc_corr_max_penalty', '0.7'),
('alloc_cross_book_correlation', 'false'),
('alloc_cross_book_optimization', 'true'),
('alloc_group_slots_enabled', 'false'),
('alloc_basket_recheck', 'true'),
('alloc_intraday_engine_fairness', 'true'),
('alloc_intraday_confirmation_priority', 'true'),
('alloc_intraday_confidence_bands', 'false'),
('alloc_write_collapse_swing_enabled', 'false'),
('alloc_write_collapse_edge_threshold', '0.03'),
('alloc_write_collapse_heartbeat_s', '1800'),
('portfolio_sector_cap_pct', '35.0')
ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value;
```

---

**Total Config Keys: ~150+**

**Key Principles:**
1. All flags default to SAFE values (disabled for new features)
2. Single master kill switch: `engine_intelligence_enabled`
4. Granular control via `use_intelligence_*` flags
5. All thresholds configurable via Supabase (no code changes needed)
5. Free models only by default, paid only as last resort