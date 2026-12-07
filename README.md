# Porting a PostgreSQL AI Agent to Google Cloud AlloyDB Express (`git diff = 0`)

[![PostgreSQL 18.4](https://img.shields.io/badge/PostgreSQL-18.4-336791?logo=postgresql&logoColor=white)](https://www.postgresql.org/)
[![AlloyDB Express](https://img.shields.io/badge/Google%20Cloud-AlloyDB%20Express-4285F4?logo=googlecloud&logoColor=white)](https://cloud.google.com/alloydb)
[![Conformance](https://img.shields.io/badge/Conformance%20Tests-17%2F17%20Passed-00C853)](#step-2-run-migrations--the-12-point-conformance-suite)
[![Zero App Diff](https://img.shields.io/badge/git%20diff%20src%2F-0%20bytes-00C853)](#architecture)

**PayGuard** is an open-source multi-tenant payment dispute triage AI agent, MCP v2 server, and 12-point PostgreSQL 18 conformance suite. It lets anyone reproduce and verify two claims end-to-end:

1. **100% PostgreSQL 18 Compatibility (`git diff HEAD -- src/ alembic/ == 0`):** Move a stateful Python AI agent (SQLAlchemy 2.0, Alembic, standard `psycopg` v3, `FORCE ROW LEVEL SECURITY`, `FOR UPDATE SKIP LOCKED` task queues, `pgvector`, JSONB GIN, `pg_trgm`, `TSVECTOR`, and rolling window analytics) from local open-source PostgreSQL 18 to **Google Cloud AlloyDB Express** ($0 monthly free tier) by changing **only `DATABASE_URL`**.
2. **Zero-App-Change SQL Turbocharge & Clean Exit:** Apply optional, reversible SQL DDL (`alloydb_scann` + **AlloyDB Columnar Engine**) to accelerate analytics (**7.1x faster p50 / 18.8x faster p95**) and cut vector buffer reads (**37% fewer shared buffers**), then revert cleanly to standard PostgreSQL HNSW for a zero-lock-in `pg_dump` exit.

---

## Architecture

![Architecture Overview: Zero-Diff Port Across Stock PostgreSQL 18 and AlloyDB Express](docs/images/01-architecture-overview.png)

### Repository Structure

```text
.
├── alembic/                         # Unmodified PostgreSQL 18 schema, GIN/HNSW indexes, FORCE RLS
├── artifacts/benchmark_report.md    # Captured EXPLAIN (ANALYZE, BUFFERS) plans & latency tables
├── docker-compose.yml               # Local open-source pgvector/pgvector:pg18 baseline
├── docs/images/                     # Live Google Cloud Console, AlloyDB Studio & terminal captures
├── scripts/
│   ├── manage_alloydb_express.py    # 1-command AlloyDB Express provision & teardown (v1beta API)
│   ├── provision_alloydb_express.sh # Shell wrapper for Express cluster + Public DNS setup
│   └── benchmark_act1_vs_act2.py    # Reproducible HNSW vs. ScaNN & Row vs. Columnar benchmark
├── sql/
│   ├── act2_alloydb_turbocharge.sql # DDL-only upgrade to alloydb_scann & Columnar Engine
│   ├── optional_ai_query_engine_view.sql
│   └── revert_to_stock_postgres.sql # Clean exit back to stock pgvector HNSW before pg_dump
├── src/payguard/                    # SQLAlchemy 2.0 models, psycopg v3 pool, tools, agent, MCP v2
└── tests/
    ├── test_offline_unit.py         # Fast offline unit & DDL compilation checks
    └── test_pg_conformance.py       # 12-point live PostgreSQL 18 compatibility conformance suite
```

---

## Step-by-Step Replication Guide

### Prerequisites
- [`uv`](https://docs.astral.sh/uv/) (automatically provisions Python 3.12 and dependencies)
- [`gcloud` CLI](https://cloud.google.com/sdk/docs/install) authenticated against a Google Cloud project (`gcloud auth login`)
- Docker *(optional—only needed if you also want to run against a local `pgvector/pgvector:pg18` container first)*

Clone the repository and install dependencies:

```bash
git clone https://github.com/engr-krooozy/alloydb-zero-diff-agent.git
cd alloydb-zero-diff-agent
uv sync --python 3.12 --extra dev
uv run pytest tests/test_offline_unit.py
```

---

### Optional Baseline: Run Locally on Stock PostgreSQL 18 (Docker)

```bash
docker compose up -d
export DATABASE_URL="postgresql+psycopg://postgres:postgres@localhost:5432/payguard"

uv run payguard ping
uv run payguard migrate
uv run payguard seed --scale standard
uv run pytest
uv run payguard triage --tenant acme-cloud-saas --count 3
```

---

### Step 1: Provision AlloyDB Express on Google Cloud ($0 Monthly Free Tier)

AlloyDB Express runs **PostgreSQL 18**, pauses compute automatically after 15 minutes of inactivity, and includes **50 Compute Unit hours + 2 GB storage per month free** (our seeded 30,000-transaction + materialized view dataset uses ~104 MB).

> **Region Note:** Pick an AlloyDB Express-supported region: `europe-west2` (London), `us-west1` (Oregon), `asia-east1`, `asia-east2`, `asia-northeast1`, `asia-southeast1`, or `australia-southeast1`.

```bash
export GCP_PROJECT_ID="your-gcp-project-id"
export GCP_REGION="europe-west2"
./scripts/provision_alloydb_express.sh
```

The script creates the Express cluster and 1-vCPU primary instance with **Public DNS**, allowlists your public IPv4 `/32` CIDR (pass `--allow-ip YOUR_VPN_CIDR` if using a multi-egress VPN like Cloudflare WARP), sets `google_columnar_engine.enabled=on`, and prints your standard `postgresql+psycopg://` `DATABASE_URL`:

```bash
export DATABASE_URL="postgresql+psycopg://postgres:YOUR_GENERATED_PASSWORD@YOUR_EXPRESS_PUBLIC_DNS.a.europe-west2.alloydb.s.cloud.goog:5432/postgres?sslmode=require"
```

![Live AlloyDB Express Cluster Overview in Google Cloud Console](docs/images/02-gcp-alloydb-express-cluster-overview.jpg)

---

### Step 2: Run Migrations & the 12-Point Conformance Suite (`git diff = 0`)

Without modifying any file in `src/` or `alembic/`, run the exact same commands against AlloyDB Express:

```bash
uv run payguard ping
uv run payguard migrate
uv run pytest
uv run payguard verify-zero-diff
```

![17/17 Conformance Checks Passing on AlloyDB Express](docs/images/03-terminal-conformance-17-passed.png)

#### What the 12 Live Conformance Tests Verify

| Test | PostgreSQL 18 Feature Verified |
|---|---|
| `test_01` | Standard `psycopg` v3 wire protocol over TLS + scale-to-zero wake handling |
| `test_02` | Extension parity (`vector`, `pg_trgm`, `btree_gin`) |
| `test_03` | Partial queue index, `GIN (jsonb_path_ops)`, `GIN (gin_trgm_ops)`, generated `TSVECTOR` |
| `test_04` | Multi-tenant `FORCE ROW LEVEL SECURITY` read isolation (`SET LOCAL ROLE payguard_app`) |
| `test_05` | RLS `WITH CHECK` cross-tenant write rejection |
| `test_06` | Concurrent lock-free worker queue claims (`FOR UPDATE SKIP LOCKED`) |
| `test_07` | `pgvector` 64-D cosine similarity retrieval (`<=>`) |
| `test_08` | Hybrid vector similarity + `JSONB @>` containment filter |
| `test_09` | Typo-tolerant `pg_trgm` `similarity()` + `websearch_to_tsquery` |
| `test_10` | Rolling 7-day window SQL + `FILTER (WHERE ...)` + `PERCENTILE_CONT(0.95)` |
| `test_11` | End-to-end stateful agent triage writing 4 atomic JSONB checkpoints |
| `test_12` | SHA-256 deterministic cross-engine dataset parity fingerprint |

---

### Step 3: Run Autonomous Dispute Triage & Inspect Checkpoints in AlloyDB Studio

Run the stateful triage agent (set `GEMINI_API_KEY` in `.env` to use live Gemini 2.5 Flash reasoning, or omit it to use the deterministic local policy engine):

```bash
uv run payguard seed --scale standard
uv run payguard triage --tenant acme-cloud-saas --count 5
uv run payguard velocity --tenant acme-cloud-saas
```

Open **AlloyDB Studio** (`postgres` database) to inspect the 5 Alembic-migrated tables (`agent_checkpoints`, `alembic_version`, `disputes`, `merchants`, `transactions`) and verify that each triaged dispute persisted 4 atomic state checkpoints:

![AlloyDB Studio: Migrated Schema and AI Agent Triage Checkpoints](docs/images/04-alloydb-studio-agent-checkpoints.jpg)

---

### Step 4: Verify DDL-Only `alloydb_scann` & Columnar Engine Plans in AlloyDB Studio

Run the automated A/B benchmark script (or execute [`sql/act2_alloydb_turbocharge.sql`](sql/act2_alloydb_turbocharge.sql) directly in AlloyDB Studio):

```bash
uv run python scripts/benchmark_act1_vs_act2.py --scale standard --queries 15
```

Because `alloydb_scann` hooks into standard `<=>` cosine operators and the Columnar Engine hooks directly into PostgreSQL's planner, **zero application code changes are required**:

1. **Live `alloydb_scann` Index Scan in AlloyDB Studio (`0.53 ms`, `24` shared buffers):**
   ![AlloyDB Studio: Index Scan using ix_disputes_embedding_scann](docs/images/05-alloydb-studio-scann-index-plan.jpg)

2. **Live Columnar Engine `Custom Scan (columnar scan)` in AlloyDB Studio (`0.99 ms`, `Rows Aggregated by Columnar Scan: 16944`, `Seq Scan never executed`):**
   ![AlloyDB Studio: Custom Scan (columnar scan) Execution Plan](docs/images/06-alloydb-studio-columnar-scan-plan.jpg)

---

### Step 5: Server-Side `EXPLAIN ANALYZE` Benchmark Summary

Full execution plans and metrics are saved to [`artifacts/benchmark_report.md`](artifacts/benchmark_report.md):

![Live Benchmark Results on AlloyDB Express](docs/images/07-benchmark-scann-and-columnar-chart.png)

#### Expose PayGuard Tools via Model Context Protocol (`payguard-mcp`)

```json
{
  "mcpServers": {
    "payguard-alloydb": {
      "command": "uv",
      "args": ["--directory", "/path/to/alloydb-zero-diff-agent", "run", "payguard-mcp"],
      "env": {
        "DATABASE_URL": "postgresql+psycopg://postgres:YOUR_PASSWORD@YOUR_PUBLIC_DNS:5432/postgres?sslmode=require"
      }
    }
  }
}
```

---

## Clean Exit to Vanilla PostgreSQL & Cloud Teardown

1. **Revert AlloyDB-specific index DDL back to stock `pgvector` HNSW** (so `pg_dump --no-owner --no-acl` restores onto any open-source PostgreSQL 18 server):
   ```bash
   uv run python -c '
   import os, psycopg
   url = os.environ["DATABASE_URL"].replace("postgresql+psycopg://", "postgresql://")
   with psycopg.connect(url) as conn:
       conn.execute(open("sql/revert_to_stock_postgres.sql").read())
       conn.commit()
   print("Reverted cleanly to stock PostgreSQL 18 HNSW!")
   '
   ```
2. **Delete your AlloyDB Express sandbox when finished** so idle storage stays at `$0.00`:
   ```bash
   uv run python scripts/manage_alloydb_express.py down \
     --project "$GCP_PROJECT_ID" \
     --region "${GCP_REGION:-europe-west2}"
   ```
