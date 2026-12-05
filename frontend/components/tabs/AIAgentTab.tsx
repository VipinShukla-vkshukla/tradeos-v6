'use client';

import { useState, useEffect, useMemo, useCallback } from 'react';
import { 
  Brain, Activity, AlertTriangle, CheckCircle, XCircle, 
  Clock, Zap, BarChart2, TrendingUp, TrendingDown,
  Settings, RefreshCw, AlertCircle, Play, Pause, 
  Loader2, Shield, Cpu, Zap as ZapIcon,
  ArrowUpRight, ArrowDownRight, Minus,
  ChevronDown, ChevronUp
} from 'lucide-react';
import { Panel, KPICard } from '@/components/core/Panel';
import { DataGuard, SkeletonKPI, SkeletonCard } from '@/components/core/DataGuard';
import { Badge } from '@/components/ui/badge';
import { Button } from '@/components/ui/button';
import { formatDate } from '@/lib/formatters';
import {
  BarChart, Bar, XAxis, YAxis, CartesianGrid, Tooltip, 
  ResponsiveContainer, LineChart, Line, AreaChart, Area
} from 'recharts';

interface AgentHealth {
  agent_name: string;
  status: string;
  last_run: string | null;
  last_success: string | null;
  consecutive_failures: number;
  total_runs: number;
  total_successes: number;
  avg_duration_ms: number;
  last_error: string;
  metadata: Record<string, unknown>;
}

interface PerformanceAttribution {
  net_r_30d: number;
  max_dd_30d: number;
  win_rate_30d: number;
  total_trades_30d: number;
  by_agent: Record<string, number>;
  by_strategy: Record<string, number>;
}

interface AgentConfig {
  key: string;
  value: boolean;
}

interface AgentRunResponse {
  success: boolean;
  result?: any;
  error?: string;
}

const AGENT_GROUPS = {
  'Pre-Trade Intelligence': [
    'engine_global_macro',    // Market regime & macro analysis
    'engine_news_sentiment',  // Multi-source sentiment (news + FII/DII + outcomes)
    'engine_discovery',       // Pattern discovery from trade history
  ],
  'Entry & Signal Optimization': [
    'engine_entry_agent',     // Entry zone & trigger optimization
    'engine_param_adapter',   // Bayesian parameter adaptation
  ],
  'Position Sizing & Risk Management': [
    'engine_risk_budget',          // Capital allocation & drawdown scaling
    'engine_portfolio_constraints', // Sector/industry/correlation limits
    'engine_kelly_sizing',         // Kelly criterion sizing (dormant)
    'engine_capital_recycling',    // Capital reallocation (dormant)
  ],
  'Trade Execution & Exit Management': [
    'engine_exit_agent',           // Trailing stops, profit targets, time exits
    'engine_execution_shortfall',  // Slippage measurement & haircuts
    'engine_fixed_cost_amortization', // Cost drag per trade
  ],
  'Monitoring & Quality Assurance': [
    'engine_drift_sentinel',       // Performance drift detection
    'engine_data_quality',         // Data integrity validation
    'engine_regime_embedding',     // Real-time regime detection
    'engine_expiry_calendar',      // F&O expiry calendar
  ],
};

const AGENT_DISPLAY_NAMES: Record<string, string> = {
  'engine_exit_agent': 'Exit Agent',
  'engine_entry_agent': 'Entry Agent',
  'engine_param_adapter': 'Param Adapter',
  'engine_regime_embedding': 'Regime Embedding',
  'engine_risk_budget': 'Risk Budget',
  'engine_drift_sentinel': 'Drift Sentinel',
  'engine_data_quality': 'Data Quality',
  'engine_portfolio_constraints': 'Portfolio Constraints',
  'engine_global_macro': 'Global Macro',
  'engine_discovery': 'Discovery',
  'engine_news_sentiment': 'News Sentiment',
  'engine_fixed_cost_amortization': 'Fixed Cost Amortization',
  'engine_execution_shortfall': 'Execution Shortfall',
  'engine_expiry_calendar': 'Expiry Calendar',
  'engine_kelly_sizing': 'Kelly Sizing',
  'engine_capital_recycling': 'Capital Recycling',
};

