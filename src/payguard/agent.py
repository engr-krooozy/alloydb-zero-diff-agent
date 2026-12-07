from __future__ import annotations

import json
import uuid
from dataclasses import dataclass
from typing import Any

from sqlalchemy import Engine

from payguard.config import Settings
from payguard.db import tenant_session
from payguard.tools import (
    claim_next_dispute,
    finalize_dispute_decision,
    find_similar_disputes,
    get_merchant_chargeback_velocity,
    save_agent_checkpoint,
    search_transactions_fuzzy,
)


@dataclass
class TriageDecision:
    thread_id: str
    dispute_id: str
    reason_code: str
    amount_cents: int
    action: str
    confidence: float
    summary: str
    engine_mode: str
    similar_cases_found: int
    checkpoints_written: int


def _deterministic_policy_reasoner(
    claimed: dict[str, Any],
    similar_cases: list[dict[str, Any]],
    velocity_rows: list[dict[str, Any]],
) -> tuple[str, float, str]:
    """
    Auditable rule + vector-consensus policy used when GEMINI_API_KEY is not configured,
    guaranteeing 100% reproducible CI and conformance benchmarks on both Postgres 18 & AlloyDB.
    """
    gw = claimed.get("gateway_metadata") or {}
    ev = claimed.get("evidence_bundle") or {}
    three_ds = bool(gw.get("three_ds_authenticated"))
    avs_match = gw.get("avs_result") == "Y"
    ip_match = bool(ev.get("ip_matches_prior_orders"))
    delivery_signed = bool(ev.get("delivery_proof_signed"))
    amount_cents = int(claimed["amount_cents"])

    rep_votes = sum(1 for c in similar_cases if c["resolution_action"] == "representment")
    liab_votes = sum(1 for c in similar_cases if c["resolution_action"] == "accept_liability")
    avg_sim = (
        round(sum(c["cosine_similarity"] for c in similar_cases) / len(similar_cases), 3)
        if similar_cases
        else 0.0
    )
    latest_rate = velocity_rows[0]["daily_dispute_rate_pct"] if velocity_rows else 0.0

    # High-value ambiguous disputes escalate to human risk analyst
    if amount_cents >= 150_000 and not (three_ds and delivery_signed):
        return (
            "escalate_human",
            0.84,
            (
                f"High-ticket dispute (${amount_cents / 100:,.2f}) without full 3DS+signed-delivery "
                f"compelling evidence (neighbor avg similarity={avg_sim}, daily CB rate={latest_rate}%)."
            ),
        )

    # Strong compelling evidence -> fight chargeback (representment)
    if (three_ds and (avs_match or ip_match)) or (delivery_signed and rep_votes >= liab_votes):
        conf = min(0.97, 0.80 + (0.04 if three_ds else 0.0) + (0.05 if delivery_signed else 0.0) + 0.02 * rep_votes)
        return (
            "representment",
            round(conf, 2),
            (
                f"Compelling evidence verified (3DS={three_ds}, AVS={gw.get('avs_result')}, "
                f"signed_delivery={delivery_signed}, prior_IP_match={ip_match}); "
                f"{rep_votes}/{len(similar_cases)} nearest pgvector cases won representment (avg sim={avg_sim})."
            ),
        )

    # Clear duplicate / canceled recurring without 3DS -> accept liability fast to save network fees
    return (
        "accept_liability",
        0.89,
        (
            f"Weak representment posture (3DS={three_ds}, signed_delivery={delivery_signed}) and "
            f"{liab_votes}/{len(similar_cases)} similar historical disputes accepted liability (avg sim={avg_sim})."
        ),
    )


def _gemini_reasoner(
    settings: Settings,
    claimed: dict[str, Any],
    similar_cases: list[dict[str, Any]],
    fuzzy_matches: list[dict[str, Any]],
    velocity_rows: list[dict[str, Any]],
) -> tuple[str, float, str]:
    """Invoke live Gemini structured JSON reasoning over PostgreSQL-retrieved context."""
    from google import genai
    from google.genai import types

    client = genai.Client(api_key=settings.gemini_api_key)
    prompt = {
        "task": (
            "You are PayGuard, an autonomous payment chargeback triage agent. "
            "Choose action in ['representment', 'accept_liability', 'escalate_human'] "
            "with confidence in [0.0, 1.0] and a concise 1-2 sentence audit summary citing evidence."
        ),
        "dispute": claimed,
        "nearest_historical_disputes": similar_cases,
        "related_descriptor_transactions": fuzzy_matches[:3],
        "recent_network_velocity": velocity_rows[:4],
    }
    response = client.models.generate_content(
        model=settings.gemini_model,
        contents=json.dumps(prompt, default=str),
        config=types.GenerateContentConfig(
            response_mime_type="application/json",
            temperature=0.1,
        ),
    )
    parsed = json.loads(response.text)
    action = parsed.get("action", "escalate_human")
    if action not in ("representment", "accept_liability", "escalate_human"):
        action = "escalate_human"
    confidence = float(parsed.get("confidence", 0.85))
    summary = str(parsed.get("summary", "Triaged via Gemini structured reasoning."))
    return action, round(confidence, 2), summary


