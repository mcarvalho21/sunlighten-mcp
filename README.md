# Sunlighten hosted MCP connector (private beta)

A remote MCP server that lets invited people control **their own** Sunlighten saunas from an AI app
(Claude, ChatGPT, Cursor, or any MCP client that does OAuth). Phase 1: private and invite-only.
There's no public listing, and nothing here talks to Sunlighten until someone deploys it with the
real upstream URLs.

> Sunlighten's API is **unofficial** (reverse-engineered from their app). It can change or break
> without notice. Don't list this publicly without Sunlighten's OK.

## What it does

- **Remote MCP over Streamable HTTP** at `/mcp` (JSON responses; protocol versions 2024-11-05 through 2025-11-25).
- **OAuth 2.1 authorization server, per the MCP spec**: protected-resource metadata (RFC 9728),
  AS metadata (RFC 8414), dynamic client registration (RFC 7591, public clients only), PKCE S256 required,
  `iss` in the redirect (RFC 9207), resource indicators (RFC 8707), rotating refresh tokens with reuse
  detection, token revocation (RFC 7009).
- **Consent and link page.** The person proves who they are by linking their Sunlighten account, either
  by pasting the `sunlighten://` redirect link or token from Sunlighten's Google sign-in, or with email
  and password. Identity comes from the token Sunlighten signed and is checked against Sunlighten's
  account details. Email or uuid values in the pasted URL are never trusted on their own.
- **Encrypted per-user Sunlighten credentials** with envelope encryption: a fresh AES-256-GCM data
  key per record, wrapped by a pluggable KMS (`local`, `gcp`, `aws`). The associated data binds each
  ciphertext to one user. Passwords are stored only if the user ticks "remember", and then only
  encrypted.
- **Per-user upstream sessions.** Each user gets their own REST/GraphQL calls and their own MQTT-over-WSS
  connection, opened on demand, closed after `SH_MQTT_IDLE_SEC` idle, and dropped entirely (along with
  the decrypted creds) after `SH_SESSION_IDLE_SEC`.
- **Strict isolation.** A tool call resolves saunas only from the caller's own account. MQTT messages for
  saunas the user doesn't own are ignored. Confirmation ids and MCP session ids are bound to one user.
- **Safety.** Caps on max temperature, session length and preheat (defaults 150°F / 60 min / 30 min;
  hard ceilings 167°F / 360 / 60). Every start or heat command (`start_session`, `set_temperature`,
  `skip_preheat`) only returns a short-lived, single-use `confirmation_id` and a summary. Nothing reaches
  the sauna until `confirm_action`. Caps are re-checked at confirm time. Stop and lights need no
  confirmation.
- **Invite-only allowlist, rate limits** (per-user tool and control buckets, per-IP auth buckets),
  an **audit log** (secrets scrubbed), and **token refresh and re-link**: if the Sunlighten token
  expires, a remembered password renews it silently; otherwise the tool tells the user to re-link at
  `/link`.

### Tools

`account_status`, `list_saunas`, `get_status`, `list_programs`, `start_session`*, `set_temperature`*,
`skip_preheat`*, `confirm_action`, `stop_session`, `set_lights`. The ones marked * need confirmation.

## Layout

```
src/sunlighten_hosted/
  app.py            OAuth AS + MCP endpoint + link pages (Starlette)
  tools.py          MCP tools, caps, confirmations
  sessions.py       per-user upstream session: account data, MQTT on demand, idle reaper, re-auth
  linking.py        verify pasted Google redirect/token or email+password; identity binding
  kms.py            envelope encryption; LocalKms / GcpKms / AwsKms
  store.py          SQLite: invites, users, encrypted links, clients, codes, hashed tokens, audit
  sunlighten/       ported from the single-user daemon: protocol helpers, async REST/GraphQL, MQTT-over-WS
  devmock.py        MOCK Sunlighten (REST, GraphQL, MQTT broker + simulated tablets) for tests/dev
  admin.py          operator CLI (invites, users, revoke, audit, key generation)
tests/              unit + end-to-end (official MCP SDK client, OAuth, two users, isolation)
scripts/dev.sh      local stack against the mock;  scripts/smoke.py  networked smoke test
```

## Run locally (mock only)

```bash
scripts/dev.sh                     # mock Sunlighten on :9900, connector on :8080
.venv/bin/python scripts/smoke.py  # in another shell: SDK OAuth + list + confirm-gated start + stop
```

Mock accounts: `alice@example.com` (Google; get a paste link at
`http://127.0.0.1:9900/auth/google?email=alice@example.com`) and `bob@example.com` (password
`bob-dev-password`). Or use Docker: see the comments in `docker-compose.yml`.

## Tests

```bash
python3 -m venv .venv && .venv/bin/pip install -e '.[test]'
.venv/bin/python -m pytest -q
```

The end-to-end test runs the official `mcp` Python SDK client through discovery, DCR, PKCE, the consent
page, token exchange and tool calls for two users against the mock. It asserts that each user sees and
controls only their own sauna, that the mock tablets only get commands from their owners, that the
broker saw zero ACL attempts, and that no secret appears in the SQLite file.

## Operating

```bash
sunlighten-admin gen-master-key --kid k20261205   # once; store the output as a platform secret
sunlighten-admin invite add friend@example.com    # must be the email on their Sunlighten account
sunlighten-admin users | audit --limit 50 | revoke EMAIL | disable EMAIL | invite remove EMAIL
```

Removing an invite or disabling a user cuts off access on the next request and revokes their tokens.

See [DEPLOY.md](DEPLOY.md) for hosting options, costs, and the go-live checklist.
