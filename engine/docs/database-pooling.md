# PostgreSQL connection budgeting

Budget each PostgreSQL server separately. For a direct deployment, start with
the server's `max_connections` and subtract one headroom allowance for reserved
slots (including `superuser_reserved_connections` and `reserved_connections`
where applicable), admin access, migrations and other services on that server.
Do not count the same slots twice.

For each group of engine processes with the same settings, use:

```text
peak processes = replicas × processes per replica + surge processes
group demand   = peak processes × (main pool max + durable pool max)
```

Sum the group demands and compare with `max_connections - headroom`. Use the
highest live replica count, including autoscaling, and count actual server
processes (for example, Uvicorn workers), not containers. Convert a surge
specified in replicas to processes and include draining processes that still
hold pools. If the old and new versions use different sizes or worker counts,
enter separate groups for the old and new processes that can coexist.

## Check the budget offline

Run from `engine/`. Pass the actual `DATABASE_POOL_MAX_SIZE` and
`DATABASE_DURABLE_POOL_MAX_SIZE` for each deployment, even if they are the
defaults (30 and 4). The calculator reads only its arguments; it does not load
engine settings, secrets or a DSN. Repeat `--group` with
`NAME:REPLICAS:PROCESSES_PER_REPLICA:SURGE:MAIN_MAX:DURABLE_MAX`; `SURGE` is in
processes. Exit codes: `0` fits (including an exact fit), `1` is over budget,
and `2` is invalid input.

Three default processes need 102 slots before headroom. With a ceiling of 120
and 18 reserved for other use, there is no margin for another process:

```console
$ python scripts/db_pool_budget.py --max-connections 120 --headroom 18 --group all:3:1:0:30:4
all: 3 processes x (30 main + 4 durable) = 102 connections
Pool demand: 102 / 102 available
With headroom: 120 / 120 max_connections (18 reserved)
$ echo $?
0
```

One extra process during a rolling deploy puts the same deployment 34 over:

```console
$ python scripts/db_pool_budget.py --max-connections 120 --headroom 18 --group all:3:1:1:30:4
all: 4 processes x (30 main + 4 durable) = 136 connections
Pool demand: 136 / 102 available
With headroom: 154 / 120 max_connections (18 reserved)
Over budget by 34 connections
$ echo $?
1
```

## Size separately deployed roles

`PROCESS_ROLE` gates side effects, not route registration or the pool settings.
Every server process mounts all routers and opens a main pool at startup; the
durable pool is separate and opens on first use in direct mode. A comma-separated combination
such as `api,worker` (or `all`, the default) uses **one pair of pools per
process**. For isolation, set the existing pool variables on each deployment
and route ingress to the intended deployment. In particular, route public
HTTP and WebSockets to API instances and keep worker, connector and bootstrap
instances off general ingress, even if their HTTP port answers.

These are example settings to test, not prescribed production sizes. Each
value in the table maps to an environment variable on that deployment; there
is no role-to-pool mapping setting. With `start-from-docker.sh`, declare
these keys in each deployment's `ENV_FILE` so the launcher forwards them.

| `PROCESS_ROLE` | `DATABASE_POOL_MAX_SIZE` | `DATABASE_DURABLE_POOL_MAX_SIZE` | Size against |
|---|---:|---:|---|
| `api` | 10 | 2 | Peak concurrent DB work from HTTP, WebSockets and API-side realtime; include durable writes from requests. |
| `worker` | 8 | 4 | Concurrent job claims and writes, recovery passes and durable operations; check job backlog and progress. |
| `connector` | 6 | 2 | Reconciliation and message bursts from enabled providers, not the number of idle provider sockets. |
| `bootstrap` | 4 | 1 | A single private startup deployment for schema and seed work, with no serving traffic. |

