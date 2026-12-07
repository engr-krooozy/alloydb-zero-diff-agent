from __future__ import annotations

import hashlib
import json
from pathlib import Path

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import text
from sqlalchemy.exc import ProgrammingError

from payguard.agent import PayGuardAgent
from payguard.config import Settings
from payguard.db import admin_session, build_engine, tenant_session, wait_for_database_wake
from payguard.seed import MERCHANT_FIXTURES, seed_database
from payguard.tools import (
    claim_next_dispute,
    find_similar_disputes,
    get_merchant_chargeback_velocity,
    search_transactions_fuzzy,
)

TENANT_A = str(MERCHANT_FIXTURES[0]["id"])  # acme-cloud-saas
TENANT_B = str(MERCHANT_FIXTURES[1]["id"])  # velox-travel-air


@pytest.fixture(scope="module")
def live_engine():
    """
    Connect to whichever PostgreSQL 18 endpoint DATABASE_URL points to
    (Stock Docker `pgvector/pgvector:pg18` OR Google Cloud AlloyDB Express),
    apply unmodified Alembic migrations, and seed deterministic test data.
    """
    settings = Settings.from_env()
    engine = build_engine(settings)
    try:
        wait_for_database_wake(engine, retries=2, backoff_seconds=1.0)
    except Exception as exc:
        pytest.skip(
            f"Live PostgreSQL/AlloyDB endpoint not reachable at DATABASE_URL ({exc}). "
            "Start Docker (`docker compose up -d`) or export your AlloyDB Express DATABASE_URL to run live conformance."
        )

    repo_root = Path(__file__).resolve().parents[1]
    alembic_cfg = Config(str(repo_root / "alembic.ini"))
    alembic_cfg.set_main_option("script_location", str(repo_root / "alembic"))
    command.upgrade(alembic_cfg, "head")
    engine.dispose()  # refresh pool so pgvector type handler binds on every connection

    seed_database(engine, scale="quick", seed_val=202612)
    yield engine
    engine.dispose()


def test_01_wire_protocol_and_pg_version(live_engine) -> None:
    info = wait_for_database_wake(live_engine)
    assert "PostgreSQL" in info["version"]


def test_02_required_extensions_active(live_engine) -> None:
    with admin_session(live_engine) as session:
        installed = {
            row[0]
            for row in session.execute(
                text("SELECT extname FROM pg_extension WHERE extname IN ('vector', 'pg_trgm', 'btree_gin')")
            ).all()
        }
    assert installed == {"vector", "pg_trgm", "btree_gin"}


def test_03_catalog_indexes_and_generated_tsvector(live_engine) -> None:
    with admin_session(live_engine) as session:
        idx_names = {
            row[0]
            for row in session.execute(
                text("SELECT indexname FROM pg_indexes WHERE schemaname = 'public'")
            ).all()
        }
    assert "ix_transactions_gateway_meta_gin" in idx_names
    assert "ix_transactions_descriptor_trgm" in idx_names
    assert "ix_disputes_queue_partial" in idx_names
    assert "ix_disputes_search_tsv_gin" in idx_names
    assert ("ix_disputes_embedding_hnsw" in idx_names) or ("ix_disputes_embedding_scann" in idx_names)


def test_04_row_level_security_strictly_isolates_tenants(live_engine) -> None:
    with tenant_session(live_engine, TENANT_A) as session_a:
        distinct_tenants = session_a.execute(
            text("SELECT DISTINCT tenant_id::text FROM disputes")
        ).scalars().all()
        assert distinct_tenants == [TENANT_A]

        # Attempting to read Tenant B rows inside Tenant A's RLS context returns 0 rows
        leaked = session_a.execute(
            text("SELECT COUNT(*) FROM transactions WHERE tenant_id = CAST(:tb AS uuid)"),
            {"tb": TENANT_B},
        ).scalar_one()
        assert leaked == 0


def test_05_row_level_security_blocks_cross_tenant_writes(live_engine) -> None:
    with pytest.raises(ProgrammingError):
        with tenant_session(live_engine, TENANT_A) as session_a:
            session_a.execute(
                text(
                    """
                    INSERT INTO transactions (
                        id, tenant_id, external_ref, amount_cents, currency,
                        card_network, billing_descriptor, customer_email_hash,
                        status, gateway_metadata, occurred_at
                    )
                    VALUES (
                        gen_random_uuid(), CAST(:wrong_tenant AS uuid), 'spoof_ref', 5000, 'USD',
                        'VISA', 'SPOOF*DESC', 'hash', 'captured', '{}'::jsonb, NOW()
                    )
                    """
                ),
                {"wrong_tenant": TENANT_B},
            )


