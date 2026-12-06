# TradeOS Migration: Supabase → Self-Hosted PostgreSQL on Oracle Cloud VM

> **Status:** Complete migration plan.  
> **Mode:** Validate entirely in **paper / DRY_RUN** before any live capital is involved.  
> **Safety:** Do not change `DRY_RUN`, capital allocation, risk limits, broker settings, or `.env` secret files without explicit approval.

---

## 1. Overview

This guide migrates TradeOS off Supabase Free onto a **dedicated Oracle Cloud Free Tier VM** running self-hosted PostgreSQL.

**Target Architecture (Two VMs in Same OCI VCN):**

```
[OCI VCN - Same Region / Same Subnet]
├── Existing VM: TradeOS Application
│   └── Connects via private IP: 10.x.x.x:5432
│
└── New VM: PostgreSQL Database
    ├── Listens on: 10.x.x.x:5432 (private IP only)
    └── Firewall: 5432 open ONLY to TradeOS VM private IP
```

**Why this removes artificial limits:**
- No Supabase 500 MB database cap
- No Supabase REST API request limits
- No Supabase connection pooler throttling
- No provider-imposed row or fetch limits
- Full control over `postgresql.conf`, `pg_hba.conf`, extensions, backups, and indexes
- Direct TCP connection between TradeOS and PostgreSQL

---

## 2. Safety Rules (Mandatory — From AGENTS.md)

1. **TradeOS must remain in paper / DRY_RUN mode** during migration and validation. Do not disable DRY_RUN until you explicitly approve live cutover.
2. **Do not modify `.env` or secret files** through this document. Apply connection strings and passwords locally yourself.
3. **No broker credentials, API keys, or passwords** in chat or in this repo. Use placeholders like `<YOUR_PASSWORD>`.
4. **Paper/live parity:** Any capital check, sizing rule, or risk gate must apply to both paper and live. Do not add paper-only guards (`if not live:`).
5. Position sizing must read `capital_for(framework)` (swing_capital / intraday_capital), never `TOTAL_CAPITAL`.
6. No new code path may place live orders without passing through the same `capacity()` + `preflight()` gates that paper orders use.

---

## 3. What Moves Automatically vs. What You Must Recreate

Supabase is **PostgreSQL + extra layers**. `pg_dump` moves your tables and data, but not the Supabase platform features.

| Object | Moves with `pg_dump`? | Needs manual recreation? |
|--------|----------------------|--------------------------|
| Tables, columns, data | ✅ Yes | No |
| Primary keys, foreign keys | ✅ Yes | No |
| Indexes | ✅ Yes | Verify after import |
| Default values, constraints | ✅ Yes | No |
| Views | ✅ Yes | No |
| Functions / stored procedures | ✅ Yes | Fix ownership after import |
| Triggers | ✅ Yes | Verify after import |
| Extensions (`pgcrypto`, `uuid-ossp`) | ❌ No | **Yes** — `CREATE EXTENSION` manually |
| Row Level Security (RLS) policies | ❌ No (usually) | **Yes** — recreate via SQL |
| Supabase Auth users/roles | ❌ No | Not needed unless TradeOS uses Supabase Auth |
| Supabase Realtime publications | ❌ No | Not needed unless TradeOS uses Realtime |
| Supabase Storage buckets | ❌ No | Not needed unless TradeOS stores files in Supabase |
| Auto-generated REST/GraphQL API | ❌ No | TradeOS connects directly to Postgres, so not needed |

### Pre-migration audit — run this in Supabase **before** migrating

