from __future__ import annotations

import json
import uuid
from typing import Any

from sqlalchemy import text
from sqlalchemy.orm import Session


def claim_next_dispute(session: Session, worker_id: str) -> dict[str, Any] | None:
    """
    Atomically claim the highest-priority queued dispute using FOR UPDATE SKIP LOCKED.
    Prevents race conditions and deadlocks when multiple AI agent workers poll concurrently.
    """
    row = session.execute(
        text(
            """
            WITH next_item AS (
                SELECT d.id
                FROM disputes d
                WHERE d.status = 'queued'
                ORDER BY d.priority DESC, d.created_at ASC
                FOR UPDATE SKIP LOCKED
                LIMIT 1
            )
            UPDATE disputes target
            SET status = 'investigating',
                locked_by = :worker_id,
                locked_at = NOW(),
                updated_at = NOW()
            FROM next_item, transactions t
            WHERE target.id = next_item.id
              AND t.id = target.transaction_id
            RETURNING
                target.id AS dispute_id,
                target.tenant_id,
                target.transaction_id,
                target.reason_code,
                target.priority,
                target.amount_cents,
                target.claim_narrative,
                target.evidence_bundle,
                t.external_ref,
                t.card_network,
                t.billing_descriptor,
                t.gateway_metadata,
                t.occurred_at
            """
        ),
        {"worker_id": worker_id},
    ).mappings().first()

    if row is None:
        return None
    result = dict(row)
    result["dispute_id"] = str(result["dispute_id"])
    result["tenant_id"] = str(result["tenant_id"])
    result["transaction_id"] = str(result["transaction_id"])
    result["occurred_at"] = result["occurred_at"].isoformat()
    return result


def find_similar_disputes(
    session: Session,
    dispute_id: str | uuid.UUID,
    top_k: int = 5,
    gateway_filter: dict[str, Any] | None = None,
) -> list[dict[str, Any]]:
    """
    Hybrid pgvector cosine distance (<=>) + optional JSONB containment (@>) search.
    Automatically leverages HNSW on stock PostgreSQL 18 or alloydb_scann on AlloyDB Express
    with zero SQL or Python application edits!
    """
    did = str(uuid.UUID(str(dispute_id)))
    filter_json = json.dumps(gateway_filter) if gateway_filter else None

    sql = """
        WITH anchor AS (
            SELECT id, embedding
            FROM disputes
            WHERE id = CAST(:did AS uuid)
        )
        SELECT
            d.id AS dispute_id,
            d.reason_code,
            d.status,
            d.resolution_action,
            d.amount_cents,
            d.claim_narrative,
            t.card_network,
            t.gateway_metadata,
            ROUND((1.0 - (d.embedding <=> anchor.embedding))::numeric, 4) AS cosine_similarity
        FROM disputes d
        JOIN anchor ON d.id <> anchor.id
        JOIN transactions t ON t.id = d.transaction_id
        WHERE d.status IN ('representment', 'accept_liability', 'escalate_human')
          AND (
              CAST(:filter_json AS text) IS NULL
              OR t.gateway_metadata @> CAST(:filter_json AS jsonb)
          )
        ORDER BY d.embedding <=> anchor.embedding
        LIMIT :top_k
    """
    rows = session.execute(
        text(sql),
        {"did": did, "filter_json": filter_json, "top_k": top_k},
    ).mappings().all()

    return [
        {
            "dispute_id": str(r["dispute_id"]),
            "reason_code": r["reason_code"],
            "status": r["status"],
            "resolution_action": r["resolution_action"],
            "amount_cents": int(r["amount_cents"]),
            "claim_narrative": r["claim_narrative"],
            "card_network": r["card_network"],
            "gateway_metadata": r["gateway_metadata"],
            "cosine_similarity": float(r["cosine_similarity"]),
        }
        for r in rows
    ]


def search_transactions_fuzzy(
    session: Session,
    descriptor_query: str,
    fulltext_dispute_query: str | None = None,
    min_similarity: float = 0.25,
    limit: int = 10,
) -> list[dict[str, Any]]:
    """
    Fuzzy trigram descriptor lookup (pg_trgm) combined with optional full-text dispute TSVECTOR search.
    """
    rows = session.execute(
        text(
            """
            SELECT
                t.id AS transaction_id,
                t.external_ref,
                t.billing_descriptor,
                t.amount_cents,
                t.card_network,
                t.gateway_metadata,
                ROUND(similarity(t.billing_descriptor, :q)::numeric, 4) AS descriptor_similarity,
                d.id AS linked_dispute_id,
                d.reason_code
            FROM transactions t
            LEFT JOIN disputes d ON d.transaction_id = t.id
            WHERE similarity(t.billing_descriptor, CAST(:q AS text)) >= :min_sim
              AND (
                  CAST(:ft_q AS text) IS NULL
                  OR d.search_tsv @@ websearch_to_tsquery('english', CAST(:ft_q AS text))
              )
            ORDER BY descriptor_similarity DESC, t.occurred_at DESC
            LIMIT :lim
            """
        ),
        {
            "q": descriptor_query,
            "ft_q": fulltext_dispute_query,
            "min_sim": min_similarity,
            "lim": limit,
        },
    ).mappings().all()

    return [
        {
            "transaction_id": str(r["transaction_id"]),
            "external_ref": r["external_ref"],
            "billing_descriptor": r["billing_descriptor"],
            "amount_cents": int(r["amount_cents"]),
            "card_network": r["card_network"],
            "gateway_metadata": r["gateway_metadata"],
            "descriptor_similarity": float(r["descriptor_similarity"]),
            "linked_dispute_id": str(r["linked_dispute_id"]) if r["linked_dispute_id"] else None,
            "reason_code": r["reason_code"],
        }
        for r in rows
    ]


