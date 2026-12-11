"""Local read-through cache for Supabase REST reads (Layer 2).

Off by default. Enable with system_config key `local_read_cache_enabled=true`
(or env var TRADEOS_LOCAL_CACHE=1). When off, get_supabase() returns the real
client and behaviour is identical to today.

Design:
  * SQLite file (WAL mode) under backend/cache/.
  * Only allowlisted tables are cached; everything else passes through.
  * Reads served from SQLite when fresh; writes/rpc pass through to Supabase
    and then invalidate the affected table's cache.
  * Snapshot tables sync once per session (date-keyed); append-only tables
    sync incrementally by watermark every 300 s.
  * Unsupported filter operators fall through to live Supabase (no caching).
  * Any error falls through to live Supabase (fail-open).
"""
from __future__ import annotations

import json
import os
import sqlite3
import threading
import time
from dataclasses import dataclass
from datetime import date, timedelta
from typing import Any, Optional

from loguru import logger

CACHE_DIR = os.path.join(os.path.dirname(os.path.dirname(__file__)), "cache")
DB_PATH = os.path.join(CACHE_DIR, "tradeos_readcache.db")

ALLOWED: dict[str, str] = {
    "stock_data_daily": "snapshot",
    "sector_strength": "snapshot",
    "market_regime": "snapshot",
    "master_shortlist": "snapshot",
    "safety_lists": "snapshot",
    "nse_holidays": "snapshot",
    "event_calendar": "snapshot",
    "intraday_setups": "append",
    # signal_output_daily is intentionally NOT cached: send_alerts must read
    # fresh data after final_snapshot writes it. Caching it risks serving
    # stale/empty rows when an upstream write fails before cache invalidation.
    "allocation_decisions": "append",
    "intraday_broker_log": "append",
    "swing_same_day_candidates": "append",
    "signal_log": "append",
    "lessons": "snapshot",
    # Read-heavy analytics (equity curve, post-trade review, ML label
    # backfill). Append-only by id; a write through this client invalidates
    # it, and the 300 s sync covers writes from other processes.
    "closed_positions": "append",
}

WATERMARK_COL: dict[str, str] = {
    "intraday_setups": "id",
    "allocation_decisions": "id",
    "intraday_broker_log": "id",
    "swing_same_day_candidates": "id",
    "signal_log": "id",
    "closed_positions": "id",
}

SNAPSHOT_WINDOW: dict[str, tuple[str, str, int]] = {
    "stock_data_daily": ("date", "gte", 14),
    "sector_strength": ("date", "gte", 7),
    "master_shortlist": ("date", "gte", 7),
    "swing_same_day_candidates": ("date", "eq", 0),
    "lessons": ("created_at", "gte", 90),
}

APPEND_SYNC_WINDOW_DAYS = 7
APPEND_DATE_COL: dict[str, str] = {
    "intraday_setups": "ts",
    "allocation_decisions": "trade_date",
    "intraday_broker_log": "ts",
    "swing_same_day_candidates": "date",
    "signal_log": "date",
    "closed_positions": "closed_at",
}
APPEND_DATE_WINDOW: dict[str, int] = {
    "intraday_setups": 7,
    "allocation_decisions": 90,
    "intraday_broker_log": 1,
    "swing_same_day_candidates": 1,
    "signal_log": 30,
    # NOT a 30-day window: closed_positions is read for full-history
    # analytics, post-trade review and the ML label backfill (180 days).
    # Caching only a month made those readers silently see a truncated
    # table -- 295 rows instead of 954 on 11-Dec. The table is small, so
    # cache all of it; writes through this client still invalidate.
    "closed_positions": 3650,
}
SNAPSHOT_RETRY_SEC = 60
SNAPSHOT_TTL_SEC = 24 * 3600   # session-long, invalidated on date change
APPEND_TTL_SEC = 300            # matches slow timer
PAGE = 1000                     # PostgREST default/max page; always paginate

_lock = threading.RLock()
_conn: Optional[sqlite3.Connection] = None


@dataclass
class _Resp:
    data: Any = None
    count: Optional[int] = None


