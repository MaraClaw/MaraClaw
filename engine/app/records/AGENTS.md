# app/records

Plain `@dataclass(slots=True)` rows for the psycopg layer. **Not** ORM models.

- Build via `from_row(dict)` from `DbConnection.fetch*`.
- Pydantic DTO exceptions are frozen, non-row shapes: `AgentSetupStatus` / `AgentSetupInputs` (`agent_setup.py`), `ChatAttachment` (`chat_attachment.py`, strict, `extra="forbid"`), `OutboundTarget` / `OutboundChunk` / `OutboundPlan` (`outbound_plan.py`, persisted credential-free provider payloads), `DiscordAttachment` / `DiscordIntakeEvent` / `StoredMedia` / `SkippedMedia` (`discord_intake.py`, the token-free JSON of a Discord intake row), `DingTalkDescriptor` / `DingTalkIntakeEvent` and its own `StoredMedia` / `SkippedMedia` / `MissingMedia` (`dingtalk_intake.py`, the secret-free JSON of a DingTalk intake row) and `PersonalRoute` (`whatsapp_personal.py`). Many records also validate literal columns with a module-level `TypeAdapter`; do not add `BaseModel` to a row record just for that.
- `PersonalRoute.external_id()` packs routing fences into `chat_sessions.external_conv_id` (`VARCHAR(200)`) and raises `PersonalRouteError` (`oversize`, `ambiguous_account`) instead of truncating. Earlier prefixed-JSON routes stay decodable.
- `ChannelStreamAuthority` (`channel_authority.py`) is the stored view of a `channel_configs` row a stream source derives from: its secrets stay sealed bytes and it is only compared or hashed (`stream_marker`), never used as a credential. `LoadedChannelStream` pairs it with the opened `ChannelConfigRecord` read by the same statement.
- Persist only through DAOs. In-memory slot updates are not auto-saved.
- `TenantRecord.tier` is required (no default) and parsed in `from_row`; the tenant Redis snapshot (`core/tenant_cache.py`) carries it and treats a snapshot without a known tier as a miss. `TenantRecord.phone` is optional (`None` for the seeded system organizations) and rides the same snapshot.
- `UserRecord` is a **tenant membership** (may have `tenant_id=None` for genesis platform admin). Login credentials live on `IdentityRecord`.
- `is_platform_admin` is `role == UserRole.PLATFORM_ADMIN` **or** loaded `identity.is_platform_admin`.
- `UserRecord` has no `membership_generation`: the session revocation counter is read from SQL only (`user_dao.get_membership_generation` / `get_generations`, or beside the record in `FreshPrincipal` for chat authorization), never from a record or the session snapshot.
- `must_change_password` is proxied from the loaded identity (genesis platform/org admins). Bare `user_dao.get()` does not join identity - force-change always appears false; use `get_with_identity` / `load_user_from_access_token`.
- `IdentityRecord` columns include `must_change_password`, defined only in the fresh-only `scripts/schema_baseline.sql`; there is no bootstrap patch or upgrade backfill. Keep DAO join column lists (`identity_dao`, `user_dao._IDENTITY_COLUMNS`) in sync when adding identity fields.
- `OrgDepartmentRecord` is frozen and represents the org department directory.
- `WeChatPollState` (`wechat_poll.py`) is a frozen projection of one `channel_configs` row, not the row: `channel_config_dao.poll_state` builds it with the bot token opened (`token` stays out of `repr`). `ChannelConfigRecord.login_generation` is the plain-text column every WeChat poll write is fenced on.
- Shared `OrgMemberRecord` retains identity/contact/profile fields and relationship references, without provider-sync `department_id`, `department_path` or `synced_at` fields.
- Use `record_factory = staticmethod(Foo.from_row)` if `BaseDAO.create` should apply dataclass defaults. Plain-function factories skip defaults (`UserDAO` `_user_record_from_row`, `SkillDAO` `_skill_from_row`).
- `ApprovalRequestRecord.execution_outcome` is what is proven about an approved call, apart from the decision: `__post_init__` reads an approval without one (a row decided before it was recorded) as `unknown`, never a success, and a pending or rejected request has none. `public_details` is the projection every surface shows: the `args`, `arguments` and `execution_args` summaries stay private, open fields stay.
- Do not import SQLAlchemy. Do not put secrets on records that get dumped to API responses.
