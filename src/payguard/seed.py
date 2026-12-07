from __future__ import annotations

import json
import random
import time
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any

from sqlalchemy import Engine, text

from payguard.db import admin_session
from payguard.embeddings import embed_dispute_text

SCALE_PRESETS: dict[str, tuple[int, int]] = {
    "quick": (1_500, 300),
    "standard": (30_000, 3_600),
    "benchmark": (120_000, 12_000),
}

MERCHANT_FIXTURES = [
    {
        "id": uuid.UUID("11111111-1111-4111-8111-111111111111"),
        "slug": "acme-cloud-saas",
        "name": "Acme Cloud SaaS Inc.",
        "mcc_code": "5734",
        "risk_tier": "standard",
        "descriptors": ["ACME*CLOUD PRO", "ACME*CLOUD TEAM", "ACME*SAAS ANNUAL", "ACME*API USAGE"],
    },
    {
        "id": uuid.UUID("22222222-2222-4222-8222-222222222222"),
        "slug": "velox-travel-air",
        "name": "Velox Travel & Air Ltd.",
        "mcc_code": "4722",
        "risk_tier": "elevated",
        "descriptors": ["VELOX*FLIGHT TKT", "VELOX*HOTEL BKG", "VELOX*FLEX UPGRD", "VELOX*BAGGAGE"],
    },
    {
        "id": uuid.UUID("33333333-3333-4333-8333-333333333333"),
        "slug": "nomad-digital-mart",
        "name": "Nomad Digital Marketplace",
        "mcc_code": "5815",
        "risk_tier": "standard",
        "descriptors": ["NOMAD*DIGI PASS", "NOMAD*CREATOR PRO", "NOMAD*STOREFRNT", "NOMAD*GIFT CRD"],
    },
]

DISPUTE_TEMPLATES = [
    (
        "fraud_unauthorized",
        "Cardholder claims unauthorized transaction on stolen card; denies recognizing merchant charge.",
        {"three_ds": True, "avs": "Y", "signed": True, "ip_match": True, "resolved_as": "representment"},
    ),
    (
        "fraud_friendly_digital",
        "Customer disputes digital download as unrecognized despite verified 3DS authentication and prior IP usage_logs.",
        {"three_ds": True, "avs": "Y", "signed": False, "ip_match": True, "resolved_as": "representment"},
    ),
    (
        "duplicate_processing",
        "Cardholder reports being charged twice for the exact same subscription invoice within two minutes; duplicate debit.",
        {"three_ds": False, "avs": "Y", "signed": False, "ip_match": True, "resolved_as": "accept_liability"},
    ),
    (
        "subscription_canceled",
        "Recurring auto-renewal charged after customer submitted cancelation ticket before trial ended.",
        {"three_ds": False, "avs": "N", "signed": False, "ip_match": False, "resolved_as": "accept_liability"},
    ),
    (
        "product_not_received",
        "Buyer claims shipping tracking stalled and physical package was never arrived or undelivered at address.",
        {"three_ds": True, "avs": "Y", "signed": True, "ip_match": True, "resolved_as": "representment"},
    ),
    (
        "not_as_described",
        "Item arrived damaged or defective according to buyer; return RMA requested and refund_pending.",
        {"three_ds": False, "avs": "N", "signed": False, "ip_match": False, "resolved_as": "accept_liability"},
    ),
]

CARD_NETWORKS = ("VISA", "MASTERCARD", "AMEX")


