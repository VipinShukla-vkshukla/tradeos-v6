import { NextResponse } from 'next/server';
import { createClient } from '@supabase/supabase-js';

const supabaseUrl = process.env.NEXT_PUBLIC_SUPABASE_URL;
const supabaseAnonKey = process.env.NEXT_PUBLIC_SUPABASE_ANON_KEY;

const supabase = supabaseUrl && supabaseAnonKey 
  ? createClient(supabaseUrl, supabaseAnonKey)
  : null;

export async function GET() {
  try {
    if (!supabase) {
      return NextResponse.json({ error: 'Supabase not configured' }, { status: 500 });
    }

    const { data, error } = await supabase
      .from('agent_heartbeats')
      .select('*')
      .order('updated_at', { ascending: false });

    if (error) {
      console.error('Agent health query error:', error);
      return NextResponse.json({ error: error.message }, { status: 500 });
    }

    // Transform to match expected format
    const health: Record<string, any> = {};
    (data || []).forEach((row) => {
      health[row.agent_name] = {
        agent_name: row.agent_name,
        status: row.status,
        last_run: row.last_run,
        last_success: row.last_success,
        consecutive_failures: row.consecutive_failures,
        total_runs: row.total_runs,
        total_successes: row.total_successes,
        avg_duration_ms: row.avg_duration_ms,
        last_error: row.last_error,
        metadata: row.metadata || {},
      };
    });

    return NextResponse.json(health);
  } catch (err) {
    console.error('Agent health API error:', err);
    return NextResponse.json({ error: 'Internal server error' }, { status: 500 });
  }
}