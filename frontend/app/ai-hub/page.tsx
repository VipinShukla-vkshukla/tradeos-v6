'use client';

import dynamic from 'next/dynamic';
import { Header } from '@/components/core/Header';
import { Sidebar } from '@/components/core/Sidebar';
import { useIntradayRegime } from '@/hooks/useIntradayRegime';
import { useLayoutStore } from '@/store/layoutStore';
import type { RegimeState } from '@/types/database';
import { isSupabaseConfigured, getSupabaseWarning, queries } from '@/lib/supabase';
import { KeyboardShortcutsProvider } from '@/hooks/useKeyboardShortcuts';
import { useState, useEffect } from 'react';
import { DevelopmentBanner } from '@/app/page';

// Dynamic import for AIHub to avoid SSR issues
const AIHub = dynamic(() => import('@/pages/AIHub').then(m => m.default), {
  ssr: false,
  loading: () => (
    <div className="flex items-center justify-center h-64">
      <div className="animate-spin rounded-full h-12 w-12 border-4 border-primary border-t-transparent" />
    </div>
  ),
});

export default function AIHubPage() {
  const [regime, setRegime] = useState<RegimeState>('NEUTRAL');
  const [aiStatus, setAiStatus] = useState<'AVAILABLE' | 'DEGRADED' | 'UNAVAILABLE' | 'DISABLED'>('AVAILABLE');
  const activeTabId = useLayoutStore((s) => s.activeTabId);
  const { intradayRegime, intradayLive } = useIntradayRegime();

  useEffect(() => {
    if (!isSupabaseConfigured()) return;
    let cancelled = false;

    const check = async () => {
      try {
        const { data } = await queries.getSystemConfig(['swing_market_regime']);
        const row = data?.find((r) => r.key === 'swing_market_regime');
        if (!cancelled && row?.value) {
          setRegime(row.value as RegimeState);
          return;
        }
        const { data: regimeData } = await queries.getMarketRegime();
        if (cancelled || !regimeData?.[0]) return;
        setRegime((regimeData[0].computed_regime ?? regimeData[0].regime) as RegimeState);
      } catch {
        // swallow
      }
    };

    void check();
    const t = setInterval(() => void check(), 60_000);
    return () => { cancelled = true; clearInterval(t); };
  }, []);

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

  const supabaseWarning = getSupabaseWarning();

  // Force the active tab to ai-intelligence when on this page
  useEffect(() => {
    if (activeTabId !== 'ai-intelligence') {
      // Don't change the store, just render AIHub directly
    }
  }, [activeTabId]);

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

          <main className="flex-1 min-w-0 overflow-auto">
            {supabaseWarning && <DevelopmentBanner message={supabaseWarning} />}
            <AIHub />
          </main>
        </div>
      </div>
    </KeyboardShortcutsProvider>
  );
}