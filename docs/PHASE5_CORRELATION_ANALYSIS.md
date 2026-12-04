# Phase 5 Correlation Analysis: What's Built vs What's Needed

**Generated:** 2026-12-04  
**Context:** Complete audit of Phase 4 intelligence system vs Phase 5 Vision requirements

---

## Executive Summary

| Category | Status |
|----------|--------|
| **Phase 4 Intelligence System** | ✅ **COMPLETE** — 11 continuous agents, weekly coordinator, 11 validation gates, Optuna optimization, Telegram/Discord alerts, AI Hub dashboard |
| **Phase 5 Preconditions** | ❌ **NOT MET** — 0/4 met (capital is binding constraint) |
| **Phase 5 Readiness Items (§4)** | 🟡 **PARTIAL** — 2/4 implementable now |
| **Phase 5 Core Capabilities** | 🔴 **NOT STARTED** — Require preconditions |

---

## Phase 4 Intelligence System: Complete Inventory

### Continuous Agents (11) — All Running, Trading-Hour-Aware

| # | Agent | Schedule | Purpose | Data Sources | Outputs to `ENGINE_INTELLIGENCE_v2` |
|---|-------|----------|---------|--------------|--------------------------------------|
| 1 | **Exit Agent** | 15-min | Quantile regression on closed_positions → trail, partial, fast-fail | closed_positions | `exit_policy` per engine/regime/vol |
| 2 | **Entry Agent** | 15-min | Contextual bandit on intraday_setups → zone offsets, p_trigger | intraday_setups | `entry_params` (zone_offset_pct, p_trigger_threshold) |
| 3 | **Param Adapter** | 5-min | Thompson sampling on param posteriors | closed_positions, intraday_setups | `param_posteriors` per engine |
| 4 | **Regime Embedding** | 1-min | Continuous market state → regime weights | market_regime, sector_strength, fii_dii, intraday_market_context | `regime_weights` per engine |
| 5 | **Risk Budget** | 15-min | Dynamic portfolio constraints | portfolio_metrics, open_positions, market_regime, fii_dii | `portfolio_constraints` meta |
| 6 | **Drift Sentinel** | 15-min (intraday: 60 cycles) | CUSUM/KS/PSI/corr/MFE decay | closed_positions, intraday_setups, signal_log | Engine lifecycle (QUARANTINED/RETIRED), alerts |
| 7 | **Data Quality** | 15-min | Fill rate, slippage, outlier, regime coverage | allocation_decisions, closed_positions, signal_log | `data_quality_reports`, `data_anomalies` |
| 8 | **Portfolio Constraints** | 15-min | Sector/industry/engine caps, correlation budgets | open_positions, market_regime, fii_dii, portfolio_metrics | `portfolio_constraints` meta |
| 9 | **Global Macro** | 15-min | VIX, FII/DII, yields, news → macro risk score | market_regime, sector_strength, fii_dii, market_news, yfinance | `meta.global_macro` (risk_score, regime_adj, sector_rot, banking_health) |
| 10 | **Discovery** | Daily | Refused-but-right, moved-but-unseen, clustering, cross-asset leads | signal_log, stock_data_daily, yfinance | `brain_proposals` (FILTER_RELAXATION, NEW_ENGINE_OPPORTUNITY, etc.) |
| 11 | **News Sentiment** | 15-min | News sentiment, events, regime shift prob | market_news | `meta.news_sentiment` (symbol/sector sentiment, events, regime_shift_prob) |

### Coordinator & Optimization
| Component | Status |
|-----------|--------|
| **Weekly Coordinator** | ✅ Runs Saturdays (configurable), runs all agents, then optimization |
| **Optuna Optimization** | ✅ 100 trials/engine, Bayesian, 11 validation gates |
| **11 Validation Gates** | ✅ min_trades, net_R improvement, holdout confirmation, max DD, group coherence, regime coverage, cost awareness, stress tests, win rate, streak |
| **Auto-apply** | ✅ APPLY/REJECT/DEFER with rollback_value in brain_proposals |
| **Telegram/Discord Alerts** | ✅ On optimization, drift, agent status |

