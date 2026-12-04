// TradeOS v6 — Supabase Server Client
// Server-side only: uses SERVICE_ROLE_KEY for admin operations
// Never import this in client components ('use client')

import { createClient } from '@supabase/supabase-js';

const supabaseUrl = process.env.NEXT_PUBLIC_SUPABASE_URL;
const supabaseServiceKey = process.env.SUPABASE_SERVICE_ROLE_KEY;

export const isSupabaseServerConfigured = (): boolean => !!(supabaseUrl && supabaseServiceKey);

export const supabaseServer = isSupabaseServerConfigured()
  ? createClient(supabaseUrl!, supabaseServiceKey!, {
      auth: {
        autoRefreshToken: false,
        persistSession: false,
      },
    })
  : null;

export function getSupabaseServer() {
  if (!supabaseServer) {
    throw new Error('Supabase server client not configured. Check SUPABASE_SERVICE_ROLE_KEY.');
  }
  return supabaseServer;
}