def _real_sb():
    import config
    return config.get_real_supabase()


def _invalidate_flag_cache():
    global _enabled_cache, _enabled_ts
    _enabled_cache = None
    _enabled_ts = 0.0


def _flag_on() -> bool:
    # Recursion guard: never call get_system_config() here.
    try:
        import os as _os
        if _os.getenv("TRADEOS_LOCAL_CACHE", "").strip().lower() in ("1", "true", "yes", "on"):
            return True
        import config
        sc = getattr(config, "_sys_config", None)
        if sc is None:
            return False
        v = (sc.get("local_read_cache_enabled") or "").strip().lower()
        return v in ("true", "1", "yes", "on")
    except Exception:
        return False


def _today() -> str:
    try:
        from config import today_ist
        return str(today_ist())
    except Exception:
        return date.today().isoformat()


def _days_ago(n: int) -> str:
    return (date.today() - timedelta(days=n)).isoformat()


def _conn_get() -> sqlite3.Connection:
    global _conn
    with _lock:
        if _conn is not None:
            return _conn
        os.makedirs(CACHE_DIR, exist_ok=True)
        c = sqlite3.connect(DB_PATH, timeout=10, check_same_thread=False)
        c.execute("PRAGMA journal_mode=WAL")
        c.execute("PRAGMA synchronous=NORMAL")
        c.execute("""CREATE TABLE IF NOT EXISTS cache_blob (
            table_name TEXT PRIMARY KEY,
            rows_json TEXT NOT NULL,
            synced_at REAL NOT NULL,
            watermark TEXT,
            session_date TEXT
        )""")
        c.commit()
        _conn = c
        return c


def _load(table: str):
    try:
        c = _conn_get()
        cur = c.execute(
            "SELECT rows_json, synced_at, watermark, session_date FROM cache_blob WHERE table_name=?",
            (table,),
        ).fetchone()
        if not cur:
            return [], 0.0, None, None
        rows = json.loads(cur[0]) if cur[0] else []
        return rows, float(cur[1]), cur[2], cur[3]
    except Exception:
        return [], 0.0, None, None


def _store(table: str, rows: list, watermark):
    try:
        c = _conn_get()
        c.execute(
            "INSERT INTO cache_blob(table_name, rows_json, synced_at, watermark, session_date) "
            "VALUES(?,?,?,?,?) ON CONFLICT(table_name) DO UPDATE SET "
            "rows_json=excluded.rows_json, synced_at=excluded.synced_at, "
            "watermark=excluded.watermark, session_date=excluded.session_date",
            (table, json.dumps(rows, default=str), time.time(), (str(watermark) if watermark is not None else None), _today()),
        )
        c.commit()
    except Exception:
        pass


def _sync_snapshot(table: str, sb) -> list[dict]:
    try:
        spec = SNAPSHOT_WINDOW.get(table)
        rows: list[dict] = []
        offset = 0
        while True:
            q = sb.table(table).select("*")
            if spec:
                col, op, days = spec
                if op == "gte":
                    q = q.gte(col, _days_ago(days))
                elif op == "eq" and days == 0:
                    q = q.eq(col, _today())
            # sort-exempt: snapshot sync pages variable-schema tables; row completeness matters, not order
            res = q.range(offset, offset + PAGE - 1).execute()
            batch = res.data or []
            rows.extend(batch)
            if len(batch) < PAGE:
                break
            offset += PAGE
        # retry soon if empty — but do NOT clobber valid cached data with an
        # empty result for a date that simply has nothing yet (e.g.
        # master_shortlist not written for today). Return the existing cached
        # snapshot so callers still see the previous data, and schedule a
        # retry so today's data is picked up once it lands.
        if not rows:
            cached_rows, _, _, _ = _load(table)
            if cached_rows:
                try:
                    c = _conn_get()
                    c.execute(
                        "UPDATE cache_blob SET synced_at=? WHERE table_name=?",
                        (time.time() - SNAPSHOT_TTL_SEC + SNAPSHOT_RETRY_SEC, table),
                    )
                    c.commit()
                except Exception:
                    pass
                return cached_rows
            try:
                c = _conn_get()
                c.execute(
                    "UPDATE cache_blob SET synced_at=? WHERE table_name=?",
                    (time.time() - SNAPSHOT_TTL_SEC + SNAPSHOT_RETRY_SEC, table),
                )
                c.commit()
            except Exception:
                pass
            return rows
        _store(table, rows, None)
        return rows
    except Exception:
        return []


