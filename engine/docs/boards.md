# Kanban boards

Per-company Kanban boards with drag-and-drop tickets, `@` mentions of people and agents, and agents that act on a ticket they are mentioned on. Behavior truth is the engine; `web-a` creates boards and names board admins, `web-e` is where members work on them.

## Switch and tiers

- **Switch.** `tenants.boards_enabled BOOLEAN NOT NULL DEFAULT false`. A platform admin turns it on or off per company with `GET|PUT /api/admin/companies/{company_id}/boards` (`{ enabled }`, audit `tenant.boards_toggle`, written even when the value is unchanged). Turning it off keeps every board. `TenantOut.boards_enabled` carries it to the apps.
- **Off means closed.** Every board route except the status read `GET /api/boards` answers **403** `boards_disabled`; the status read answers with `enabled: false` so a client can show why.
- **Tier caps.** `OrganizationPlanId.board_limit` in `app/records/organization_plan.py` is the only place the numbers live: Pro 2, Max 3, Ultra 5. Organizations flagged `is_system` get the same literal cap; they are not exempt. Creating past the cap is **409** `board_limit_reached` with `{ limit, used }`; the check runs under the tenant lock, so concurrent creates cannot exceed it.
- **Existing databases.** `scripts/schema_baseline.sql` creates the board tables on boot, and a guarded `DO` block right after `CREATE TABLE tenants` adds `tenants.boards_enabled` to a database whose `tenants` table predates it (`BOOLEAN NOT NULL DEFAULT false`, a constant default, so nothing is rewritten and every existing company starts with boards off). `bootstrap_db` runs it on every start, so no manual `ALTER TABLE` is needed; a rerun finds the column in the catalog and takes no lock. `tests/test_bootstrap_postgres.py` proves rows are kept, the definition matches the fresh one and a switch a platform admin already turned on survives a rerun.

- **Upgrade to ticket keys.** A guarded `DO` block after `CREATE TABLE board_tickets` gives the boards and tickets of an older database their keys, numbers, types and priorities (below). Release in this order: stop the older engine processes, start the new engine (it upgrades the schema), then release the web apps. An older engine on the new schema still reads and edits, but its board and ticket creates fail with a 500, because it writes no key or number. A newer web app on an older engine cannot read the board list, because it requires `key`. Roll back in the opposite order: the web apps first.

## Keys, types and priorities

- **A ticket's name** is its board's `key` and its `number`, ROAD-12. The answers carry the two apart (`BoardOut.key`, `number` on every ticket) and the client joins them.
- **Board key.** `services/board_keys.py` makes it from the name when the board is created: the first four Latin letters, without accents and in capitals (`Lộ trình` is `LOTR`), or `BOARD` when the name has none. A key another board of the company uses gets the smallest free number from 2 (`ROAD2`). It cannot be edited and stays when the board is renamed; a deleted board's key is free again.
- **Ticket number.** Counts from 1 on each board. `boards.last_ticket_number` holds the last one given out, taken under the board row, so a deleted ticket's number is never used again and a refused or repeated create uses none.
- **Type** is `task` (default), `bug` or `story`; **priority** is `highest`, `high`, `medium` (default), `low` or `lowest`. Create and patch take both as optional fields; null is a 422.
- **Existing databases.** The upgrade gives each company's boards their keys oldest first, by the same rule in SQL (`tests/test_board_keys_upgrade_postgres.py` holds the two equal), and numbers a board's tickets in the order they were written. Every existing ticket becomes a medium task. No version or `updated_at` moves.

## Who may do what

One predicate (`services/board_access.py`) decides every route. A person who cannot reach a board gets the **404** a missing board gets; another company's board is indistinguishable from none.

| Action | Org admin | Board admin | Board member | Platform admin |
|---|---|---|---|---|
| List / read boards | Every board of the company | Boards they are on | Boards they are on | **403** `platform_admin_no_content` |
| Create, rename, delete a board; replace its admins (`PUT .../admins`) | Yes | **403** | **403** | No |
| Add or remove members, define columns, read member candidates | Yes | Yes (cannot remove an admin row: **403** `board_admin_protected`) | Read members and columns only | No |
| Create, read, edit, move tickets; comment | Yes | Yes | Yes | No |
| Delete a ticket | Any | Any | Own only | No |
| Edit a comment | Own | Own | Own | No |
| Delete a comment | Any | Any | Own only | No |

An organization admin is a superset of board admin on every board of the company, member or not. Platform admins never read board content. Leaving or being moved out of a company releases the user's board rows in the old company (`dao/board_release_sql.py`).

