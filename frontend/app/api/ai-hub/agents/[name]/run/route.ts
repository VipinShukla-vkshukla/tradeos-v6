import { NextResponse } from 'next/server';
import { createClient } from '@supabase/supabase-js';

const supabaseUrl = process.env.NEXT_PUBLIC_SUPABASE_URL;
const supabaseAnonKey = process.env.NEXT_PUBLIC_SUPABASE_ANON_KEY;

const supabase = supabaseUrl && supabaseAnonKey 
  ? createClient(supabaseUrl, supabaseAnonKey)
  : null;

const AGENT_MAP: Record<string, string> = {
  'engine_exit_agent': 'engine_exit_agent',
  'engine_entry_agent': 'engine_entry_agent',
  'engine_param_adapter': 'engine_param_adapter',
  'engine_regime_embedding': 'engine_regime_embedding',
  'engine_risk_budget': 'engine_risk_budget',
  'engine_drift_sentinel': 'engine_drift_sentinel',
  'engine_data_quality': 'engine_data_quality',
  'engine_portfolio_constraints': 'engine_portfolio_constraints',
  'engine_global_macro': 'engine_global_macro',
  'engine_discovery': 'engine_discovery',
  'engine_news_sentiment': 'engine_news_sentiment',
  'engine_fixed_cost_amortization': 'engine_fixed_cost_amortization',
  'engine_execution_shortfall': 'engine_execution_shortfall',
  'engine_expiry_calendar': 'engine_expiry_calendar',
  'engine_kelly_sizing': 'engine_kelly_sizing',
  'engine_capital_recycling': 'engine_capital_recycling',
};

export async function POST(
  request: Request,
  { params }: { params: Promise<{ name: string }> }
) {
  try {
    const { name } = await params;
    const agentKey = name.replace('-', '_');
    
    if (!AGENT_MAP[agentKey]) {
      return NextResponse.json(
        { error: `Unknown agent: ${name}` },
        { status: 404 }
      );
    }

    if (!supabase) {
      return NextResponse.json(
        { error: 'Supabase not configured' },
        { status: 500 }
      );
    }
    
    // Trigger agent run by updating its heartbeat
    // The actual agent runner picks up 'pending' status on its next cycle
    const { error } = await supabase
      .from('agent_heartbeats')
      .upsert({
        agent_name: AGENT_MAP[agentKey],
        status: 'pending',
        last_run: new Date().toISOString(),
        metadata: { manual_trigger: true, triggered_at: new Date().toISOString() },
      });

    if (error) {
      console.error('Agent trigger error:', error);
      return NextResponse.json(
        { error: 'Failed to trigger agent' },
        { status: 500 }
      );
    }

    return NextResponse.json({ 
      success: true, 
      message: `Agent ${name} triggered. Will run on next cycle.` 
    });
  } catch (error) {
    console.error('Agent run error:', error);
    return NextResponse.json(
      { error: 'Failed to run agent' },
      { status: 500 }
    );
  }
}