```sql
-- 1. Check extensions
SELECT * FROM pg_extension;

-- 2. Check Row Level Security policies
SELECT schemaname, tablename, policyname, roles, cmd, qual, with_check
FROM pg_policies
WHERE schemaname = 'public';

-- 3. Check if RLS is enabled on tables
SELECT schemaname, tablename, rowsecurity, forcerowsecurity
FROM pg_tables
WHERE schemaname = 'public';

-- 4. Check indexes
SELECT tablename, indexname, indexdef
FROM pg_indexes
WHERE schemaname = 'public'
ORDER BY tablename, indexname;

-- 5. Check functions
SELECT routine_name, routine_type, data_type
FROM information_schema.routines
WHERE routine_schema = 'public';

-- 6. Check triggers
SELECT trigger_name, event_object_table, action_statement
FROM information_schema.triggers
WHERE trigger_schema = 'public';

-- 7. Check publications (Realtime)
SELECT * FROM pg_publication;

-- 8. Record current version
SELECT version();
SELECT pg_size_pretty(pg_database_size(current_database())) AS db_size;
```

**If any of the above return rows, note them down.** You will recreate extensions, RLS policies, indexes, functions, and triggers on the new Oracle VM.

---

## 4. Phase 0 — Inventory & Supabase Backup

### 4.1 Record current Supabase state

Run in Supabase SQL Editor:
```sql
SELECT version();
SELECT pg_size_pretty(pg_database_size(current_database())) AS db_size;
SELECT table_name FROM information_schema.tables WHERE table_schema='public' ORDER BY table_name;
```

### 4.2 Take logical backup

From a machine that can reach Supabase (your laptop or a runner):
```bash
pg_dump -h <SUPABASE_HOST> -U postgres -d postgres \
  --no-owner --no-privileges \
  --verbose \
  -f tradeos_supabase_backup.sql
```

### 4.3 Save current connection string

Copy your existing Supabase `DATABASE_URL` to a local file (e.g., `supabase_url_backup.txt`) for rollback.

---

## 5. Phase 1 — Create Oracle Cloud Free Tier Instance (Database VM)

OCI Always Free supports up to **2 AMD/ARM instances** with up to **4 OCPU and 24 GB RAM** combined.

### 5.1 Via OCI Console

1. **Compute → Instances → Create Instance**
2. **Name:** `tradeos-db-vm`
3. **Image:** Canonical Ubuntu 22.04 (or Oracle Linux 9)
4. **Shape:** Ampere A1 → `VM.Standard.A1.Flex`
   - Recommended: **2 OCPU, 8–16 GB RAM**
5. **Networking:** Select the **same VCN and subnet** as your existing TradeOS VM
6. **Boot Volume:** 100 GB (Balanced or Higher Performance)
7. **SSH Keys:** Generate new key pair, download private key (`tradeos_db_key.pem`)
8. Click **Create**

### 5.2 Note IPs after instance is Running

- **Private IP:** e.g., `10.0.1.50` (TradeOS connects here)
- **Public IP:** e.g., `152.67.x.x` (SSH admin access only)

---

## 6. Phase 2 — OCI Networking & Firewall

Both VMs must be in the same VCN. **Port 5432 must never be open to the public internet.**

### 6.1 Security List (subnet containing both VMs)

Go to **Networking → Virtual Cloud Networks → [Your VCN] → Security Lists → [Subnet] → Add Ingress Rules**:

| Rule | Source Type | Source CIDR | IP Protocol | Dest Port | Description |
|------|-------------|-------------|-------------|-----------|-------------|
| SSH (you) | CIDR | `<YOUR_HOME_IP>/32` | TCP | 22 | Admin SSH |
| PostgreSQL | CIDR | `<EXISTING-TRADEOS-VM-PRIVATE-IP>/32` | TCP | 5432 | TradeOS → DB only |

> **Do not** add `0.0.0.0/0` for port 5432.

---

## 7. Phase 3 — Connect to New VM & Harden OS

Run from your local terminal (PowerShell, Git Bash, or Linux).

### 7.1 Set key permissions

```powershell
# PowerShell
icacls C:\path\to\tradeos_db_key.pem /grant "$env:USERNAME:(R)"

# Linux/Mac
chmod 400 ~/tradeos_db_key.pem
```

### 7.2 SSH into new VM