### Infrastructure
| Component | Status |
|-----------|--------|
| **ENGINE_INTELLIGENCE_v2** | ✅ Single JSON in system_config, atomic writes, rollback_value |
| **brain_proposals** | ✅ Full audit trail with rollback_value |
| **ai_context** | ✅ Dashboard feed (ENGINE_INTELLIGENCE, OPTIMIZATION_AUDIT) |
| **agent_heartbeats** | ✅ Health monitoring per agent |
| **Trading hour guards** | ✅ nse_holidays table, 09:15-15:30 IST, weekends |
| **Auto-retrain cron** | ✅ GitHub Actions Sunday 2:30 AM UTC |
| **AI Hub Dashboard** | ✅ /ai-hub with 6 tabs, config flags, rollback |

---

## Phase 5 Vision Capabilities vs Current Architecture

### Phase 5 Vision Capabilities (§2) — Correlation Matrix

| Phase 5 Capability | Current Implementation | Gap Analysis | Agent-Native? |
|--------------------|------------------------|--------------|---------------|
| **2.1 Edge-proportional sizing (Fractional Kelly)** | Fixed % sizing (`risk_pct_per_trade`) | **CRITICAL GAP** — Need win_prob CI, payoff ratio, fractional Kelly | ✅ New Agent |
| **2.2 Capital recycling** | None | **CRITICAL GAP** — Need swap cost model, marginal edge comparison | ✅ New Agent |
| **2.3 Self-managing lifecycle** | Drift Sentinel (QUARANTINE/RETIRE) | **PARTIAL** — Has quarantine/retire, needs batch governance | 🟡 Extend Drift Sentinel |
| **2.4 Per-regime conditioning** | Regime weights per engine | **MAJOR GAP** — Need per-regime hurdles, sizing, exposure | ✅ Extend Agents |
| **2.5 Automated hypothesis generation** | Discovery Agent (refused-but-right, clustering) | **PARTIAL** — Has discovery, needs hypothesis class proposals | ✅ Extend Discovery |
| **2.6 Explainable attribution** | brain_proposals audit trail | **PARTIAL** — Has rollback_value, needs decomposition | 🟡 Extend Coordinator |
| **2.7 Alternative data** | market_news, macro, yfinance | **PARTIAL** — Has news/macro, needs corp actions, insider, shareholding | 🟡 New Ingestion |
| **2.8 Online learning/RL** | Thompson sampling (Param Adapter) | **PARTIAL** — Has bandit, needs RL at detection level | 🟡 Extend Param Adapter |
| **2.9 Institutional scale** | Out of scope | N/A | N/A |

---

## Phase 5 Readiness Items (§4) — Current Status

| Readiness Item | Description | Current Status | Implementation Path |
|----------------|-------------|----------------|---------------------|
| **4.1 Fixed-cost amortization** | Model ₹500/mo API charge in hurdle/edge | **NOT IMPLEMENTED** | New Agent: `engine_fixed_cost_amortization` |
| **4.2 Real F&O expiry calendar** | Exact expiry dates for per-day-type priors | **NOT IMPLEMENTED** | New Agent: `engine_expiry_calendar` |
| **4.3 Execution-shortfall instrumentation** | Decision-price vs fill for counterfactual haircuts | **NOT IMPLEMENTED** | New Agent: `engine_execution_shortfall` + fill tracking |
| **4.4 Static egress path** | Orders only from VM (static IP) for Kite allowlist | **INFRA ONLY** | Deploy VM with static IP, deploy agents there |

---

## Phase 5 Preconditions (§3) — Hard Reality Check

| Precondition | Required | Actual | Gap | Timeline |
|--------------|----------|--------|-----|----------|
| **Scored allocation decisions** | ~200 | **0** | 200 | 6-9 months (shadow) |
| **Closed positions (rank/R/excursion)** | ~100 | **~21** | 79 | ~2 years at current rate |
| **Allocator live + beating greedy** | 1 quarter | **Not promoted** | — | ≥30 disagreements first |
| **Capital where sizing matters** | ~₹5L | **₹20K** | **BINDING** | Capital dependent |

**Verdict:** Phase 5 **should not begin** per readiness doc. Capital is the binding constraint — at ₹20K, ₹500/mo API = 30%/yr drag.

---

## What's Implementable NOW (Agent-Native, No Preconditions)

These 4 items from Readiness §4 can be built **today** as agents:

