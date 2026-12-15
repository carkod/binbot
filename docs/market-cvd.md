# Stored KuCoin Futures CVD

The `cronjobs.main` worker collects public executions independently of
bots and browsers, alongside scheduled maintenance in the same process/container.
No extra service, image, credentials or pybinbot release is required. Collection
uses the registered, active linear USDTM futures universe, refreshed every 15
minutes and independent of `autotrade_settings.fiat`. Minute delta is taker buy
minus sell USDT notional
(`price × contracts × multiplier`).

`BlockingScheduler` starts collection once in a dedicated executor thread. That
job owns the WebSocket event loop and restarts failed collection with backoff;
the other maintenance jobs keep their normal scheduler executor. On shutdown,
cronjobs signals the collector to stop and waits for its final checkpoint before
joining the executors.

## Rollout and monitoring

1. Run `uv run alembic upgrade head`, then deploy the updated API.
2. Deploy the updated streaming image first to stop its previous collector,
   then restart cronjobs. Keep one cronjobs replica per database and
   allow 30 seconds for graceful shutdown (`stop_grace_period: 30s`).
3. Check checkpoint logs and `GET /charts/cvd-symbol?symbol=XBTUSDTM`: expected
   versus covered symbols, acknowledged subscriptions, freshness, rejected
   payloads and disconnect/flush errors. Allow two minutes after a minute closes
   to finalize.

Deploy terminal after the schema and API. Futures bot detail shows the stored
symbol buckets (15 minutes, one-minute points, five-second polling) and handles
empty history while collection starts. There is no market-wide CVD: it was
almost always flat, so the rollup table and its endpoint were removed.

Endpoint parameters, reset semantics, coverage and gap fields are documented in
FastAPI Swagger at `/docs` under **charts** (`/charts/cvd-symbol`). Chart requests
read Postgres only. Symbol requests must use a USDTM contract ID; spot IDs and
other settlement currencies return HTTP 404 with `CVD data not available`. The
endpoint defaults to `market_type=FUTURES` and returns the same error for
`market_type=SPOT` or `MARGIN`.

## Storage and recovery

- Save absolute per-symbol minute buckets atomically on a five-second cadence,
  including checkpoint processing time. Current-minute values are immediately
  readable while provisional; the two-minute late-arrival allowance determines
  finalization, not when observations become available. Combined with terminal
  polling, normal visible lag is about ten seconds plus database/network time.
  Unchanged older buckets are not rewritten on every checkpoint, while current
  buckets retain their freshness heartbeat. Each row
  carries `finalized` (its late-arrival window had passed) and `updated_at` (its
  checkpoint time). Retain seven days: about 1.12 million symbol rows/day for 780 symbols.
  Provision Postgres disk, autovacuum and I/O accordingly.
- In memory, retain exact execution IDs grouped by exchange minute and symbol;
  release them only after a successful checkpoint and expiry of the two-minute
  late-arrival window. The two-million-ID safety cap remains in force.
  Checkpoint logs include `dedup_entries`, the current retained ID count, alongside
  cumulative `trades`. A local 100,000-execution replay across 780 symbols retained
  10.9 MiB of traced allocations, down from 19.7 MiB with per-trade tuple keys;
  these measurements exclude imported dependencies and other worker memory.
- Each execution WebSocket shard uses a 16-frame receive queue high-water mark
  to apply backpressure, with a 64 KiB message limit. This replaces the previous
  4,096-frame queue. Larger messages close the connection and invalidate coverage
  through the normal disconnect path. Monitor disconnects, rejected executions,
  checkpoint freshness and container memory after rollout. See the
  [WebSocket buffer documentation](https://websockets.readthedocs.io/en/stable/topics/memory.html).
- A session advisory lock on the writer connection prevents overlapping owners.
  Retried checkpoints replace totals without adding them again. Lost ownership
  or database failures restart collection with backoff; scheduled maintenance
  continues. The streaming healthcheck tracks positions; use cronjobs CVD logs and API
  freshness/coverage to monitor collection.
- History starts at collection startup. Reconnects do not backfill; unflushed
  executions may be lost. Restart restores saved totals, marks restored minutes
  partial, and drops executions before startup or at/below the saved per-symbol
  timestamp cutoff. Coverage resumes with full acknowledged minutes; quiet
  covered markets count as zero, while outages remain gaps.

Collector code and its unsigned REST/WebSocket transport live in
[cronjobs/cvd](../cronjobs/cvd). Ownership locking, checkpoint reads/writes and
retention use [cvd_crud.py](../api/databases/crud/cvd_crud.py), with every write
using the same physical connection that holds the collector's ownership lock.
The collector reconstructs its in-memory flow from those stored rows. See
[KuCoin executions](https://www.kucoin.com/docs-new/3470084w0),
[connection and heartbeat](https://www.kucoin.com/docs-new/websocket-api/base-info/introduction)
and [rate limits](https://www.kucoin.com/docs-new/rate-limit-rule-classic).

Run the root formatting, tests and entry-point smoke checks. PostgreSQL ownership
and checkpoint tests additionally require `CVD_TEST_POSTGRES_URL` pointing to an
isolated disposable database.
