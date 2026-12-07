from __future__ import annotations

from typing import Any

try:
    from mcp.server.mcpserver import MCPServer
except ImportError:  # Fallback for mcp 1.x environments
    from mcp.server.fastmcp import FastMCP as MCPServer  # type: ignore[no-redef]

from payguard.config import Settings
from payguard.db import build_engine, tenant_session
from payguard.tools import (
    find_similar_disputes,
    get_merchant_chargeback_velocity,
    search_transactions_fuzzy,
)

mcp = MCPServer("PayGuard-Postgres-AlloyDB-MCP")
_engine = None


def _get_engine():
    global _engine
    if _engine is None:
        _engine = build_engine(Settings.from_env())
    return _engine


@mcp.tool()
def mcp_similar_disputes(
    tenant_id: str,
    dispute_id: str,
    top_k: int = 5,
    three_ds_only: bool = False,
) -> list[dict[str, Any]]:
    """Find semantically similar historical chargebacks for a tenant under PostgreSQL RLS."""
    gw_filter = {"three_ds_authenticated": True} if three_ds_only else None
    with tenant_session(_get_engine(), tenant_id) as session:
        return find_similar_disputes(session, dispute_id=dispute_id, top_k=top_k, gateway_filter=gw_filter)


@mcp.tool()
def mcp_fuzzy_descriptor_lookup(
    tenant_id: str,
    descriptor_query: str,
    fulltext_dispute_query: str | None = None,
) -> list[dict[str, Any]]:
    """Search merchant transactions using pg_trgm trigram similarity + TSVECTOR full-text search."""
    with tenant_session(_get_engine(), tenant_id) as session:
        return search_transactions_fuzzy(
            session,
            descriptor_query=descriptor_query,
            fulltext_dispute_query=fulltext_dispute_query,
        )


@mcp.tool()
def mcp_chargeback_velocity(tenant_id: str, lookback_days: int = 30) -> list[dict[str, Any]]:
    """Compute rolling 7-day chargeback velocity and p95 ticket size per card network."""
    with tenant_session(_get_engine(), tenant_id) as session:
        return get_merchant_chargeback_velocity(session, lookback_days=lookback_days)


def main() -> None:
    mcp.run()


if __name__ == "__main__":
    main()
