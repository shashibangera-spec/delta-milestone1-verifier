-- Supabase-only isolated rolling backup store. Existing public V1.0 tables are untouched.
CREATE SCHEMA IF NOT EXISTS neon_backup;
REVOKE ALL ON SCHEMA neon_backup FROM PUBLIC, anon, authenticated;
GRANT USAGE ON SCHEMA neon_backup TO service_role;

CREATE TABLE IF NOT EXISTS neon_backup.records (
    source_branch TEXT NOT NULL,
    source_schema TEXT NOT NULL,
    source_table TEXT NOT NULL,
    record_key TEXT NOT NULL,
    source_time TIMESTAMPTZ NOT NULL,
    payload JSONB NOT NULL,
    synced_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (source_branch, source_schema, source_table, record_key)
);
CREATE INDEX IF NOT EXISTS neon_backup_records_time_idx
    ON neon_backup.records(source_time DESC);
CREATE INDEX IF NOT EXISTS neon_backup_records_source_idx
    ON neon_backup.records(source_branch, source_schema, source_table, source_time DESC);
REVOKE ALL ON TABLE neon_backup.records FROM PUBLIC, anon, authenticated;
GRANT SELECT, INSERT, UPDATE, DELETE ON TABLE neon_backup.records TO service_role;

CREATE TABLE IF NOT EXISTS neon_backup.backup_runs (
    run_id BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    started_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    finished_at TIMESTAMPTZ NULL,
    status TEXT NOT NULL CHECK (status IN ('RUNNING','SUCCEEDED','FAILED')),
    records_upserted INTEGER NOT NULL DEFAULT 0 CHECK (records_upserted >= 0),
    source_counts JSONB NOT NULL DEFAULT '{}'::jsonb,
    error_message TEXT NULL
);
REVOKE ALL ON TABLE neon_backup.backup_runs FROM PUBLIC, anon, authenticated;
GRANT SELECT, INSERT, UPDATE ON TABLE neon_backup.backup_runs TO service_role;
GRANT USAGE, SELECT ON SEQUENCE neon_backup.backup_runs_run_id_seq TO service_role;

-- Defense in depth: the schema is private and also protected by table RLS.
ALTER TABLE neon_backup.records ENABLE ROW LEVEL SECURITY;
ALTER TABLE neon_backup.backup_runs ENABLE ROW LEVEL SECURITY;

DO $$
BEGIN
    IF NOT EXISTS (
        SELECT 1 FROM pg_policies
        WHERE schemaname='neon_backup' AND tablename='records'
          AND policyname='service_role_full_access'
    ) THEN
        CREATE POLICY service_role_full_access ON neon_backup.records
            FOR ALL TO service_role USING (true) WITH CHECK (true);
    END IF;
    IF NOT EXISTS (
        SELECT 1 FROM pg_policies
        WHERE schemaname='neon_backup' AND tablename='backup_runs'
          AND policyname='service_role_full_access'
    ) THEN
        CREATE POLICY service_role_full_access ON neon_backup.backup_runs
            FOR ALL TO service_role USING (true) WITH CHECK (true);
    END IF;
END $$;
