-- migration_match.sql
-- New tables and indexes for the match_person_to_photos feature.
-- Safe to run multiple times (IF NOT EXISTS).
--
-- Applied automatically by match.ensure_match_schema() on startup.
-- Run manually with:  sqlite3 pac_photos.db < migration_match.sql

CREATE TABLE IF NOT EXISTS audit_log (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    ts         TEXT    NOT NULL,
    action     TEXT    NOT NULL,
    query_id   TEXT,
    query_name TEXT,
    result_count INTEGER DEFAULT 0,
    detail     TEXT DEFAULT ''
);

-- Speed up name-based lookups in the officers table
CREATE INDEX IF NOT EXISTS idx_officers_name
    ON officers(name COLLATE NOCASE);

-- Speed up tier-4 filename matching
CREATE INDEX IF NOT EXISTS idx_photos_filename
    ON photos(filename);

-- Speed up audit log queries by timestamp
CREATE INDEX IF NOT EXISTS idx_audit_ts
    ON audit_log(ts);

