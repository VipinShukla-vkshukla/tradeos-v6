// app/api/cache-read/route.ts
//
// Read-only endpoint that serves cached Supabase-table reads from the local
// SQLite cache written by the Python backend (backend/cache/tradeos_readcache.db).
// This reduces Supabase egress for high-frequency frontend polls.
//
// Falls back with { source: 'miss' } when the cache is unavailable/stale for
// the requested table, so callers can transparently fall back to Supabase.

import { NextRequest, NextResponse } from 'next/server';
import path from 'path';
import fs from 'fs';

export const runtime = 'nodejs';
export const dynamic = 'force-dynamic';

type FilterOp = 'eq' | 'neq' | 'gt' | 'gte' | 'lt' | 'lte' | 'in' | 'is' | 'ilike';

interface QueryBody {
  table: string;
  select?: string;
  filter?: Record<string, unknown>;
  order?: { column: string; ascending?: boolean };
  limit?: number;
  offset?: number;
  count?: 'exact' | null;
}

const ALLOWED = new Set([
  'stock_data_daily',
  'sector_strength',
  'market_regime',
  'master_shortlist',
  'safety_lists',
  'nse_holidays',
  'event_calendar',
  'intraday_setups',
  'signal_output_daily',
  'allocation_decisions',
  'intraday_broker_log',
  'swing_same_day_candidates',
  'signal_log',
  'lessons',
]);

const SNAPSHOT_TTL_SEC = 24 * 3600;
const APPEND_TTL_SEC = 300;
const SNAPSHOT_RETRY_SEC = 60;
const SNAPSHOT_TABLES = new Set([
  'stock_data_daily', 'sector_strength', 'market_regime', 'master_shortlist',
  'safety_lists', 'nse_holidays', 'event_calendar', 'lessons',
]);

function dbPath(): string | null {
  const env = process.env.TRADEOS_CACHE_DB;
  const candidates = [
    env,
    path.join(process.cwd(), 'backend', 'cache', 'tradeos_readcache.db'),
    path.join(process.cwd(), '..', 'backend', 'cache', 'tradeos_readcache.db'),
    path.join(process.cwd(), '..', '..', 'backend', 'cache', 'tradeos_readcache.db'),
  ].filter(Boolean) as string[];
  for (const p of candidates) {
    try { if (fs.existsSync(p)) return p; } catch { /* ignore */ }
  }
  return null;
}

function todayIST(): string {
  // Simple IST date (UTC+5:30) - good enough for freshness check
  const now = new Date(Date.now() + 330 * 60 * 1000);
  return now.toISOString().slice(0, 10);
}

function isFresh(table: string, syncedAt: number, sessionDate: string | null, rowCount: number): boolean {
  if (sessionDate !== todayIST()) return false;
  const age = Date.now() / 1000 - syncedAt;
  if (SNAPSHOT_TABLES.has(table)) {
    if (rowCount === 0) return age <= SNAPSHOT_RETRY_SEC;
    return age <= SNAPSHOT_TTL_SEC;
  }
  return age <= APPEND_TTL_SEC;
}

function applyFilters(rows: any[], filter: Record<string, unknown> | undefined): any[] {
  if (!filter) return rows;
  let out = rows;
  for (const [key, value] of Object.entries(filter)) {
    if (value === undefined || value === null) continue;
    if (Array.isArray(value)) {
      const set = new Set(value);
      out = out.filter((r) => set.has(r?.[key]));
    } else if (typeof value === 'object') {
      const f = value as Record<string, unknown>;
      if ('gt' in f) out = out.filter((r) => r?.[key] != null && r[key] > (f.gt as any));
      if ('gte' in f) out = out.filter((r) => r?.[key] != null && r[key] >= (f.gte as any));
      if ('lt' in f) out = out.filter((r) => r?.[key] != null && r[key] < (f.lt as any));
      if ('lte' in f) out = out.filter((r) => r?.[key] != null && r[key] <= (f.lte as any));
      if ('ilike' in f) {
        const pat = String(f.ilike).replace(/%/g, '.*').replace(/_/g, '.');
        const re = new RegExp(pat, 'i');
        out = out.filter((r) => r?.[key] != null && re.test(String(r[key])));
      }
    } else {
      out = out.filter((r) => r?.[key] === value);
    }
  }
  return out;
}

function project(rows: any[], select?: string): any[] {
  if (!select || select.trim() === '*') return rows.map((r) => ({ ...r }));
  const cols = select.split(',').map((c) => c.trim()).filter(Boolean);
  // If select contains parens (embedded/join) - we shouldn't get here (caller should fallback)
  if (cols.some((c) => c.includes('('))) return rows;
  return rows.map((r) => {
    const o: any = {};
    for (const c of cols) o[c] = r?.[c];
    return o;
  });
}

export async function POST(req: NextRequest) {
  let body: QueryBody;
  try {
    body = await req.json();
  } catch {
    return NextResponse.json({ error: 'invalid json' }, { status: 400 });
  }

  const { table, select = '*', filter, order, limit, offset, count } = body || ({} as QueryBody);
  if (!table || typeof table !== 'string') {
    return NextResponse.json({ error: 'table required' }, { status: 400 });
  }
  if (!ALLOWED.has(table)) {
    return NextResponse.json({ source: 'miss', reason: 'not_allowlisted' });
  }
  if (select && select.includes('(')) {
    return NextResponse.json({ source: 'miss', reason: 'embedded_select' });
  }

  const p = dbPath();
  if (!p) return NextResponse.json({ source: 'miss', reason: 'no_db' });

  let DatabaseSync: any;
  try {
    ({ DatabaseSync } = await import('node:sqlite'));
  } catch {
    return NextResponse.json({ source: 'miss', reason: 'no_sqlite' });
  }

  let db: any;
  try {
    db = new DatabaseSync(p, { readOnly: true });
    const row = db.prepare(
      'SELECT rows_json, synced_at, watermark, session_date FROM cache_blob WHERE table_name=?'
    ).get(table) as any;
    if (!row) return NextResponse.json({ source: 'miss', reason: 'no_table' });

    const syncedAt = Number(row.synced_at || 0);
    const sessionDate = row.session_date ?? null;
    let rows: any[] = [];
    try { rows = JSON.parse(row.rows_json || '[]'); } catch { rows = []; }

    if (!isFresh(table, syncedAt, sessionDate, rows.length)) {
      return NextResponse.json({ source: 'miss', reason: 'stale' });
    }

    let filtered = applyFilters(rows, filter);
    const total = filtered.length;
    if (order?.column) {
      const col = order.column;
      const asc = order.ascending !== false;
      filtered = [...filtered].sort((a, b) => {
        const av = a?.[col]; const bv = b?.[col];
        const an = av == null ? 1 : 0; const bn = bv == null ? 1 : 0;
        if (an !== bn) return an - bn;
        if (av === bv) return 0;
        return (av > bv ? 1 : -1) * (asc ? 1 : -1);
      });
    }
    let projected = project(filtered, select);
    if (typeof offset === 'number') {
      const lim = typeof limit === 'number' ? limit : 10;
      projected = projected.slice(offset, offset + lim);
    } else if (typeof limit === 'number') {
      projected = projected.slice(0, limit);
    }

    return NextResponse.json({
      source: 'cache',
      data: projected,
      count: count === 'exact' ? total : null,
    });
  } catch (e) {
    return NextResponse.json({ source: 'miss', reason: 'error', detail: String(e) });
  } finally {
    try { db?.close(); } catch { /* ignore */ }
  }
}