const AGENT_LIFECYCLE_STAGE: Record<string, string> = {
  'engine_global_macro': 'Pre-Trade',
  'engine_news_sentiment': 'Pre-Trade',
  'engine_discovery': 'Pre-Trade',
  'engine_entry_agent': 'Entry',
  'engine_param_adapter': 'Entry',
  'engine_risk_budget': 'Sizing/Risk',
  'engine_portfolio_constraints': 'Sizing/Risk',
  'engine_kelly_sizing': 'Sizing/Risk',
  'engine_capital_recycling': 'Sizing/Risk',
  'engine_exit_agent': 'Execution/Exit',
  'engine_execution_shortfall': 'Execution/Exit',
  'engine_fixed_cost_amortization': 'Execution/Exit',
  'engine_drift_sentinel': 'Monitoring',
  'engine_data_quality': 'Monitoring',
  'engine_regime_embedding': 'Monitoring',
  'engine_expiry_calendar': 'Monitoring',
};

const AGENT_DESCRIPTIONS: Record<string, string> = {
  'engine_exit_agent': 'Manages exit policies, trailing stops, profit targets, and time-based exits',
  'engine_entry_agent': 'Optimizes entry zones, trigger thresholds, and bandit-based exploration',
  'engine_param_adapter': 'Bayesian parameter adaptation for engine hyperparameters',
  'engine_regime_embedding': 'Market regime detection and embedding for context-aware decisions',
  'engine_risk_budget': 'Capital allocation and risk budgeting across swing/intraday sleeves',
  'engine_drift_sentinel': 'Monitors engine performance drift and triggers quarantines',
  'engine_data_quality': 'Validates data integrity across all pipeline stages',
  'engine_portfolio_constraints': 'Enforces sector, industry, and correlation limits',
  'engine_global_macro': 'Macro regime analysis (VIX, FII/DII, global cues, rates)',
  'engine_discovery': 'Discovers new profitable patterns from trade history',
  'engine_news_sentiment': 'Multi-source news sentiment analysis (news + regime + FII/DII + outcomes)',
  'engine_fixed_cost_amortization': 'Amortizes fixed API costs into per-trade hurdle rates',
  'engine_execution_shortfall': 'Measures slippage and applies haircuts to counterfactual edges',
  'engine_expiry_calendar': 'Maintains exact F&O expiry calendar for regime conditioning',
  'engine_kelly_sizing': 'Kelly criterion position sizing (dormant until preconditions met)',
  'engine_capital_recycling': 'Capital recycling from low-edge to high-edge positions (dormant)',
};

function StatusBadge({ status, lastRun, consecutiveFailures }: { 
  status: string; 
  lastRun: string | null;
  consecutiveFailures: number;
}) {
  const statusConfig = {
    healthy: { label: 'Healthy', className: 'bg-emerald-500/20 text-emerald-400 border-emerald-500/30', icon: <CheckCircle className="h-3 w-3" /> },
    degraded: { label: 'Degraded', className: 'bg-amber-500/20 text-amber-400 border-amber-500/30', icon: <AlertTriangle className="h-3 w-3" /> },
    unhealthy: { label: 'Unhealthy', className: 'bg-red-500/20 text-red-400 border-red-500/30', icon: <XCircle className="h-3 w-3" /> },
    disabled: { label: 'Disabled', className: 'bg-slate-500/20 text-slate-400 border-slate-500/30', icon: <Settings className="h-3 w-3" /> },
    dormant: { label: 'Dormant', className: 'bg-blue-500/20 text-blue-400 border-blue-500/30', icon: <ZapIcon className="h-3 w-3" /> },
  };
  
  const config = statusConfig[status as keyof typeof statusConfig] || statusConfig.disabled;
  
  return (
    <Badge className={`${config.className} flex items-center gap-1 px-2 py-1 border`}>
      {config.icon}
      {config.label}
      {consecutiveFailures > 0 && (
        <span className="ml-1 px-1.5 py-0.5 rounded text-xs bg-red-500/30 text-red-300">
          {consecutiveFailures} fails
        </span>
      )}
    </Badge>
  );
}

