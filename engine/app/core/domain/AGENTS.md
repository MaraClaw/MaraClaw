# app/core/domain

Canonical closed engine values, grouped by owning domain. Parent: `../AGENTS.md`.

Domain modules import only the standard library; `__init__.py` contains only a docstring. No records, DAOs, schemas, settings or I/O. Keep them that way so `app.records`, `app.core`, `app.schemas`, `app.dao` and `scripts/` can all import them without cycles.

## Modules

| File | Exports | Stored or wire mirror |
|---|---|---|
| `users.py` | `UserRole` | `user_role_enum` |
| `agents.py` | `AgentStatus`, `AgentType`, `PermissionAccessLevel`, `AgentAccessReason`, `AgentAccessDecision`, `CompanyAccessLevel`, `AgentSharingMode`, `PermissionGrantScope`, `AgentPermissionScope` | `agent_status_enum`, `permission_scope_enum`; `agent_type`, `access_mode`, `company_access_level`, `access_level` are `VARCHAR` |
| `channels.py` | `ChannelType` | `channel_type_enum` |
| `activity.py` | `ActivityAction` | `activity_action_enum` |
| `approvals.py` | `ApprovalAction`, `ApprovalStatus`, `ApprovalExecutionOutcome` | `approval_status_enum`; `approval_requests.execution_outcome` is a `VARCHAR(16)` with a `CHECK` on the four values (`unknown` is the claim's marker; `NULL` is a pending or rejected request, or an approval decided before it was recorded, which the record reads as `unknown`) |
| `notifications.py` | `BroadcastJobStatus` | `broadcast_jobs.status` check in `scripts/schema_baseline.sql`; registered in `scripts/api_contract_registry.py` |
| `tasks.py` | `TaskType`, `TaskStatus`, `TaskPriority` | `task_type_enum`, `task_status_enum`, `task_priority_enum` |
| `triggers.py` | `TriggerExecutionStatus` | `trigger_executions.status` |
| `gateway.py` | `GatewayMessageStatus` | `gateway_messages.status` is `VARCHAR(20)` with no `CHECK`; DAO SQL and the partial indexes in `scripts/schema_baseline.sql` spell the three literals, keep them in step |
| `focus.py` | `FocusStatus`, `FocusKind` | `agent_focus_items.status` / `kind` |
| `okr.py` | `PeriodFrequency`, `KeyResultStatus`, `MemberType`, `CollectionTargetKind`, `CollectionDeliveryStatus` | OKR period and key-result rows; `member_daily_reports.member_type` is `VARCHAR(20)` with no `CHECK`: the report route and the `upsert_member_daily_report` tool refuse any other value before they write, while the record keeps `str`, because a row filed before that check may hold other text and must not fail its day's page; the roster SQL in `dao/okr_dao.py` spells both literals; `okr_collection_deliveries` and `okr_manual_collection_deliveries` `target_kind` / `status` checks in `scripts/schema_baseline.sql` (the last two enums are not registered in the API contract) |
| `documents.py` | `DocumentScope`, `DocumentType`, `DocumentOcrState` | `document_ocr_jobs.scope` and `state` checks in `scripts/schema_baseline.sql`; `DocumentType` is also the `kind` of the document previews returned by `api/files.py`; not registered in the API contract |
| `avatars.py` | `AgentAvatar`, `UserAvatar` (the built-in avatars; `for_id` of their base `BuiltinAvatar` is the one a new owner gets) | `agents.avatar_url` and `users.avatar_url` hold the address, not the name; one drawing per member in `app/assets/agent_avatars/` and `user_avatars/`, a name never in both, and the once-only backfill in `scripts/schema_baseline.sql` repeats the names in this order |
| `agent_sections.py` | `AGENT_SECTION_IDS`, `DEFAULT_HIDDEN_AGENT_SECTIONS` (used until a company saves a choice), `canonical_agent_sections` | Member agent page sections a platform admin can hide per company; stored in `tenants.im_config["hidden_agent_sections"]`, not an enum |
| `boards.py` | `BoardRole`, `BoardAccess` (what the board access rule answers; the `role` of a board on the wire), `BoardTicketType`, `BoardTicketPriority` (the most urgent first), `BoardMentionKind`, `BoardCommentAuthorKind`, `BoardDispatchState`, `BoardToolName` (the four agent tool names), and the board limits (`MAX_*_PER_BOARD`, `MAX_MENTIONS_PER_TEXT`, `MAX_AGENT_DISPATCHES_PER_DAY`, the name, title, description and comment length bounds, `POSITION_REBALANCE_LENGTH`) | The role, ticket type, ticket priority, mention-kind, author-kind and dispatch-state checks of the board tables in `scripts/schema_baseline.sql`; not registered in the API contract. The per-tier board cap is not here: it is `OrganizationPlanId.board_limit` |

## Shared and easy to confuse

- Use `UserRole` for membership records, session snapshots, role checks, assignments, `require_role(...)` and DAO predicates. The `create_access_token` claim and historical `AdminAuditLogRecord.actor_role` can include other values. `UserRoleResponse.role` is an open acknowledgement, not an assignment: it must round-trip future role names. The legacy `super_admin` checks in `api/files.py` are not another membership role. `security.ROLE_HIERARCHY` ranks all four members, lowest privilege first; `tests/test_domain_enums.py` fails when a role is added without ranking it.
- `AgentPermissionScope` is a legacy HTTP sharing selector (`company` / `user` / `custom`, where `user` means private). `AgentSharingMode` (`company` / `private` / `custom`) is the stored `access_mode`. `PermissionGrantScope` (`company` / `department` / `user`) is the permission-row grant scope. Convert at the boundary; never substitute one for another.
- `CompanyAccessLevel` is `PermissionAccessLevel | ""`. The empty string is the sealed-transfer sentinel that means no company access; do not collapse it to `use` or `manage`.
- `ChannelType` is the persisted `channel_configs.channel_type`. The provider registry (`services/channels/types.py` `ChannelKind`) wraps it with an `outbound_key` (for example `teams` for `microsoft_teams`), aliases and transport flags; those are not enum values. `atlassian` is a stored type too, but is a `skill_only` channel.
- `ActivityAction` is a closed set, distinct from open-ended audit action names (`audit_logger`, `admin_audit`).
- `MemberType` (`user` / `agent`) names whose daily report a row is. `CollectionTargetKind` (`member` / `agent`) names whom a collection reminds; never substitute one for the other.
- `FocusKind` is closed, but focus `source` stays a free string by design.
- `AgentType` has one member (`openclaw`); the column defaults to the same value.
- `BoardRole` (`admin` / `member`) is a per-board attribute, never a `UserRole`: an organization admin reaches every board of the organization without holding one. `BoardAccess` (`org_admin`, `board_admin`, `board_member`) is what `services/board_access.board_access` answers for one person on one board; it is derived, never stored.

## Changing a value

- A new or renamed member mirrors into every place in the table: the Postgres `CREATE TYPE` (or `CHECK`/default) in `scripts/schema_baseline.sql`, every `Enum(str_from_row(...))` decode in `records/`, and the routes and schemas that type it. Editing a fresh definition does not alter an existing database; guarded legacy upgrades are explicitly listed in `../../scripts/AGENTS.md`.
- `scripts/api_contract_registry.py` `ENUM_TYPES` registers every enum here except `PeriodFrequency`, `CollectionTargetKind`, `CollectionDeliveryStatus`, `DocumentScope`, `DocumentType`, `DocumentOcrState`, the `boards.py` enums (until a board response model types them) and `GatewayMessageStatus` (the only schema typing it, the gateway-messages route response, is outside the contract closure). Adding a member changes `contracts/api-contract.json` and the generated frontend validators; refresh and check them as described in `contracts/README.md`.
- Decoding records with `Enum(value)` raises `ValueError` on an unknown stored value. Treat a rejected row as a schema/baseline mismatch, not something to coerce.
- A new channel: add `ChannelType` and `channel_type_enum` together, then follow the registry steps in `services/channels/AGENTS.md`.

## Tests

- No test file targets this package directly. `tests/test_api_contract_export.py` asserts each registered enum's exported values equal its members; record-decoding tests cover the rest. After a value change run those first, then the owning area's tests.
