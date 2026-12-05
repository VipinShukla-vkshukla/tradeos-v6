import { NextResponse } from 'next/server';
import { createClient } from '@supabase/supabase-js';
import { spawn } from 'child_process';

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

// Store running processes to prevent duplicate runs
const runningAgents = new Set<string>();

function runAgentModule(agentModule: string): Promise<{ success: boolean; output: string; error?: string }> {
  return new Promise((resolve) => {
    const pythonCmd = process.platform === 'win32' ? 'python' : 'python3';
    console.log('[Agent Run] Spawning:', pythonCmd, '-m', `backend.swing.brain.${agentModule}`, '--once');
    console.log('[Agent Run] CWD:', process.cwd());
    console.log('[Agent Run] PYTHONPATH:', process.cwd());
    
    const child = spawn(pythonCmd, ['-m', `backend.swing.brain.${agentModule}`, '--once'], {
      cwd: process.cwd(),
      env: { ...process.env, PYTHONPATH: process.cwd() },
    });

    let stdout = '';
    let stderr = '';

    child.stdout.on('data', (data) => {
      stdout += data.toString();
    });

    child.stderr.on('data', (data) => {
      stderr += data.toString();
      console.log('[Agent Run] stderr:', data.toString());
    });

    child.on('close', (code) => {
      console.log('[Agent Run] Process exited with code:', code);
      console.log('[Agent Run] stdout length:', stdout.length);
      console.log('[Agent Run] stderr length:', stderr.length);
      if (code === 0) {
        resolve({ success: true, output: stdout });
      } else {
        resolve({ success: false, output: stdout, error: stderr || `Process exited with code ${code}` });
      }
    });

    child.on('error', (err) => {
      console.error('[Agent Run] Spawn error:', err);
      resolve({ success: false, output: stdout, error: `Failed to spawn: ${err.message}` });
    });

    // Timeout after 5 minutes
    setTimeout(() => {
      if (!child.killed) {
        child.kill('SIGTERM');
        resolve({ success: false, output: stdout, error: 'Timeout after 5 minutes' });
      }
    }, 300000);
  });
}

export async function POST(
  request: Request,
  { params }: { params: Promise<{ name: string }> }
) {
  try {
    const { name } = await params;
    console.log('[Agent Run] Requested agent:', name);
    
    // Try multiple key formats for flexibility
    const possibleKeys = [
      name,
      name.replace('-', '_'),
      name.replace('_', '-'),
    ];
    
    let agentKey: string | null = null;
    for (const key of possibleKeys) {
      if (AGENT_MAP[key]) {
        agentKey = key;
        break;
      }
    }
    
    console.log('[Agent Run] Possible keys:', possibleKeys, 'Found:', agentKey, 'Available:', Object.keys(AGENT_MAP));
    
    if (!agentKey) {
      return NextResponse.json(
        { error: `Unknown agent: ${name}. Available: ${Object.keys(AGENT_MAP).join(', ')}` },
        { status: 404 }
      );
    }

    if (runningAgents.has(agentKey)) {
      return NextResponse.json(
        { error: `Agent ${name} is already running` },
        { status: 409 }
      );
    }

    runningAgents.add(agentKey);

    try {
      // Execute the agent module directly
      const result = await runAgentModule(AGENT_MAP[agentKey]);

      if (result.success) {
        // Update heartbeat with success
        if (supabase) {
          await supabase
            .from('agent_heartbeats')
            .upsert({
              agent_name: AGENT_MAP[agentKey],
              status: 'healthy',
              last_run: new Date().toISOString(),
              last_success: new Date().toISOString(),
              metadata: { manual_trigger: true, triggered_at: new Date().toISOString() },
            });
        }

        return NextResponse.json({ 
          success: true, 
          message: `Agent ${name} completed successfully`,
          output: result.output.slice(-2000), // Return last 2000 chars
        });
      } else {
        // Update heartbeat with error
        if (supabase) {
          await supabase
            .from('agent_heartbeats')
            .upsert({
              agent_name: AGENT_MAP[agentKey],
              status: 'unhealthy',
              last_run: new Date().toISOString(),
              last_error: result.error || 'Unknown error',
              metadata: { manual_trigger: true, triggered_at: new Date().toISOString() },
            });
        }

        return NextResponse.json(
          { 
            success: false, 
            error: result.error || 'Agent execution failed',
            output: result.output.slice(-2000),
          },
          { status: 500 }
        );
      }
    } finally {
      runningAgents.delete(agentKey);
    }
  } catch (error) {
    runningAgents.delete(agentKey);
    console.error('Agent run error:', error);
    return NextResponse.json(
      { error: `Failed to run agent: ${error instanceof Error ? error.message : 'Unknown error'}` },
      { status: 500 }
    );
  }
}