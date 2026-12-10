'use client';

import { useState, useEffect } from 'react';
import { Header } from '@/components/core/Header';
import { Sidebar } from '@/components/core/Sidebar';
import { DailyBookSummary } from '@/components/core/DailyBookSummary';
import { useLayoutStore } from '@/store/layoutStore';
import { isSupabaseConfigured, getSupabaseWarning, queries } from '@/lib/supabase';
import { KeyboardShortcutsProvider } from '@/hooks/useKeyboardShortcuts';
import { useIntradayRegime } from '@/hooks/useIntradayRegime';
import { startVisiblePolling } from '@/lib/visiblePolling';
import type { RegimeState } from '@/types/database';

import { OverviewTab } from '@/components/tabs/OverviewTab';
import { PerformanceTab } from '@/components/tabs/PerformanceTab';
import { PositionsTab } from '@/components/tabs/PositionsTab';
import { IntradayTab } from '@/components/tabs/IntradayTab';
import { AIAgentTab } from '@/components/tabs/AIAgentTab';
import { AllocatorTab } from '@/components/tabs/AllocatorTab';
import { BrainEngineTab } from '@/components/tabs/BrainEngineTab';
import { AIIntelTab } from '@/components/tabs/AIIntelTab';
import { DataManagementTab } from '@/components/tabs/DataManagementTab';

export function DevelopmentBanner({ message }: { message: string }) {
  return (
    <div className="mb-4 rounded-lg border border-warning/30 bg-warning/10 px-4 py-2.5 text-xs text-warning">
      {message}
    </div>
  );
}

const SWING_REGIMES: RegimeState[] = ['TRENDING', 'RISK ON', 'NEUTRAL', 'RECOVERING', 'RISK OFF'];

function istDatePart(d: Date): string {
  const parts = new Intl.DateTimeFormat('en-GB', {
    timeZone: 'Asia/Kolkata', year: 'numeric', month: '2-digit', day: '2-digit',
  }).formatToParts(d);
  const get = (t: string) => parts.find((p) => p.type === t)?.value ?? '';
  return `${get('year')}-${get('month')}-${get('day')}`;
}

function isTodayIST(iso: string | null | undefined): boolean {
  if (!iso) return false;
  const d = new Date(iso);
  return !Number.isNaN(d.getTime()) && istDatePart(d) === istDatePart(new Date());
}

function normalizeSwingRegime(raw: unknown): RegimeState | null {
  if (typeof raw !== 'string') return null;
  const normalised = raw.trim().toUpperCase().replace(/_/g, ' ');
  return SWING_REGIMES.includes(normalised as RegimeState)
    ? (normalised as RegimeState)
    : null;
}

export default function Dashboard() {
  const [regime, setRegime] = useState<RegimeState>('NEUTRAL');
  const [aiStatus, setAiStatus] = useState<'AVAILABLE' | 'DEGRADED' | 'UNAVAILABLE' | 'DISABLED'>('AVAILABLE');
  const activeTabId = useLayoutStore((s) => s.activeTabId);

  // Drives both the sidebar's live dot and the header's INTRADAY badge. The
  // heartbeat poll already ran here for the dot; the hook reuses that same
  // 60s timer to also read the daemon's mirrored regime state.
  const { intradayRegime, intradayLive } = useIntradayRegime();

  // Swing regime is mirrored live to system_config['swing_market_regime'] by
  // the daemon (same pattern as intraday_market_regime). Use that mirror
  // FIRST so the badge reflects live intraday market conditions — but only
  // when it was written today (IST) and the daemon is live (the hook's
  // intradayLive, i.e. heartbeat <20min old). Yesterday's leftover mirror, or
  // any mirror after the close, must not masquerade as the live value: fall
  // back to the EOD market_regime table (computed_regime, else regime). The
  // effect re-runs when intradayLive flips, so the post-close flip back to
  // EOD happens immediately rather than at some later poll.
  useEffect(() => {
    if (!isSupabaseConfigured()) return;
    let cancelled = false;

    const check = async () => {
      try {
        if (intradayLive) {
          const { data } = await queries.getSystemConfig(['swing_market_regime']);
          const row = data?.find((r) => r.key === 'swing_market_regime');
          const liveRegime = normalizeSwingRegime(row?.value);
          if (!cancelled && liveRegime && isTodayIST(row?.updated_at)) {
            setRegime(liveRegime);
            return;
          }
        }
        const { data: regimeData } = await queries.getMarketRegime();
        if (!cancelled && regimeData?.[0]) {
          const eodRegime = regimeData[0].computed_regime ?? regimeData[0].regime;
          if (eodRegime) setRegime(eodRegime as RegimeState);
        }
      } catch {
        // swallow — next poll will retry
      }
    };

    void check();
    const stopPolling = startVisiblePolling(() => void check(), 60_000);
    return () => { cancelled = true; stopPolling(); };
  }, [intradayLive]);

  useEffect(() => {
    if (!isSupabaseConfigured()) return;
    queries.getSystemConfig(['ai_active_provider', 'ai_provider', 'ai_fallback_mode']).then(({ data }) => {
      if (!data) return;
      const cfg = Object.fromEntries(data.map((r) => [r.key, r.value]));
      const provider = cfg['ai_active_provider'] || cfg['ai_provider'];
      if (!provider || provider === 'disabled') setAiStatus('DISABLED');
      else if (cfg['ai_fallback_mode'] === 'true') setAiStatus('DEGRADED');
      else setAiStatus('AVAILABLE');
    });
  }, []);

  function renderTab() {
    switch (activeTabId) {
      case 'overview':        return <OverviewTab />;
      case 'positions':       return <PositionsTab />;
      case 'intraday':        return <IntradayTab />;
      case 'ai-agents':       return <AIAgentTab />;
      case 'performance':     return <PerformanceTab />;
      case 'allocator':       return <AllocatorTab />;
      case 'brain-engine':    return <BrainEngineTab />;
      case 'ai-intelligence': return <AIIntelTab />;
      case 'data-management': return <DataManagementTab />;
      default:                return <OverviewTab />;
    }
  }

  const supabaseWarning = getSupabaseWarning();

  return (
    <KeyboardShortcutsProvider>
      <div className="h-screen bg-dashboard flex flex-col overflow-hidden">
        <Header
          marketRegime={regime}
          intradayRegime={intradayRegime}
          intradayLive={intradayLive}
          aiProviderStatus={aiStatus}
        />

        <div className="flex flex-1 min-h-0">
          <Sidebar intradayLive={intradayLive} />

          <main className="flex-1 min-w-0 overflow-auto p-4">
            {supabaseWarning && <DevelopmentBanner message={supabaseWarning} />}

            {/* Only on Overview — matches Main.dc.html exactly. Positions &
                P&L has its own distinct KPI row (Open Positions/Unrealized/
                Open Risk/Avg R) in PositionsPnL.dc.html, not this block —
                showing both would duplicate the same book-value numbers. */}
            {activeTabId === 'overview' && (
              <div className="mb-4">
                <DailyBookSummary />
              </div>
            )}

            {renderTab()}
          </main>
        </div>
      </div>
    </KeyboardShortcutsProvider>
  );
}
