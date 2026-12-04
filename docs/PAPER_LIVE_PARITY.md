# Paper/Live Parity Specification

## Principle
**The decision logic is IDENTICAL between paper and live trading. Only the execution layer differs.**

## Architecture

```
┌─────────────────────────────────────────────────────────────────┐
│                    DECISION LAYER (IDENTICAL)                   │
│  ┌─────────────┐  ┌─────────────┐  ┌─────────────┐             │
│  │ Coordinator │  │   Agents    │  │  Allocator  │             │
│  │  (11 gates) │  │ (8 agents)  │  │  (selection)│             │
│  └──────┬──────┘  └──────┬──────┘  └──────┬──────┘             │
└─────────┼────────────────┼────────────────┼────────────────────┘
          │                │                │
          ▼                ▼                ▼
┌─────────────────────────────────────────────────────────────────┐
│                    EXECUTION LAYER (DIFFERS)                    │
│  ┌─────────────────────┐           ┌─────────────────────┐     │
│  │   PAPER BROKER      │           │   LIVE BROKER       │     │
│  │  (simulated fills)  │           │   (Kite API)        │     │
│  └─────────────────────┘           └─────────────────────┘     │
└─────────────────────────────────────────────────────────────────┘
```

## Identical Decision Logic

### Shared Code Paths
| Component | File | Paper | Live |
|-----------|------|-------|------|
| Coordinator | `engine_coordinator.py` | ✅ | ✅ |
| Allocator | `allocator.py` | ✅ | ✅ |
| Exit Agent | `engine_exit_agent.py` | ✅ | ✅ |
| Entry Agent | `engine_entry_agent.py` | ✅ | ✅ |
| Param Adapter | `engine_param_adapter.py` | ✅ | ✅ |
| Regime Embedding | `engine_regime_embedding.py` | ✅ | ✅ |
| Risk Budget | `engine_risk_budget.py` | ✅ | ✅ |
| Drift Sentinel | `engine_drift_sentinel.py` | ✅ | ✅ |
| Data Quality | `engine_data_quality.py` | ✅ | ✅ |
| Portfolio Constraints | `engine_portfolio_constraints.py` | ✅ | ✅ |
| Optimizer | `engine_optimizer.py` | ✅ | ✅ |
| Drift Sentinel | `engine_drift_sentinel.py` | ✅ | ✅ |

### Divergence Points (Only These)
| Component | Paper | Live |
|-----------|-------|------|
| Order Placement | `paper_broker.place()` | `order_manager.place()` |
| Reconciliation | `reconcile_with_broker()` (simulated) | `reconcile_with_broker()` (real Kite) |
| Position Sync | In-memory state | Kite holdings API |
| Kill Switch | Same flag | Same flag |

## Configuration Parity

### Shared Config (Identical)
```python
# These configs are IDENTICAL between paper and live
engine_intelligence_enabled = true
use_intelligence_exit = true
use_intelligence_sizing = true
use_intelligence_regime = true
use_intelligence_all = true
drift_sentinel_enabled = true
data_quality_enabled = true
risk_budget_enabled = true
exit_agent_enabled = true
entry_agent_enabled = true
param_adapter_enabled = true
regime_embedding_enabled = true
risk_budget_enabled = true
```

### Environment-Specific (Only These Differ)
| Config | Paper | Live |
|--------|-------|------|
| `intraday_trading_mode` | `PAPER` | `LIVE` |
| `intraday_orders_enabled` | `false` | `true` |
| `swing_trading_mode` | `PAPER` | `LIVE` |
| `swing_auto_exit` | `true` | `true` |
| `alloc_live_swing` | `false` | `true` |
| `alloc_live_intraday` | `false` | `true` |
| `kite_login_mode` | `local` | `server` |

## Verification Procedures

### 1. Automated Parity Check
```bash
# Run benchmark comparison
python -m tools.benchmark --paper --live --compare

# Run allocator replay on historical data
python -m tools.allocator_replay --paper --live --compare

# Health check
python -m tools.health --full
```

### 2. Allocator Replay Test
```bash
# Replay last 30 days of decisions
python -m tools.allocator_replay --days 30 --mode both

# Expected: Paper and Live decisions match 100%
# Tolerance: 0.0% divergence on decisions
# Tolerance: < 0.1R divergence on P&L
```

### 3. Decision Log Comparison
```python
# In Python
from tools.benchmark import compare_decisions

paper_decisions = load_decisions("paper", days=30)
live_decisions = load_decisions("live", days=30)

comparison = compare_decisions(paper_decisions, live_decisions)
assert comparison.divergence_rate == 0.0
assert abs(comparison.pnl_divergence) < 0.1
```

## Divergence Detection

### Automated Monitoring
```python
# In tools/health.py
def check_paper_live_parity():
    paper_decisions = get_recent_decisions("paper", hours=24)
    live_decisions = get_recent_decisions("live", hours=24)
    
    # Compare verdicts
    for sym in set(paper) | set(live):
        p_verdict = paper.get(sym)
        l_verdict = live.get(sym)
        
        if p_verdict != l_verdict:
            alert(f"DIVERGENCE: {sym} paper={p_verdict} live={l_verdict}")
            return False
    
    return True
```

