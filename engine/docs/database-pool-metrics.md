# Database pool metrics

Scrape `GET /api/metrics` with `Authorization: Bearer <METRICS_TOKEN>` on each engine process
that serves the route. An empty token leaves the route unmounted. The scrape reads process
memory, including Psycopg's non-resetting `get_stats()`; it never borrows a connection or opens
the durable pool. A scrape of one process does not include other workers.

`pool="main"` is the request pool (`maraclaw`); `pool="durable"` is the independent commit
pool (`maraclaw-durable`). These are the only pool labels. Prometheus adds target labels such
as `job` and `instance`. In transaction pooling mode the engine measures client connections
to the proxy, not PostgreSQL backends behind it.

## Checkout and hold time

Both classic histograms expose `_bucket` (with `le`), `_sum` and `_count`. The borrowing
event loop records observations inline, including raw `pool.connection()` callers. A nested
scope reusing a connection does not check it out again.

- `maraclaw_db_pool_checkout_seconds`: context entry until Psycopg yields a usable
  connection, including any queueing, retries and checks. Only successful acquisitions count.
- `maraclaw_db_pool_hold_seconds`: acquisition through context exit, including work,
  commit or rollback and the return to Psycopg, even on errors or cancellation. It does
  not wait for the background replacement of a broken or expired connection. A still-held
  connection has no hold sample yet.

A checkout that fails or is cancelled before yielding adds **neither** sample. Check request
errors alongside percentiles: timed-out callers are absent from the distribution. Histograms
are cumulative per process and appear for a pool after the first observation. Psycopg
gauges and counters belong to each registered pool and counters reset on pool replacement.

### p50, p95 and p99 in seconds

Run each line separately. Take `rate` before summing, retain `le` for interpolation, and add
`instance` to the grouping to isolate one target. A window with no observations has no usable
quantile; these are bucket estimates, not exact durations.

```promql
histogram_quantile(0.50, sum by (job, pool, le) (rate(maraclaw_db_pool_checkout_seconds_bucket[5m])))
histogram_quantile(0.95, sum by (job, pool, le) (rate(maraclaw_db_pool_checkout_seconds_bucket[5m])))
histogram_quantile(0.99, sum by (job, pool, le) (rate(maraclaw_db_pool_checkout_seconds_bucket[5m])))

histogram_quantile(0.50, sum by (job, pool, le) (rate(maraclaw_db_pool_hold_seconds_bucket[5m])))
histogram_quantile(0.95, sum by (job, pool, le) (rate(maraclaw_db_pool_hold_seconds_bucket[5m])))
histogram_quantile(0.99, sum by (job, pool, le) (rate(maraclaw_db_pool_hold_seconds_bucket[5m])))
```

## Reading Psycopg counters

The gauges `maraclaw_db_pool_max_connections`, `maraclaw_db_pool_connections`,
`maraclaw_db_pool_available_connections` and `maraclaw_db_pool_waiting_requests` report
the configured ceiling, pool size, idle connections and current queue. The following
counters use the prefix `maraclaw_db_pool_`; missing Psycopg counters read as zero.

| Suffix | Psycopg statistic | Meaning |
| --- | --- | --- |
| `requests_total` | `requests_num` | Requests for a connection |
| `requests_queued_total` | `requests_queued` | Times a request entered the queue |
| `request_wait_seconds_total` | `requests_wait_ms` / 1000 | Cumulative queue time, including unsuccessful waits; not total checkout latency |
| `request_errors_total` | `requests_errors` | Request failures Psycopg counts, including queue refusal and wait timeout; not SQL errors |
| `connection_attempts_total` | `connections_num` | Physical connection attempts, not successful creations |
| `connection_seconds_total` | `connections_ms` / 1000 | Cumulative time in successful connect calls, excluding subsequent configuration |
| `connection_errors_total` | `connections_errors` | Errors Psycopg counted during connect |
| `connections_lost_total` | `connections_lost` | Broken connections found by checks |
| `bad_returns_total` | `returns_bad` | Connections discarded as unusable on return |

For reconnection pressure, compare `rate(maraclaw_db_pool_connection_attempts_total[5m])`
with pool size, traffic, connect errors, lost connections and bad returns on the same target.
Attempts include initial fill, growth, retries and replacements. Lifetime expiry or regrowth
after idle shrinkage can produce attempts without failures. Neither attempts nor attempts
minus errors is a reconnect count. A rising queue with long holds points to occupied
slots; rising connect errors with a queue points to trouble replenishing them.

## Example Prometheus rules

These are starting policies, not observed thresholds. Tune the windows and durations to the
scrape interval and service budget. Each rule retains the target and pool labels. The failure
rules require repeated activity across windows, not a single historic increment.

```yaml
groups:
  - name: maraclaw-db-pools
    rules:
      - alert: MaraClawPoolQueueSustained
        expr: maraclaw_db_pool_waiting_requests > 0
        for: 5m
        annotations:
          summary: 'Requests remain queued on {{ $labels.instance }} ({{ $labels.pool }})'
      - alert: MaraClawPoolRequestFailures
        expr: increase(maraclaw_db_pool_request_errors_total[5m]) > 0
        for: 10m
        annotations:
          summary: 'Repeated checkout failures on {{ $labels.instance }} ({{ $labels.pool }})'
      - alert: MaraClawPoolConnectFailures
        expr: increase(maraclaw_db_pool_connection_errors_total[5m]) > 0
        for: 10m
        annotations:
          summary: 'Repeated connection failures on {{ $labels.instance }} ({{ $labels.pool }})'
```