## HTTP surface

Routers: `app/api/boards.py` (includes `board_members.py`, `board_mentions.py`, `board_tickets.py`), all under `/api`.

| Area | Routes |
|---|---|
| Boards | `GET /boards` (`{ enabled, limit, used, items }`), `POST /boards`, `GET\|PATCH\|DELETE /boards/{id}` |
| People | `GET\|POST /boards/{id}/members`, `DELETE /boards/{id}/members/{user_id}`, `PUT /boards/{id}/admins`, `GET /boards/{id}/member-candidates` |
| Columns | `GET\|POST /boards/{id}/columns`, `PATCH\|DELETE /boards/{id}/columns/{column_id}` (`?move_to=` re-homes tickets) |
| Poll | `GET /boards/{id}/version` (one cheap read, no lock) |
| Tickets | `GET /boards/{id}/columns/{column_id}/tickets` (keyset, default 50, max 100, carries `board_version`), `POST /boards/{id}/tickets`, `GET\|PATCH\|DELETE /boards/{id}/tickets/{ticket_id}`, `POST .../tickets/{ticket_id}/move` |
| Comments | `GET\|POST .../tickets/{ticket_id}/comments`, `PATCH\|DELETE .../comments/{comment_id}` |
| Mentions | `GET /boards/{id}/mention-candidates?q=&kind=user\|agent\|all` |

Response models are all `Board`-prefixed in OpenAPI. A model name another module already uses makes FastAPI emit `app__schemas__...` and the contract codegen refuses it. Web clients must write every `apiRequest` path as a literal ending in whole `encodeURIComponent(...)` segments, with no path or spread helpers (`tests/test_client_route_resolution.py` scans them).

Typed refusals carry `{ code }`: 403 `boards_disabled`, `platform_admin_no_content`, `board_admin_protected`; 409 `board_limit_reached`, `board_name_taken`, `board_member_limit_reached`, `column_limit_reached`, `column_name_taken`, `column_not_empty`, `ticket_limit_reached`, `ticket_id_taken`, `comment_id_taken`, `ticket_version_conflict`, `position_conflict`; 422 `invalid_board_user`, `invalid_after_column`, `invalid_move_target`, `invalid_column`, `invalid_after_ticket`, `invalid_assignee`, `invalid_mention`, `too_many_mentions`.

## Ordering, versions and writes

