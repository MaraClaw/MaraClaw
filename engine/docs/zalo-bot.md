# Zalo Bot Platform: SDK evaluation and setup

MaraClaw's `zalo-bot` connector uses a **Zalo Bot Platform token** to receive and reply to linked members' private text messages. It is separate from `zalo` (Personal QR login with `zca-js`) and does not use the Zalo Official Account messaging API. Both MaraClaw connectors can be configured on the same agent. There is no Bot Platform setup screen; use the engine API below.

## SDK evaluation

The evaluation compared the [KaiyoDev repository](https://github.com/KaiyoDev/zalo-bot-js), [maintainer documentation](https://kaiyodev.github.io/zalo-bot-js/en/getting-started), the exact [npm release manifest](https://registry.npmjs.org/zalo-bot-js/0.2.3) and its installed JavaScript, and [Zalo's official API documentation](https://bot.zaloplatforms.com/en/docs/call-api/). The npm tarball's SHA-512 matched the integrity in the [lockfile](../connectors/zalo-bot/package-lock.json). The pin is MIT-licensed and has no runtime dependencies of its own. The registry declares source commit `751d1f68d0b2f64fa87bebd755f630279fecd1f8`; the commit-to-tarball link was not independently verified. Public platform documents were reviewed on December 8, 2026. No real bot token or live Bot API call was used.

| Finding | Integration decision |
| --- | --- |
| The published package has a CommonJS root export (`require` and `types`) despite `import` examples in its unversioned docs. | Use a small CommonJS Node package pinned to `0.2.3`, built and tested with the engine's Node version. |
| The [published SDK constants](https://cdn.jsdelivr.net/npm/zalo-bot-js@0.2.3/dist/src/constants.js) name `bot-api.zapps.me`; the official [`getMe`](https://bot.zaloplatforms.com/en/docs/apis/getMe/) and [`sendMessage`](https://bot.zaloplatforms.com/en/docs/apis/sendMessage/) examples use `bot-api.zaloplatforms.com`. | Pass the documented official HTTPS origin to the SDK. Input cannot choose the origin, and redirects are refused. |
| [`BaseRequest`](https://cdn.jsdelivr.net/npm/zalo-bot-js@0.2.3/dist/src/request/BaseRequest.js) unwraps `result` after HTTP success without requiring `ok: true`. [`Bot`](https://cdn.jsdelivr.net/npm/zalo-bot-js@0.2.3/dist/src/core/Bot.js) can synthesize a send ID when a provider response lacks one, and initialization errors can include the token. | Call `getMe` and `sendMessage` directly over a bounded SDK transport. Require `ok: true` and the corresponding real provider ID. The SDK makes one attempt and returns no raw errors. |
| [`getUpdates`](https://bot.zaloplatforms.com/en/docs/apis/getUpdates/) and webhooks are mutually exclusive; Zalo recommends HTTPS webhooks for production. [`setWebhook`](https://bot.zaloplatforms.com/en/docs/apis/setWebhook/) saves the URL even if its verification probe fails. | Accept callbacks in FastAPI instead of adding a poller. Save the local configuration first, register the URL with Zalo explicitly, then verify delivery. |
| A [private webhook](https://bot.zaloplatforms.com/en/docs/webhook/) provides an opaque `from.id` for the sender and a distinct `chat.id` for replies. [`sendMessage`](https://bot.zaloplatforms.com/en/docs/apis/sendMessage/) takes plain text of up to 2,000 characters and consumes the bot's send quota. | Bind senders using the sender ID and reply only to the stored chat ID; preserve opaque IDs rather than parsing them as numbers. Use the existing durable relay, split long replies, and do not offer proactive sends. |
| The [published locale resolver](https://cdn.jsdelivr.net/npm/zalo-bot-js@0.2.3/dist/src/i18n/runtime.js) defaults to `vi`; the [SDK docs](https://kaiyodev.github.io/zalo-bot-js/en/getting-started#create-env) document `en` as the alternative. | Engine SDK processes default to Vietnamese. Set the engine process environment variable `ZALO_BOT_LANG=en` to override the SDK locale. This does not translate incoming text or set the agent's reply language. |

## Configure an agent

1. Use a database whose schema includes the `zalo-bot` enum value, the unique bot-account index, and the sender-link constraints in [the baseline](../scripts/schema_baseline.sql). They are available on fresh installs. Bootstrap does **not** upgrade existing sender-link tables or add this enum value to an existing database; have the operator plan a schema change before enabling this connector there.
2. Set engine `PUBLIC_BASE_URL` to the real external HTTPS origin, and route its `/api` traffic to the engine. Create a bot in [Zalo Bot Manager](https://bot.zaloplatforms.com/en/docs/create-bot/) and keep the issued token private. Generate a new random webhook secret, for example with `openssl rand -hex 32`. Do not reuse the secret across bots.
3. As the agent creator, `POST /api/agents/{agent_id}/zalo-bot-channel` with JSON `{"bot_token":"<bot token>","webhook_secret":"<random secret>"}`. The engine verifies the token with `getMe` before saving encrypted credentials. `GET` on the same path returns the public bot account ID and masked credentials. A given Bot Platform account can be configured only once per MaraClaw database. `is_configured` is local state; it does not verify Zalo's callback delivery.
4. As the creator, `GET /api/agents/{agent_id}/zalo-bot-channel/webhook-url`. Register that exact URL with Zalo's [`setWebhook`](https://bot.zaloplatforms.com/en/docs/apis/setWebhook/) using the same `secret_token`. Check `result.verification.ok`, or call [`testWebhook`](https://bot.zaloplatforms.com/en/docs/apis/testWebhook/) and check `result.ok`. Outer `ok: true` alone does not prove reachability.
5. Each member needs `use` or `manage` access to the agent. As that member, `POST /api/agents/{agent_id}/channel-links/zalo-bot/code` and send `/link CODE` in the bot's private chat before the code expires. Confirm with `GET /api/agents/{agent_id}/channel-links/zalo-bot`; the link command does not send a chat response. Then send a private text message. `DELETE` on the link status path removes that member's binding.

Use the same setup POST to rotate credentials. If the bot account changes, the webhook URL changes, the old URL stops accepting events, and members must link again. Update the provider webhook and test it after rotation. `DELETE /api/agents/{agent_id}/zalo-bot-channel` removes local configuration and bindings; separately remove the provider registration with [`deleteWebhook`](https://bot.zaloplatforms.com/en/docs/apis/deleteWebhook/).

## Delivery and limits

The webhook checks `X-Bot-Api-Secret-Token` before reading the bounded body. Of authenticated callbacks, only ordinary private `message.text.received` events from linked humans reach the [native acceptance transaction](../app/services/channels/submissions.py). That transaction holds the current config check, sender authorization, receipt, quota and queue write together. The [report relay](../app/services/gateway_report_relay.py) sends text only back to the originating Bot chat, and rechecks the member and bot before delivery. Unbound messages, bot echoes, and non-text events are ignored. The connector does not support groups, media, polling, keyboards, or proactive sends.

The service acknowledges authenticated empty callbacks and JSON objects without a supported event name. Zalo documents that its webhook probe expects a successful HTTP status, but does not publish the exact probe body or Bot Platform retry schedule. Test each deployed callback with Zalo; do not assume Official Account retry rules apply. The engine deduplicates inbound messages durably, but the send API documents no idempotency key. A send accepted by Zalo before a lost response or relay checkpoint can be repeated. A provider acknowledgment is not a device-delivery receipt.

## Verify locally

The Docker engine build includes the connector. To build and test it on a Node 26 development host, run from the repository root:

```sh
npm ci --prefix engine/connectors/zalo-bot --ignore-scripts
npm test --prefix engine/connectors/zalo-bot
```

The Node tests run the real CLI and pinned SDK against scripted responses, covering request shape, refusal, timeout, and genuine send acknowledgments. From `engine/`, set `CHAT_SUBMISSION_TEST_DATABASE_URL` to a disposable PostgreSQL instance and run `uv run --extra dev pytest tests/test_zalo_bot_postgres.py`. The engine tests call the mounted routes, exercise stored links and the durable relay, and check the default Vietnamese locale at the real SDK boundary. They do not register a real webhook or send a real message.
