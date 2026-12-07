-- ============================================================================
-- OPTIONAL BONUS: SQL-Native AI Triage View (`google_ml_integration`)
-- ============================================================================
-- Demonstrates adding an AlloyDB AI Query Engine semantic filter (`ai.if`)
-- purely as an optional database view — keeping base tables and application
-- ORM code 100% portable!
-- Prerequisite: Grant Vertex AI User (`roles/aiplatform.user`) to the AlloyDB
-- service agent (`service-PROJECT_NUMBER@gcp-sa-alloydb.iam.gserviceaccount.com`).
-- ============================================================================

CREATE EXTENSION IF NOT EXISTS google_ml_integration CASCADE;

CREATE OR REPLACE VIEW v_high_risk_friendly_fraud_candidates AS
SELECT
    d.id AS dispute_id,
    d.tenant_id,
    d.reason_code,
    d.amount_cents,
    t.card_network,
    d.claim_narrative
FROM disputes d
JOIN transactions t ON t.id = d.transaction_id
WHERE d.status = 'queued'
  AND (t.gateway_metadata ->> 'three_ds_authenticated')::boolean IS TRUE
  AND ai.if(
      prompt => 'Does this dispute claim unauthorized or unrecognized digital usage despite authentication? Claim: '
                || d.claim_narrative
  );