def _sync_append(table: str, sb, existing: list, wm) -> list[dict]:
    wm_col = WATERMARK_COL.get(table, "id")
    try:
        new_rows: list[dict] = []
        offset = 0
        while True:
            q = sb.table(table).select("*")
            if wm is not None:
                q = q.gt(wm_col, wm)
            else:
                date_col = APPEND_DATE_COL.get(table)
                days = APPEND_DATE_WINDOW.get(table, APPEND_SYNC_WINDOW_DAYS)
                cutoff = _days_ago(days)
                if date_col:
                    try:
                        q = q.gte(date_col, cutoff)
                    except Exception:
                        pass
            # stable pagination
            try:
                q = q.order(wm_col, desc=False)
            except Exception:
                pass
            res = q.range(offset, offset + PAGE - 1).execute()
            batch = res.data or []
            new_rows.extend(batch)
            if len(batch) < PAGE:
                break
            offset += PAGE
        if not new_rows:
            _store(table, existing, wm)
            return existing
        pk = "id" if any(isinstance(r, dict) and "id" in r for r in new_rows) else None
        if pk:
            by_id = {r.get(pk): r for r in existing if isinstance(r, dict) and r.get(pk) is not None}
            for r in new_rows:
                if isinstance(r, dict) and r.get(pk) is not None:
                    by_id[r.get(pk)] = r
            merged = list(by_id.values())
        else:
            merged = existing + new_rows
        try:
            vals = [r.get(wm_col) for r in new_rows if isinstance(r, dict) and r.get(wm_col) is not None]
            new_wm = max(vals) if vals else wm
        except Exception:
            new_wm = wm
        _store(table, merged, new_wm)
        return merged
    except Exception as e:
        # A swallowed error here silently freezes the cache at whatever it
        # holds. That is how a date column that did not exist (executed_at on
        # allocation_decisions) went unnoticed: every sync failed and the cache
        # simply served stale rows.
        logger.warning(f"  local_cache: append sync failed for {table} ({e}) "
                       f"— serving cached rows")
        return existing


def _needs_sync(table: str, rows: list, synced_at: float, session_date: Optional[str]) -> bool:
    kind = ALLOWED.get(table)
    if kind is None:
        return False
    today = _today()
    if session_date != today:
        return True
    if not rows and synced_at == 0:
        return True
    if kind == "snapshot":
        if not rows:
            # Empty snapshot cache (e.g. corrupted by a prior empty sync, or a
            # date that hasn't landed yet) must always force an immediate
            # re-sync from Supabase — otherwise a stale empty entry poisons
            # every call until the retry window elapses.
            return True
        return False
    # append
    return (time.time() - synced_at) > APPEND_TTL_SEC


def _sync(table: str, sb) -> list[dict]:
    rows, synced_at, wm, sd = _load_rows(table) if False else _load(table)
    if not _needs_sync(table, rows, synced_at, sd):
        return rows
    kind = ALLOWED.get(table)
    if kind == "snapshot":
        return _sync_snapshot(table, sb)
    return _sync_append(table, sb, rows, wm)


def _load_rows(table):
    return _load(table)