function PerformanceChart({ data, title, color, format = (v: number) => v.toFixed(4) }: { 
  data: Record<string, number>; 
  title: string;
  color: string;
  format?: (v: number) => string;
}) {
  const chartData = Object.entries(data)
    .map(([name, value]) => ({ name: name.length > 20 ? name.slice(0, 18) + '…' : name, value, fullName: name }))
    .sort((a, b) => Math.abs(b.value) - Math.abs(a.value))
    .slice(0, 10);

  if (chartData.length === 0) {
    return (
      <div className="h-48 flex items-center justify-center">
        <p className="text-muted-foreground text-sm">No data available</p>
      </div>
    );
  }

  return (
    <Panel title={title} className="h-[320px]">
      <ResponsiveContainer width="100%" height="100%">
        <BarChart data={chartData} layout="vertical" margin={{ top: 5, right: 5, left: 5, bottom: 5 }}>
          <CartesianGrid strokeDasharray="3 3" stroke="var(--border-default)" opacity={0.4} vertical={false} />
          <XAxis type="number" fontSize={10} tickLine={false} axisLine={false} stroke="var(--text-muted)" 
            tickFormatter={format} />
          <YAxis dataKey="name" type="category" fontSize={10} tickLine={false} axisLine={false} 
            stroke="var(--text-muted)" width={140} interval={0} />
          <Tooltip
            contentStyle={{ backgroundColor: 'var(--bg-tooltip)', border: '1px solid var(--border-default)', borderRadius: '6px', fontSize: '12px' }}
            formatter={(value: number, name: string) => [format(value), name]}
            labelFormatter={(name: string) => {
              const item = chartData.find(d => d.name === name);
              return item?.fullName || name;
            }}
          />
          <Bar dataKey="value" fill={color} fillOpacity={0.8} radius={[0, 4, 4, 0]} 
            barSize={20} maxBarSize={30} />
        </BarChart>
      </ResponsiveContainer>
    </Panel>
  );
}

