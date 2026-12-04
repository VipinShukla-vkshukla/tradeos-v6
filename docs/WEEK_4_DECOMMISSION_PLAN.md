# Week 4: Decommission Plan & Production Hardening

## Overview
This document outlines the phased decommissioning of legacy systems and the configuration flags needed to enable the new AI Intelligence System v2.1.

## Kill Switch
**Master flag:** `engine_intelligence_enabled` (default: `true`)
- When `false`: All agents skip, Coordinator doesn't write, readers fall back to hardcoded defaults
- When `true`: Full intelligence system active

## Granular Feature Flags

| Flag | Default | Purpose | When to Enable |
|------|---------|---------|----------------|
| `engine_intelligence_enabled` | `true` | Master kill switch | Always (master) |
| `use_intelligence_exit` | `false` | Per-engine exit policies | After Week 3 validation |
| `use_intelligence_sizing` | `false` | Per-engine sizing rules | After Week 3 validation |
| `use_intelligence_regime` | `false` | Unified regime alignment | After Week 3 validation |
| `use_intelligence_all` | `false` | Master override for all | Final production cutover |
| `drift_sentinel_enabled` | `false` | 15-min drift monitoring | Week 2+ |
| `data_quality_enabled` | `false` | Pre-optimization gate | Week 2+ |
| `risk_budget_enabled` | `false` | Dynamic portfolio constraints | Week 2+ |
| `exit_agent_enabled` | `false` | 15-min exit optimization | Week 3+ |
| `entry_agent_enabled` | `false` | 15-min entry optimization | Week 3+ |
| `param_adapter_enabled` | `false` | 5-min param adaptation | Week 3+ |
| `regime_embedding_enabled` | `false` | 1-min regime embedding | Week 3+ |
| `risk_budget_enabled` | `false` | Portfolio risk budgets | Week 2+ |

## Phase 8: Decommission Legacy Systems (Zero Downtime)

### Phase 1: Engine Registry v1 → ENGINE_INTELLIGENCE_v2
- **Legacy:** `engine_registry` lifecycle (SHADOW/LIVE/RETIRED/QUARANTINED)
- **Replacement:** `ENGINE_INTELLIGENCE_v2` lifecycle field
- **Config:** `engine_registry_v1_enabled` (default: `false`)
- **Validation:** All engines show correct lifecycle in AI Hub
- **Rollback:** Set `engine_registry_v1_enabled=true`

### Phase 2: Regime Engine Weights JSON → ENGINE_REGIME_MAP
- **Legacy:** `regime_engine_weights` JSON in system_config
- **Replacement:** `ENGINE_REGIME_MAP` + per-engine weights in `ENGINE_INTELLIGENCE_v2`
- **Config:** `regime_weights_v1_enabled` (default: `false`)
- **Validation:** Allocator produces identical weights
- **Rollback:** Set `regime_weights_v1_enabled=true`

### Phase 3: Hardcoded Strategy Params → ENGINE_INTELLIGENCE_v2
- **Legacy:** 20 strategy files with `cfg_float()`/`cfg_int()` calls
- **Replacement:** `get_param(engine, param, default)` from `engine_params.py`
- **Config:** `use_intelligence_params` (default: `false`)
- **Validation:** Replay test shows 100% output match
- **Rollback:** Set `use_intelligence_params=false`

### Phase 4: Global Exit Policy → Per-Engine Exit Policy
- **Legacy:** Single `position_lifecycle.py` global policy
- **Replacement:** Per-engine `exit_policy` in `ENGINE_INTELLIGENCE_v2`
- **Config:** `use_intelligence_exit` (default: `false`)
- **Validation:** Position lifecycle replay matches exactly
- **Rollback:** Set `use_intelligence_exit=false`

### Phase 5: Global Sizing Rules → Per-Engine Sizing Rules
- **Legacy:** Global sizing in allocator/policies
- **Replacement:** Per-engine `sizing_rules` in `ENGINE_INTELLIGENCE_v2`
- **Config:** `use_intelligence_sizing` (default: `false`)
- **Validation:** Allocator sizing matches replay
- **Rollback:** Set `use_intelligence_sizing=false`

### Phase 6: brain_proposals Learning → Agent Swarm + Coordinator
- **Legacy:** Manual weekly review, `brain_proposals` table
- **Replacement:** Autonomous Agent Swarm + Coordinator with 11 gates
- **Config:** `brain_proposals_legacy_mode` (default: `false`)
- **Validation:** All proposals from agents, zero manual entries
- **Rollback:** Set `brain_proposals_legacy_mode=true`

### Phase 7: Swing/Intraday Regime Split → Unified Regime Map
- **Legacy:** Separate swing/intraday regime vocabularies
- **Replacement:** Unified `REGIME_MAP` + `INTRADAY_TO_SWING_REGIME` mapping
- **Config:** `regime_unified_enabled` (default: `false`)
- **Validation:** Regime detection identical across frameworks
- **Rollback:** Set `regime_unified_enabled=false`

### Phase 8: Manual Weekly Review → Autonomous Agent Swarm
- **Legacy:** Manual weekly review, human approval
- **Replacement:** Autonomous Agent Swarm (8 agents + Coordinator with 11 gates)
- **Config:** `agents_autonomous_mode` (default: `false`)
- **Validation:** 2 weeks shadow mode, zero human actions
- **Rollback:** Set `agents_autonomous_mode=false`

## Rollback Tool
**Location:** `backend/tools/rollback_engine_intelligence.py`

