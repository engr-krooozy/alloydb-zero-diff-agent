-- ============================================================================
-- ZERO-LOCK-IN EXIT: Revert AlloyDB-Specific Indexes Back to Stock PostgreSQL 18
-- ============================================================================
-- Run before `pg_dump --no-owner --no-acl` if migrating back to self-hosted
-- open-source PostgreSQL 18. Zero application changes required!
-- ============================================================================

DROP INDEX IF EXISTS ix_disputes_embedding_scann;
DROP EXTENSION IF EXISTS alloydb_scann;

CREATE INDEX IF NOT EXISTS ix_disputes_embedding_hnsw
ON disputes
USING hnsw (embedding vector_cosine_ops)
WITH (m = 16, ef_construction = 64);

ANALYZE disputes;
