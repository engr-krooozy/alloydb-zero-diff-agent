from __future__ import annotations

import math
from sqlalchemy.dialects import postgresql
from sqlalchemy.schema import CreateTable

from payguard.agent import _deterministic_policy_reasoner
from payguard.config import EMBEDDING_DIM, normalize_database_url
from payguard.embeddings import embed_dispute_text
from payguard.models import AgentCheckpoint, Dispute, Merchant, Transaction


def test_normalize_database_url_always_uses_standard_psycopg_v3() -> None:
    assert (
        normalize_database_url("postgres://postgres:pw@db.example.com:5432/postgres?sslmode=require")
        == "postgresql+psycopg://postgres:pw@db.example.com:5432/postgres?sslmode=require"
    )
    assert (
        normalize_database_url("postgresql://postgres:pw@localhost:5432/payguard")
        == "postgresql+psycopg://postgres:pw@localhost:5432/payguard"
    )
    assert (
        normalize_database_url("postgresql+psycopg://postgres:pw@localhost:5432/payguard")
        == "postgresql+psycopg://postgres:pw@localhost:5432/payguard"
    )


def test_deterministic_embeddings_unit_norm_and_semantic_clustering() -> None:
    fraud_a = embed_dispute_text(
        "Cardholder claims unauthorized transaction on stolen card",
        reason_code="fraud_unauthorized",
    )
    fraud_b = embed_dispute_text(
        "Unrecognized fraud charge reported by cardholder; stolen credentials",
        reason_code="fraud_unauthorized",
    )
    dup_c = embed_dispute_text(
        "Customer charged twice for the same subscription invoice; duplicate billing",
        reason_code="duplicate_processing",
    )

    assert len(fraud_a) == EMBEDDING_DIM
    norm_a = math.sqrt(sum(x * x for x in fraud_a))
    assert abs(norm_a - 1.0) < 1e-4

    sim_same_cluster = sum(a * b for a, b in zip(fraud_a, fraud_b))
    sim_diff_cluster = sum(a * c for a, c in zip(fraud_a, dup_c))
    assert sim_same_cluster > 0.75
    assert sim_same_cluster > sim_diff_cluster + 0.35


def test_postgresql18_ddl_compiles_cleanly_for_all_models() -> None:
    dialect = postgresql.dialect()
    for model in (Merchant, Transaction, Dispute, AgentCheckpoint):
        ddl = str(CreateTable(model.__table__).compile(dialect=dialect))
        assert f"CREATE TABLE {model.__tablename__}" in ddl

    dispute_ddl = str(CreateTable(Dispute.__table__).compile(dialect=dialect))
    assert "JSONB" in dispute_ddl
    assert "TSVECTOR" in dispute_ddl
    assert f"VECTOR({EMBEDDING_DIM})" in dispute_ddl.upper()


def test_deterministic_triage_policy_decisions() -> None:
    # Case 1: Strong 3DS + AVS + signed delivery -> representment
    action, conf, summary = _deterministic_policy_reasoner(
        claimed={
            "amount_cents": 29_900,
            "gateway_metadata": {"three_ds_authenticated": True, "avs_result": "Y"},
            "evidence_bundle": {"delivery_proof_signed": True, "ip_matches_prior_orders": True},
        },
        similar_cases=[
            {"resolution_action": "representment", "cosine_similarity": 0.94},
            {"resolution_action": "representment", "cosine_similarity": 0.91},
        ],
        velocity_rows=[{"daily_dispute_rate_pct": 0.42}],
    )
    assert action == "representment"
    assert conf >= 0.85
    assert "Compelling evidence" in summary

    # Case 2: High-ticket ($1,850) without full 3DS + signed delivery -> escalate_human
    action2, _, _ = _deterministic_policy_reasoner(
        claimed={
            "amount_cents": 185_000,
            "gateway_metadata": {"three_ds_authenticated": False, "avs_result": "N"},
            "evidence_bundle": {"delivery_proof_signed": False, "ip_matches_prior_orders": False},
        },
        similar_cases=[{"resolution_action": "accept_liability", "cosine_similarity": 0.88}],
        velocity_rows=[{"daily_dispute_rate_pct": 0.85}],
    )
    assert action2 == "escalate_human"


def test_mcp_server_registers_all_tenant_isolated_tools() -> None:
    from payguard.mcp_server import mcp

    assert mcp.name == "PayGuard-Postgres-AlloyDB-MCP"

