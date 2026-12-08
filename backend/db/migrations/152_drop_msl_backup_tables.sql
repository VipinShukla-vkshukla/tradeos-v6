-- Drop the two one-off MSL snapshots taken on 27-Jul-2026.
--
-- Verified 09-Dec-2026: the only references anywhere in the repository are in
-- 008_retire_sheet_era_schema.sql, which CREATED them. No Python, TypeScript,
-- view, function or RPC reads them. They are point-in-time copies whose
-- purpose -- making the sheet-era retirement reversible -- has been served.
--
-- IF EXISTS so this is a no-op on a database that never had them, and a
-- second run is harmless.
DROP TABLE IF EXISTS public._backup_msl_computed_20260727;
DROP TABLE IF EXISTS public._backup_msl_sheet_era_20260727;
