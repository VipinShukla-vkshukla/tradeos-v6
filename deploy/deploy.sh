#!/usr/bin/env bash
# ═══════════════════════════════════════════════════════════════════════════
# TradeOS — one-button server publish. Called by `tradeos vcn deploy`.
#
#   bash ~/tradeos-v6/deploy/deploy.sh
#
# Handles EVERY kind of change so the operator never has to remember a
# follow-up command: code, systemd units, python deps, npm deps, models,
# .env (pushed by the laptop wrapper before this runs), syntax, and restarts.
#
# Fails fast: a dirty tree, a failed pull, a failed install or a syntax error
# aborts before anything is restarted.
# ═══════════════════════════════════════════════════════════════════════════
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
BACKEND="$ROOT/backend"
FRONTEND="$ROOT/frontend"
VENV="$ROOT/.venv"

say() { echo "  $*"; }

cd "$ROOT"

# ── 1. Guards: the server tree must be clean before a pull ────────────────
# Next.js regenerates next-env.d.ts on every build. Restore a tracked copy
# before the cleanliness check; on an untracked clone the ls-files guard
# makes this a no-op instead of an abort.
if git ls-files --error-unmatch -- 'frontend/next-env.d.ts' >/dev/null 2>&1; then
  git checkout -- 'frontend/next-env.d.ts'
fi
if ! git diff --quiet || ! git diff --cached --quiet; then
  echo 'ABORT: tracked local changes on server:'
  git status --short
  exit 1
fi

# ── 2. Pull code ───────────────────────────────────────────────────────────
OLD_HEAD="$(git rev-parse HEAD)"
say "pulling latest code"
git log --oneline -1
git pull --ff-only

# ── 3. Systemd units ───────────────────────────────────────────────────────
# The repo is the single source of truth for units we ship. Copy every one
# into place so a change to a .service/.timer takes effect on deploy instead
# of silently staying on the old version. Clear drop-in overrides for those
# units: a stale override (e.g. a hand-added ExecStartPre) survives a pull
# and conflicts with the repo unit on restart — exactly how the log viewer
# failed on 30-Nov.
say "syncing systemd units"
for unit in deploy/*.service deploy/*.timer; do
  [ -f "$unit" ] || continue
  name="$(basename "$unit")"
  sudo cp "$unit" "/etc/systemd/system/$name"
  sudo rm -rf "/etc/systemd/system/$name.d"
done
sudo systemctl daemon-reload

# ── 4. Python dependencies (requirements.txt can change in the pull) ──────
say "syncing python dependencies"
"$VENV/bin/pip" install --quiet -r "$BACKEND/requirements.txt"

# ── 5. Syntax gate on the SERVER interpreter ──────────────────────────────
# Python 3.10 rejects f-strings that a 3.12 laptop accepts. Compile here,
# before restart, so incompatible code fails the deploy rather than
# crash-looping the daemon.
PYVER="$("$VENV/bin/python" -c 'import sys; print("%d.%d" % sys.version_info[:2])')"
say "syntax check (server Python $PYVER)"
"$VENV/bin/python" -m compileall -q "$BACKEND"

# ── 5b. Clear read-through cache DB on deploy ──────────────────────────────
# The Layer-2 SQLite cache (backend/cache/tradeos_readcache.db) can hold stale
# entries written by the previous spec (e.g. master_shortlist synced only for
# today's date, then empty because pipeline hasn't run yet). The new spec
# keeps 7 days and empty snapshots self-heal on next call, but a clean start
# guarantees no corrupted cache entry poisons the freshly deployed code.
say "clearing read-through cache DB"
rm -f "$BACKEND/cache/tradeos_readcache.db" "$BACKEND/cache/tradeos_readcache.db-wal" "$BACKEND/cache/tradeos_readcache.db-shm"

# ── 6. npm dependencies (only when they changed in this pull) ─────────────
if git diff --name-only "$OLD_HEAD" HEAD -- frontend/package.json frontend/package-lock.json | grep -q .; then
  say "npm dependencies changed — installing"
  (cd "$FRONTEND" && npm install --quiet)
else
  say "npm dependencies unchanged"
fi

# pm2 runs the dashboard as root, so re-own cache before an ubuntu-run build.
say "building dashboard"
cd "$FRONTEND"
if [ -d .next ]; then sudo chown -R ubuntu:ubuntu .next; fi
npm run build
cd "$ROOT"

# ── 7. Restart everything ─────────────────────────────────────────────────
say "restarting dashboard"
sudo pm2 restart tradeos-dashboard

say "restarting log viewer (re-applies port 8765 rule via ExecStartPre)"
sudo systemctl restart tradeos-log-viewer

say "restarting daemon"
sudo systemctl restart tradeos-intraday
# The daemon needs time to connect the websocket and load contexts before it
# reports active. A fixed sleep is too short; poll instead.
for i in $(seq 1 30); do
  systemctl is-active --quiet tradeos-intraday 2>/dev/null && break
  sleep 2
done

# ── 8. Health checks ──────────────────────────────────────────────────────
# Non-fatal: outside market hours the daemon exits cleanly on purpose, so an
# inactive/failed status is a report, not a deploy failure. The operator reads
# these lines; a real crash is visible in the daemon log and in journalctl.
echo '--- daemon ---'
systemctl is-active tradeos-intraday || true
echo '--- dashboard ---'
curl -s -o /dev/null -w 'http_%{http_code}' http://127.0.0.1:3000
echo
echo '--- log viewer ---'
curl -s -o /dev/null -w 'http_%{http_code}' http://127.0.0.1:8765/logs/
echo
echo '--- commit ---'
git log --oneline -1
say "deploy complete"
