/**
 * Poll on an interval, but only while the tab is visible.
 *
 * A dashboard left open in a background tab kept hitting Supabase every
 * 30-300s all day, paying egress and log ingestion for data nobody was
 * looking at. While visible the cadence is unchanged; when the tab becomes
 * visible again `fn` runs immediately so a returning user never sees stale
 * data for a full interval.
 *
 * Returns a cleanup function (clears the interval and the listener).
 */
export function startVisiblePolling(fn: () => void, intervalMs: number): () => void {
  const id = setInterval(() => {
    if (typeof document === 'undefined' || document.visibilityState === 'visible') fn();
  }, intervalMs);

  const onVisibility = () => {
    if (document.visibilityState === 'visible') fn();
  };
  if (typeof document !== 'undefined') {
    document.addEventListener('visibilitychange', onVisibility);
  }

  return () => {
    clearInterval(id);
    if (typeof document !== 'undefined') {
      document.removeEventListener('visibilitychange', onVisibility);
    }
  };
}
