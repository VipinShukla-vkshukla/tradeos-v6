'use client';

// Top bar — brand, both regimes, AI status, clock. Matches the Canvas mockup's
// topbar exactly: no icon-button cluster, no layout/notifications/settings —
// those belonged to features (ViewWizard, ThemeEditor) that no longer exist.
// Health and Control Room live in the sidebar now, not here.
//
// TWO regimes, two vocabularies: swing is the once-a-day market_regime label
// (space-separated), intraday is the index gate's live state (underscore-
// separated). They are deliberately shown side by side with a scope prefix —
// "RISK ON" and "RISK_ON" are different systems and must not be read as one.

import { useState, useEffect } from 'react';
import { TrendingUp, TrendingDown, Minus, Cpu, AlertTriangle } from 'lucide-react';
import type { RegimeState, IntradayRegimeState } from '@/types/database';
import { formatISTDateTime } from '@/lib/formatters';

interface HeaderProps {
  marketRegime?: RegimeState;
  intradayRegime?: IntradayRegimeState | null;
  /** False outside market hours or when the daemon heartbeat is stale — a
   *  last-session regime shown as live would be worse than no badge. */
  intradayLive?: boolean;
  aiProviderStatus?: 'AVAILABLE' | 'DEGRADED' | 'UNAVAILABLE' | 'DISABLED';
}

type BadgeConfig = { label: string; icon: typeof TrendingUp; className: string };

// Both vocabularies live here so a future state cannot silently fall through
// to NEUTRAL. Swing keys keep their spaces; intraday keys keep underscores.
const REGIME_CONFIG: Record<string, BadgeConfig> = {
  // swing — market_regime (once daily)
  'TRENDING':   { label: 'TRENDING',   icon: TrendingUp,   className: 'badge-success' },
  'RISK ON':    { label: 'RISK ON',    icon: TrendingUp,   className: 'badge-success' },
  'NEUTRAL':    { label: 'NEUTRAL',    icon: Minus,        className: 'badge-warning' },
  'RECOVERING': { label: 'RECOVERING', icon: Minus,        className: 'badge-warning' },
  'RISK OFF':   { label: 'RISK OFF',   icon: TrendingDown, className: 'badge-danger' },
  // intraday — market_context (live index gate)
  'RISK_ON':    { label: 'RISK ON',    icon: TrendingUp,   className: 'badge-success' },
  'CAUTION':    { label: 'CAUTION',    icon: AlertTriangle, className: 'badge-warning' },
  'RISK_OFF':   { label: 'RISK OFF',   icon: TrendingDown, className: 'badge-danger' },
};

function RegimeBadge({
  regime, scope, live = true,
}: {
  regime?: string | null;
  scope: 'SWING' | 'INTRADAY';
  live?: boolean;
}) {
  const config = regime ? REGIME_CONFIG[regime] : undefined;
  // Unknown/swing-neutral values use NEUTRAL's shape; an intraday badge with
  // no fresh state is muted so last session's regime cannot look current.
  const { label, icon: Icon, className } = config ?? REGIME_CONFIG['NEUTRAL'];
  const unavailable = !regime || (scope === 'INTRADAY' && !live);
  const title = scope === 'SWING'
    ? 'Swing regime — market_regime, computed once per session'
    : unavailable
      ? 'Intraday regime unavailable — daemon not live or no state recorded yet'
      : 'Intraday regime — live index gate (market_context)';

  return (
    <div
      title={title}
      className={`flex items-center gap-1 text-[11px] font-medium px-2 py-1 rounded-md ${
        unavailable ? 'bg-muted text-muted-foreground' : className
      }`}
    >
      <span className="text-[9px] font-semibold uppercase tracking-wide opacity-70">{scope}</span>
      {unavailable ? <Minus className="w-3.5 h-3.5" /> : <Icon className="w-3.5 h-3.5" />}
      <span>{unavailable ? '—' : label}</span>
    </div>
  );
}

function AIBadge({ status }: { status: 'AVAILABLE' | 'DEGRADED' | 'UNAVAILABLE' | 'DISABLED' }) {
  const config = {
    AVAILABLE:   { label: 'AI Ready',    className: 'border border-border text-muted-foreground' },
    DEGRADED:    { label: 'AI Degraded', className: 'badge-warning' },
    UNAVAILABLE: { label: 'AI Offline',  className: 'badge-danger' },
    DISABLED:    { label: 'AI Disabled', className: 'bg-muted text-muted-foreground' },
  };
  const { label, className } = config[status];
  return (
    <div className={`flex items-center gap-1.5 text-xs font-medium px-2.5 py-1 rounded-md ${className}`}>
      <Cpu className="h-3.5 w-3.5" />
      <span>{label}</span>
    </div>
  );
}

export function Header({
  marketRegime = 'NEUTRAL',
  intradayRegime = null,
  intradayLive = false,
  aiProviderStatus = 'AVAILABLE',
}: HeaderProps) {
  const [currentTime, setCurrentTime] = useState<string>('');

  useEffect(() => {
    setCurrentTime(formatISTDateTime('dd MMM yyyy, HH:mm'));
    const interval = setInterval(() => setCurrentTime(formatISTDateTime('dd MMM yyyy, HH:mm')), 60000);
    return () => clearInterval(interval);
  }, []);

  return (
    <header className="h-14 shrink-0 bg-header border-b border-border px-4 flex items-center justify-between">
      <div className="flex items-center gap-4 min-w-0">
        <h1 className="text-[15px] font-semibold tracking-tight text-foreground truncate">
          TRADEOS INTELLIGENCE CONSOLE
        </h1>
        <div className="flex items-center gap-1.5 shrink-0">
          <RegimeBadge regime={marketRegime} scope="SWING" />
          <RegimeBadge regime={intradayRegime} scope="INTRADAY" live={intradayLive} />
          <AIBadge status={aiProviderStatus} />
        </div>
      </div>
      <span className="font-mono text-xs text-muted-foreground shrink-0">{currentTime} IST</span>
    </header>
  );
}

export default Header;
