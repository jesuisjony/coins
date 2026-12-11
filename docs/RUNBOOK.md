# Listing alert pipeline runbook

Operational notes for the listing alert pipeline that feeds the `listings/` trade loop. Every value here is a placeholder. Real URLs, paths, tokens, keys, database IDs and deployment IDs live in the deployment's own secret store and never in this repository.

## 1. Purpose

Detect new exchange listings quickly, store every webhook hit, and forward real listing alerts to a notification or automation endpoint. The `listings/` loop takes the same events through its drop directory, `/ingest` endpoint or `backfill` command.

Alert sources:

- A listing-alert service (CoinSentry-style) that follows Upbit, Bithumb, Binance, Coinbase, Bybit and OKX and posts webhooks to the Worker.
- An optional websocket collector for a second feed. It is paused by default and only needed if that feed is resumed.

## 2. Architecture

```
alert service webhook ──> Cloudflare Worker (D1: records, forward_log, forward_dedupe, secure_config, meta)
                                   │
                                   ├──> notification / automation endpoint (HTTP POST)
                                   └──> GET /read?since=<id>  ──>  `python3 -m listings backfill`
```

The Worker source is `worker/worker.js`. Its D1 schema is `worker/schema.sql`. Its configuration template is `worker/wrangler.toml.example`.

- **Store everything.** Every hit on a webhook path is written to `records` and answered with 200, so the sender never disables the hook.
- **Forward rules.** Real listings only. Tests, delistings and price alerts are stored and not forwarded. Events are deduplicated for 30 minutes per source, exchange and symbol. Events older than 6 hours are dropped, and events older than 10 minutes carry a `stale` flag. A forward gets 3 attempts (immediately, after 2 s, after 5 s) and stops early on HTTP 400, 401, 403 or 404. Nothing is forwarded after `FORWARD_UNTIL` or inside the `PAUSE_FROM`..`PAUSE_UNTIL` window. Each decision is logged in `forward_log`.
- **Signature header.** The sender's signature header is stored with the record. The Worker does not verify it, so the webhook path itself is the credential. Keep it secret and rotate it if it leaks.

## 3. Configuration and secrets

Nothing below is committed. Use placeholders in documents, tickets and logs.

| Name | Kind | Purpose |
|---|---|---|
| `PATH_CA`, `PATH_CS` | Worker secret | Secret URL paths for the two webhook senders |
| `READ_TOKEN_SHA256` | Worker secret | SHA-256 hex digest of the bearer token that may call `/read`, `/forward-log` and `/admin/config` |
| `CONFIG_ENC_KEY` | Worker secret | Base64 of 32 random bytes. Encrypts the forwarding config at rest (AES-GCM) |
| `FORWARD_UNTIL` | Worker var | ISO 8601 end of forwarding |
| `PAUSE_FROM`, `PAUSE_UNTIL` | Worker vars | Optional pause window |
| `DB` | D1 binding | The database created from `worker/schema.sql` |
| `ROUTINE_WEBHOOK_URL`, `ROUTINE_WEBHOOK_KEY` | encrypted in D1 `secure_config` | Where and how alerts are forwarded. Written through `POST /admin/config` |
| `LISTINGS_WORKER_URL` | env var for `backfill` | Worker base URL |
| `LISTINGS_WORKER_TOKEN_FILE` | env var for `backfill` | Path to a file (mode 600) holding the read token |

Rules:

- Generate the read token locally, store only its SHA-256 digest in the Worker, and keep the token itself in a mode-600 file outside the repository.
- Config changes through `/admin/config` take effect within 60 s because the Worker caches the decrypted config for that long.
- Changing only `FORWARD_UNTIL` or the pause window is a settings change. Patch the Worker's bindings and keep the existing secret bindings. Do not re-upload code for it.

## 4. Procedures

### 4.1 Health check (read-only)

1. `GET <worker>/forward-log` with the read token. Expect the last 50 forward events, `forward_until` in the future and `pause.active = false`.
2. `GET <worker>/read?since=<last seen id>` for new records.
3. Treat delistings, sender test events and other non-listing payloads as expected skips (stored, not forwarded, no `forward_log` row). Only a real listing without a successful (2xx) forward is a break.
4. Check that `FORWARD_UNTIL` is not about to pass.

### 4.2 Rotate the forwarding endpoint or key

1. Create the new endpoint URL and key in the receiving service.
2. `POST <worker>/admin/config` with the read token and a JSON body holding `ROUTINE_WEBHOOK_URL` and `ROUTINE_WEBHOOK_KEY`. The response lists the stored names only.
3. Wait 60 s for the config cache, then run the end-to-end test (4.5).

### 4.3 Extend the forwarding end date

Patch the Worker settings so only the `FORWARD_UNTIL` binding changes. Keep every other binding and the secret bindings. Verify with `GET /forward-log` that `forward_until` shows the new value and `pause.active` is false.

### 4.4 Follow another exchange

In the alert service, add the exchange to the listing alert with the webhook channel pointing at the Worker's webhook path. Send the service's test webhook: it is stored and not forwarded.

### 4.5 End-to-end test

POST to the Worker's webhook path a body with `"__grokbot_test": true`, an `event` containing `list` (for example `listing`), and `listing: {exchange, baseAssetSymbol}` with a fake ticker. The Worker marks the alert as a synthetic test and forwards it. Expect a `forwarded` row with a 2xx status in `forward_log`. Use a new fake ticker each time because of the 30-minute dedupe.

### 4.6 Roll back the Worker

Redeploy the previous known-good version of `worker/worker.js` from git history with the same bindings, then verify with `GET /forward-log`.

### 4.7 Quiet period for Korean listings

1. Run the health check.
2. Check the official Upbit and Bithumb notice pages by hand. Bithumb blocks automated reads, so mark that check unverified.
3. Compare with the alert service's public listings page.
4. Report quiet-but-healthy or a gap, with evidence.

## 5. Feeding the trade loop

- **Drop directory.** The forwarding endpoint or a cron job writes each raw event to a temporary name in `LISTINGS_DROP_DIR`, then renames it to `.json`.
- **HTTP ingest.** POST the event to `http://127.0.0.1:<port>/ingest` with the `X-Listings-Secret` header if `LISTINGS_INGEST_SECRET` is set.
- **Backfill.** `python3 -m listings backfill --since <date or record id>` pulls from the Worker's `/read` endpoint. Webhook bodies forwarded by the Worker carry no record id or receive time, so pulling from `/read` is the reliable path. Ingest is idempotent.

See the root `README.md` for the loop itself, its environment variables and its safety model.

## 6. Rules

- Never print, log or commit secrets, tokens, webhook paths, database IDs or keys.
- Live trading and any change to risk limits need the operator's explicit approval.
- Record every operational change as one line: date, what changed, who, result. Keep that log in the deployment's private notes, not in this repository.
