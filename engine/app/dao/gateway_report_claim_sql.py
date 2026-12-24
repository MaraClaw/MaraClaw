"""The report-delivery claim statement: filter by provider allowance, rank per tenant, lease with SKIP LOCKED.

``route`` (channel name to outbound provider key) and ``allowance`` (rows each provider may still lease) arrive as
parameters. Registered names and aliases are ASCII. Trim Python's whitespace characters, then lowercase under
the C collation. The Kelvin sign is the only non-ASCII character Python lowercases to ASCII.
``lanes`` excludes saturated providers and ranks the remaining due rows inside their tenant and provider.
``slotted`` ranks each row inside its provider so the allowance is shared one row per tenant at a time.
``ranked`` drops the rows past their provider's allowance
before it ranks what is left per tenant, so a saturated provider cannot use up a tenant's rank. ``due`` re-checks the
due predicates on the locked row itself and the ``UPDATE`` returns the provider bucket it charged.

``oldest_due_sql`` reads since when the oldest report under those due predicates has waited, whatever its provider.
"""


def _due(alias: str) -> str:
    return f"""{alias}.delivered_at IS NULL AND {alias}.terminal_at IS NULL AND {alias}.available_at <= %(now)s
        AND ({alias}.lease_expires_at IS NULL OR {alias}.lease_expires_at <= %(now)s)"""


def _source_completed(alias: str) -> str:
    return f"""EXISTS (SELECT 1 FROM gateway_messages AS message
                      WHERE message.id = {alias}.message_id
                        AND message.status = 'completed')"""


def oldest_due_sql(table: str) -> str:
    return f"""SELECT pending.available_at FROM {table} AS pending
    WHERE {_due("pending")}
      AND {_source_completed("pending")}
    ORDER BY pending.available_at, pending.id LIMIT 1"""


def claim_sql(table: str, returning: str) -> str:
    return f"""WITH route AS (
        SELECT alias, provider FROM unnest(%(aliases)s::text[], %(providers)s::text[]) AS routed(alias, provider)
    ), allowance AS (
        SELECT provider, free FROM unnest(%(limited)s::text[], %(free)s::int[]) AS granted(provider, free)
    ), lanes AS (
        SELECT pending.id, pending.available_at, pending.tenant_id, route.provider, allowance.free,
               row_number() OVER (PARTITION BY pending.tenant_id, route.provider
                                  ORDER BY pending.available_at, pending.id) AS lane_rank
        FROM {table} AS pending
        LEFT JOIN chat_sessions AS destination
               ON pending.destination_kind = 'im' AND destination.id = pending.destination_id
        LEFT JOIN route ON route.alias = lower(
            replace(btrim(destination.source_channel COLLATE "C", %(blank)s), '\N{KELVIN SIGN}', 'k')
        )
        LEFT JOIN allowance ON allowance.provider = route.provider
        WHERE {_due("pending")}
          AND allowance.free IS DISTINCT FROM 0
          AND {_source_completed("pending")}
    ), slotted AS (
        SELECT lanes.*, row_number() OVER (PARTITION BY lanes.provider
                                           ORDER BY lanes.lane_rank, lanes.available_at, lanes.id) AS provider_rank
        FROM lanes
    ), ranked AS (
        SELECT slotted.id, slotted.available_at, slotted.provider,
               row_number() OVER (PARTITION BY slotted.tenant_id
                                  ORDER BY slotted.available_at, slotted.id) AS tenant_rank
        FROM slotted
        WHERE slotted.free IS NULL OR slotted.provider_rank <= slotted.free
    ), due AS (
        SELECT candidate.id, ranked.provider FROM {table} AS candidate
        JOIN ranked ON ranked.id = candidate.id
        WHERE ranked.tenant_rank <= %(per_tenant_limit)s AND {_due("candidate")}
        ORDER BY ranked.tenant_rank, ranked.available_at, ranked.id
        LIMIT %(limit)s FOR UPDATE OF candidate SKIP LOCKED
    )
    UPDATE {table} AS delivery
    SET claim_token = gen_random_uuid(),
        lease_expires_at = %(lease_expires_at)s,
        attempts = delivery.attempts + 1
    FROM due WHERE delivery.id = due.id
    RETURNING {returning}, due.provider AS provider_key"""