| Item | Agent Name | Schedule | Effort | Dependencies |
|------|------------|----------|--------|--------------|
| **4.1 Fixed-cost amortization** | `engine_fixed_cost_amortization` | Hourly | 1 day | Capital config |
| **4.2 Real F&O expiry calendar** | `engine_expiry_calendar` | Daily | 1 day | NSE holiday calendar |
| **4.3 Execution-shortfall instrumentation** | `engine_execution_shortfall` | 5-min | 2 days | Fill tracking with decision prices |
| **4.4 Static egress path** | Infra | N/A | 1 day | Cloud VM with static IP |

---

## Phase 5 Core Capabilities — Design for Agent Infrastructure

When preconditions are met, here's how each capability maps to agents:

### 1. Fractional Kelly Sizing Agent
```python
# backend/swing/brain/engine_kelly_sizing.py
class EngineKellySizingAgent(EngineAgentBase):
    AGENT_NAME = "engine_kelly_sizing"
    SCHEDULE_SECONDS = 300  # 5-min
    
    def _execute(self):
        # 1. Load per-engine priors: win_rate (with Wilson CI), avg_win/loss, n
        # 2. Compute fractional Kelly: f* = max(0, 0.25 * (p_low - q/b))
        #    - p_low = Wilson lower CI bound on win rate
        #    - b = avg_win / avg_loss (payoff ratio)
        #    - Cap at engine's max_position_pct
        # 3. Write to ENGINE_INTELLIGENCE_v2: kelly_fraction per engine
        # 4. Allocator reads kelly_fraction → overrides fixed risk_pct_per_trade
```

**Integration Point:** Allocator's `check_new_entry` → reads `kelly_fraction` from engine sizing rules

### 2. Capital Recycling Agent
```python
# backend/swing/brain/engine_capital_recycling.py
class EngineCapitalRecyclingAgent(EngineAgentBase):
    AGENT_NAME = "engine_capital_recycling"
    SCHEDULE_SECONDS = 300
    
    def _execute(self):
        # 1. Load open positions with marginal_edge (from allocator scoring)
        # 2. Load pending TAKE proposals with edge
        # 3. For each TAKE proposal: find weakest position with lower edge
        # 4. If (prop_edge - pos_edge) > (swap_cost_prop + swap_cost_pos) * 1.5:
        #      Execute recycle: close pos, open prop
        # 5. Log to brain_proposals with rollback_value
```

**Integration Point:** Coordinator runs this after optimization; allocator's `cross_book_optimize` calls recycle check

### 3. Fixed-Cost Amortization Agent (Readiness §4.1)
```python
# backend/swing/brain/engine_fixed_cost_amortization.py
class EngineFixedCostAmortizationAgent(EngineAgentBase):
    AGENT_NAME = "engine_fixed_cost_amortization"
    SCHEDULE_SECONDS = 3600  # Hourly
    
    def _execute(self):
        capital = self._get_capital()
        monthly_cost_pct = (500 / capital) * 100  # ₹500/mo
        daily_cost_pct = monthly_cost_pct / 30
        trades_per_month = 10  # estimated
        cost_per_trade_pct = monthly_cost_pct / 10
        avg_risk_pct = 1.0
        cost_r_drag = cost_per_trade_pct / avg_risk_pct  # R units
        
        # Update allocator hurdle floor
        self._update_hurdle_floor(cost_r_drag)
```

### 4. Execution Shortfall Agent (Readiness §4.3)
```python
# backend/swing/brain/engine_execution_shortfall.py
class EngineExecutionShortfallAgent(EngineAgentBase):
    AGENT_NAME = "engine_execution_shortfall"
    SCHEDULE_SECONDS = 300
    
    def _execute(self):
        # 1. Load fills with decision_price from allocation_decisions
        # 2. shortfall_pct = (fill_px - decision_px) / decision_px (LONG)
        # 3. Aggregate by engine/regime → shortfall_r distribution
        # 4. Apply haircut to priors: prior.edge *= (1 - avg_shortfall_r)
```

### 5. Real F&O Expiry Calendar (Readiness §4.2)
```python
# backend/swing/brain/engine_expiry_calendar.py
class EngineExpiryCalendarAgent(EngineAgentBase):
    AGENT_NAME = "engine_expiry_calendar"
    SCHEDULE_SECONDS = 86400  # Daily
    
    def _execute(self):
        # Compute NSE F&O expiries (last Thursday, adjusted for holidays)
        # Store in expiry_calendar table
        # Update regime embeddings with days_to_expiry feature
```

