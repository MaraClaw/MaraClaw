# PgBouncer transaction pooling

Leave `DATABASE_POOL_MODE=direct` (the default) for PostgreSQL or a proxy
that preserves sessions. Direct mode sets session limits on connect and
opens its durable pool on first use. **Do not point direct mode at a
transaction pool.** Statement pooling is unsupported.

## Configure the routes

Example `pgbouncer.ini` fragment, not a complete authentication or TLS setup:

```ini
[databases]
main_test = host=postgres port=5432 dbname=proxy_test pool_size=1 reserve_pool_size=0
durable_test = host=postgres port=5432 dbname=proxy_test pool_size=1 reserve_pool_size=0

[pgbouncer]
pool_mode = transaction
max_prepared_statements = 0
```

These tiny server pools are for the smoke test. Use two **distinct aliases**
on the same proxy for the same writable PostgreSQL database and login role.
A request can hold a main transaction while awaiting an independent durable
commit. Give each alias its own server capacity; avoid aggregate limits
(including `max_user_connections`) that let main traffic take every slot.
Budget clients per process using both `DATABASE_POOL_MAX_SIZE` and
`DATABASE_DURABLE_POOL_MAX_SIZE`. Separately budget server connections per
alias, user and proxy instance, including reserves, other clients and deploy
overlap. See [connection budgeting](database-pooling.md) and the
[PgBouncer configuration reference](https://www.pgbouncer.org/config.html).

Example engine environment (provide credentials through your secret store):

```dotenv
DATABASE_URL=postgresql://maraclaw@pgbouncer:6432/main_test
DATABASE_POOL_MODE=transaction
DATABASE_PGBOUNCER_DURABLE_DATABASE=durable_test
DATABASE_STATEMENT_TIMEOUT_MS=30000
DATABASE_IDLE_IN_TRANSACTION_SESSION_TIMEOUT_MS=60000
DATABASE_REQUEST_LOCK_TIMEOUT_MS=5000
```

The main URL (or `init_pool(conninfo=...)` override) must name the main
database explicitly. The durable value is a database name, **not a DSN**:
the engine replaces only `dbname`, keeping the endpoint, credentials and
connection options. Each pool still has its own checkout timeout and queue.

## Set PostgreSQL login defaults

Have the database operator review the existing role settings and record them
for rollback. Example for the role and **physical database** above, not the
proxy aliases:

```sql
ALTER ROLE maraclaw IN DATABASE proxy_test SET statement_timeout = '30s';
ALTER ROLE maraclaw IN DATABASE proxy_test SET idle_in_transaction_session_timeout = '60s';
ALTER ROLE maraclaw IN DATABASE proxy_test SET lock_timeout = '0';
```

These [role defaults](https://www.postgresql.org/docs/current/sql-alterrole.html)
affect other clients using that role and database, and apply only at login.
Drain and recycle PostgreSQL server connections for **both** aliases on every
proxy after changes. Restarting engine clients alone is insufficient. The
engine never alters roles or installs a migration for this mode.

## Startup and limits

Transaction mode opens both pools before publishing either. It checks one
transaction on each route while holding the main transaction open (10-second
startup check budget, 5-second connect timeout). Both must report the same
`current_database()` and `current_user`. In `pg_settings`, statement and
idle-in-transaction timeouts must match the configured integer milliseconds
with source `database user`, even for zero. `lock_timeout` must be zero
from that source or the PostgreSQL default. Session overrides fail the check.
Failure closes both pools; there is no fallback to direct mode.

This samples one backend per alias, not every server. It cannot identify a
different cluster with identical names or prove the proxy mode or capacity.
Check the actual mappings and server limits separately. Do not share these
server pools with clients that mutate session state.

Both pools disable [automatic prepared statements](https://www.psycopg.org/psycopg3/docs/advanced/prepare.html)
and use no session `SET` or `RESET` for limits. A bound request applies its
lock timeout locally on first SQL or explicit transaction entry. After an
intermediate commit, no transaction starts until the next SQL or explicit
entry. Zero disables the request limit. Workers, bootstrap and durable
transactions do not inherit it. Long-running statement overrides are
transaction-local. Do not rely on a stable backend, session advisory locks,
session settings, named prepared statements, `LISTEN` or temporary objects
across commits.

## Verify and roll out

From `engine/`, run the offline tests, then opt in **only** against a
disposable proxy configured as above. Replace the example endpoint and
provide test credentials securely. The live tests require both variables;
they do not change PostgreSQL role defaults.

```sh
.venv/bin/python -m pytest -q tests/test_db_transaction_pool.py
MARACLAW_TEST_PGBOUNCER_DSN=postgresql://maraclaw@127.0.0.1:6432/main_test \
DATABASE_PGBOUNCER_DURABLE_DATABASE=durable_test \
  .venv/bin/python -m pytest -q tests/test_db_transaction_pool_postgres.py
```

Canary one process group after server recycling. Check startup, request
flushes, durable writes under main saturation, backend waits, pool checkout
errors and worker progress. Pause on regressions. To roll back, restore
**both** the previous direct/session endpoint and `DATABASE_POOL_MODE=direct`,
remove the durable alias setting and replace processes within the direct
connection budget. Drain proxy traffic before restoring any prior role
defaults and recycle affected server sessions again.