```bash
ssh -i ~/tradeos_db_key.pem ubuntu@<NEW-VM-PUBLIC-IP>
```
*(Use `opc` instead of `ubuntu` if using Oracle Linux image.)*

### 7.3 Update OS

```bash
# Ubuntu
sudo apt update && sudo apt upgrade -y

# Oracle Linux
# sudo dnf update -y
```

### 7.4 Set timezone and hostname

```bash
sudo timedatectl set-timezone Asia/Kolkata
sudo hostnamectl set-hostname tradeos-db
exec bash
```

---

## 8. Phase 4 — Install PostgreSQL (Match Supabase Version)

Check Supabase version first: `SHOW server_version;` in Supabase SQL Editor. Install the **same major version**.

### 8.1 Install PostgreSQL 15 (example)

```bash
sudo apt install -y postgresql-15 postgresql-contrib postgresql-client postgresql-common
sudo systemctl enable --now postgresql
sudo systemctl status postgresql
```

### 8.2 Verify version

```bash
psql --version
```

---

## 9. Phase 5 — Configure PostgreSQL for High Performance & No Limits

### 9.1 Edit `postgresql.conf`

```bash
sudo nano /etc/postgresql/15/main/postgresql.conf
```

```conf
# Listen only on private VCN IP + localhost (NOT public internet)
listen_addresses = 'localhost,<NEW-VM-PRIVATE-IP>'
port = 5432

# Connections
max_connections = 200
superuser_reserved_connections = 3

# Memory (tune to ~25-30% of VM RAM; example for 8-16 GB VM)
shared_buffers = 2GB
work_mem = 64MB
maintenance_work_mem = 512MB
effective_cache_size = 6GB

# WAL / Write performance (critical for trading writes)
max_wal_size = 4GB
min_wal_size = 1GB
wal_buffers = 16MB
wal_writer_delay = 10ms
commit_delay = 0
commit_siblings = 0

# Planner
random_page_cost = 1.1
effective_io_concurrency = 200

# Logging
log_min_duration_statement = 1000
log_line_prefix = '%t [%p] %u@%d '

# Autovacuum tuning for frequent trading writes
autovacuum = on
autovacuum_vacuum_scale_factor = 0.05
autovacuum_analyze_scale_factor = 0.02

# Statement safety
statement_timeout = 5s
idle_in_transaction_session_timeout = 60s
```

Save and exit.

### 9.2 Edit `pg_hba.conf`

```bash
sudo nano /etc/postgresql/15/main/pg_hba.conf
```

```conf
# Local Unix socket
local   all             all                                     peer

# Localhost TCP
host    all             all             127.0.0.1/32            scram-sha-256
host    all             all             ::1/128                 scram-sha-256

# TradeOS VM only (Replace with actual private IP)
host    all             all             <EXISTING-TRADEOS-VM-PRIVATE-IP>/32  scram-sha-256
```

### 9.3 Restart PostgreSQL

```bash
sudo systemctl restart postgresql
sudo systemctl status postgresql
```

### 9.4 Create database and user

```bash
sudo -u postgres psql
```

```sql
CREATE DATABASE tradeos;
CREATE USER tradeos_app WITH PASSWORD '<YOUR_STRONG_PASSWORD>';
GRANT ALL PRIVILEGES ON DATABASE tradeos TO tradeos_app;
\q
```

### 9.5 Enable extensions (from your Phase 3 audit)

```bash
sudo -u postgres psql -d tradeos
```

```sql
CREATE EXTENSION IF NOT EXISTS pgcrypto;
CREATE EXTENSION IF NOT EXISTS "uuid-ossp";
CREATE EXTENSION IF NOT EXISTS btree_gin;
-- Add any other extensions found in your Supabase audit
\q
```

### 9.6 Recreate Row Level Security policies (if any from audit)

```sql
-- Example only — replace with your actual policies from Supabase audit
ALTER TABLE orders ENABLE ROW LEVEL SECURITY;

CREATE POLICY tradeos_isolation ON orders
    FOR ALL TO tradeos_app
    USING (true);
```

