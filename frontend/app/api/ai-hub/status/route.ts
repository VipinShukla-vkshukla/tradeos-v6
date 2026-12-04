import { NextResponse } from 'next/server';
import { getSupabaseServer } from '@/lib/supabaseServer';

export async function GET() {
  try {
    const sb = getSupabaseServer();
    
    // Fetch ENGINE_INTELLIGENCE_v2 from system_config
    const { data: intelData, error: intelError } = await sb
      .from('system_config')
      .select('value')
      .eq('key', 'engine_intelligence_v2')
      .single();

    if (intelError || !intelData?.value) {
      return NextResponse.json({
        intelligence: {
          version: 2,
          last_optimized: null,
          live_engines: 0,
          total_engines: 0,
          gates_passed: 0,
          recent_decisions: [],
        },
        engines: {},
        agents: {},
        performance: {},
        decommission: [],
        llm_usage: {
          total_calls: 0,
          cost_usd: 0,
          budget_usd: 10,
          budget_used_pct: 0,
          avg_latency_ms: 0,
          by_model: {},
          by_tier: {},
        },
        config_flags: {},
        last_updated: new Date().toISOString(),
      });
    }

    const intelligence = typeof intelData.value === 'string' ? JSON.parse(intelData.value) : intelData.value;
    
    // Fetch agent heartbeats
    const { data: heartbeats } = await sb
      .from('agent_heartbeats')
      .select('*');

    const agents: Record<string, any> = {};
    if (heartbeats) {
      for (const hb of heartbeats) {
        agents[hb.agent_name] = {
          agent_name: hb.agent_name,
          status: hb.status,
          last_run: hb.last_run,
          last_success: hb.last_success,
          consecutive_failures: hb.consecutive_failures,
          total_runs: hb.total_runs,
          total_successes: hb.total_successes,
          avg_duration_ms: hb.avg_duration_ms,
          last_error: hb.last_error,
        };
      }
    }

    // Fetch LLM usage from ai_usage_log
    const { data: usageData } = await sb
      .from('ai_usage_log')
      .select('*')
      .gte('created_at', new Date(new Date().setDate(1)).toISOString()); // This month

    let llm_usage = {
      total_calls: 0,
      cost_usd: 0,
      budget_usd: 10,
      budget_used_pct: 0,
      avg_latency_ms: 0,
      by_model: {} as Record<string, number>,
      by_tier: {} as Record<string, number>,
    };

    if (usageData && usageData.length > 0) {
      const totalCalls = usageData.length;
      const totalCost = usageData.reduce((sum, u) => sum + (u.cost_usd || 0), 0);
      const avgLatency = usageData.reduce((sum, u) => sum + (u.latency_ms || 0), 0) / totalCalls;
      const byModel: Record<string, number> = {};
      const byTier: Record<string, number> = { free: 0, cheap: 0 };

      for (const u of usageData) {
        const model = u.model || 'unknown';
        byModel[model] = (byModel[model] || 0) + 1;
        if (model.includes(':free') || model.includes('free')) {
          byTier.free = (byTier.free || 0) + 1;
        } else {
          byTier.cheap = (byTier.cheap || 0) + 1;
        }
      }

      llm_usage = {
        total_calls: totalCalls,
        cost_usd: totalCost,
        budget_usd: 10,
        budget_used_pct: (totalCost / 10) * 100,
        avg_latency_ms: avgLatency,
        by_model: byModel,
        by_tier: byTier,
      };
    }

    // Fetch performance from portfolio_metrics
    const { data: perfData } = await sb
      .from('portfolio_metrics')
      .select('*')
      .order('date', { ascending: false })
      .limit(1);

    let performance: Record<string, any> = {
      net_r_30d: 0,
      max_dd_30d: 0,
      win_rate_30d: 0,
      total_trades_30d: 0,
      by_engine: {},
      by_agent: {},
    };

    if (perfData && perfData.length > 0) {
      performance = {
        net_r_30d: perfData[0].net_r_30d || 0,
        max_dd_30d: perfData[0].max_drawdown || 0,
        win_rate_30d: perfData[0].win_rate_30d || 0,
        total_trades_30d: perfData[0].total_trades_30d || 0,
        by_engine: {},
        by_agent: {},
      };
    }

    // Fetch decommission info (placeholder)
    const decommission = [
      { system: 'Legacy Brain', status: 'REPLACED', target_date: '2025-12-31', progress_pct: 100 },
      { system: 'Old Allocator', status: 'MIGRATING', target_date: '2026-06-30', progress_pct: 60 },
    ];

    // Build engines summary
    const engines: Record<string, any> = {};
    const engineIntel = intelligence.engines || {};
    for (const [name, eng] of Object.entries(engineIntel)) {
      const e = eng as any;
      engines[name] = {
        lifecycle: e.lifecycle || 'ACTIVE',
        framework: e.framework || 'SWING',
        regime_weights: e.regime_weights || {},
        exit_policy: e.exit_policy || {},
        entry_params: e.entry_params || {},
        performance: e.performance || {
          net_r_30d: 0,
          win_rate_30d: 0,
          trades_30d: 0,
          max_dd_30d: 0,
        },
      };
    }

    // Build config flags
    const meta = intelligence.meta || {};
    const config_flags = {
      engine_intelligence_enabled: meta.engine_intelligence_enabled !== false,
      use_intelligence_exit: meta.use_intelligence_exit !== false,
      use_intelligence_sizing: meta.use_intelligence_sizing !== false,
      use_intelligence_regime: meta.use_intelligence_regime !== false,
      use_intelligence_all: meta.use_intelligence_all !== false,
      drift_sentinel_enabled: meta.drift_sentinel_enabled !== false,
      data_quality_enabled: meta.data_quality_enabled !== false,
      risk_budget_enabled: meta.risk_budget_enabled !== false,
      exit_agent_enabled: meta.exit_agent_enabled !== false,
      entry_agent_enabled: meta.entry_agent_enabled !== false,
      param_adapter_enabled: meta.param_adapter_enabled !== false,
      regime_embedding_enabled: meta.regime_embedding_enabled !== false,
      risk_budget_agent_enabled: meta.risk_budget_agent_enabled !== false,
      portfolio_constraints_enabled: meta.portfolio_constraints_enabled !== false,
    };

    return NextResponse.json({
      intelligence,
      engines,
      agents,
      performance,
      decommission,
      llm_usage,
      config_flags,
      last_updated: intelligence.meta?.last_optimized || new Date().toISOString(),
    });
  } catch (error) {
    console.error('AI Hub status error:', error);
    return NextResponse.json(
      { error: 'Failed to fetch AI Hub status' },
      { status: 500 }
    );
  }
}