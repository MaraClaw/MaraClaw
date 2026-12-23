# app/schemas

Pydantic request/response models live here. Focused modules sit beside the large shared `schemas.py` grab bag. The empty `__init__.py` has no package-level re-exports. Import from the owning module.

## Pydantic Rules

- Use Pydantic v2 style: `model_config`, not an inner `Config` class.
- Use `Field(default_factory=...)` for mutable defaults.
- Keep output models from exposing encrypted API keys, cookies, provider secrets, password hashes, or plaintext credential fields.

## Placement

- Focused modules group by owner. Domain request/response: `okr`, `department`, `board`, `board_members`, `board_mentions`, `company_admission`, `company_transfer`, `transfer_policy`, `agent_*` (credential, deletion request, lifecycle, ownership transfer, setup MCP), `openclaw_updates`, `schedule_*`, `trigger_execution`, `tenant_email`, `whatsapp_personal`, `admin_audit`, `admin_metrics`. Audience-split projections: `member_auth` (end-user) beside shared auth DTOs, and the `*_response*` families (`activity`, `auth`, `notification`, `channel`, `collaboration_*`, `content_*`, `operator_*`, `organization_*`). Sockets: `chat_wire.py` owns the closed chat event contract. Reuse a nearby module before opening a new one.
- OKR HTTP models live in `okr.py` (imported by `app/api/okr.py`).
- Org department HTTP models live in `department.py`, not `schemas.py`. Provider directory sync is retired; relationship responses retain `department_path` as an empty string, not a provider hierarchy.
- Board HTTP models (the name a board is created or renamed with, a board, the status read) live in `board.py`; the platform admin's boards switch (`CompanyBoards`) sits in `admin_companies.py` beside the agent sections. The bodies and pages of a board's people and columns (`BoardAdminsSet`, `BoardMemberAdd`, `BoardMemberOut`, `BoardMembersPageOut`, `BoardCandidatesPageOut`, `BoardColumnCreate`, `BoardColumnPatch`, `BoardColumnOut`, `BoardColumnsOut`) live in `board_members.py`: the bodies forbid extra fields, so a `role` on an add is 422, and a column patch needs a name or an `after_id`. The mention ref a ticket or comment body carries (`MentionRefIn`) and the candidates picker's query and page (`MentionKindFilter`, `MentionCandidatesOut`, its limits) live in `board_mentions.py`.
- Board ticket and comment HTTP models live in `board_tickets.py`: the bodies (`BoardTicketCreate`, `BoardTicketPatch`, `BoardTicketMove`, `BoardCommentCreate`, `BoardCommentPatch`) forbid extra fields, a title and a comment body arrive trimmed, and a text with a NUL is refused there because PostgreSQL text cannot hold it. `BoardTicketCreate.after_id` tells absent (bottom) from null (top) through `model_fields_set`; `BoardTicketPatch` needs `expected_version` and one of `title`, `description`, `type`, `priority`, `assignee_id` (null clears the assignee, a null in any other field and `mentions` without `description` are refused); the raw `mentions` list is bounded at `MAX_RAW_MENTIONS` (100) because the service's 20-distinct cap is the typed 422. The answers are `BoardTicketCardOut` (a column's card: no description, no mentions), `BoardTicketOut`, `BoardTicketMoveOut`, `BoardTicketsPageOut` (with the `board_version` the page was read at), `BoardVersionOut`, `BoardCommentOut` (`updated_at` is the last edit or the creation, `edited` says which) and `BoardCommentsPageOut`; a ticket's position key is in none of them. `BoardTicketWriteOut` and `BoardCommentWriteOut` are the ticket and the comment plus the `board_version` the write moved the board to, built as `model_validate({**out.model_dump(), "board_version": v})`: a `**model_dump()` splat is `Any` to basedpyright.
- `schemas.py` is already a cross-domain grab bag. Do not add unrelated schemas to it by default.
- Prefer a domain module when adding a coherent new group of schemas, then re-export only if an existing import surface needs it.
- Endpoint-only request models may remain local to the route module when they are not reused.

## Naming

- Keep `Create`, `Update`, and `Out`/`Response` suffixes aligned with nearby models.
- Make tenant/admin-sensitive response names explicit when the same domain has user and admin views.
- Any HTTP model or `chat_wire.py` change alters the checked `contracts/api-contract.json` (full OpenAPI plus contract registry). Refresh it with `uv run python -m scripts.export_api_contracts` from `engine/`; `--check` is the freshness gate.

## Auth / admin contract notes

- `TokenResponse`, `AuthUser`, and `IdentityOut` expose `must_change_password` for first-login force-change UX (web-a and other clients).
- Do not put `password_hash` or env bootstrap secrets on any Out model.
- Company create request/response for platform admin lives on `app/api/admin.py` (`POST /admin/companies`) and `app/api/tenants.py` (`POST /tenants`) models (`tier` + `phone` + `admin_email` / `admin_password` in, `org_admin_email` + `must_change_password` out; `tier` is a required `OrganizationPlanId` with no default; `phone` is the shared `PhoneNumber` from `phone.py`, also on `OrganizationAdmissionQuoteRequest` (the public quote request, with a required `billing: OrganizationBillingCycle`; the quote response, `OrganizationAdmissionQuoteTerms` and the acknowledgment live in `organization_admission.py` too): international input, compact E.164 out, contract `maxLength` 16 + pattern; `CompanyStats.tier` and `TenantOut.tier` are required, read from `tenants.tier`; `CompanyStats.phone` is nullable, read from `tenants.phone`, and `TenantOut` has none). Shared write path is `app/services/tenant_provisioning.py`. Keep `docs/admin-apis.md` aligned when those change.