function AgentCard({ 
  agent, 
  health, 
  performanceByAgent,
  configFlags,
  onRun,
  runningAgents
}: { 
  agent: string;
  health: AgentHealth | null;
  performanceByAgent: Record<string, number>;
  configFlags: AgentConfig[];
  onRun: (agent: string) => void;
  runningAgents: Set<string>;
}) {
  const displayName = AGENT_DISPLAY_NAMES[agent] || agent.replace('engine_', '').replace(/_/g, ' ');
  const description = AGENT_DESCRIPTIONS[agent] || '';
  const isEnabled = configFlags.find(f => f.key === `${agent}_enabled`)?.value ?? true;
  const status = health?.status || (isEnabled ? 'healthy' : 'disabled');
  const isRunning = runningAgents.has(agent);
  
  const perfKeys = [
    health?.agent_name,
    agent,
    agent.replace('engine_', ''),
    displayName,
  ].filter(Boolean) as string[];
  
  let avgR: number | null = null;
  for (const key of perfKeys) {
    if (performanceByAgent[key] !== undefined) {
      avgR = performanceByAgent[key];
      break;
    }
  }
  const hasPerfData = avgR !== null;

  const formatDuration = (ms: number) => {
    if (ms < 1000) return `${ms.toFixed(0)}ms`;
    if (ms < 60000) return `${(ms / 1000).toFixed(1)}s`;
    return `${(ms / 60000).toFixed(1)}m`;
  };

  const formatTime = (iso: string | null) => {
    if (!iso) return 'Never';
    try {
      return new Date(iso).toLocaleString();
    } catch {
      return iso;
    }
  };

  const handleRun = (e: React.MouseEvent) => {
    e.stopPropagation();
    onRun(agent);
  };

  return (
    <div className="bg-card border border-border rounded-lg p-4 hover:border-primary/30 transition-all group">
      <div className="flex items-start justify-between gap-4 mb-3">
        <div className="flex items-center gap-2 flex-1 min-w-0">
          <div className="w-10 h-10 rounded-lg bg-primary/10 flex items-center justify-center shrink-0">
            <Brain className="h-5 w-5 text-primary" />
          </div>
          <div className="min-w-0">
            <h4 className="font-medium text-sm truncate">{displayName}</h4>
            <p className="text-xs text-muted-foreground truncate">{agent}</p>
          </div>
        </div>
        <div className="flex items-center gap-2 shrink-0">
          <StatusBadge 
            status={status} 
            lastRun={health?.last_run || null}
            consecutiveFailures={health?.consecutive_failures || 0}
          />
          {AGENT_LIFECYCLE_STAGE[agent] && (
            <Badge variant="outline" className="text-xs h-5 px-2 gap-1">
              <span className="w-1.5 h-1.5 rounded-full bg-primary" />
              {AGENT_LIFECYCLE_STAGE[agent]}
            </Badge>
          )}
        </div>
      </div>

      <p className="text-xs text-muted-foreground mb-3 line-clamp-2">{description}</p>

      <div className="grid grid-cols-2 gap-3 mb-3 text-sm">
        <div className="bg-muted/30 rounded p-2">
          <p className="text-muted-foreground text-[10px] uppercase tracking-wider">Last Run</p>
          <p className="font-mono text-xs">{formatTime(health?.last_run || null)}</p>
        </div>
        <div className="bg-muted/30 rounded p-2">
          <p className="text-muted-foreground text-[10px] uppercase tracking-wider">Avg Duration</p>
          <p className="font-mono text-xs">{formatDuration(health?.avg_duration_ms || 0)}</p>
        </div>
        <div className="bg-muted/30 rounded p-2">
          <p className="text-muted-foreground text-[10px] uppercase tracking-wider">Runs / Success</p>
          <p className="font-mono text-xs">
            {health?.total_runs || 0} / {health?.total_successes || 0}
          </p>
        </div>
        <div className="bg-muted/30 rounded p-2">
          <p className="text-muted-foreground text-[10px] uppercase tracking-wider">30d Avg R</p>
          <p className={`font-mono text-xs ${hasPerfData ? (avgR! >= 0 ? 'text-emerald-400' : 'text-red-400') : 'text-muted-foreground'}`}>
            {hasPerfData ? avgR!.toFixed(4) : '—'}
          </p>
        </div>
      </div>

      <div className="flex items-center gap-2 pt-2 border-t border-border/30">
        <Button
          variant={isEnabled ? (isRunning ? 'secondary' : 'default') : 'outline'}
          size="sm"
          onClick={handleRun}
          disabled={!isEnabled || isRunning}
          className="flex-1 flex items-center justify-center gap-1"
        >
          {isRunning ? (
            <>
              <Loader2 className="h-3 w-3 animate-spin" />
              Running…
            </>
          ) : (
            <>
              <Play className="h-3 w-3" />
              Run Agent
            </>
          )}
        </Button>
        {!isEnabled && (
          <Badge variant="outline" className="text-xs shrink-0">
            <Settings className="h-3 w-3 mr-1" /> Disabled
          </Badge>
        )}
      </div>

      {health?.last_error && (
        <details className="group mt-3">
          <summary className="text-xs text-muted-foreground flex items-center gap-1 cursor-pointer">
            <AlertCircle className="h-3 w-3" />
            Last Error
          </summary>
          <pre className="mt-1 p-2 bg-muted/50 rounded text-xs text-red-300 overflow-x-auto">
            {health.last_error}
          </pre>
        </details>
      )}
    </div>
  );
}

function PerformanceSummary({ performance }: { performance: PerformanceAttribution }) {
  return (
    <div className="grid grid-cols-2 md:grid-cols-4 gap-3 mb-4">
      <KPICard 
        label="Net R (30d)" 
        value={performance.net_r_30d.toFixed(4)} 
        trend={performance.net_r_30d >= 0 ? 'up' : 'down'}
        trendValue={Math.abs(performance.net_r_30d).toFixed(4)}
        icon={<TrendingUp className="h-4 w-4" />}
      />
      <KPICard 
        label="Max DD (30d)" 
        value={performance.max_dd_30d.toFixed(2)} 
        trend="down"
        trendValue={performance.max_dd_30d.toFixed(2)}
        icon={<TrendingDown className="h-4 w-4" />}
      />
      <KPICard 
        label="Win Rate (30d)" 
        value={`${(performance.win_rate_30d * 100).toFixed(1)}%`} 
        trend={performance.win_rate_30d >= 0.5 ? 'up' : 'down'}
        trendValue={`${(performance.win_rate_30d * 100).toFixed(1)}%`}
        icon={<BarChart2 className="h-4 w-4" />}
      />
      <KPICard 
        label="Total Trades (30d)" 
        value={performance.total_trades_30d.toString()} 
        icon={<Activity className="h-4 w-4" />}
      />
    </div>
  );
}