### Alert Thresholds
| Metric | Warning | Critical |
|--------|---------|----------|
| Decision Divergence Rate | > 0% | > 0% |
| P&L Divergence (30d) | > 0.05R | > 0.1R |
| Agent Health | Any 🟡 | Any 🔴 |

## Paper Broker Implementation

### `backend/execution/paper_broker.py`
```python
class PaperBroker:
    def place(self, order: Order) -> Fill:
        # Simulate fill at mid-price + slippage model
        mid = (bid + ask) / 2
        slip = self.slippage_model.estimate(order)
        fill_price = mid * (1 + slip) if order.side == "BUY" else mid * (1 - slip)
        return Fill(price=fill_price, qty=order.qty, timestamp=now())
    
    def cancel(self, order_id: str) -> bool:
        return True  # Always succeeds in paper
    
    def get_positions(self) -> List[Position]:
        return self._positions  # In-memory
```

### Live Broker (`backend/execution/order_manager.py`)
```python
class OrderManager:
    def place(self, order: Order) -> Fill:
        # Real Kite API call
        response = kite.place_order(...)
        return Fill.from_kite_response(response)
    
    def cancel(self, order_id: str) -> bool:
        return kite.cancel_order(order_id)
    
    def get_positions(self) -> List[Position]:
        return kite.positions()  # Real Kite API
```

## Reconciliation Parity

### Paper Reconciliation
```python
# backend/control/position_lifecycle.py
def reconcile_with_broker(paper_mode=True):
    if paper_mode:
        # Simulated: compare in-memory positions with expected
        expected = get_expected_positions()
        actual = paper_broker.get_positions()
    else:
        # Live: compare DB with Kite
        expected = get_open_positions_from_db()
        actual = kite.positions()
    
    return reconcile(expected, actual)
```

## Configuration for Parity Testing

### System Config Keys (Identical)
```sql
-- Shared config (same for paper and live)
INSERT INTO system_config (key, value) VALUES 
('engine_intelligence_enabled', 'true'),
('use_intelligence_exit', 'true'),
('use_intelligence_sizing', 'true'),
('use_intelligence_regime', 'true'),
('use_intelligence_all', 'true'),
('drift_sentinel_enabled', 'true'),
('data_quality_enabled', 'true'),
('risk_budget_enabled', 'true'),
('exit_agent_enabled', 'true'),
('entry_agent_enabled', 'true'),
('param_adapter_enabled', 'true'),
('regime_embedding_enabled', 'true'),
('risk_budget_enabled', 'true'),
('engine_intelligence_enabled', 'true');
```

### Environment-Specific (Only These Differ)
```sql
-- Paper
UPDATE system_config SET value='PAPER' WHERE key='intraday_trading_mode';
UPDATE system_config SET value='false' WHERE key='intraday_orders_enabled';
UPDATE system_config SET value='PAPER' WHERE key='swing_trading_mode';

-- Live
UPDATE system_config SET value='LIVE' WHERE key='intraday_trading_mode';
UPDATE system_config SET value='true' WHERE key='intraday_orders_enabled';
UPDATE system_config SET value='LIVE' WHERE key='swing_trading_mode';
```

## Verification Checklist

### Pre-Deployment
- [ ] Run `python -m tools.benchmark --paper --live --compare`
- [ ] Run `python -m tools.allocator_replay --days 30 --mode both`
- [ ] Run `python -m tools.health --full`
- [ ] Verify all 8 agents show 🟢 in AI Hub
- [ ] Verify 11 gates pass for all engines

### Post-Deployment (First 48 Hours)
- [ ] Monitor decision divergence rate (must be 0%)
- [ ] Monitor P&L divergence (< 0.1R over 48h)
- [ ] Monitor agent health (all 🟢)
- [ ] Monitor LLM budget (< 80%)
- [ ] Check Telegram alerts for divergences

### Ongoing (Daily)
- [ ] Run `python -m tools.health --parity`
- [ ] Check AI Hub for divergences
- [ ] Review Telegram alerts
- [ ] Verify LLM budget < 80%

## Rollback Procedure

### If Divergence Detected
```bash
# 1. Instant kill switch
python -c "from config import get_supabase; get_supabase().table('system_config').update({'value':'false'}).eq('key','engine_intelligence_enabled').execute()"

# 2. Verify paper mode still works
python -m tools.health --paper-only

# 3. Investigate divergence
python -m tools.benchmark --compare --last-divergence

# 4. Fix root cause, then re-enable
python -c "from config import get_supabase; get_supabase().table('system_config').update({'value':'true'}).eq('key','engine_intelligence_enabled').execute()"
```

## Acceptance Criteria for Production

| Criterion | Threshold | Measurement |
|-----------|-----------|-------------|
| Decision Divergence | 0% | 0/1000 decisions differ |
| P&L Divergence (30d) | < 0.1R | `tools/benchmark.py` |
| Agent Uptime | 99.9% | AI Hub 🟢 > 99.9% |
| Gate Pass Rate | > 90% | Coordinator logs |
| LLM Cost | $0/month | Free models only |
| Alert Latency | < 5 min | Telegram delivery |

---

**Status:** Ready for production when all checklist items pass.
**Rollback:** Single flag `engine_intelligence_enabled=false` disables all intelligence instantly.