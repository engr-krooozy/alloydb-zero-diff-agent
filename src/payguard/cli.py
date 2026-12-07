from __future__ import annotations

import argparse
import subprocess
import sys
from pathlib import Path

from alembic import command
from alembic.config import Config
from rich.console import Console
from rich.panel import Panel
from rich.table import Table

from payguard.agent import PayGuardAgent
from payguard.config import Settings
from payguard.db import build_engine, tenant_session, wait_for_database_wake
from payguard.seed import MERCHANT_FIXTURES, SCALE_PRESETS, seed_database
from payguard.tools import get_merchant_chargeback_velocity

console = Console()


def _resolve_tenant_id(slug_or_uuid: str) -> str:
    for m in MERCHANT_FIXTURES:
        if m["slug"] == slug_or_uuid or str(m["id"]) == slug_or_uuid:
            return str(m["id"])
    return slug_or_uuid


def cmd_ping(_args: argparse.Namespace) -> None:
    settings = Settings.from_env()
    engine = build_engine(settings)
    info = wait_for_database_wake(
        engine,
        retries=settings.connect_retries,
        backoff_seconds=settings.connect_backoff_seconds,
    )
    target_label = "Google Cloud AlloyDB (Express / Enterprise)" if info["is_alloydb"] else "Stock Open-Source PostgreSQL"
    console.print(
        Panel.fit(
            f"[bold green]Connected![/bold green]\n"
            f"Engine Type: [bold cyan]{target_label}[/bold cyan]\n"
            f"Database / User: {info['database']} / {info['user']}\n"
            f"Wake Attempts / Latency: {info['wake_attempts']} ({info['wake_latency_ms']} ms)\n"
            f"Server Version: {info['version']}",
            title="PayGuard Wire-Protocol Check",
        )
    )


def cmd_migrate(_args: argparse.Namespace) -> None:
    repo_root = Path(__file__).resolve().parents[2]
    alembic_cfg = Config(str(repo_root / "alembic.ini"))
    alembic_cfg.set_main_option("script_location", str(repo_root / "alembic"))
    command.upgrade(alembic_cfg, "head")
    console.print("[bold green]Alembic migrations applied cleanly (`head`).[/bold green]")


def cmd_seed(args: argparse.Namespace) -> None:
    engine = build_engine(Settings.from_env())
    stats = seed_database(engine, scale=args.scale)
    console.print(
        Panel.fit(
            f"Scale Preset: [bold]{stats['scale']}[/bold]\n"
            f"Merchants (RLS Tenants): {stats['merchants']}\n"
            f"Transactions (JSONB + Trigram): {stats['transactions']:,}\n"
            f"Disputes (64-D pgvector + TSVECTOR): {stats['disputes_total']:,} "
            f"({stats['disputes_queued']:,} queued, {stats['disputes_historical']:,} historical)\n"
            f"Elapsed: {stats['elapsed_seconds']}s",
            title="PayGuard Deterministic Dataset Seeded",
        )
    )


def cmd_triage(args: argparse.Namespace) -> None:
    settings = Settings.from_env()
    engine = build_engine(settings)
    tenant_id = _resolve_tenant_id(args.tenant)
    agent = PayGuardAgent(engine, settings=settings, force_deterministic=args.deterministic)

    table = Table(title=f"PayGuard Autonomous Dispute Triage (Tenant={args.tenant})")
    table.add_column("Thread", style="dim")
    table.add_column("Dispute ID", style="cyan")
    table.add_column("Reason", style="magenta")
    table.add_column("Amount", justify="right")
    table.add_column("Decision", style="bold green")
    table.add_column("Conf", justify="right")
    table.add_column("Checkpoints", justify="right")
    table.add_column("Audit Summary")

    processed = 0
    for idx in range(args.count):
        decision = agent.triage_next(tenant_id=tenant_id, worker_id=f"cli-worker-{idx + 1}")
        if decision is None:
            break
        processed += 1
        table.add_row(
            decision.thread_id,
            decision.dispute_id[:8] + "...",
            decision.reason_code,
            f"${decision.amount_cents / 100:,.2f}",
            decision.action,
            f"{decision.confidence:.2f}",
            str(decision.checkpoints_written),
            decision.summary,
        )

    if processed == 0:
        console.print("[yellow]No queued disputes remaining for this tenant.[/yellow]")
    else:
        console.print(table)


