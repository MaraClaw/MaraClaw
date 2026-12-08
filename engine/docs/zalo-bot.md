# Zalo Bot Platform: SDK and setup

MaraClaw's `zalo_bot` connector uses a **Zalo Bot Platform token** to receive and reply to linked members' private text messages. It is separate from `zalo_personal` (Personal QR login with `zca-js`) and does not use the Zalo Official Account messaging API. Both MaraClaw connectors can be configured on the same agent. There is no Bot Platform setup screen; use the engine API below.

## SDK source and compatibility

MaraClaw builds its [own copy of the MIT-licensed SDK](../connectors/zalo_bot/vendor/zalo-bot-js/UPSTREAM.md) from the complete KaiyoDev `src/` tree. The pinned `main` commit is also the commit named by the [npm 0.2.3 release](https://registry.npmjs.org/zalo-bot-js/0.2.3); the engine no longer installs that package. The connector's runtime has no npm dependencies. The supported wire contract was checked against [Zalo's official API documentation](https://bot.zaloplatforms.com/en/docs/call-api/) on December 8, 2026 without a real bot token.

| Finding | Integration decision |
| --- | --- |
| The SDK targets CommonJS. | Compile the vendored source and the connector with the engine's Node toolchain. |
| The original SDK default was `bot-api.zapps.me`; the official [`getMe`](https://bot.zaloplatforms.com/en/docs/apis/getMe/) and [`sendMessage`](https://bot.zaloplatforms.com/en/docs/apis/sendMessage/) examples use `bot-api.zaloplatforms.com`. | The vendored default uses the documented official HTTPS origin. Input cannot choose the origin, and redirects are refused. |
| Zalo's [JSON error codes](https://bot.zaloplatforms.com/en/docs/error-code/) are distinct from HTTP status. `401` indicates invalid or expired credentials; `403` and `503` indicate temporary service trouble; `429` is monthly message quota exhaustion. | Setup distinguishes a bad token from provider unavailability. The relay may retry temporary failures; invalid destinations, send permission or content refusals, and documented monthly quota exhaustion end the current reply. The bridge does not expose raw provider error text. |
| The SDK unwraps `result` after HTTP success without requiring `ok: true`. It can synthesize a send ID when a provider response lacks one, and initialization errors can include the token. | Call `getMe` and `sendMessage` directly over a bounded SDK transport. Require `ok: true` and the corresponding real provider ID. The bridge makes one attempt and returns no raw errors. |
| [`getUpdates`](https://bot.zaloplatforms.com/en/docs/apis/getUpdates/) and webhooks are mutually exclusive; Zalo recommends HTTPS webhooks for production. [`setWebhook`](https://bot.zaloplatforms.com/en/docs/apis/setWebhook/) saves the URL even if its verification probe fails. | Accept callbacks in FastAPI instead of adding a poller. Save the local configuration first, register the URL with Zalo explicitly, then verify delivery. |
| A [private webhook](https://bot.zaloplatforms.com/en/docs/webhook/) provides an opaque `from.id` for the sender and a distinct `chat.id` for replies. [`sendMessage`](https://bot.zaloplatforms.com/en/docs/apis/sendMessage/) takes plain text of up to 2,000 characters and consumes the bot's send quota. | Bind senders using the sender ID and reply only to the stored chat ID; preserve opaque IDs rather than parsing them as numbers. Use the existing durable relay, split long replies, and do not offer proactive sends. |
| The [vendored locale resolver](../connectors/zalo_bot/vendor/zalo-bot-js/src/i18n/runtime.ts) defaults to `vi` and accepts `en`. | Engine SDK processes default to Vietnamese. Set the engine process environment variable `ZALO_BOT_LANG=en` to override the SDK locale. This does not translate incoming text or set the agent's reply language. |

## Configure an agent

1. Run the engine bootstrap first. Fresh schemas include Bot support. If the database already has `zalo-bot`, follow the [Zalo connector upgrade](channels.md#upgrade-existing-zalo-connectors); bootstrap renames that value and retains its data. If it has **neither** Bot label, add support during the maintenance window by running `ALTER TYPE channel_type_enum ADD VALUE IF NOT EXISTS 'zalo_bot';` as a standalone committed statement **before** bootstrap. Bootstrap then installs the unique bot-account index and updates sender-link checks before any engine writer starts. PostgreSQL [cannot use a newly added value](https://www.postgresql.org/docs/current/sql-altertype.html) to build that index until the transaction commits.
2. Set engine `PUBLIC_BASE_URL` to the real external HTTPS origin, and route its `/api` traffic to the engine. Create a bot in [Zalo Bot Manager](https://bot.zaloplatforms.com/en/docs/create-bot/) and keep the issued token private. Generate a new random webhook secret, for example with `openssl rand -hex 32`. Do not reuse the secret across bots.
3. As the agent creator, `POST /api/agents/{agent_id}/zalo_bot-channel` with JSON `{"bot_token":"<bot token>","webhook_secret":"<random secret>"}`. The engine verifies the token with `getMe` before saving encrypted credentials. `GET` on the same path returns the public bot account ID and masked credentials. A given Bot Platform account can be configured only once per MaraClaw database. `is_configured` is local state; it does not verify Zalo's callback delivery.
4. As the creator, `GET /api/agents/{agent_id}/zalo_bot-channel/webhook-url`. Register that exact URL with Zalo's [`setWebhook`](https://bot.zaloplatforms.com/en/docs/apis/setWebhook/) using the same `secret_token`. Check `result.verification.ok`, or call [`testWebhook`](https://bot.zaloplatforms.com/en/docs/apis/testWebhook/) and check `result.ok`. Outer `ok: true` alone does not prove reachability.
5. Each member needs `use` or `manage` access to the agent. As that member, `POST /api/agents/{agent_id}/channel-links/zalo_bot/code` and send `/link CODE` in the bot's private chat before the code expires. Confirm with `GET /api/agents/{agent_id}/channel-links/zalo_bot`; the link command does not send a chat response. Then send a private text message. `DELETE` on the link status path removes that member's binding.

Use the same setup POST to rotate credentials. If the bot account changes, the webhook URL changes, the old URL stops accepting events, and members must link again. Update the provider webhook and test it after rotation. `DELETE /api/agents/{agent_id}/zalo_bot-channel` removes local configuration and bindings; separately remove the provider registration with [`deleteWebhook`](https://bot.zaloplatforms.com/en/docs/apis/deleteWebhook/).

An existing registration on `/api/channel/zalo-bot/{config_id}/bot-{account_id}/webhook` still works after upgrade. The setup API returns only the `/api/channel/zalo_bot/...` URL; use that for new registrations.

## Delivery and limits

The webhook checks `X-Bot-Api-Secret-Token` before reading the bounded body. Of authenticated callbacks, only ordinary private `message.text.received` events from linked humans reach the [native acceptance transaction](../app/services/channels/submissions.py). That transaction holds the current config check, sender authorization, receipt, quota and queue write together. The [report relay](../app/services/gateway_report_relay.py) sends text only back to the originating Bot chat, and rechecks the member and bot before delivery. Unbound messages, bot echoes, and non-text events are ignored. The connector does not support groups, media, polling, keyboards, or proactive sends.

The service acknowledges authenticated empty callbacks and JSON objects without a supported event name. Zalo documents that its webhook probe expects a successful HTTP status, but does not publish the exact probe body or Bot Platform retry schedule. Test each deployed callback with Zalo; do not assume Official Account retry rules apply. The engine deduplicates inbound messages durably, but the send API documents no idempotency key. A send accepted by Zalo before a lost response or relay checkpoint can be repeated. A provider acknowledgment is not a device-delivery receipt.

## Verify locally

The Docker engine build includes the connector. To build and test it on a Node 26 development host, run from the repository root:

```sh
npm ci --prefix engine/connectors/zalo_bot --ignore-scripts
npm test --prefix engine/connectors/zalo_bot
```

The Node tests run the real CLI and vendored SDK against scripted responses, covering request shape, refusal, timeout, and genuine send acknowledgments. From `engine/`, set `CHAT_SUBMISSION_TEST_DATABASE_URL` to a disposable PostgreSQL instance and run `uv run --extra dev pytest tests/test_zalo_bot_postgres.py`. The engine tests call the mounted routes, exercise stored links and the durable relay, and check the default Vietnamese locale at the real SDK boundary. They do not register a real webhook or send a real message. The [engine image smoke test](../../.github/scripts/smoke-engine-image.sh) checks that the shipped connector starts with its license and no runtime npm packages.
