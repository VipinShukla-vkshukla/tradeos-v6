'use client';

import { useState, useEffect, useMemo } from 'react';
import { 
  Brain, Activity, AlertTriangle, CheckCircle, XCircle, 
  Clock, Zap, BarChart2, TrendingUp, TrendingDown,
  Settings, RefreshCw, AlertCircle
} from 'lucide-react';
import { Panel, KPICard } from '@/components/core/Panel';
import { DataGuard, SkeletonKPI, SkeletonCard } from '@/components/core/DataGuard';
import { Badge } from '@/components/ui/badge';
import { formatDate } from '@/lib/formatters';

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
  by_engine: Record<string, number>;
}

interface AgentConfig {
  key: string;
  value: boolean;
}

const AGENT_GROUPS = {
  'Phase 4 Core': [
    'engine_exit_agent', 'engine_entry_agent', 'engine_param_adapter',
    'engine_regime_embedding', 'engine_risk_budget', 'engine_drift_sentinel',
    'engine_data_quality', 'engine_portfolio_constraints',
  ],
  'Phase 4.5 (New)': [
    'engine_global_macro', 'engine_discovery', 'engine_news_sentiment',
  ],
  'Phase 5 Readiness': [
    'engine_fixed_cost_amortization', 'engine_execution_shortfall', 'engine_expiry_calendar',
  ],
  'Phase 5 Core (Dormant)': [
    'engine_kelly_sizing', 'engine_capital_recycling',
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

function StatusBadge({ status, lastRun, consecutiveFailures }: { 
  status: string; 
  lastRun: string | null;
  consecutiveFailures: number;
}) {
  const statusConfig = {
    healthy: { label: 'Healthy', className: 'bg-emerald-500/20 text-emerald-400', icon: <CheckCircle className="h-3 w-3" /> },
    degraded: { label: 'Degraded', className: 'bg-amber-500/20 text-amber-400', icon: <AlertTriangle className="h-3 w-3" /> },
    unhealthy: { label: 'Unhealthy', className: 'bg-red-500/20 text-red-400', icon: <XCircle className="h-3 w-3" /> },
    disabled: { label: 'Disabled', className: 'bg-slate-500/20 text-slate-400', icon: <Settings className="h-3 w-3" /> },
    dormant: { label: 'Dormant', className: 'bg-blue-500/20 text-blue-400', icon: <Zap className="h-3 w-3" /> },
  };
  
  const config = statusConfig[status as keyof typeof statusConfig] || statusConfig.disabled;
  
  return (
    <Badge className={`${config.className} flex items-center gap-1 px-2 py-1`}>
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

function AgentCard({ 
  agent, 
  health, 
  performanceByAgent,
  configFlags 
}: { 
  agent: string;
  health: AgentHealth | null;
  performanceByAgent: Record<string, number>;
  configFlags: AgentConfig[];
}) {
  const displayName = AGENT_DISPLAY_NAMES[agent] || agent.replace('engine_', '').replace(/_/g, ' ');
  const isEnabled = configFlags.find(f => f.key === `${agent}_enabled`)?.value ?? true;
  const status = health?.status || (isEnabled ? 'healthy' : 'disabled');
  
  // Try multiple keys to find performance data (health name, agent key, display name)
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

  return (
    <div className="bg-card border border-border rounded-lg p-4 hover:border-primary/30 transition-colors">
      <div className="flex items-start justify-between gap-4 mb-3">
        <div className="flex items-center gap-2">
          <Brain className="h-5 w-5 text-primary" />
          <div>
            <h4 className="font-medium text-sm">{displayName}</h4>
            <p className="text-xs text-muted-foreground">{agent}</p>
          </div>
        </div>
        <StatusBadge 
          status={status} 
          lastRun={health?.last_run || null}
          consecutiveFailures={health?.consecutive_failures || 0}
        />
      </div>

      <div className="grid grid-cols-2 gap-3 mb-3 text-sm">
        <div>
          <p className="text-muted-foreground">Last Run</p>
          <p className="font-mono">{formatTime(health?.last_run || null)}</p>
        </div>
        <div>
          <p className="text-muted-foreground">Avg Duration</p>
          <p className="font-mono">{formatDuration(health?.avg_duration_ms || 0)}</p>
        </div>
        <div>
          <p className="text-muted-foreground">Runs / Success</p>
          <p className="font-mono">
            {health?.total_runs || 0} / {health?.total_successes || 0}
          </p>
        </div>
        <div>
          <p className="text-muted-foreground">30d Avg R</p>
          <p className={`font-mono ${hasPerfData ? (avgR! >= 0 ? 'text-emerald-400' : 'text-red-400') : 'text-muted-foreground'}`}>
            {hasPerfData ? avgR!.toFixed(4) : '—'}
          </p>
        </div>
      </div>

      {health?.last_error && (
        <details className="group">
          <summary className="text-xs text-muted-foreground flex items-center gap-1 cursor-pointer">
            <AlertCircle className="h-3 w-3" />
            Last Error
          </summary>
          <pre className="mt-1 p-2 bg-muted/50 rounded text-xs text-red-300 overflow-x-auto">
            {health.last_error}
          </pre>
        </details>
      )}

      {!isEnabled && (
        <Badge variant="outline" className="mt-2 text-xs">
          <Settings className="h-3 w-3 mr-1" /> Disabled in config
        </Badge>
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
        icon={<TrendingUp className="h-4 w-4" />}
      />
      <KPICard 
        label="Max DD (30d)" 
        value={performance.max_dd_30d.toFixed(2)} 
        trend="down"
        icon={<TrendingDown className="h-4 w-4" />}
      />
      <KPICard 
        label="Win Rate (30d)" 
        value={`${(performance.win_rate_30d * 100).toFixed(1)}%`} 
        trend={performance.win_rate_30d >= 0.5 ? 'up' : 'down'}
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

  const fetchData = async () => {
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
  };

  useEffect(() => {
    fetchData();
    const interval = setInterval(fetchData, 60000); // Refresh every 60s
    return () => clearInterval(interval);
  }, []);

  // Flatten all agents from groups
  const allAgents = useMemo(() => 
    Object.values(AGENT_GROUPS).flat(), 
    []
  );

  if (loading) {
    return (
      <div className="space-y-4">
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
          <button onClick={fetchData} className="mt-4 px-4 py-2 bg-primary text-primary-foreground rounded-lg">
            <RefreshCw className="h-4 w-4 mr-2 inline" /> Retry
          </button>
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
            Real-time health, performance attribution, and configuration for all 16 intelligence agents
          </p>
        </div>
        <div className="flex items-center gap-2">
          {lastUpdated && (
            <span className="text-xs text-muted-foreground flex items-center gap-1">
              <Clock className="h-3 w-3" />
              Updated {lastUpdated.toLocaleTimeString()}
            </span>
          )}
          <button onClick={fetchData} className="px-3 py-1.5 text-sm bg-primary text-primary-foreground rounded-lg hover:bg-primary/90 flex items-center gap-1">
            <RefreshCw className="h-4 w-4" />
            Refresh
          </button>
        </div>
      </div>

      {/* Performance Summary */}
      {performance && (
        <Panel title="30-Day Performance Attribution" subtitle="Aggregated across all agents and engines">
          <PerformanceSummary performance={performance} />
          
          <div className="grid grid-cols-1 md:grid-cols-2 gap-4 mt-4">
            <div>
              <h4 className="font-medium mb-2 text-sm">By Agent</h4>
              {Object.keys(performance.by_agent).length === 0 ? (
                <p className="text-sm text-muted-foreground py-4">No agent performance data yet</p>
              ) : (
                <div className="space-y-1 text-sm">
                  {Object.entries(performance.by_agent).map(([agent, avgR]) => (
                    <div key={agent} className="flex justify-between py-1 border-b border-border/50">
                      <span className="text-muted-foreground">{AGENT_DISPLAY_NAMES[agent] || agent}</span>
                      <span className={`${avgR >= 0 ? 'text-emerald-400' : 'text-red-400'} font-mono`}>
                        {avgR.toFixed(4)}
                      </span>
                    </div>
                  ))}
                </div>
              )}
            </div>
            <div>
              <h4 className="font-medium mb-2 text-sm">By Strategy</h4>
              {Object.keys(performance.by_strategy || {}).length === 0 ? (
                <p className="text-sm text-muted-foreground py-4">No strategy performance data yet</p>
              ) : (
                <div className="space-y-1 text-sm">
                  {Object.entries(performance.by_strategy || {}).map(([strategy, avgR]) => (
                    <div key={strategy} className="flex justify-between py-1 border-b border-border/50">
                      <span className="text-muted-foreground">{strategy}</span>
                      <span className={`${avgR >= 0 ? 'text-emerald-400' : 'text-red-400'} font-mono`}>
                        {avgR.toFixed(4)}
                      </span>
                    </div>
                  ))}
                </div>
              )}
            </div>
          </div>
        </Panel>
      )}

      {/* Agent Groups */}
      {Object.entries(AGENT_GROUPS).map(([groupName, agents]) => (
        <Panel key={groupName} title={groupName} subtitle={`${agents.length} agents`}>
          <div className="grid grid-cols-1 md:grid-cols-2 lg:grid-cols-3 gap-4">
            {agents.map(agent => (
              <AgentCard
                key={agent}
                agent={agent}
                health={agentHealth[agent] || null}
                performanceByAgent={performance?.by_agent || {}}
                configFlags={configFlags}
              />
            ))}
          </div>
        </Panel>
      ))}

      {/* Config Flags */}
      <ConfigFlagsPanel flags={configFlags} />
    </div>
  );
}

export default AIAgentTab;