---

## Integration Architecture: How Agents Connect

```
┌─────────────────────────────────────────────────────────────────────────────┐
│                         ENGINE_INTELLIGENCE_v2 (Single JSON)                 │
├─────────────────────────────────────────────────────────────────────────────┤
│  engines: {                                                                  │
│    ORB: {                                                                    │
│      lifecycle: "ACTIVE",                                                    │
│      regime_weights: {...},                                                  │
│      entry_params: {...},                                                    │
│      exit_policy: {...},                                                     │
│      sizing_rules: {                                                         │
│        risk_pct_per_trade: 0.8,         ← FIXED (Phase 4)                    │
│        kelly_fraction: 0.023,           ← NEW: Phase 5 Kelly Agent           │
│        max_position_pct: 5.0,                                               │
│        risk_pct_per_trade: 0.8,                                               │
│        max_cost_r: 0.15               ← NEW: Fixed Cost Agent                │
│      },                                                                       │
│      kelly_fraction: 0.023,           ← Phase 5 output                       │
│      marginal_edge: 0.42,             ← Allocator output for recycling       │
│      execution_shortfall_r: 0.08      ← Phase 5 Shortfall Agent              │
│    },                                                                        │
│    ...                                                                       │
│  },                                                                          │
│  meta: {                                                                     │
│    global_macro: {...},              ← Global Macro Agent                    │
│    news_sentiment: {...},            ← News Sentiment Agent                  │
│    fixed_cost_amortization: {        ← Phase 5 Fixed Cost Agent              │
│      cost_r_drag_per_trade: 0.02,                                               │
│      hurdle_floor_updated: true                                             │
│    },                                                                         │
│    execution_shortfall: {            ← Phase 5 Shortfall Agent               │
│      avg_shortfall_r: 0.08,                                                   │
│      by_engine: {...},                                                         │
│    },                                                                         │
│    expiry_calendar: {...},           ← Phase 5 Expiry Agent                  │
│    capital_recycling: {              ← Phase 5 Recycling Agent               │
│      last_recycle: "2026-12-04",                                             │
│      net_benefit_r: 0.34                                                    │
│    },                                                                         │
│    fixed_cost_amortization: {        ← Phase 5 Fixed Cost Agent              │
│      monthly_cost_pct: 2.5,                                                  │
│      cost_r_drag_per_trade: 0.02                                            │
│    }                                                                          │
│  }                                                                           │
└─────────────────────────────────────────────────────────────────────────────┘
```

### Agent Execution Flow (Coordinator Cycle)

```python
# engine_coordinator.py — Phase 1: Continuous Agents
agents = {
    # Phase 4 (existing)
    "exit_agent": EngineExitAgent(),                    # 15-min
    "entry_agent": EngineEntryAgent(),                  # 15-min
    "param_adapter": EngineParamAdapter(),              # 5-min
    "regime_embedding": EngineRegimeEmbeddingAgent(),   # 1-min
    "risk_budget": EngineRiskBudgetAgent(),             # 15-min
    "drift_sentinel": EngineDriftSentinel(),            # 15-min
    "data_quality": EngineDataQualityAgent(),           # 15-min
    "portfolio_constraints": EnginePortfolioConstraintsAgent(),  # 15-min
    # Phase 4.5 (new in this cycle)
    "global_macro": EngineGlobalMacroAgent(),           # 15-min
    "discovery": EngineDiscoveryAgent(),                # Daily
    "news_sentiment": EngineNewsSentimentAgent(),       # 15-min
    # Phase 5 Infrastructure (new)
    "fixed_cost_amortization": EngineFixedCostAmortizationAgent(),  # Hourly
    "execution_shortfall": EngineExecutionShortfallAgent(),         # 5-min
    "expiry_calendar": EngineExpiryCalendarAgent(),               # Daily
    # Phase 5 Core (dormant until preconditions met)
    "kelly_sizing": EngineKellySizingAgent(),           # 5-min (dormant)
    "capital_recycling": EngineCapitalRecyclingAgent(), # 5-min (dormant)
}
```

---

## Decision Gates for Phase 5 Activation

