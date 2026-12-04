import { NextResponse } from 'next/server';
import { getSupabaseServer } from '@/lib/supabaseServer';

export async function POST(request: Request) {
  try {
    const { searchParams } = new URL(request.url);
    const version = searchParams.get('version');
    
    if (!version) {
      return NextResponse.json(
        { error: 'Version parameter required' },
        { status: 400 }
      );
    }

    const sb = getSupabaseServer();
    
    // Get the rollback proposal from brain_proposals
    const { data: proposals, error: propError } = await sb
      .from('brain_proposals')
      .select('*')
      .eq('proposal_type', 'ENGINE_PARAMETERS')
      .eq('status', 'APPLIED')
      .order('created_at', { ascending: false })
      .limit(50);

    if (propError) {
      throw propError;
    }

    // Find the proposal matching the version
    // In a real implementation, versions would be tracked in intelligence meta
    // For now, we'll just return an error asking for proper implementation
    
    return NextResponse.json(
      { 
        error: 'Rollback requires versioned intelligence snapshots. Use the rollback_engine_intelligence.py tool directly for now.',
        detail: `Version ${version} not found in web API. Run: python backend/tools/rollback_engine_intelligence.py --version ${version}`
      },
      { status: 501 }
    );
  } catch (error) {
    console.error('Rollback error:', error);
    return NextResponse.json(
      { error: 'Rollback failed' },
      { status: 500 }
    );
  }
}