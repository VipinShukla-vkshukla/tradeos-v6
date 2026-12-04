import { NextResponse } from 'next/server';
import { createClient } from '@supabase/supabase-js';

const supabaseUrl = process.env.NEXT_PUBLIC_SUPABASE_URL;
const supabaseAnonKey = process.env.NEXT_PUBLIC_SUPABASE_ANON_KEY;

const supabase = supabaseUrl && supabaseAnonKey 
  ? createClient(supabaseUrl, supabaseAnonKey)
  : null;

export async function GET(request: Request) {
  try {
    if (!supabase) {
      return NextResponse.json({ error: 'Supabase not configured' }, { status: 500 });
    }

    const { searchParams } = new URL(request.url);
    const days = parseInt(searchParams.get('days') || '30', 10);
    const since = new Date(Date.now() - days * 24 * 60 * 60 * 1000).toISOString().split('T')[0];

    // Get closed positions with agent attribution
    // Use 'source' column (engine name) and 'strategy' for attribution
    const { data: closed, error } = await supabase
      .from('closed_positions')
      .select('source, strategy, r_multiple, realized_pnl, exit_date')
      .gte('exit_date', since);

    if (error) {
      console.error('Performance attribution query error:', error);
      return NextResponse.json({ error: error.message }, { status: 500 });
    }

    const trades = (closed || []).filter(t => t.r_multiple !== null && t.r_multiple !== undefined);

    if (trades.length === 0) {
      return NextResponse.json({
        net_r_30d: 0,
        max_dd_30d: 0,
        win_rate_30d: 0,
        total_trades_30d: 0,
        by_agent: {},
        by_engine: {},
      });
    }

    const totalTrades = trades.length;
    const wins = trades.filter(t => (t.r_multiple || 0) > 0).length;
    const winRate = wins / totalTrades;

    const rVals = trades.map(t => t.r_multiple || 0);
    const netR = rVals.reduce((a, b) => a + b, 0) / rVals.length;

    // Max drawdown
    let runningPeak = 0;
    let maxDD = 0;
    let cumulative = 0;
    for (const t of trades) {
      const r = t.r_multiple || 0;
      cumulative += r;
      if (cumulative > runningPeak) runningPeak = cumulative;
      const dd = runningPeak - cumulative;
      if (dd > maxDD) maxDD = dd;
    }

    // By agent (using source as agent identifier)
    const byAgentMap: Record<string, number[]> = {};
    for (const t of trades) {
      const agent = t.source || 'unknown';
      const r = t.r_multiple || 0;
      if (!byAgentMap[agent]) byAgentMap[agent] = [];
      byAgentMap[agent].push(r);
    }
    const byAgent: Record<string, number> = {};
    for (const [agent, vals] of Object.entries(byAgentMap)) {
      byAgent[agent] = vals.reduce((a, b) => a + b, 0) / vals.length;
    }

    // By strategy
    const byStrategyMap: Record<string, number[]> = {};
    for (const t of trades) {
      const strategy = t.strategy || 'unknown';
      const r = t.r_multiple || 0;
      if (!byStrategyMap[strategy]) byStrategyMap[strategy] = [];
      byStrategyMap[strategy].push(r);
    }
    const byStrategy: Record<string, number> = {};
    for (const [strategy, vals] of Object.entries(byStrategyMap)) {
      byStrategy[strategy] = vals.reduce((a, b) => a + b, 0) / vals.length;
    }

    return NextResponse.json({
      net_r_30d: Math.round(netR * 10000) / 10000,
      max_dd_30d: Math.round(maxDD * 10000) / 10000,
      win_rate_30d: Math.round(winRate * 10000) / 10000,
      total_trades_30d: totalTrades,
      by_agent: Object.fromEntries(Object.entries(byAgent).map(([k, v]) => [k, Math.round(v * 10000) / 10000])),
      by_strategy: Object.fromEntries(Object.entries(byStrategy).map(([k, v]) => [k, Math.round(v * 10000) / 10000])),
    });
  } catch (err) {
    console.error('Performance attribution API error:', err);
    return NextResponse.json({ error: 'Internal server error' }, { status: 500 });
  }
}