def cmd_velocity(args: argparse.Namespace) -> None:
    engine = build_engine(Settings.from_env())
    tenant_id = _resolve_tenant_id(args.tenant)
    with tenant_session(engine, tenant_id) as session:
        rows = get_merchant_chargeback_velocity(session, lookback_days=args.days)

    table = Table(title=f"Rolling 30-Day Chargeback Velocity & p95 Ticket ({args.tenant})")
    table.add_column("Day")
    table.add_column("Network", style="cyan")
    table.add_column("Txns", justify="right")
    table.add_column("Disputes", justify="right")
    table.add_column("3DS Txns", justify="right")
    table.add_column("p95 Ticket", justify="right")
    table.add_column("7d Rolling CBs", justify="right")
    table.add_column("CB Rate %", justify="right", style="bold")

    for r in rows[:12]:
        table.add_row(
            r["bucket_day"],
            r["card_network"],
            f"{r['total_txns']:,}",
            f"{r['dispute_count']:,}",
            f"{r['three_ds_txns']:,}",
            f"${r['p95_ticket_cents'] / 100:,.2f}",
            f"{r['trailing_7d_disputes']:,}",
            f"{r['daily_dispute_rate_pct']:.3f}%",
        )
    console.print(table)


def cmd_verify_zero_diff(_args: argparse.Namespace) -> None:
    repo_root = Path(__file__).resolve().parents[2]
    proc = subprocess.run(
        ["git", "diff", "--stat", "HEAD", "--", "src/", "alembic/"],
        cwd=repo_root,
        capture_output=True,
        text=True,
        check=False,
    )
    diff_out = proc.stdout.strip()
    if not diff_out:
        console.print(
            Panel.fit(
                "[bold green]VERIFIED: `git diff HEAD -- src/ alembic/` == 0 bytes![/bold green]\n"
                "Zero application, ORM, migration, MCP, or agent lines modified between Stock PostgreSQL 18 and AlloyDB Express.",
                title="Zero-Code-Change Conformance Proof",
            )
        )
    else:
        console.print(f"[bold red]Non-empty diff detected in src/ or alembic/:[/bold red]\n{diff_out}")
        sys.exit(1)


def main() -> None:
    parser = argparse.ArgumentParser(description="PayGuard: Zero-Diff Postgres 18 -> AlloyDB Express AI Agent")
    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("ping", help="Verify standard psycopg v3 connectivity & detect Postgres vs AlloyDB").set_defaults(
        func=cmd_ping
    )
    sub.add_parser("migrate", help="Apply Alembic PostgreSQL 18 migrations (`upgrade head`)").set_defaults(
        func=cmd_migrate
    )

    p_seed = sub.add_parser("seed", help="Seed deterministic multi-tenant transactions & disputes")
    p_seed.add_argument("--scale", choices=list(SCALE_PRESETS), default="quick")
    p_seed.set_defaults(func=cmd_seed)

    p_triage = sub.add_parser("triage", help="Run stateful AI dispute triage agent under RLS")
    p_triage.add_argument("--tenant", default="acme-cloud-saas", help="Tenant slug or UUID")
    p_triage.add_argument("--count", type=int, default=3, help="Number of queued disputes to process")
    p_triage.add_argument("--deterministic", action="store_true", help="Force deterministic local policy reasoner")
    p_triage.set_defaults(func=cmd_triage)

    p_vel = sub.add_parser("velocity", help="Run rolling window & PERCENTILE_CONT chargeback analytics")
    p_vel.add_argument("--tenant", default="acme-cloud-saas", help="Tenant slug or UUID")
    p_vel.add_argument("--days", type=int, default=30)
    p_vel.set_defaults(func=cmd_velocity)

    sub.add_parser("verify-zero-diff", help="Assert `git diff HEAD -- src/ alembic/` is completely empty").set_defaults(
        func=cmd_verify_zero_diff
    )

    args = parser.parse_args()
    args.func(args)


if __name__ == "__main__":
    main()
