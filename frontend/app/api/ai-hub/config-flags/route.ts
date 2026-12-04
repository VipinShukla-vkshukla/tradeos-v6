import { NextResponse } from 'next/server';
import { getSupabaseServer } from '@/lib/supabaseServer';

export async function GET() {
  try {
    const sb = getSupabaseServer();
    
    const { data: intelData, error: intelError } = await sb
      .from('system_config')
      .select('value')
      .eq('key', 'engine_intelligence_v2')
      .single();

    if (intelError || !intelData?.value) {
      return NextResponse.json({
        engine_intelligence_enabled: true,
        use_intelligence_exit: true,
        use_intelligence_sizing: true,
        use_intelligence_regime: true,
        use_intelligence_all: true,
        drift_sentinel_enabled: true,
        data_quality_enabled: true,
        risk_budget_enabled: true,
        exit_agent_enabled: true,
        entry_agent_enabled: true,
        param_adapter_enabled: true,
        regime_embedding_enabled: true,
        risk_budget_agent_enabled: true,
        portfolio_constraints_enabled: true,
      });
    }

    const intelligence = typeof intelData.value === 'string' ? JSON.parse(intelData.value) : intelData.value;
    const meta = intelligence.meta || {};

    return NextResponse.json({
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
    });
  } catch (error) {
    console.error('AI Hub config-flags GET error:', error);
    return NextResponse.json(
      { error: 'Failed to fetch config flags' },
      { status: 500 }
    );
  }
}

export async function POST(request: Request) {
  try {
    const sb = getSupabaseServer();
    const body = await request.json();
    
    // Get current intelligence
    const { data: intelData, error: intelError } = await sb
      .from('system_config')
      .select('value')
      .eq('key', 'engine_intelligence_v2')
      .single();

    if (intelError || !intelData?.value) {
      return NextResponse.json(
        { error: 'Intelligence not found' },
        { status: 404 }
      );
    }

    const intelligence = typeof intelData.value === 'string' ? JSON.parse(intelData.value) : intelData.value;
    
    if (!intelligence.meta) {
      intelligence.meta = {};
    }

    // Update meta with new flags
    for (const [key, value] of Object.entries(body)) {
      intelligence.meta[key] = value;
    }
    intelligence.meta.last_updated = new Date().toISOString();

    // Save back to Supabase
    const { error: updateError } = await sb
      .from('system_config')
      .upsert({
        key: 'engine_intelligence_v2',
        value: JSON.stringify(intelligence),
        updated_at: new Date().toISOString(),
      });

    if (updateError) {
      throw updateError;
    }

    return NextResponse.json({ success: true });
  } catch (error) {
    console.error('AI Hub config-flags POST error:', error);
    return NextResponse.json(
      { error: 'Failed to update config flags' },
      { status: 500 }
    );
  }
}