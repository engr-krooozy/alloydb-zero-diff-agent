# PayGuard Act 1 vs. Act 2 Benchmark Report

- **Server:** `PostgreSQL 18.4 on x86_64-pc-linux-gnu, compiled by Debian clang version 12.0.1, 64-bit`
- **AlloyDB Detected:** `True`
- **Dataset Scale:** `standard`
- **Zero App Code Diff (`git diff HEAD -- src/ alembic/` == empty):** `True`

## 1. Filtered Vector Similarity (`pgvector <=>` + `JSONB @>`)

| Mode | p50 (ms) | p95 (ms) | QPS | Recall@10 |
|---|---:|---:|---:|---:|
| Act 1: Stock pgvector HNSW | 0.25 | 0.30 | 3862.9 | 0.9625 |
| Act 2: AlloyDB ScaNN (DDL-only) | 0.48 | 1.60 | 1633.7 | 0.9625 |

## 2. HTAP Rolling Chargeback Velocity (`PERCENTILE_CONT(0.95)`)

| Mode | p50 (ms) | p95 (ms) |
|---|---:|---:|
| Act 1: AlloyDB Row Store (Columnar OFF) | 4.74 | 14.31 |
| Act 2: AlloyDB Columnar Engine ON | 0.67 | 0.76 |

## 3. Captured `EXPLAIN (ANALYZE, BUFFERS)` Excerpts

### Act 1: Stock pgvector HNSW
```text
Limit  (cost=20.23..6521.16 rows=3 width=24) (actual time=0.148..0.216 rows=10.00 loops=1)
  Buffers: shared hit=164
  ->  Nested Loop  (cost=20.23..6521.16 rows=3 width=24) (actual time=0.147..0.214 rows=10.00 loops=1)
        Buffers: shared hit=164
        ->  Index Scan using ix_disputes_embedding_hnsw on disputes d  (cost=19.94..2320.50 rows=1011 width=296) (actual time=0.115..0.131 rows=10.00 loops=1)
              Order By: (embedding <=> '[0.474091,0.436164,0.398237,0.360309,0.322382,0.241433,0.246527,0.239128,0,0,0,0,0,0,0,-0.037146,0,0.035436,-0.033428,-0.046517,0,0,0,0,0,0.040567,0,0,0.041757,0,0,0,0.044137,0,-0.032759,0,0,0,0,0,-0.041237,0,0,-0.039377,0,0,0,0,0,0,0,0,0,0,0,0.028743,0,0,0,0,0,0,0,0]'::vector)
              Filter: ((id <> '1a2c8726-cef5-4ea0-b2bf-6817099edb02'::uuid) AND ((status)::text = ANY ('{representment,accept_liability,escalate_human}'::text[])) AND ((COALESCE(current_setting('app.bypass_rls'::text, true), ''::text) = 'on'::text) OR (tenant_id = (NULLIF(current_setting('app.tenant_id'::text, true), ''::text))::uuid)))
              Index Searches: 1
              Buffers: shared hit=134
        ->  Index Scan using transactions_pkey on transactions t  (cost=0.29..4.15 rows=1 width=16) (actual time=0.007..0.007 rows=1.00 loops=10)
```

### Act 2: AlloyDB ScaNN (DDL-only)
```text
Limit  (cost=54.54..6205.28 rows=3 width=24) (actual time=0.330..0.416 rows=10.00 loops=1)
  Buffers: shared hit=101
  ->  Nested Loop  (cost=54.54..6205.28 rows=3 width=24) (actual time=0.329..0.414 rows=10.00 loops=1)
        Buffers: shared hit=101
        ->  Index Scan using ix_disputes_embedding_scann on disputes d  (cost=54.25..2004.62 rows=1011 width=296) (actual time=0.288..0.308 rows=10.00 loops=1)
              Order By: (embedding <=> '[0.474091,0.436164,0.398237,0.360309,0.322382,0.241433,0.246527,0.239128,0,0,0,0,0,0,0,-0.037146,0,0.035436,-0.033428,-0.046517,0,0,0,0,0,0.040567,0,0,0.041757,0,0,0,0.044137,0,-0.032759,0,0,0,0,0,-0.041237,0,0,-0.039377,0,0,0,0,0,0,0,0,0,0,0,0.028743,0,0,0,0,0,0,0,0]'::vector)
              Filter: ((id <> '1a2c8726-cef5-4ea0-b2bf-6817099edb02'::uuid) AND ((status)::text = ANY ('{representment,accept_liability,escalate_human}'::text[])) AND ((COALESCE(current_setting('app.bypass_rls'::text, true), ''::text) = 'on'::text) OR (tenant_id = (NULLIF(current_setting('app.tenant_id'::text, true), ''::text))::uuid)))
              Rows Removed by Filter: 40
              Index Searches: 1
              Buffers: shared hit=71
```

### Act 1: AlloyDB Row Store (Columnar OFF)
```text
HashAggregate  (cost=822.08..822.12 rows=3 width=79) (actual time=4.484..4.486 rows=3.00 loops=1)
  Group Key: card_network
  Batches: 1  Memory Usage: 32kB
  Buffers: shared hit=320
  ->  Seq Scan on mv_transactions_analytics t  (cost=0.00..695.00 rows=16944 width=15) (actual time=0.021..2.103 rows=16944.00 loops=1)
        Filter: (amount_cents >= 14900)
        Rows Removed by Filter: 13056
        Buffers: shared hit=320
Planning Time: 0.104 ms
Execution Time: 4.575 ms
```

### Act 2: AlloyDB Columnar Engine ON
```text
HashAggregate  (cost=481.51..481.56 rows=3 width=79) (actual time=0.883..0.887 rows=3.00 loops=1)
  Group Key: card_network
  Batches: 1  Memory Usage: 32kB
  ->  Append  (cost=20.00..354.43 rows=16945 width=15) (actual time=0.867..0.869 rows=3.00 loops=1)
        ->  Custom Scan (columnar scan) on mv_transactions_analytics t  (cost=20.00..350.41 rows=16944 width=15) (actual time=0.865..0.866 rows=3.00 loops=1)
              Filter: (amount_cents >= 14900)
              Rows Removed by Columnar Filter: 13056
              Rows Aggregated by Columnar Scan: 16944
              Columnar cache search mode: native
        ->  Seq Scan on mv_transactions_analytics t  (cost=0.00..4.01 rows=1 width=15) (never executed)
              Filter: (amount_cents >= 14900)
Planning Time: 0.330 ms
```
