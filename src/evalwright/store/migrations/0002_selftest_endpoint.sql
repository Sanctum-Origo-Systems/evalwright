-- Migration 0002: a self-test also vouches for the settings of its endpoint. The column is NULL in
-- older rows, which no longer count.

ALTER TABLE selftests ADD COLUMN endpoint_sha256 TEXT;

UPDATE schema_version SET version = 2;
