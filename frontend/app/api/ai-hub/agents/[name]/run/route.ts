import { NextResponse } from 'next/server';
import { getSupabaseServer } from '@/lib/supabaseServer';

const AGENT_MAP: Record<string, string> = {
  'engine_exit_agent': 'engine_exit_agent',
  'engine_entry_agent': 'engine_entry_agent',
  'engine_param_adapter': 'engine_param_adapter',
  'engine_regime_embedding': 'engine_regime_embedding',
  'engine_risk_budget': 'engine_risk_budget',
  'engine_drift_sentinel': 'engine_drift_sentinel',
  'engine_data_quality': 'engine_data_quality',
  'engine_portfolio_constraints': 'engine_portfolio_constraints',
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

    const sb = getSupabaseServer();
    
    // Trigger agent run by updating its last_run to force a check
    // In a real implementation, this would trigger the agent via a queue or direct call
    // For now, we just update the heartbeat to mark it as "needs run"
    const { error } = await sb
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
      message: `Agent ${name} triggered` 
    });
  } catch (error) {
    console.error('Agent run error:', error);
    return NextResponse.json(
      { error: 'Failed to run agent' },
      { status: 500 }
    );
  }
}