Keep the main maximum at least as large as `DATABASE_POOL_MIN_SIZE` (default
2 per process). Account for the resulting warm connections across replicas
even with no traffic; the direct durable pool starts at zero but its maximum
still counts. `/api/health` and the DB part of `/api/ready` need a checkout
from the main pool, so tiny pools can starve probes as well as traffic.
`/api/live` is not a DB probe.

With a dedicated bootstrap deployment, run it before bringing up serving roles
that need the schema/seeds. The Docker entrypoint runs schema bootstrap for the
`bootstrap` or `all` role, closes that command's pool when it exits, then
launches Uvicorn; lifespan opens its own pool and runs the seeders. Do not add
the schema runner and Uvicorn pool caps for the same container as though they
run concurrently. Do count simultaneous bootstraps in different containers or
any bootstrap overlapping already-running deployments. A bootstrap-only
server never returns ready; check successful schema and lifespan startup in
its logs instead. If using a separate schema-only command
(`python -m app.scripts.bootstrap_db`), it does not run the lifespan seeds.
Reserve its capacity if it overlaps any serving processes; do not add it in
headroom again if it is already represented by a group.

Example peak with two API replicas of two processes each plus one whole API
replica of surge, one worker, one connector, and one temporary bootstrap
process (zero steady replicas, one additional process):

```console
$ python scripts/db_pool_budget.py --max-connections 120 --headroom 18 \
    --group api:2:2:2:10:2 --group worker:1:1:0:8:4 \
    --group connector:1:1:0:6:2 --group bootstrap:0:1:1:4:1
api: 6 processes x (10 main + 2 durable) = 72 connections
worker: 1 processes x (8 main + 4 durable) = 12 connections
connector: 1 processes x (6 main + 2 durable) = 8 connections
bootstrap: 1 processes x (4 main + 1 durable) = 5 connections
Pool demand: 97 / 102 available
With headroom: 115 / 120 max_connections (18 reserved)
$ echo $?
0
```

## If using PgBouncer

The calculator sums engine client connections. With **session pooling**, a
client keeps its assigned PostgreSQL backend for its session, even while idle.
Do not assume the proxy reduces worst-case backend demand; a lower server cap
can make clients wait. With **transaction pooling**, backends can be reused
between transactions. Check engine sockets plus other proxy clients against
PgBouncer's client limits, then budget the proxy's separate backend pools
(including reserve capacity across database/user pools and proxy instances)
and direct connections against PostgreSQL. The calculator does not size the
transaction-pool backend fleet or prove transaction-mode compatibility. See
[PgBouncer deployment and compatibility](pgbouncer.md).

## Tune, roll out and roll back

1. Record the current pool env, replica/process counts, rollout overlap and
   reserved slots. Check steady state and peak overlap before changing any
   of them. If the budget does not fit, reduce concurrent rollout processes
   or resize pools using measurements before continuing.
2. Use representative load in staging, including restarts and bursts. See
   the [database stress workloads](stress-tests/README.md). The durable pool
   now queues at most 16 waiters (`DATABASE_DURABLE_POOL_MAX_WAITING`) for
   up to 5 seconds each (`DATABASE_DURABLE_POOL_TIMEOUT`) by default.
   Previously it had no queue cap and inherited the main checkout timeout.
   Tune both positive limits against checkout errors, latency and work
   completion. They cap waiting, not connections or query execution time.
3. Canary one deployment at a time. Compare pool size, availability, queue
   depth, wait and error counters by process and pool alongside PostgreSQL
   connections, serving readiness, request latency and worker/connector
   progress. Use the [pool counters and alerts](database-pool-metrics.md) to
   set rollout gates against your baseline. Investigate long transactions or
   a saturated database before raising pool maxima.
4. Pause on regressing readiness, timeouts, queue growth or lost database
   headroom. Restore the prior pool and routing settings with a bounded
   replacement rollout; budget that overlap too. Wait for drained processes
   and their sockets to disappear, then confirm counters, latency and
   readiness return to baseline before resuming.