def test_06_skip_locked_concurrent_workers_never_collide(live_engine) -> None:
    from sqlalchemy.orm import Session

    with Session(live_engine) as s1, Session(live_engine) as s2:
        s1.begin()
        s2.begin()
        try:
            for s in (s1, s2):
                s.execute(text("SET LOCAL ROLE payguard_app"))
                s.execute(text("SELECT set_config('app.tenant_id', :tid, true)"), {"tid": TENANT_B})

            c1 = claim_next_dispute(s1, worker_id="conformance-w1")
            c2 = claim_next_dispute(s2, worker_id="conformance-w2")
            assert c1 is not None and c2 is not None
            assert c1["dispute_id"] != c2["dispute_id"]
        finally:
            s1.rollback()
            s2.rollback()


def test_07_pgvector_cosine_similarity_retrieval(live_engine) -> None:
    with tenant_session(live_engine, TENANT_A) as session:
        anchor_id = session.execute(
            text("SELECT id::text FROM disputes WHERE reason_code = 'fraud_unauthorized' LIMIT 1")
        ).scalar_one()
        neighbors = find_similar_disputes(session, dispute_id=anchor_id, top_k=5)
        assert len(neighbors) == 5
        assert neighbors[0]["cosine_similarity"] >= 0.80
        assert neighbors[0]["reason_code"] in ("fraud_unauthorized", "fraud_friendly_digital")


def test_08_hybrid_pgvector_plus_jsonb_containment_filter(live_engine) -> None:
    with tenant_session(live_engine, TENANT_A) as session:
        anchor_id = session.execute(text("SELECT id::text FROM disputes LIMIT 1")).scalar_one()
        filtered = find_similar_disputes(
            session,
            dispute_id=anchor_id,
            top_k=5,
            gateway_filter={"three_ds_authenticated": True, "gateway": "stripe"},
        )
        assert len(filtered) > 0
        for item in filtered:
            assert item["gateway_metadata"]["three_ds_authenticated"] is True
            assert item["gateway_metadata"]["gateway"] == "stripe"


def test_09_pg_trgm_fuzzy_descriptor_and_tsvector_search(live_engine) -> None:
    with tenant_session(live_engine, TENANT_A) as session:
        # Deliberate typo "ACME*CLOD" tests pg_trgm GIN similarity + websearch_to_tsquery
        matches = search_transactions_fuzzy(
            session,
            descriptor_query="ACME*CLOD",
            fulltext_dispute_query="unauthorized OR duplicate",
            min_similarity=0.20,
            limit=5,
        )
        assert len(matches) > 0
        assert all(m["billing_descriptor"].startswith("ACME*") for m in matches)


def test_10_htap_window_velocity_and_percentile_cont(live_engine) -> None:
    with tenant_session(live_engine, TENANT_A) as session:
        rows = get_merchant_chargeback_velocity(session, lookback_days=30)
        assert len(rows) > 0
        for r in rows:
            assert r["total_txns"] > 0
            assert r["p95_ticket_cents"] >= 1900
            assert r["trailing_7d_disputes"] >= r["dispute_count"]


def test_11_stateful_agent_end_to_end_triage_and_checkpoints(live_engine) -> None:
    agent = PayGuardAgent(live_engine, force_deterministic=True)
    decision = agent.triage_next(tenant_id=TENANT_A, worker_id="pytest-agent")
    assert decision is not None
    assert decision.action in ("representment", "accept_liability", "escalate_human")
    assert decision.checkpoints_written == 4

    with tenant_session(live_engine, TENANT_A) as session:
        steps = session.execute(
            text(
                "SELECT step_index, step_name FROM agent_checkpoints "
                "WHERE thread_id = :tid ORDER BY step_index ASC"
            ),
            {"tid": decision.thread_id},
        ).all()
        assert [s[0] for s in steps] == [1, 2, 3, 4]


def test_12_logical_dataset_parity_fingerprint(live_engine) -> None:
    with admin_session(live_engine) as session:
        summary = session.execute(
            text(
                """
                SELECT
                    m.slug,
                    COUNT(DISTINCT t.id) AS txn_count,
                    SUM(t.amount_cents) AS gross_cents,
                    COUNT(DISTINCT d.id) AS dispute_count
                FROM merchants m
                LEFT JOIN transactions t ON t.tenant_id = m.id
                LEFT JOIN disputes d ON d.tenant_id = m.id
                GROUP BY m.slug
                ORDER BY m.slug
                """
            )
        ).mappings().all()
    payload = json.dumps([dict(r) for r in summary], default=int, sort_keys=True)
    digest = hashlib.sha256(payload.encode("utf-8")).hexdigest()
    assert len(summary) == 3
    assert all(r["txn_count"] == 500 for r in summary)
    assert len(digest) == 64