---

## 10. Phase 6 — OS Kernel Tuning (High Concurrent Connections)

Edit `/etc/sysctl.conf` on the new VM:

```conf
net.core.somaxconn = 65535
net.ipv4.tcp_max_syn_backlog = 65535
net.ipv4.ip_local_port_range = 1024 65535
```

Apply:

```bash
sudo sysctl -p
```

---

## 11. Phase 7 — Migrate Data from Supabase to New VM

### 11.1 Copy dump to new VM

From your local machine:

```bash
scp -i ~/tradeos_db_key.pem tradeos_supabase_backup.sql ubuntu@<NEW-VM-PUBLIC-IP>:~/
```

### 11.2 Import into new VM's PostgreSQL

SSH into new VM:

```bash
ssh -i ~/tradeos_db_key.pem ubuntu@<NEW-VM-PUBLIC-IP>
psql -h 127.0.0.1 -U tradeos_app -d tradeos -f ~/tradeos_supabase_backup.sql
```

### 11.3 Fix ownership and privileges (critical after `--no-owner --no-privileges`)

```bash
sudo -u postgres psql -d tradeos
```

```sql
ALTER DATABASE tradeos OWNER TO tradeos_app;
REASSIGN OWNED BY postgres TO tradeos_app;
GRANT ALL ON ALL TABLES IN SCHEMA public TO tradeos_app;
GRANT ALL ON ALL SEQUENCES IN SCHEMA public TO tradeos_app;
GRANT ALL ON ALL FUNCTIONS IN SCHEMA public TO tradeos_app;
\q
```

### 11.4 Resync sequences (prevent duplicate key errors)

```bash
sudo -u postgres psql -d tradeos
```

```sql
SELECT setval(pg_get_serial_sequence('orders','id'), COALESCE((SELECT MAX(id) FROM orders), 1), false);
SELECT setval(pg_get_serial_sequence('positions','id'), COALESCE((SELECT MAX(id) FROM positions), 1), false);
-- Add other serial/identity tables here
\q
```

### 11.5 Refresh planner statistics and reindex

```bash
sudo -u postgres psql -d tradeos
```

```sql
VACUUM ANALYZE;
REINDEX DATABASE tradeos;
\q
```

### 11.6 Verify import

```bash
psql -h 127.0.0.1 -U tradeos_app -d tradeos
```

```sql
\dt
SELECT count(*) FROM <your_largest_table>;
SELECT pg_size_pretty(pg_database_size('tradeos')) AS db_size;
\q
```

---

## 12. Phase 8 — Update TradeOS Connection (Existing VM)

SSH into your **existing TradeOS VM**.

### 12.1 Back up TradeOS config

```bash
cp /path/to/tradeos/config /path/to/tradeos/config.bak.<DATE>
```

### 12.2 Edit connection string (you do this locally)

Replace Supabase URL with:

```
postgresql+psycopg2://tradeos_app:<YOUR_PASSWORD>@<NEW-VM-PRIVATE-IP>:5432/tradeos
```

- Use the **new VM's private IP** (e.g., `10.0.1.50`).
- Adjust prefix (`postgresql://`, `postgres://`, SQLAlchemy format, etc.) to match TradeOS.
- Restart TradeOS service/process after editing.

### 12.3 Verify from TradeOS VM

```bash
nc -zv <NEW-VM-PRIVATE-IP> 5432

psql -h <NEW-VM-PRIVATE-IP> -U tradeos_app -d tradeos -c "SELECT version();"
```

---

## 13. Phase 9 — Optional PgBouncer (If Many Short-Lived Connections)

If TradeOS creates/destroys connections frequently, install PgBouncer on the DB VM:

```bash
sudo apt install -y pgbouncer
```

Edit `/etc/pgbouncer/pgbouncer.ini`:

```ini
[databases]
tradeos = host=127.0.0.1 port=5432 dbname=tradeos

[pgbouncer]
listen_addr = 127.0.0.1
listen_port = 6432
auth_type = md5
auth_file = /etc/pgbouncer/userlist.txt
pool_mode = transaction
max_client_conn = 500
default_pool_size = 50
```

