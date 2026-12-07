"""Initial PayGuard multi-tenant schema, extensions, GIN/HNSW indexes, and RLS policies.

Revision ID: 0001_initial_payguard
Revises:
Create Date: 2026-12-07
"""
from __future__ import annotations

from alembic import op
import sqlalchemy as sa
from pgvector.sqlalchemy import Vector
from sqlalchemy.dialects import postgresql

from payguard.config import EMBEDDING_DIM

revision = "0001_initial_payguard"
down_revision = None
branch_labels = None
depends_on = None


def upgrade() -> None:
    # 1. Standard open-source PostgreSQL extensions supported natively on PG 18 & AlloyDB Express
    op.execute("CREATE EXTENSION IF NOT EXISTS vector")
    op.execute("CREATE EXTENSION IF NOT EXISTS pg_trgm")
    op.execute("CREATE EXTENSION IF NOT EXISTS btree_gin")

    # 2. Core tables
    op.create_table(
        "merchants",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column("slug", sa.String(64), nullable=False, unique=True),
        sa.Column("name", sa.String(128), nullable=False),
        sa.Column("mcc_code", sa.String(8), nullable=False),
        sa.Column("risk_tier", sa.String(16), nullable=False, server_default="standard"),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
    )

    op.create_table(
        "transactions",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column(
            "tenant_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("merchants.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("external_ref", sa.String(64), nullable=False),
        sa.Column("amount_cents", sa.BigInteger(), nullable=False),
        sa.Column("currency", sa.String(3), nullable=False, server_default="USD"),
        sa.Column("card_network", sa.String(16), nullable=False),
        sa.Column("billing_descriptor", sa.String(128), nullable=False),
        sa.Column("customer_email_hash", sa.String(64), nullable=False),
        sa.Column("status", sa.String(24), nullable=False, server_default="captured"),
        sa.Column("gateway_metadata", postgresql.JSONB(), nullable=False, server_default=sa.text("'{}'::jsonb")),
        sa.Column("occurred_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint("amount_cents > 0", name="ck_transactions_positive_amount"),
    )
    op.create_index("ix_transactions_tenant_occurred", "transactions", ["tenant_id", "occurred_at"])
    op.execute(
        "CREATE INDEX ix_transactions_gateway_meta_gin ON transactions USING gin (gateway_metadata jsonb_path_ops)"
    )
    op.execute(
        "CREATE INDEX ix_transactions_descriptor_trgm ON transactions USING gin (billing_descriptor gin_trgm_ops)"
    )

    op.create_table(
        "disputes",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column(
            "tenant_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("merchants.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column(
            "transaction_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("transactions.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("reason_code", sa.String(32), nullable=False),
        sa.Column("status", sa.String(24), nullable=False, server_default="queued"),
        sa.Column("priority", sa.Integer(), nullable=False, server_default="1"),
        sa.Column("amount_cents", sa.BigInteger(), nullable=False),
        sa.Column("claim_narrative", sa.Text(), nullable=False),
        sa.Column("evidence_bundle", postgresql.JSONB(), nullable=False, server_default=sa.text("'{}'::jsonb")),
        sa.Column("embedding", Vector(EMBEDDING_DIM), nullable=False),
        sa.Column(
            "search_tsv",
            postgresql.TSVECTOR(),
            sa.Computed(
                "to_tsvector('english', coalesce(reason_code, '') || ' ' || coalesce(claim_narrative, ''))",
                persisted=True,
            ),
        ),
        sa.Column("locked_by", sa.String(64), nullable=True),
        sa.Column("locked_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("resolution_action", sa.String(32), nullable=True),
        sa.Column("resolution_confidence", sa.Float(), nullable=True),
        sa.Column("resolution_summary", sa.Text(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.CheckConstraint(
            "status IN ('queued', 'investigating', 'representment', 'accept_liability', 'escalate_human')",
            name="ck_disputes_valid_status",
        ),
    )
    op.execute(
        "CREATE INDEX ix_disputes_queue_partial ON disputes (priority DESC, created_at ASC) WHERE status = 'queued'"
    )
    op.execute("CREATE INDEX ix_disputes_search_tsv_gin ON disputes USING gin (search_tsv)")
    op.execute(
        "CREATE INDEX ix_disputes_embedding_hnsw ON disputes "
        "USING hnsw (embedding vector_cosine_ops) WITH (m = 16, ef_construction = 64)"
    )

    op.create_table(
        "agent_checkpoints",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column(
            "tenant_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("merchants.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column(
            "dispute_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("disputes.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("thread_id", sa.String(64), nullable=False),
        sa.Column("step_index", sa.Integer(), nullable=False),
        sa.Column("step_name", sa.String(64), nullable=False),
        sa.Column("state_payload", postgresql.JSONB(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
    )
    op.create_index(
        "ix_agent_checkpoints_thread_step",
        "agent_checkpoints",
        ["thread_id", "step_index"],
        unique=True,
    )

    # 3. Create NOBYPASSRLS application role so Row-Level Security behaves identically
    # whether connected as stock Docker superuser `postgres` or AlloyDB `postgres`.
    op.execute(
        """
        DO $$
        BEGIN
            IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'payguard_app') THEN
                CREATE ROLE payguard_app NOLOGIN NOSUPERUSER NOBYPASSRLS;
            END IF;
            EXECUTE format('GRANT payguard_app TO %I', current_user);
        END
        $$;
        """
    )
    op.execute("GRANT USAGE ON SCHEMA public TO payguard_app")
    op.execute("GRANT SELECT ON merchants TO payguard_app")
    op.execute(
        "GRANT SELECT, INSERT, UPDATE, DELETE ON transactions, disputes, agent_checkpoints TO payguard_app"
    )

    # 4. Enforce multi-tenant Row-Level Security across all tenant-owned tables
    for tbl in ("transactions", "disputes", "agent_checkpoints"):
        op.execute(f"ALTER TABLE {tbl} ENABLE ROW LEVEL SECURITY")
        op.execute(f"ALTER TABLE {tbl} FORCE ROW LEVEL SECURITY")
        op.execute(
            f"""
            CREATE POLICY {tbl}_tenant_isolation ON {tbl}
            FOR ALL
            USING (
                COALESCE(current_setting('app.bypass_rls', true), '') = 'on'
                OR tenant_id = NULLIF(current_setting('app.tenant_id', true), '')::uuid
            )
            WITH CHECK (
                COALESCE(current_setting('app.bypass_rls', true), '') = 'on'
                OR tenant_id = NULLIF(current_setting('app.tenant_id', true), '')::uuid
            )
            """
        )


def downgrade() -> None:
    for tbl in ("agent_checkpoints", "disputes", "transactions"):
        op.execute(f"DROP POLICY IF EXISTS {tbl}_tenant_isolation ON {tbl}")
    op.drop_table("agent_checkpoints")
    op.drop_table("disputes")
    op.drop_table("transactions")
    op.drop_table("merchants")