class PayGuardAgent:
    """
    Stateful multi-step AI Triage Agent backed purely by standard PostgreSQL 18 SQL & ORM primitives.
    """

    def __init__(self, engine: Engine, settings: Settings | None = None, force_deterministic: bool = False):
        self.engine = engine
        self.settings = settings or Settings.from_env()
        self.force_deterministic = force_deterministic

    def triage_next(self, tenant_id: str | uuid.UUID, worker_id: str = "agent-worker-1") -> TriageDecision | None:
        thread_id = f"thread-{uuid.uuid4().hex[:12]}"
        use_gemini = bool(self.settings.gemini_api_key) and not self.force_deterministic
        engine_mode = f"gemini:{self.settings.gemini_model}" if use_gemini else "deterministic-policy"

        with tenant_session(self.engine, tenant_id) as session:
            # Step 1: Lock-free queue claim (FOR UPDATE SKIP LOCKED) under RLS
            claimed = claim_next_dispute(session, worker_id=worker_id)
            if claimed is None:
                return None

            dispute_id = claimed["dispute_id"]
            save_agent_checkpoint(
                session,
                tenant_id=tenant_id,
                dispute_id=dispute_id,
                thread_id=thread_id,
                step_index=1,
                step_name="claim_dispute_skip_locked",
                state_payload={"worker_id": worker_id, "dispute": claimed},
            )

            # Step 2: Hybrid pgvector (<=>) + JSONB (@>) similarity retrieval
            similar = find_similar_disputes(
                session,
                dispute_id=dispute_id,
                top_k=5,
                gateway_filter={"card_present": False},
            )
            save_agent_checkpoint(
                session,
                tenant_id=tenant_id,
                dispute_id=dispute_id,
                thread_id=thread_id,
                step_index=2,
                step_name="retrieve_pgvector_neighbors",
                state_payload={"similar_count": len(similar), "top_neighbors": similar[:3]},
            )

            # Step 3: Fuzzy trigram descriptor + analytical velocity context
            fuzzy_txns = search_transactions_fuzzy(
                session,
                descriptor_query=claimed["billing_descriptor"][:16],
                limit=5,
            )
            velocity = get_merchant_chargeback_velocity(session, lookback_days=30)
            save_agent_checkpoint(
                session,
                tenant_id=tenant_id,
                dispute_id=dispute_id,
                thread_id=thread_id,
                step_index=3,
                step_name="gather_trgm_and_window_velocity",
                state_payload={
                    "fuzzy_matches": len(fuzzy_txns),
                    "velocity_buckets": len(velocity),
                },
            )

            # Step 4: Reason & commit resolution + final checkpoint atomically
            if use_gemini:
                action, confidence, summary = _gemini_reasoner(
                    self.settings, claimed, similar, fuzzy_txns, velocity
                )
            else:
                action, confidence, summary = _deterministic_policy_reasoner(claimed, similar, velocity)

            final_row = finalize_dispute_decision(
                session,
                dispute_id=dispute_id,
                action=action,
                confidence=confidence,
                summary=summary,
            )
            save_agent_checkpoint(
                session,
                tenant_id=tenant_id,
                dispute_id=dispute_id,
                thread_id=thread_id,
                step_index=4,
                step_name="finalize_decision",
                state_payload={"decision": final_row, "engine_mode": engine_mode, "summary": summary},
            )

            return TriageDecision(
                thread_id=thread_id,
                dispute_id=dispute_id,
                reason_code=claimed["reason_code"],
                amount_cents=int(claimed["amount_cents"]),
                action=action,
                confidence=confidence,
                summary=summary,
                engine_mode=engine_mode,
                similar_cases_found=len(similar),
                checkpoints_written=4,
            )