def _apply_filters(rows, filters):
    out = list(rows)
    for op, col, val in filters:
        if op == "eq":
            out = [r for r in out if r.get(col) == val]
        elif op == "neq":
            out = [r for r in out if r.get(col) != val]
        elif op == "gt":
            out = [r for r in out if r.get(col) is not None and r.get(col) > val]
        elif op == "gte":
            out = [r for r in out if r.get(col) is not None and r.get(col) >= val]
        elif op == "lt":
            out = [r for r in out if r.get(col) is not None and r.get(col) < val]
        elif op == "lte":
            out = [r for r in out if r.get(col) is not None and r.get(col) <= val]
        elif op == "in":
            vals = val or []
            out = [r for r in out if r.get(col) in vals]
        elif op == "is":
            if val is None or str(val).lower() == "null":
                out = [r for r in out if r.get(col) is None]
            else:
                out = [r for r in out if r.get(col) is not None]
        elif op == "ilike":
            import re
            pat = str(val).replace("%", ".*").replace("_", ".")
            out = [r for r in out if r.get(col) is not None and re.search(pat, str(r.get(col)), re.I)]
        elif op == "like":
            import re
            pat = str(val).replace("%", ".*").replace("_", ".")
            out = [r for r in out if r.get(col) is not None and re.search(pat, str(r.get(col)))]
    return out


def _project(rows, columns):
    if not columns or str(columns).strip() == "*":
        return [dict(r) for r in rows]
    cols = [c.strip() for c in str(columns).split(",") if c.strip()]
    return [{c: r.get(c) for c in cols} for r in rows]


class _NotBuilder:
    def __init__(self, parent):
        self._p = parent
    def is_(self, col, val):
        self._p._filters.append(("not_is", col, val))
        return self._p


class _Builder:
    def __init__(self, client, table):
        self._client = client
        self._table = table
        self._method = "select"
        self._columns = "*"
        self._count = False
        self._filters = []
        self._order = []
        self._limit = None
        self._range = None
        self._payload = None
        self._upsert_kwargs = {}
        self._update_kwargs = {}
        self.not_ = _NotBuilder(self)

    def select(self, columns="*", *args, **kwargs):
        self._columns = columns if columns else "*"
        opts = None
        if args and isinstance(args[0], dict):
            opts = args[0]
        if isinstance(kwargs.get("count"), str):
            pass
        if kwargs.get("count") == "exact":
            self._count = True
        if opts and opts.get("count") == "exact":
            self._count = True
        return self

    def eq(self, col, val):
        self._filters.append(("eq", col, val))
        return self
    def neq(self, col, val):
        self._filters.append(("neq", col, val))
        return self
    def gt(self, col, val):
        self._filters.append(("gt", col, val))
        return self
    def gte(self, col, val):
        self._filters.append(("gte", col, val))
        return self
    def lt(self, col, val):
        self._filters.append(("lt", col, val))
        return self
    def lte(self, col, val):
        self._filters.append(("lte", col, val))
        return self
    def in_(self, col, val):
        self._filters.append(("in", col, val))
        return self
    def is_(self, col, val):
        self._filters.append(("is", col, val))
        return self
    def ilike(self, col, val):
        self._filters.append(("ilike", col, val))
        return self

    def like(self, col, val):
        self._filters.append(("like", col, val))
        return self

    def order(self, col, desc=False, **kwargs):
        ascending = kwargs.get("ascending", not desc)
        self._order.append((col, not ascending))
        return self
    def limit(self, n):
        self._limit = n
        return self
    def range(self, a, b):
        self._range = (a, b)
        return self

    def insert(self, payload):
        self._method = "insert"
        self._payload = payload
        return self
    def update(self, payload, **kwargs):
        self._method = "update"
        self._payload = payload
        # PostgREST options (e.g. returning="minimal") must reach the real
        # query, or the proxy silently changes what the caller asked for.
        self._update_kwargs = kwargs
        return self
    def upsert(self, payload, **kwargs):
        self._method = "upsert"
        self._payload = payload
        self._upsert_kwargs = kwargs
        return self
    def delete(self):
        self._method = "delete"
        return self

    def execute(self):
        if self._method != "select":
            return self._execute_write()
        # unsupported operator -> live
        for op, col, val in self._filters:
            if op in ("not_is", "is"):
                return _replay_live(self)
        if "(" in str(self._columns or ""):
            return _replay_live(self)
        if not _flag_on():
            return _replay_live(self)
        if self._table not in ALLOWED:
            return _replay_live(self)
        try:
            rows = _sync(self._table, _real_sb())
        except Exception:
            return _replay_live(self)
        filtered = _apply_filters(rows, self._filters)
        total = len(filtered)
        for col, desc in reversed(self._order):
            filtered.sort(key=lambda r: (r.get(col) is None, r.get(col)), reverse=desc)
        projected = _project(filtered, self._columns)
        if self._range is not None:
            a, b = self._range
            projected = projected[a:b + 1]
        elif self._limit is not None:
            projected = projected[:self._limit]
        resp = _Resp(data=projected)
        if self._count:
            resp.count = total
        return resp

    def _execute_write(self):
        real = _real_sb()
        q = real.table(self._table)
        if self._method == "insert":
            r = q.insert(self._payload).execute()
        elif self._method == "update":
            q2 = q.update(self._payload, **self._update_kwargs)
            for op, col, val in self._filters:
                if op == "not_is":
                    q2 = q2.not_.is_(col, val)
                elif op == "is":
                    q2 = q2.is_(col, val)
                else:
                    m = "in_" if op == "in" else op
                    q2 = getattr(q2, m)(col, val)
            r = q2.execute()
        elif self._method == "upsert":
            r = q.upsert(self._payload, **self._upsert_kwargs).execute()
        elif self._method == "delete":
            q2 = q.delete()
            for op, col, val in self._filters:
                if op == "not_is":
                    q2 = q2.not_.is_(col, val)
                elif op == "is":
                    q2 = q2.is_(col, val)
                else:
                    m = "in_" if op == "in" else op
                    q2 = getattr(q2, m)(col, val)
            r = q2.execute()
        else:
            r = q.select("*").execute()
        # invalidate cache for this table
        try:
            c = _conn_get()
            kind = ALLOWED.get(self._table)
            if kind == "append" and self._method == "insert":
                # A pure insert only adds rows past the watermark, so keep
                # rows+watermark and let the next read sync incrementally.
                c.execute("UPDATE cache_blob SET synced_at=0 WHERE table_name=?", (self._table,))
            elif kind == "append":
                # update/upsert/delete can change EXISTING rows, and an
                # id-watermark sync never re-reads those: it only asks for
                # id > watermark. Keeping the watermark is how signal_log's
                # pre-enrichment rows survived step 19's ai_conviction_reason
                # update and made C14 report 0/N enriched. Drop the watermark
                # so the next read re-pulls the date window and merges by id.
                c.execute("UPDATE cache_blob SET synced_at=0, watermark=NULL WHERE table_name=?",
                          (self._table,))
            else:
                c.execute("DELETE FROM cache_blob WHERE table_name=?", (self._table,))
            c.commit()
        except Exception:
            pass
        return r