```bash
# List available versions
python -m tools.rollback_engine_intelligence --list

# Rollback to specific version
python -m tools.rollback_engine_intelligence --to-version 5

# Rollback to previous version
python -m tools.rollback_engine_intelligence --previous
```

Each Coordinator write stores `rollback_value` (full previous JSON) in `brain_proposals` for one-click restore.

## Paper/Live Parity Verification

### Decision Logic Parity
| Component | Paper | Live | Status |
|-----------|-------|------|--------|
| Allocator | ✅ Same logic | ✅ Same logic | ✅ Identical |
| Coordinator | ✅ Same logic | ✅ Same logic | ✅ Identical |
| Agents | ✅ Same logic | ✅ Same logic | ✅ Identical |
| Risk Budget | ✅ Same logic | ✅ Same logic | ✅ Identical |
| Drift Sentinel | ✅ Same logic | ✅ Same logic | ✅ Identical |

### Divergence Points (Intended)
| Component | Paper | Live |
|-----------|-------|------|
| Order Placement | `paper_broker.place()` | `order_manager.place()` |
| Reconciliation | `reconcile_with_broker()` (simulated) | `reconcile_with_broker()` (real Kite) |
| Kill Switch | `engine_intelligence_enabled` | `engine_intelligence_enabled` |

### Verification Checklist
- [ ] Run `tools/benchmark.py` - compare paper vs live outputs
- [ ] Run `tools/allocator_replay.py` - replay historical decisions
- [ ] Check `tools/health.py` - all health checks pass
- [ ] Verify `tools/verify.py` - all config flags consistent

## Configuration Commands

### Enable All Intelligence (Production Cutover)
```sql
-- In Supabase system_config table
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

### Disable All Intelligence (Emergency Kill)
```sql
UPDATE system_config SET value = 'false' WHERE key = 'engine_intelligence_enabled';
```

### Individual Feature Toggles
```sql
-- Exit policies only
UPDATE system_config SET value = 'true' WHERE key = 'use_intelligence_exit';

-- Sizing rules only
UPDATE system_config SET value = 'true' WHERE key = 'use_intelligence_sizing';

-- Regime alignment only
UPDATE system_config SET value = 'true' WHERE key = 'use_intelligence_regime';

-- All at once
UPDATE system_config SET value = 'true' WHERE key = 'use_intelligence_all';
```

### Agent-Specific Toggles
```sql
-- Drift Sentinel
UPDATE system_config SET value = 'true' WHERE key = 'drift_sentinel_enabled';

-- Data Quality Gate
UPDATE system_config SET value = 'true' WHERE key = 'data_quality_enabled';

-- Risk Budget Agent
UPDATE system_config SET value = 'true' WHERE key = 'risk_budget_enabled';

-- Continuous Agents
UPDATE system_config SET value = 'true' WHERE key = 'exit_agent_enabled';
UPDATE system_config SET value = 'true' WHERE key = 'entry_agent_enabled';
UPDATE system_config SET value = 'true' WHERE key = 'param_adapter_enabled';
UPDATE system_config SET value = 'true' WHERE key = 'regime_embedding_enabled';
UPDATE system_config SET value = 'true' WHERE key = 'risk_budget_enabled';
```

## Monitoring & Alerting

### Key Metrics to Watch
| Metric | Healthy Range | Alert Threshold |
|--------|---------------|-----------------|
| Agent Health | All 🟢 | Any 🔴/🟡 > 5min |
| LLM Budget | < 80% | > 80% |
| Gate Pass Rate | > 90% | < 80% |
| Paper/Live Parity | < 0.1R | > 0.1R |
| Agent Latency | < 5s | > 10s |

### Telegram Alerts
- Coordinator cycle complete (every run)
- Drift Sentinel QUARANTINE/RETIRE
- Data Quality gate failures
- Optimization applied/rejected
- Rollback executed

## Rollback Procedures

### Emergency Rollback (All Intelligence)
```bash
# Instant kill switch
python -c "from config import get_supabase; get_supabase().table('system_config').update({'value':'false'}).eq('key','engine_intelligence_enabled').execute()"
```

### Selective Rollback (Single Feature)
```bash
# Disable exit policies only
python -c "from config import get_supabase; get_supabase().table('system_config').update({'value':'false'}).eq('key','use_intelligence_exit').execute()"
```

### Full Intelligence Rollback (Versioned)
```bash
# List versions
python -m tools.rollback_engine_intelligence --list

# Rollback to version N
python -m tools.rollback_engine_intelligence --to-version 5
```

## Success Criteria for Full Cutover

| Criterion | Target | Measurement |
|-----------|--------|-------------|
| All 8 agents healthy | 100% | AI Hub shows 🟢 for all |
| Gate pass rate | > 90% | Coordinator logs |
| Paper/Live parity | < 0.1R divergence | `tools/benchmark.py` |
| LLM cost | $0/month | Free models only |
| Zero human actions | 0 in 14 days | Coordinator logs |
| Decommission complete | 100% | All legacy systems REPLACED |

## Timeline
| Week | Milestone |
|------|-----------|
| 1 | Core schema, agents, router, migration |
| 2 | Drift Sentinel, Data Quality, Portfolio Constraints, 11 Gates |
| 3 | Regime Alignment, Screening, Transitions |
| 4 | Dashboard, Decommission, Parity, Docs |
| 5-6 | Shadow mode (2 weeks) |
| 7 | Full cutover (`use_intelligence_all=true`) |

---

**Next Step:** Run `python -m backend.run_pipeline --step refresh_priors` to verify pipeline health, then begin Phase 1 decommission by setting `engine_registry_v1_enabled=false` and verifying all engines show correct lifecycle in AI Hub.