function ConfigFlagsPanel({ flags }: { flags: AgentConfig[] }) {
  return (
    <Panel title="Intelligence Config Flags" subtitle="Toggle agent enablement (requires admin)">
      <div className="grid grid-cols-1 md:grid-cols-2 lg:grid-cols-3 gap-3">
        {flags.map((flag) => (
          <div key={flag.key} className="flex items-center justify-between p-3 bg-muted/30 rounded-lg">
            <span className="text-sm font-medium">{flag.key.replace('_enabled', '').replace(/_/g, ' ')}</span>
            <Badge variant={flag.value ? 'default' : 'outline'} className="gap-1">
              {flag.value ? (
                <>
                  <CheckCircle className="h-3 w-3" />
                  Enabled
                </>
              ) : (
                <>
                  <XCircle className="h-3 w-3" />
                  Disabled
                </>
              )}
            </Badge>
          </div>
        ))}
      </div>
    </Panel>
  );
}

export function AIAgentTab() {
  const [agentHealth, setAgentHealth] = useState<Record<string, AgentHealth>>({});
  const [performance, setPerformance] = useState<PerformanceAttribution | null>(null);
  const [configFlags, setConfigFlags] = useState<AgentConfig[]>([]);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);
  const [lastUpdated, setLastUpdated] = useState<Date | null>(null);
  const [runningAgents, setRunningAgents] = useState<Set<string>>(new Set());
  const [activeView, setActiveView] = useState<'cards' | 'table'>('cards');

  const fetchData = useCallback(async () => {
    try {
      setLoading(true);
      setError(null);
      
      const [healthRes, perfRes, flagsRes] = await Promise.all([
        fetch('/api/ai-hub/agents/health'),
        fetch('/api/ai-hub/performance/attribution'),
        fetch('/api/ai-hub/config-flags'),
      ]);

      if (!healthRes.ok) throw new Error('Failed to load agent health');
      if (!perfRes.ok) throw new Error('Failed to load performance');
      if (!flagsRes.ok) throw new Error('Failed to load config flags');

      const health = await healthRes.json();
      const perf = await perfRes.json();
      const flags = await flagsRes.json();

      setAgentHealth(health);
      setPerformance(perf);
      setConfigFlags(Object.entries(flags).map(([key, value]) => ({ key, value: Boolean(value) })));
      setLastUpdated(new Date());
    } catch (err) {
      setError(err instanceof Error ? err.message : 'Failed to load AI agents data');
    } finally {
      setLoading(false);
    }
  }, []);

  const runAgent = useCallback(async (agent: string) => {
    setRunningAgents(prev => new Set(prev).add(agent));
    try {
      const res = await fetch(`/api/ai-hub/agents/${agent}/run`, {
        method: 'POST',
      });
      const result = await res.json();
      if (!result.success) {
        alert(`Failed to run ${agent}: ${result.error || 'Unknown error'}`);
      }
      // Refresh data after run
      setTimeout(fetchData, 2000);
    } catch (err) {
      alert(`Failed to run ${agent}: ${err instanceof Error ? err.message : 'Unknown error'}`);
    } finally {
      setRunningAgents(prev => {
        const next = new Set(prev);
        next.delete(agent);
        return next;
      });
    }
  }, [fetchData]);

  useEffect(() => {
    fetchData();
    const interval = setInterval(fetchData, 60000);
    return () => clearInterval(interval);
  }, [fetchData]);

  const allAgents = useMemo(() => Object.values(AGENT_GROUPS).flat(), []);

  if (loading) {
    return (
      <div className="space-y-6">
        <div className="flex items-center justify-between">
          <div>
            <h2 className="text-xl font-semibold">AI Agents</h2>
            <p className="text-sm text-muted-foreground">Loading agent health and performance...</p>
          </div>
        </div>
        <div className="grid grid-cols-2 md:grid-cols-4 gap-3">
          {[1,2,3,4].map(i => <SkeletonKPI key={i} />)}
        </div>
        <div className="grid grid-cols-1 md:grid-cols-2 lg:grid-cols-3 gap-4">
          {Array.from({length: 16}).map((_, i) => <SkeletonCard key={i} />)}
        </div>
      </div>
    );
  }

  if (error) {
    return (
      <Panel title="AI Agents" subtitle="Performance tracking for all intelligence agents">
        <div className="text-center py-12">
          <AlertCircle className="h-12 w-12 text-red-500 mx-auto mb-4" />
          <p className="text-red-400">{error}</p>
          <Button onClick={fetchData} className="mt-4 flex items-center gap-1">
            <RefreshCw className="h-4 w-4" />
            Retry
          </Button>
        </div>
      </Panel>
    );
  }

  return (
    <div className="space-y-6">
      {/* Header */}
      <div className="flex flex-col sm:flex-row sm:items-center sm:justify-between gap-4">
        <div>
          <h2 className="text-xl font-semibold">AI Agents</h2>
          <p className="text-sm text-muted-foreground">
            Real-time health, performance attribution, and control for all 16 intelligence agents
          </p>
        </div>
        <div className="flex flex-wrap items-center gap-2">
          <div className="flex items-center gap-2 text-xs text-muted-foreground">
            <span className="flex items-center gap-1">
              <span className="w-2 h-2 rounded-full bg-emerald-500" />
              {Object.values(agentHealth).filter(h => h.status === 'healthy').length} Healthy
            </span>
            <span className="flex items-center gap-1">
              <span className="w-2 h-2 rounded-full bg-amber-500" />
              {Object.values(agentHealth).filter(h => h.status === 'degraded').length} Degraded
            </span>
            <span className="flex items-center gap-1">
              <span className="w-2 h-2 rounded-full bg-blue-500" />
              {Object.values(agentHealth).filter(h => h.status === 'dormant').length} Dormant
            </span>
          </div>
          {lastUpdated && (
            <span className="text-xs text-muted-foreground flex items-center gap-1">
              <Clock className="h-3 w-3" />
              Updated {lastUpdated.toLocaleTimeString()}
            </span>
          )}
          <div className="flex items-center gap-1">
            <Button 
              variant="outline" 
              size="sm" 
              onClick={() => setActiveView(v => v === 'cards' ? 'table' : 'cards')}
              className={activeView === 'cards' ? 'bg-primary text-primary-foreground' : ''}
            >
              <Cpu className="h-3 w-3" />
              Cards
            </Button>
            <Button 
              variant="outline" 
              size="sm" 
              onClick={() => setActiveView(v => v === 'cards' ? 'table' : 'cards')}
              className={activeView === 'table' ? 'bg-primary text-primary-foreground' : ''}
            >
              <BarChart2 className="h-3 w-3" />
              Table
            </Button>
            <Button onClick={fetchData} className="px-3 py-1.5 text-sm bg-primary text-primary-foreground rounded-lg hover:bg-primary/90 flex items-center gap-1">
              <RefreshCw className="h-4 w-4" />
              Refresh
            </Button>
          </div>
        </div>
      </div>

      {/* Performance Summary */}
      {performance && (
        <Panel title="30-Day Performance Attribution" subtitle="Aggregated across all agents and strategies">
          <PerformanceSummary performance={performance} />
          
          <div className="grid grid-cols-1 lg:grid-cols-2 gap-6 mt-4">
            <PerformanceChart 
              data={performance.by_agent} 
              title="Avg R by Agent (Source)" 
              color="#3b82f6" 
            />
            <PerformanceChart 
              data={performance.by_strategy || {}} 
              title="Avg R by Strategy" 
              color="#22c55e" 
            />
          </div>
        </Panel>
      )}

      {/* Agent Views */}
      <div className="space-y-6">
        {Object.entries(AGENT_GROUPS).map(([groupName, agents]) => (
          <Panel key={groupName} title={groupName} subtitle={`${agents.length} agents`}>
            {activeView === 'cards' ? (
              <div className="grid grid-cols-1 md:grid-cols-2 lg:grid-cols-3 gap-4">
                {agents.map(agent => (
                  <AgentCard
                    key={agent}
                    agent={agent}
                    health={agentHealth[agent] || null}
                    performanceByAgent={performance?.by_agent || {}}
                    configFlags={configFlags}
                    onRun={runAgent}
                    runningAgents={runningAgents}
                  />
                ))}
              </div>
            ) : (
              <div className="overflow-x-auto">
                <table className="w-full text-sm">
                  <thead>
                    <tr className="border-b border-border/30 bg-muted/50">
                      <th className="py-2 px-3 text-left font-medium text-muted-foreground">Agent</th>
                      <th className="py-2 px-3 text-center font-medium text-muted-foreground">Stage</th>
                      <th className="py-2 px-3 text-center font-medium text-muted-foreground">Status</th>
                      <th className="py-2 px-3 text-center font-medium text-muted-foreground">Last Run</th>
                      <th className="py-2 px-3 text-center font-medium text-muted-foreground">Avg Duration</th>
                      <th className="py-2 px-3 text-center font-medium text-muted-foreground">Runs / OK</th>
                      <th className="py-2 px-3 text-center font-medium text-muted-foreground">30d Avg R</th>
                      <th className="py-2 px-3 text-center font-medium text-muted-foreground">Action</th>
                    </tr>
                  </thead>
                  <tbody>
                    {agents.map(agent => {
                      const health = agentHealth[agent];
                      const displayName = AGENT_DISPLAY_NAMES[agent] || agent;
                      const status = health?.status || 'unknown';
                      const isEnabled = configFlags.find(f => f.key === `${agent}_enabled`)?.value ?? true;
                      const isRunning = runningAgents.has(agent);
                      
                      const perfKeys = [
                        health?.agent_name,
                        agent,
                        agent.replace('engine_', ''),
                        displayName,
                      ].filter(Boolean) as string[];
                      
                      let avgR: number | null = null;
                      for (const key of perfKeys) {
                        if (performance?.by_agent?.[key] !== undefined) {
                          avgR = performance.by_agent[key];
                          break;
                        }
                      }
                      
                      return (
                        <tr key={agent} className="border-b border-border/20 hover:bg-muted/30">
                          <td className="py-3 px-3">
                            <div className="font-medium text-sm">{displayName}</div>
                            <div className="text-xs text-muted-foreground">{agent}</div>
                          </td>
                          <td className="py-3 px-3 text-center">
                            {AGENT_LIFECYCLE_STAGE[agent] && (
                              <Badge variant="outline" className="text-xs h-5 px-2">
                                {AGENT_LIFECYCLE_STAGE[agent]}
                              </Badge>
                            )}
                          </td>
                          <td className="py-3 px-3 text-center">
                            <StatusBadge 
                              status={status} 
                              lastRun={health?.last_run || null}
                              consecutiveFailures={health?.consecutive_failures || 0}
                            />
                          </td>
                          <td className="py-3 px-3 text-center text-xs font-mono">
                            {health?.last_run ? new Date(health.last_run).toLocaleString() : 'Never'}
                          </td>
                          <td className="py-3 px-3 text-center text-xs font-mono">
                            {health ? (health.avg_duration_ms < 1000 ? `${health.avg_duration_ms.toFixed(0)}ms` : `${(health.avg_duration_ms/1000).toFixed(1)}s`) : '—'}
                          </td>
                          <td className="py-3 px-3 text-center text-xs font-mono">
                            {health ? `${health.total_runs} / ${health.total_successes}` : '0 / 0'}
                          </td>
                          <td className="py-3 px-3 text-center text-xs font-mono">
                            {avgR !== null ? (
                              <span className={avgR >= 0 ? 'text-emerald-400' : 'text-red-400'}>
                                {avgR.toFixed(4)}
                              </span>
                            ) : (
                              <span className="text-muted-foreground">—</span>
                            )}
                          </td>
                          <td className="py-3 px-3 text-center">
                            <Button
                              variant={isEnabled ? (isRunning ? 'secondary' : 'default') : 'outline'}
                              size="sm"
                              onClick={() => runAgent(agent)}
                              disabled={!isEnabled || isRunning}
                              className="w-full sm:w-auto"
                            >
                              {isRunning ? (
                                <>
                                  <Loader2 className="h-3 w-3 animate-spin mr-1" />
                                  Running
                                </>
                              ) : (
                                <>
                                  <Play className="h-3 w-3 mr-1" />
                                  Run
                                </>
                              )}
                            </Button>
                          </td>
                        </tr>
                      );
                    })}
                  </tbody>
                </table>
              </div>
            )}
          </Panel>
        ))}
      </div>

      {/* Config Flags */}
      <ConfigFlagsPanel flags={configFlags} />
    </div>
  );
}

export default AIAgentTab;