- **Server-side keys.** Tickets carry a fractional position key made from the neighbours' keys. Clients send neighbour ids (`after_id`), never keys. A key past 32 characters renumbers its column inside the same transaction.
- **Create `after_id`.** Absent = bottom, `null` = top, an id = right after it. Move bodies are `{ to_column_id, after_id | null, expected_version }`.
- **Idempotency.** Creates and comments carry a client uuid: an identical repeat is 200, a different body under the same id is 409. A move whose ticket already sits in the requested place answers 200 with no version bump; a stale `expected_version` is **409** `ticket_version_conflict` with the current ticket.
- **Board version.** `boards.version` moves on every write to the board or anything on it (except a user's release on leaving the company). Clients poll `GET /version` every 10-15 s and refetch the loaded pages when it changes; there is no push channel.
- **Lock order.** Tenant, user and agent locks first, then the board row, then the ticket row (`services/board_writes.py`). A company move takes a user lock and then wants board rows, so a write that took the board row first could deadlock with it.
- **Saturated load.** All writes to one board serialize on its row (about 220 moves/s). Measured twice with 20 movers on a 5,000-ticket board, 0 errors and no duplicate positions in every run. On the in-process app (service layer, 30-connection pool): paced load (each mover thinks 0-200 ms, about 170 moves/s) p95 22 ms, no think time p95 242 ms. Over HTTP against a live engine on a busy laptop: paced p95 15-16 ms, no think time p95 169 ms at about 300 moves/s. The 50 ms target was set for the paced load; the saturated figure is above it.

## Mentions

`mentions: [{ kind: user|agent, id }]` ride on ticket create/patch and comment create/patch; the server validates and never parses `@` text. At most 20 distinct refs per text (**422** `too_many_mentions`; the raw list is capped at 100). People must reach the board; agents must be visible to the author and in the same company. People newly mentioned get a `MENTION` notification linking `/app/boards/{board_id}?ticket={ticket_id}`; agents are never notified, they are dispatched.

## Agents acting on a ticket

An `@agent` mention queues work, in the same transaction as the mention ledger row, in `board_agent_dispatches` (one active row per mention source and agent). The `board_dispatch` worker pass (`services/board_dispatch_worker.py`, registered in `runtime/lifecycle.py`) claims one row at a time under a 300 s lease, at most 3 attempts (retries after 30 s, 2 min).

Before any model call it re-authorizes from fresh reads and ends the row `skipped` with a fixed text otherwise: boards on; ticket and board exist; the agent exists, is in the board's company and is not a system agent; a mention of it still stands on that ticket; **the dispatch's own mentioner** is still an active member of the company who reaches the board and may `use` the agent; and the agent has run fewer than 50 non-skipped dispatches in the last 24 hours (the 51st skips). Every `skipped` or `failed` row sends the mentioner one `SYSTEM_ALERT` notification with that fixed text.

The run is an engine-run one-shot (`run_agent_oneshot`), never a guest turn: no gateway router, no skill. Its prompt is fixed text plus the ticket id; ticket text reaches the model only through `board_get_ticket`, inside an escaped `<board-data>` envelope that says it is data. It is offered exactly four tools (`BoardToolName`): `board_get_ticket`, `board_add_comment`, `board_move_ticket`, `board_update_ticket` (title, description, type and priority, at least one of them). They are seeded `is_default` with `config.oneshot_only`, which keeps them out of every other catalog (`include_oneshot_only` on `get_agent_tools_for_llm`; hidden from the per-agent tool lists; `PUT /api/tools/agents/{id}` refuses them with 422). The observer pins the dispatch's ticket, refuses everything else, and aborts after 12 calls.

Each tool call re-checks the grant (`services/board_agent_access.py`). In an engine-run loop the tool context's `user_id` is the agent's creator, never authority. Agent comments and edits process no mentions, so an agent cannot start another agent, and they never set an assignee.

A write is recorded on the row before it runs and confirmed from the tool's own success sentence. A row that began a write is never run again: all confirmed settles `done`, an unknown outcome settles `failed` ("It may have run, so it was not retried"). A run that wrote nothing is retried until its attempts are spent. A company with no model for the agent shows as a generic failure after the retries, because `run_agent_oneshot` turns exceptions into a failed outcome.

## Limits

| Limit | Value | Source |
|---|---|---|
| Boards per company | 2 / 3 / 5 (Pro / Max / Ultra) | `OrganizationPlanId.board_limit` |
| Columns per board | 20 | `MAX_COLUMNS_PER_BOARD` |
| Tickets per board | 5,000 | `MAX_TICKETS_PER_BOARD` |
| People per board | 200 | `MAX_MEMBERS_PER_BOARD` |
| Mentions per text | 20 | `MAX_MENTIONS_PER_TEXT` |
| Agent dispatches per agent per day | 50 | `MAX_AGENT_DISPATCHES_PER_DAY` |
| Name / title / description / comment | 100 / 200 / 10,000 / 4,000 characters | `app/core/domain/boards.py` |

## Known limits

- Removing a member clears their assignee rows but does not bump ticket versions.
- Deleting a ticket answers 204 without a board version, so a client refreshes once more after a delete.
- No index leads with `board_mentions.target_id` (deleting an agent scans) or with `tenant_id` on `board_columns` and `board_members`.
- `migrate_agent` leaves board mentions in the old company; the grant rule then refuses the agent there.
- A board whose only admin member leaves has no admin member; organization admins still manage it.
- An agent's edit of a description leaves the mention ledger as it was.
- Editing a description re-checks every mention it carries against the editor, not only the new ones. A person who has since left the board, or an agent the editor may not see, makes the save a 422 `invalid_mention` until that `@name` is removed from the text.
- The four board tools are kept from other runs by what a run is offered, not by a check when a tool runs: `llm/caller.py` drops the allowed-tool list and `heartbeat.py` runs any tool name a model sends. A heartbeat or trigger run that sent a board tool name with a ticket it is mentioned on would be judged by `agent_grant` alone, without the dispatch observer's ticket pin, call cap and daily budget.
- `execute_tool` logs the first 100 characters of each argument and the first 300 of each result in the agent's activity log, so excerpts of board tool calls (ticket ids, comment text) show to anyone who may use the agent through `GET /api/agents/{id}/activity`.

## Update triggers

Track `app/api/boards.py`, `board_members.py`, `board_mentions.py`, `board_tickets.py`, `app/services/board_*.py`, `app/dao/board_*.py`, `app/core/domain/boards.py`, `app/records/organization_plan.py` (`board_limit`), the board tables in `scripts/schema_baseline.sql` and `app/services/tool_definitions/board.py`.