def seed_database(engine: Engine, scale: str = "quick", seed_val: int = 202612) -> dict[str, Any]:
    """
    Deterministically populate multi-tenant merchants, transactions, and historical + queued disputes.
    Identical seed_val produces byte-for-byte equivalent logical datasets across Postgres 18 & AlloyDB Express.
    """
    if scale not in SCALE_PRESETS:
        raise ValueError(f"Unknown scale '{scale}'. Choose from {list(SCALE_PRESETS)}")

    total_txns, total_disputes = SCALE_PRESETS[scale]
    rng = random.Random(seed_val)
    base_now = datetime(2026, 12, 7, 12, 0, 0, tzinfo=timezone.utc)
    t0 = time.perf_counter()

    with admin_session(engine) as session:
        session.execute(text("TRUNCATE TABLE agent_checkpoints, disputes, transactions, merchants CASCADE"))

        for m in MERCHANT_FIXTURES:
            session.execute(
                text(
                    """
                    INSERT INTO merchants (id, slug, name, mcc_code, risk_tier)
                    VALUES (CAST(:id AS uuid), :slug, :name, :mcc_code, :risk_tier)
                    """
                ),
                {
                    "id": str(m["id"]),
                    "slug": m["slug"],
                    "name": m["name"],
                    "mcc_code": m["mcc_code"],
                    "risk_tier": m["risk_tier"],
                },
            )

        # Pre-compute template embeddings plus slight phrasing variants for fast bulk generation
        variant_phrases = [
            "verified 3ds token present.",
            "issuer submitted chargeback notice.",
            "webhook log captured checkout session.",
            "customer contacted bank directly.",
            "automated risk score flagged velocity.",
        ]
        embedding_cache: dict[tuple[str, int], list[float]] = {}
        for reason_code, base_narrative, _ in DISPUTE_TEMPLATES:
            for v_idx, suffix in enumerate(variant_phrases):
                embedding_cache[(reason_code, v_idx)] = embed_dispute_text(
                    f"{base_narrative} {suffix}", reason_code=reason_code
                )

        txn_rows: list[dict[str, Any]] = []
        chosen_for_dispute: list[dict[str, Any]] = []
        dispute_stride = max(1, total_txns // total_disputes)

        for idx in range(total_txns):
            merchant = MERCHANT_FIXTURES[idx % len(MERCHANT_FIXTURES)]
            txn_id = uuid.UUID(int=rng.getrandbits(128), version=4)
            tmpl_idx = idx % len(DISPUTE_TEMPLATES)
            reason_code, base_narrative, profile = DISPUTE_TEMPLATES[tmpl_idx]

            three_ds = profile["three_ds"] if (idx % dispute_stride == 0) else (rng.random() < 0.68)
            avs = profile["avs"] if (idx % dispute_stride == 0) else ("Y" if rng.random() < 0.75 else "N")
            amount_cents = rng.choice([1900, 4900, 9900, 14900, 29900, 74900, 185000])
            occurred_at = base_now - timedelta(
                days=rng.randint(0, 29),
                hours=rng.randint(0, 23),
                minutes=rng.randint(0, 59),
            )
            descriptor = f"{rng.choice(merchant['descriptors'])} #{1000 + (idx % 9000)}"
            gw_meta = {
                "card_present": False,
                "three_ds_authenticated": three_ds,
                "three_ds_version": "2.2.0" if three_ds else None,
                "avs_result": avs,
                "gateway": "stripe" if idx % 2 == 0 else "adyen",
                "ip_country": rng.choice(["US", "GB", "DE", "NG", "BR", "CA"]),
            }

            row = {
                "id": str(txn_id),
                "tenant_id": str(merchant["id"]),
                "external_ref": f"txn_{idx:07d}_{txn_id.hex[:6]}",
                "amount_cents": amount_cents,
                "currency": "USD",
                "card_network": CARD_NETWORKS[idx % len(CARD_NETWORKS)],
                "billing_descriptor": descriptor,
                "customer_email_hash": f"sha256_{rng.getrandbits(64):016x}",
                "status": "captured",
                "gateway_metadata": json.dumps(gw_meta),
                "occurred_at": occurred_at,
            }
            txn_rows.append(row)

            if len(chosen_for_dispute) < total_disputes and (idx % dispute_stride == 0):
                chosen_for_dispute.append(
                    {
                        "txn": row,
                        "reason_code": reason_code,
                        "base_narrative": base_narrative,
                        "profile": profile,
                        "variant_idx": idx % len(variant_phrases),
                        "variant_suffix": variant_phrases[idx % len(variant_phrases)],
                    }
                )

            if len(txn_rows) >= 2_500:
                _flush_transactions(session, txn_rows)
                txn_rows.clear()

        if txn_rows:
            _flush_transactions(session, txn_rows)
            txn_rows.clear()

        dispute_rows: list[dict[str, Any]] = []
        queued_count = 0
        historical_count = 0
        for d_idx, item in enumerate(chosen_for_dispute):
            txn = item["txn"]
            profile = item["profile"]
            is_queued = d_idx < max(30, total_disputes // 6)
            if is_queued:
                status = "queued"
                res_action = None
                res_conf = None
                res_summary = None
                queued_count += 1
            else:
                status = profile["resolved_as"]
                res_action = profile["resolved_as"]
                res_conf = 0.91
                res_summary = f"Historical benchmark case resolved via {res_action}."
                historical_count += 1

            dispute_id = uuid.UUID(int=rng.getrandbits(128), version=4)
            narrative = f"{item['base_narrative']} {item['variant_suffix']} Ref={txn['external_ref']}."
            ev_bundle = {
                "delivery_proof_signed": profile["signed"],
                "ip_matches_prior_orders": profile["ip_match"],
                "prior_successful_orders": rng.randint(2, 14) if profile["ip_match"] else 0,
            }
            emb = embedding_cache[(item["reason_code"], item["variant_idx"])]

            dispute_rows.append(
                {
                    "id": str(dispute_id),
                    "tenant_id": txn["tenant_id"],
                    "transaction_id": txn["id"],
                    "reason_code": item["reason_code"],
                    "status": status,
                    "priority": rng.randint(1, 5),
                    "amount_cents": txn["amount_cents"],
                    "claim_narrative": narrative,
                    "evidence_bundle": json.dumps(ev_bundle),
                    "embedding": json.dumps(emb),
                    "resolution_action": res_action,
                    "resolution_confidence": res_conf,
                    "resolution_summary": res_summary,
                }
            )
            if len(dispute_rows) >= 1_000:
                _flush_disputes(session, dispute_rows)
                dispute_rows.clear()

        if dispute_rows:
            _flush_disputes(session, dispute_rows)
            dispute_rows.clear()

        session.execute(text("ANALYZE merchants, transactions, disputes, agent_checkpoints"))

    elapsed_s = round(time.perf_counter() - t0, 2)
    return {
        "scale": scale,
        "merchants": len(MERCHANT_FIXTURES),
        "transactions": total_txns,
        "disputes_total": len(chosen_for_dispute),
        "disputes_queued": queued_count,
        "disputes_historical": historical_count,
        "elapsed_seconds": elapsed_s,
    }


def _flush_transactions(session, rows: list[dict[str, Any]]) -> None:
    payload = json.dumps(
        [
            {
                **r,
                "occurred_at": r["occurred_at"].isoformat(),
                "gateway_metadata": json.loads(r["gateway_metadata"]),
            }
            for r in rows
        ]
    )
    session.execute(
        text(
            """
            INSERT INTO transactions (
                id, tenant_id, external_ref, amount_cents, currency,
                card_network, billing_descriptor, customer_email_hash,
                status, gateway_metadata, occurred_at
            )
            SELECT
                x.id, x.tenant_id, x.external_ref, x.amount_cents, x.currency,
                x.card_network, x.billing_descriptor, x.customer_email_hash,
                x.status, x.gateway_metadata, x.occurred_at
            FROM jsonb_to_recordset(CAST(:payload AS jsonb)) AS x(
                id uuid,
                tenant_id uuid,
                external_ref text,
                amount_cents bigint,
                currency text,
                card_network text,
                billing_descriptor text,
                customer_email_hash text,
                status text,
                gateway_metadata jsonb,
                occurred_at timestamptz
            )
            """
        ),
        {"payload": payload},
    )


def _flush_disputes(session, rows: list[dict[str, Any]]) -> None:
    payload = json.dumps(
        [
            {
                **r,
                "evidence_bundle": json.loads(r["evidence_bundle"]),
            }
            for r in rows
        ]
    )
    session.execute(
        text(
            """
            INSERT INTO disputes (
                id, tenant_id, transaction_id, reason_code, status, priority,
                amount_cents, claim_narrative, evidence_bundle, embedding,
                resolution_action, resolution_confidence, resolution_summary
            )
            SELECT
                x.id, x.tenant_id, x.transaction_id, x.reason_code, x.status, x.priority,
                x.amount_cents, x.claim_narrative, x.evidence_bundle, CAST(x.embedding AS vector),
                x.resolution_action, x.resolution_confidence, x.resolution_summary
            FROM jsonb_to_recordset(CAST(:payload AS jsonb)) AS x(
                id uuid,
                tenant_id uuid,
                transaction_id uuid,
                reason_code text,
                status text,
                priority integer,
                amount_cents bigint,
                claim_narrative text,
                evidence_bundle jsonb,
                embedding text,
                resolution_action text,
                resolution_confidence double precision,
                resolution_summary text
            )
            """
        ),
        {"payload": payload},
    )