Then point TradeOS to port `6432` on the DB VM private IP.

---

## 14. Phase 10 — Backups & Maintenance

### 14.1 Automated `pg_dump` cron (on new VM)

```bash
sudo crontab -e -u postgres
```

```
0 3 * * * /usr/bin/pg_dump -h 127.0.0.1 -U postgres -d tradeos > /backup/tradeos_$(date +\%F).sql
```

### 14.2 OCI Block Volume Snapshot

Take manual snapshots of the new VM boot disk before major changes via OCI Console → Storage → Block Volumes → Snapshots.

### 14.3 Vacuum / Analyze

```bash
sudo -u postgres psql -h 127.0.0.1 -d tradeos -c "VACUUM ANALYZE;"
```

---

## 15. Phase 11 — Paper / DRY_RUN Validation Checklist

Run TradeOS in **DRY_RUN / paper mode** against the new VM. Confirm each item:

| Check | Command / Method |
|-------|------------------|
| TCP connectivity | `nc -zv <NEW-VM-PRIVATE-IP> 5432` |
| App connects to DB | Start TradeOS paper; no connection errors |
| `preflight()` passes | Run TradeOS preflight against new DB |
| `capacity()` passes | Confirms it reads `capital_for(framework)` (swing/intraday), not `TOTAL_CAPITAL` |
| Schema matches | `SELECT count(*) FROM <tables>` matches Supabase |
| Paper order write | Simulate order; confirm row inserted in local DB |
| Concurrent connections | `SELECT count(*) FROM pg_stat_activity;` under load |
| Query speed | `EXPLAIN ANALYZE SELECT ...` on hot tables < 50ms |
| Extensions present | `SELECT extname FROM pg_extension;` |
| RLS policies (if used) | `SELECT * FROM pg_policies;` |

---

### ✅ Pre-Flight Checklist: Run Before Starting TradeOS

Run every command below **before** you start TradeOS against the new database. If any check fails, fix it before proceeding.

#### A. Network & Reachability
```bash
# 1. From TradeOS VM, confirm TCP port 5432 is reachable
nc -zv <NEW-VM-PRIVATE-IP> 5432

# 2. Confirm PostgreSQL is listening only on expected interfaces
sudo -u postgres psql -c "SHOW listen_addresses;"
```

#### B. Database & Schema Integrity
```bash
# 3. Connect as tradeos_app and verify core objects
psql -h <NEW-VM-PRIVATE-IP> -U tradeos_app -d tradeos -c "\dt"
psql -h <NEW-VM-PRIVATE-IP> -U tradeos_app -d tradeos -c "SELECT count(*) FROM orders;"
psql -h <NEW-VM-PRIVATE-IP> -U tradeos_app -d tradeos -c "SELECT count(*) FROM positions;"
psql -h <NEW-VM-PRIVATE-IP> -U tradeos_app -d tradeos -c "SELECT pg_size_pretty(pg_database_size('tradeos'));"
```

#### C. Extensions & RLS (from your Supabase audit)
```bash
# 4. Confirm extensions created
psql -h <NEW-VM-PRIVATE-IP> -U tradeos_app -d tradeos -c "SELECT extname FROM pg_extension;"

# 5. Confirm RLS policies (only if you had them in Supabase)
psql -h <NEW-VM-PRIVATE-IP> -U tradeos_app -d tradeos -c "SELECT * FROM pg_policies;"
```

#### D. Sequence & Ownership Fixes (post-`pg_dump`)
```bash
# 6. Confirm tradeos_app owns the database and tables
sudo -u postgres psql -d tradeos -c "\dt"
sudo -u postgres psql -d tradeos -c "SELECT datname, datdba FROM pg_database WHERE datname='tradeos';"

# 7. Confirm sequences are synced (example for orders/positions)
sudo -u postgres psql -d tradeos -c "SELECT last_value FROM orders_id_seq;"
sudo -u postgres psql -d tradeos -c "SELECT last_value FROM positions_id_seq;"
```

