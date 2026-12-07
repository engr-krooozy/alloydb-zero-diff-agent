from __future__ import annotations

import time
import uuid
from contextlib import contextmanager
from typing import Iterator

from pgvector.psycopg import register_vector
from sqlalchemy import Engine, create_engine, event, text
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session

from payguard.config import Settings


def build_engine(settings: Settings | None = None, echo: bool = False) -> Engine:
    """
    Create a standard SQLAlchemy + psycopg v3 engine with zero cloud-proprietary SDKs.
    Includes cold-wake retry logic so AlloyDB Express scale-to-zero resume works seamlessly.
    """
    cfg = settings or Settings.from_env()
    engine = create_engine(
        cfg.database_url,
        echo=echo,
        pool_pre_ping=True,
        pool_size=5,
        max_overflow=10,
        connect_args={
            "connect_timeout": 15,
            "keepalives": 1,
            "keepalives_idle": 15,
            "keepalives_interval": 5,
            "keepalives_count": 3,
            "prepare_threshold": None,
        },
    )

    @event.listens_for(engine, "connect")
    def _on_connect(dbapi_connection, _connection_record) -> None:
        # Before the initial Alembic migration runs `CREATE EXTENSION vector`,
        # the vector OID does not exist yet. Guard smoothly so migrations succeed.
        try:
            with dbapi_connection.cursor() as cur:
                cur.execute("SELECT 1 FROM pg_type WHERE typname = 'vector' LIMIT 1")
                has_vector = cur.fetchone() is not None
            if has_vector:
                register_vector(dbapi_connection)
            dbapi_connection.commit()
        except Exception:
            try:
                dbapi_connection.rollback()
            except Exception:
                pass

    return engine


def wait_for_database_wake(engine: Engine, retries: int = 5, backoff_seconds: float = 1.5) -> dict:
    """
    Verify database connectivity with exponential backoff.
    Handles AlloyDB Express scale-to-zero wake-up (after 15m idle) using standard Postgres wire protocol.
    """
    last_err: Exception | None = None
    t0 = time.perf_counter()
    for attempt in range(1, retries + 1):
        try:
            with engine.connect() as conn:
                row = conn.execute(
                    text(
                        "SELECT version(), current_database(), current_user, "
                        "EXISTS(SELECT 1 FROM pg_available_extensions WHERE name = 'alloydb_scann') AS is_alloydb"
                    )
                ).mappings().one()
                elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 2)
                return {
                    "version": row["version"],
                    "database": row["current_database"],
                    "user": row["current_user"],
                    "is_alloydb": bool(row["is_alloydb"]),
                    "wake_attempts": attempt,
                    "wake_latency_ms": elapsed_ms,
                }
        except OperationalError as exc:
            last_err = exc
            if attempt == retries:
                break
            time.sleep(backoff_seconds * (2 ** (attempt - 1)))
    assert last_err is not None
    raise last_err


@contextmanager
def tenant_session(engine: Engine, tenant_id: uuid.UUID | str) -> Iterator[Session]:
    """
    Open a strictly tenant-isolated database transaction enforced by PostgreSQL Row-Level Security.
    Switches to NOBYPASSRLS role `payguard_app` so RLS behaves identically on Docker superuser & AlloyDB.
    """
    tid = str(uuid.UUID(str(tenant_id)))
    with Session(engine) as session:
        with session.begin():
            session.execute(text("SET LOCAL ROLE payguard_app"))
            session.execute(
                text("SELECT set_config('app.tenant_id', :tid, true), set_config('app.bypass_rls', 'off', true)"),
                {"tid": tid},
            )
            yield session


@contextmanager
def admin_session(engine: Engine) -> Iterator[Session]:
    """Administrative transaction for schema verification, seeding, and global A/B benchmarks."""
    with Session(engine) as session:
        with session.begin():
            session.execute(text("SELECT set_config('app.bypass_rls', 'on', true)"))
            yield session