def _replay_live(builder: _Builder):
    real = _real_sb()
    # count="exact" is a PostgREST header request, not a column projection.
    # Dropping it makes .count come back None (→ 0 at every `or 0` call site).
    # Non-allowlisted tables (chartink_raw_data, data_anomalies, open_positions,
    # ...) always take this passthrough path, so the option must be replayed too.
    select_opts = {"count": "exact"} if builder._count else {}
    q = real.table(builder._table).select(builder._columns, **select_opts)
    for op, col, val in builder._filters:
        if op == "not_is":
            q = q.not_.is_(col, val)
        elif op == "is":
            q = q.is_(col, val)
        else:
            m = "in_" if op == "in" else op
            q = getattr(q, m)(col, val)
    for col, desc in builder._order:
        q = q.order(col, desc=desc)
    if builder._range is not None:
        a, b = builder._range
        q = q.range(a, b)
    elif builder._limit is not None:
        q = q.limit(builder._limit)
    return q.execute()


class CachedClient:
    def __init__(self, real):
        self._real = real
    def table(self, name):
        return _Builder(self, name)
    def rpc(self, *a, **k):
        return self._real.rpc(*a, **k)
    def __getattr__(self, name):
        return getattr(self._real, name)


def get_cached_client():
    if not _flag_on():
        return _real_sb()
    try:
        return CachedClient(_real_sb())
    except Exception:
        return _real_sb()


def invalidate(table: str):
    try:
        c = _conn_get()
        c.execute("DELETE FROM cache_blob WHERE table_name=?", (table,))
        c.commit()
    except Exception:
        pass