#### E. PostgreSQL Safety Guards
```bash
# 8. Confirm statement timeout and connection limits
sudo -u postgres psql -d tradeos -c "SHOW statement_timeout;"
sudo -u postgres psql -d tradeos -c "SHOW max_connections;"
sudo -u postgres psql -d tradeos -c "SHOW shared_buffers;"
```

#### F. TradeOS Config (apply locally on TradeOS VM)
```bash
# 9. Confirm TradeOS config points to new VM private IP (NOT Supabase, NOT public IP)
grep -R "DATABASE_URL" /path/to/tradeos/config/

# 10. Confirm TradeOS is in DRY_RUN / paper mode
grep -R "DRY_RUN" /path/to/tradeos/config/
```

#### G. Go / No-Go Decision
| Item | Status |
|------|--------|
| All commands above return expected results | ☐ |
| TradeOS config uses `<NEW-VM-PRIVATE-IP>:5432` | ☐ |
| TradeOS is in DRY_RUN / paper mode | ☐ |
| `preflight()` and `capacity()` pass in paper mode | ☐ |

> **Do not start TradeOS in live mode until every box is checked.**

---

## 16. Constraints & Problems Post-Migration (Fix During Migration)

### 15.1 Network & Connectivity

| Problem | Symptom | Fix During Migration |
|---------|---------|----------------------|
| Public IP changes on VM stop/start | TradeOS loses connection after OCI reboot | Use **private IP** (`10.x.x.x`) in TradeOS `DATABASE_URL`, never public IP |
| Security List too open | Port 5432 exposed to internet | Allow port 5432 **only** from `<EXISTING-TRADEOS-VM-PRIVATE-IP>/32` |
| Security List too tight | Connection refused from TradeOS VM | Add ingress rule: TradeOS VM private IP → new VM port 5432 |

### 15.2 PostgreSQL Configuration

| Problem | Symptom | Fix During Migration |
|---------|---------|----------------------|
| `max_connections` too low (default 100) | `FATAL: too many clients already` at market open | Set `max_connections = 200` in `postgresql.conf` |
| `shared_buffers` too low | Slow reads, high disk I/O | Set to ~25% of VM RAM (e.g., `2GB` on 8–16 GB VM) |
| No autovacuum tuning | Table bloat from frequent order updates | Set `autovacuum_vacuum_scale_factor = 0.05`, `autovacuum_analyze_scale_factor = 0.02` |
| WAL settings too conservative | Frequent checkpoints spike I/O | Set `max_wal_size = 4GB`, `min_wal_size = 1GB`, `wal_buffers = 16MB` |
| No statement timeout | Runaway query locks tables | Set `statement_timeout = 5s`, `idle_in_transaction_session_timeout = 60s` |
| Missing extensions | `gen_random_uuid()`, `crypt()` fail | Run `CREATE EXTENSION IF NOT EXISTS pgcrypto;` etc. |

### 15.3 Data & Schema Integrity

| Problem | Symptom | Fix During Migration |
|---------|---------|----------------------|
| `--no-owner --no-privileges` | `tradeos_app` can't insert/update | `ALTER DATABASE ... OWNER TO`, `REASSIGN OWNED BY`, `GRANT ALL` |
| Sequences out of sync | Duplicate key errors on insert | `SELECT setval(...)` for every serial/identity table |
| Missing indexes | Queries crawl after migration | Run `REINDEX DATABASE tradeos;`, verify with `EXPLAIN ANALYZE` |
| RLS policies missing | Wrong data visible to users | Recreate from Supabase audit (`CREATE POLICY`) |
| Foreign keys not enforced | Orphaned positions/trades | Verify `\d <table>` shows FKs; add if missing |

### 15.4 TradeOS Application Layer

