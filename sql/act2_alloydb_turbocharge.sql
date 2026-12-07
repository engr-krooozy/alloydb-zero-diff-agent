-- ============================================================================
-- ACT 2: AlloyDB Express DDL-Only Turbocharge (`git diff src/ alembic/ == 0`)
-- ============================================================================
-- Run this script on AlloyDB Express AFTER completing Act 1 conformance tests.
-- Notice: ZERO Python files, ORM models, or SQL queries in `src/` change!
-- PostgreSQL's planner transparently routes `<=>` cosine queries to `alloydb_scann`
-- and analytical CTE/window queries to the AlloyDB Columnar Engine.
-- ============================================================================

-- 1. Enable Google's ScaNN vector index extension (compatible with pgvector `<=>`)
CREATE EXTENSION IF NOT EXISTS alloydb_scann CASCADE;

-- 2. Replace stock HNSW index with Google's ScaNN index
--    Rule of thumb for num_leaves: ~sqrt(rows) to rows/100 (64 leaves fits 3k-12k disputes well)
DROP INDEX IF EXISTS ix_disputes_embedding_hnsw;

CREATE INDEX IF NOT EXISTS ix_disputes_embedding_scann
ON disputes
USING scann (embedding cosine)
WITH (
    mode = 'MANUAL',
    num_leaves = 64
);

ANALYZE disputes;

-- 3. Populate AlloyDB Columnar Engine for HTAP chargeback velocity & p95 analytics
--    Prerequisite on AlloyDB Express (off by default on Express):
--    Enable instance flag `google_columnar_engine.enabled=on` via gcloud/Console.
DO $$
BEGIN
    IF EXISTS (
        SELECT 1 FROM pg_proc WHERE proname = 'google_columnar_engine_add'
    ) AND COALESCE(current_setting('google_columnar_engine.enabled', true), 'off') = 'on' THEN
        PERFORM google_columnar_engine_add(
            relation => 'public.transactions',
            columns  => 'id,tenant_id,amount_cents,card_network,gateway_metadata,occurred_at'
        );
        PERFORM google_columnar_engine_add(
            relation => 'public.disputes',
            columns  => 'id,tenant_id,transaction_id,reason_code,status,amount_cents'
        );
        RAISE NOTICE 'AlloyDB Columnar Engine populated for transactions and disputes.';
    ELSE
        RAISE NOTICE 'Columnar Engine flag is currently off; enable google_columnar_engine.enabled=on on the instance to benchmark columnar scans.';
    END IF;
END
$$;
