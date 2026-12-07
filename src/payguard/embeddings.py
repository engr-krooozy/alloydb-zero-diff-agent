from __future__ import annotations

import hashlib
import numpy as np

from payguard.config import EMBEDDING_DIM

# Domain archetypes allow deterministic, offline-reproducible 64-D embeddings that
# preserve genuine semantic clustering for cosine distance (<=>) & Recall@10 benchmarks.
ARCHETYPE_KEYWORDS: list[tuple[int, tuple[str, ...]]] = [
    (0, ("unauthorized", "stolen", "fraud", "unrecognized", "cardholder denies", "compromised", "ato")),
    (8, ("duplicate", "charged twice", "double billing", "second charge", "repeated debit")),
    (16, ("subscription", "canceled", "recurring", "auto-renewal", "trial ended", "cancelation")),
    (24, ("not received", "undelivered", "missing package", "tracking stalled", "never arrived", "shipping")),
    (32, ("defective", "damaged", "not as described", "broken", "counterfeit", "wrong item")),
    (40, ("3ds", "authenticated", "avs_match", "device_fingerprint", "verified", "compelling_evidence")),
    (48, ("friendly_fraud", "family_member", "digital_download", "ip_match", "logged_in", "usage_logs")),
    (56, ("refund_pending", "credit_not_processed", "return_accepted", "rma", "partial_refund")),
]


def embed_dispute_text(text_input: str, reason_code: str = "") -> list[float]:
    """
    Generate a normalized 64-D unit vector combining semantic dispute-archetype
    activations with deterministic token hashing (zero external API latency/cost required).
    """
    combined = f"{reason_code} {text_input}".lower()
    vec = np.zeros(EMBEDDING_DIM, dtype=np.float32)

    # 1. Semantic subspace activations (dims 0..63 in blocks of 8)
    for base_idx, phrases in ARCHETYPE_KEYWORDS:
        hits = sum(1 for p in phrases if p in combined)
        if hits > 0:
            for offset in range(8):
                vec[base_idx + offset] += float(hits) * (1.0 - 0.08 * offset)

    # 2. Fine-grained deterministic n-gram signature across all 64 dimensions
    tokens = [tok.strip(".,;:!?()[]{}\"'") for tok in combined.split() if len(tok) > 2]
    for tok in tokens:
        digest = hashlib.blake2b(tok.encode("utf-8"), digest_size=8).digest()
        idx = digest[0] % EMBEDDING_DIM
        sign = 1.0 if (digest[1] & 1) == 0 else -1.0
        magnitude = 0.18 + (digest[2] / 255.0) * 0.12
        vec[idx] += sign * magnitude

    norm = float(np.linalg.norm(vec))
    if norm < 1e-8:
        vec[0] = 1.0
        norm = 1.0
    vec = vec / norm
    return [round(float(x), 6) for x in vec]