```python
# In engine_coordinator.py — before running Phase 5 core agents
def _check_phase5_preconditions() -> dict:
    """Returns (ready: bool, gaps: dict)"""
    sb = get_supabase()
    
    # 1. Scored allocation decisions
    alloc_decisions = sb.table("allocation_decisions").select("id", count="exact").execute().count or 0
    
    # 2. Closed positions with rank/R/excursion
    closed = sb.table("closed_positions").select("id", count="exact")\
        .not_.is_("entry_rank", "null").not_.is_("r_multiple", "null")\
        .not_.is_("mfe", "null").not_.is_("mae", "null").execute().count or 0
    
    # 3. Allocator live + beating greedy
    allocator_live = cfg_bool("alloc_live_swing", False) or cfg_bool("alloc_live_intraday", False)
    greedy_beat = _check_allocator_beats_greedy()  # Custom check
    
    # 4. Capital
    capital = cfg_float("swing_capital", 0) + cfg_float("intraday_capital", 0)
    min_capital = 500000  # ₹5L
    
    ready = (
        alloc_decisions >= 200 and
        closed >= 100 and
        allocator_live and greedy_beat and
        capital >= min_capital
    )
    
    return {
        "ready": ready,
        "gaps": {
            "allocation_decisions": f"{alloc_decisions}/200",
            "closed_positions": f"{closed}/100",
            "allocator_live_beating_greedy": allocator_live and greedy_beat,
            "capital": f"₹{capital:,.0f}/₹{min_capital:,}"
        }
    }

# In run_coordinator_cycle():
phase5_ready = _check_phase5_preconditions()
if phase5_ready["ready"]:
    agents["kelly_sizing"] = EngineKellySizingAgent()
    agents["capital_recycling"] = EngineCapitalRecyclingAgent()
    logger.info("🚀 PHASE 5 ACTIVATED: Kelly Sizing + Capital Recycling enabled")
else:
    logger.info(f"Phase 5 not ready: {phase5_ready['gaps']}")
```

---

## Summary: What's Done vs What's Needed

| Category | Complete | In Progress | Not Started |
|----------|----------|-------------|-------------|
| **Phase 4 Intelligence** | ✅ 11 agents, coordinator, optimization, dashboard | — | — |
| **Trading Hour Guards** | ✅ All 11 agents | — | — |
| **Phase 5 Readiness §4** | 0/4 | 0/4 | 4/4 (Fixed Cost, Expiry, Shortfall, Static Egress) |
| **Phase 5 Core Capabilities** | 0/9 | 0/9 | 9/9 (Kelly, Recycling, Lifecycle, Per-Regime, Hypothesis, Attribution, Alt Data, RL, Scale) |
| **Preconditions Met** | 0/4 | — | 4/4 |

---

## Next Actions (Priority Order)

| Priority | Action | Effort | Blocked By |
|----------|--------|--------|------------|
| **1** | Run `add_sentiment_column.sql` in Supabase | 5 min | — |
| **2** | Add GitHub Secrets for retrain workflow | 10 min | — |
| **3** | Run enable-all SQL | 5 min | — |
| **4** | Deploy Static Egress VM (static IP) | 1 day | Cloud access |
| **5** | Build Fixed-Cost Amortization Agent | 1 day | — |
| **6** | Build Execution Shortfall Agent | 2 days | Fill tracking with decision prices |
| **7** | Build F&O Expiry Calendar Agent | 1 day | NSE holiday calendar |
| **8** | Deploy Static Egress VM | 1 day | Cloud provider |
| **8** | Build Kelly Sizing Agent (dormant) | 3 days | Engine priors with CI |
| **9** | Build Capital Recycling Agent (dormant) | 5 days | Kelly + swap cost model |

---

## Final Recommendation

**Build the Phase 5 *infrastructure* now (agents, instrumentation, calendar, shortfall measurement)** so it's production-ready when capital scales. 

**Keep Phase 5 *sizing logic* (Kelly, recycling) dormant** behind the precondition gate. The system will auto-activate when:
1. ≥200 scored allocation decisions
2. ≥100 closed positions with rank/R/excursion  
3. Allocator live + beating greedy for a quarter
4. Capital ≥ ₹5L

The agent infrastructure is ready. The preconditions are documented. The code is agent-native. When the math works, flip the switch.