| Problem | Symptom | Fix During Migration |
|---------|---------|----------------------|
| Connection string still points to Supabase | App connects to old DB or fails after Supabase suspends | Update `DATABASE_URL` to new VM private IP; restart TradeOS |
| No connection pooling | Hundreds of short-lived connections exhaust `max_connections` | Install PgBouncer on DB VM (port 6432) |
| No retry logic for DB restart | TradeOS crashes when Postgres restarts | Add reconnect/retry in TradeOS DB client; test mid-session |
| `preflight()` / `capacity()` assume Supabase behavior | Risk checks behave differently live | Run against new DB in paper mode; confirm `capital_for(framework)` usage |
| Paper/live parity broken | Guard added only for paper (`if not live:`) | Apply any capital/sizing/risk gate to shared code, not paper-only |

### 15.5 Backup & Disaster Recovery

| Problem | Symptom | Fix During Migration |
|---------|---------|----------------------|
| No automated backups | Data loss on disk corruption | Cron `pg_dump` + OCI block volume snapshots |
| No WAL archiving | Cannot do point-in-time recovery | Configure `archive_mode` if PITR needed |
| Backup not tested | Restore fails when needed | Restore `pg_dump` to a test database once during migration |

### 15.6 OCI Free Tier Specifics

| Problem | Symptom | Fix During Migration |
|---------|---------|----------------------|
| Ampere A1 ARM architecture | Some Python wheels fail to install | Test TradeOS startup on ARM VM in paper mode |
| Free tier instance reclamation | Instance reclaimed if idle | Keep instance active (trade periodically) |
| Boot volume I/O limits | WAL fsync slower than Supabase | Use `max_wal_size = 4GB`; attach second Block Volume for `pg_wal` if needed |

### 15.7 Performance & Observability

| Problem | Symptom | Fix During Migration |
|---------|---------|----------------------|
| Cold planner statistics | Bad query plans after import | Run `VACUUM ANALYZE;` immediately after import |
| No slow query log | Don't know which query blocks orders | Set `log_min_duration_statement = 1000` |
| Log rotation missing | `/var/log/postgresql` fills boot volume | Configure `logrotate` or `log_truncate_on_rotation = on` |
| No disk space alert | Disk fills; Postgres read-only | Monitor `df -h /`; set up OCI alarm |

---

## 17. Phase 12 — Rollback Plan

If anything fails:
1. Revert TradeOS connection string to the saved Supabase URL (`supabase_url_backup.txt`).
2. Restart TradeOS.
3. Do **not** delete the Supabase project until stable for at least one full paper trading cycle.

---

## 18. Phase 13 — Cutover to Live (Only After Full Paper Validation)

Criteria:
- [ ] Paper trading ran cleanly for X sessions against the new VM.
- [ ] `preflight()` and `capacity()` passed consistently.
- [ ] You have explicit approval to change production config.
- [ ] Backups verified (`pg_dump` cron + OCI block volume snapshot).
- [ ] Rollback plan tested.

---

## 19. Quick Command Reference

| Task | Command |
|------|---------|
| Check PG version | `psql -c "SHOW server_version;"` |
| List databases | `sudo -u postgres psql -c "\l"` |
| Active connections | `SELECT * FROM pg_stat_activity;` |
| DB size | `SELECT pg_size_pretty(pg_database_size('tradeos'));` |
| Restart PG | `sudo systemctl restart postgresql` |
| View PG logs | `sudo journalctl -u postgresql -f` |
| Test reachability | `nc -zv <NEW-VM-PRIVATE-IP> 5432` |
| Fix ownership | `REASSIGN OWNED BY postgres TO tradeos_app;` |
| Resync sequence | `SELECT setval(pg_get_serial_sequence('table','id'), (SELECT MAX(id) FROM table));` |
| Vacuum analyze | `VACUUM ANALYZE;` |

---

**File location:** `tradeos-v6/README_MIGRATION_SUPABASE_TO_ORACLE_VM.md`  
**Do not execute live cutover without explicit approval.**