def get_merchant_chargeback_velocity(session: Session, lookback_days: int = 30) -> list[dict[str, Any]]:
    """
    HTAP analytical rollup combining CTEs, rolling window aggregations, FILTER clauses,
    and PERCENTILE_CONT(0.95). Accelerated transparently by AlloyDB's Columnar Engine in Act 2.
    """
    rows = session.execute(
        text(
            """
            WITH daily_network AS (
                SELECT
                    date_trunc('day', t.occurred_at) AS bucket_day,
                    t.card_network,
                    COUNT(*) AS total_txns,
                    SUM(t.amount_cents) AS gross_volume_cents,
                    COUNT(d.id) AS dispute_count,
                    COALESCE(SUM(d.amount_cents), 0) AS disputed_volume_cents,
                    COUNT(*) FILTER (
                        WHERE (t.gateway_metadata ->> 'three_ds_authenticated')::boolean IS TRUE
                    ) AS three_ds_txns,
                    PERCENTILE_CONT(0.95) WITHIN GROUP (ORDER BY t.amount_cents) AS p95_ticket_cents
                FROM transactions t
                LEFT JOIN disputes d ON d.transaction_id = t.id
                WHERE t.occurred_at >= NOW() - (:days * INTERVAL '1 day')
                GROUP BY 1, 2
            )
            SELECT
                bucket_day,
                card_network,
                total_txns,
                gross_volume_cents,
                dispute_count,
                disputed_volume_cents,
                three_ds_txns,
                ROUND(p95_ticket_cents::numeric, 2) AS p95_ticket_cents,
                SUM(dispute_count) OVER (
                    PARTITION BY card_network
                    ORDER BY bucket_day
                    ROWS BETWEEN 6 PRECEDING AND CURRENT ROW
                ) AS trailing_7d_disputes,
                ROUND(
                    (100.0 * dispute_count / NULLIF(total_txns, 0))::numeric,
                    3
                ) AS daily_dispute_rate_pct
            FROM daily_network
            ORDER BY bucket_day DESC, card_network ASC
            LIMIT 14
            """
        ),
        {"days": lookback_days},
    ).mappings().all()

    return [
        {
            "bucket_day": r["bucket_day"].date().isoformat(),
            "card_network": r["card_network"],
            "total_txns": int(r["total_txns"]),
            "gross_volume_cents": int(r["gross_volume_cents"]),
            "dispute_count": int(r["dispute_count"]),
            "disputed_volume_cents": int(r["disputed_volume_cents"]),
            "three_ds_txns": int(r["three_ds_txns"]),
            "p95_ticket_cents": float(r["p95_ticket_cents"]),
            "trailing_7d_disputes": int(r["trailing_7d_disputes"]),
            "daily_dispute_rate_pct": float(r["daily_dispute_rate_pct"]),
        }
        for r in rows
    ]


def save_agent_checkpoint(
    session: Session,
    tenant_id: str | uuid.UUID,
    dispute_id: str | uuid.UUID,
    thread_id: str,
    step_index: int,
    step_name: str,
    state_payload: dict[str, Any],
) -> str:
    """Persist a deterministic multi-turn agent checkpoint row in PostgreSQL."""
    checkpoint_id = uuid.uuid4()
    session.execute(
        text(
            """
            INSERT INTO agent_checkpoints (
                id, tenant_id, dispute_id, thread_id, step_index, step_name, state_payload
            )
            VALUES (
                CAST(:id AS uuid),
                CAST(:tenant_id AS uuid),
                CAST(:dispute_id AS uuid),
                :thread_id,
                :step_index,
                :step_name,
                CAST(:payload AS jsonb)
            )
            """
        ),
        {
            "id": str(checkpoint_id),
            "tenant_id": str(uuid.UUID(str(tenant_id))),
            "dispute_id": str(uuid.UUID(str(dispute_id))),
            "thread_id": thread_id,
            "step_index": step_index,
            "step_name": step_name,
            "payload": json.dumps(state_payload),
        },
    )
    return str(checkpoint_id)


def finalize_dispute_decision(
    session: Session,
    dispute_id: str | uuid.UUID,
    action: str,
    confidence: float,
    summary: str,
) -> dict[str, Any]:
    """Commit the AI agent's final dispute triage resolution."""
    if action not in ("representment", "accept_liability", "escalate_human"):
        raise ValueError(f"Unsupported action: {action}")
    row = session.execute(
        text(
            """
            UPDATE disputes
            SET status = :action,
                resolution_action = :action,
                resolution_confidence = :confidence,
                resolution_summary = :summary,
                updated_at = NOW()
            WHERE id = CAST(:did AS uuid)
            RETURNING id, status, resolution_action, resolution_confidence, updated_at
            """
        ),
        {
            "did": str(uuid.UUID(str(dispute_id))),
            "action": action,
            "confidence": confidence,
            "summary": summary,
        },
    ).mappings().one()
    return {
        "dispute_id": str(row["id"]),
        "status": row["status"],
        "resolution_action": row["resolution_action"],
        "resolution_confidence": float(row["resolution_confidence"]),
        "updated_at": row["updated_at"].isoformat(),
    }
