-- Migration 0003: an attempt knows the passing self-test that dispatch found for it. The column is
-- NULL in older rows.

ALTER TABLE attempts ADD COLUMN selftest_id INTEGER REFERENCES selftests(id);

UPDATE schema_version SET version = 3;
