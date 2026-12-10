'use client';

// The header's SECOND regime badge.
//
// Swing has a row in market_regime the UI can read once on mount. Intraday's
// classifier (backend/intraday/market_context.py) has no table of its own —
// the daemon mirrors its state into system_config['intraday_market_regime']
// only when the state actually changes. This hook reuses the heartbeat poll
// the dashboard already ran for the sidebar's live dot, so showing both
// regimes costs one extra tiny key/value read per minute, not a new channel
// and not a new high-frequency query.

import { useEffect, useState } from 'react';
import { isSupabaseConfigured, queries } from '@/lib/supabase';
import { startVisiblePolling } from '@/lib/visiblePolling';
import type { IntradayRegimeState } from '@/types/database';

const VALID: IntradayRegimeState[] = ['RISK_ON', 'NEUTRAL', 'CAUTION', 'RISK_OFF'];
const STALE_AFTER_MS = 20 * 60_000; // same threshold the sidebar live dot uses

export function useIntradayRegime() {
  const [intradayRegime, setIntradayRegime] = useState<IntradayRegimeState | null>(null);
  const [intradayLive, setIntradayLive] = useState(false);

  useEffect(() => {
    if (!isSupabaseConfigured()) return;
    let cancelled = false;

    const check = async () => {
      try {
        const [beat, cfg] = await Promise.all([
          queries.getIntradayHeartbeat(),
          queries.getSystemConfig(['intraday_market_regime']),
        ]);
        if (cancelled) return;

        // A stale state is worse than no state: the daemon is asleep outside
        // market hours and the last session's RISK_OFF must not look current.
        const ts = beat.data?.[0]?.ts;
        setIntradayLive(!!ts && Date.now() - new Date(ts).getTime() < STALE_AFTER_MS);

        const raw = cfg.data?.find((r) => r.key === 'intraday_market_regime')?.value;
        const normalised = typeof raw === 'string' ? raw.trim().toUpperCase() : '';
        setIntradayRegime(
          VALID.includes(normalised as IntradayRegimeState)
            ? (normalised as IntradayRegimeState)
            : null,
        );
      } catch {
        if (!cancelled) {
          setIntradayLive(false);
          setIntradayRegime(null);
        }
      }
    };

    void check();
    const stopPolling = startVisiblePolling(() => void check(), 60_000);
    return () => { cancelled = true; stopPolling(); };
  }, []);

  return { intradayRegime, intradayLive };
}
