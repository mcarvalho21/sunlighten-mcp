# sunlighten-mcp

A **self-run, single-user** MCP connector for your own Sunlighten (mPulse) saunas. Your AI agent
(for example a Grok Bot) runs it on its own computer, signs in to *your* Sunlighten account, and
registers it as a local MCP server. There's no hosting, no shared server and no other users. You
only approve Google sign-in (tap the account, and enter a security code if Google asks); the
agent captures the redirect, stores credentials at mode 0600, and never shows you a login link.

> Sunlighten's API is **unofficial** (reverse-engineered from their app). It can change or break
> without notice. This project isn't affiliated with Sunlighten.

The Sunlighten protocol code was ported from Marco's
[omarchy-sunlighten](https://github.com/mcarvalho21/omarchy-sunlighten) plugin.

- **Step-by-step for a bot:** [SETUP.md](SETUP.md). There's also a drop-in skill at
  [skills/sunlighten-sauna-setup/SKILL.md](skills/sunlighten-sauna-setup/SKILL.md).
- **One-command install:** `./install.sh`. It's idempotent, so you can re-run it after a box refresh.

## Tools

| tool | what it does | confirmation |
|---|---|---|
| `account_status` | signed in? as whom? safety caps, cloud connection | — |
| `list_saunas`, `get_status` | saunas on your account: online, temperature, session, lights | — |
| `list_programs` | presets and your custom programs (with `allowed_by_caps`) | — |
| `start_session` | preset, custom or quick session (minutes, °F, optional preheat) | **required** |
| `set_temperature` | change the target temperature of a running session | **required** |
| `skip_preheat` | jump straight to the session | **required** |
| `confirm_action` | carry out a pending action by its single-use `confirmation_id` | — |
| `stop_session` | stop now | none (always allowed) |
| `set_lights` | interior brightness 0-10 and exterior on/off | none |

## Safety

- **Caps:** default to Sunlighten's own limits: 167°F, 360-minute sessions and 60-minute preheat.
  You can lower them with `SUNLIGHTEN_MAX_TEMP_F`, `SUNLIGHTEN_MAX_DURATION_MIN` and
  `SUNLIGHTEN_MAX_PREHEAT_MIN`. A value above the hard ceiling (167°F, 360 min, 60 min preheat) is
  clamped to it. Temperatures are converted to whole °C and always rounded *down*, so a request at
  the cap never exceeds it.
- **Confirmation:** every start or heat command only returns a summary and a `confirmation_id`
  (single use, 120 s TTL). Nothing reaches the sauna until `confirm_action`, and the caps are checked
  again at that point.
- **Rate limits:** 30 tool calls and 6 control calls per minute. The limits are shared by every
  server process on the box (SQLite token bucket).
- **Audit log:** `sunlighten-mcp audit` shows sign-ins, tool calls and connections. Secrets are scrubbed.
- **Credentials** stay on the box only, in `$SUNLIGHTEN_MCP_HOME/credentials.json` (mode 0600, in a
  0700 directory outside the repo). Your password is stored only if you sign in with `--remember`.
  If the token expires, a remembered password renews it automatically. Otherwise the tools say
  "run `sunlighten-mcp sign-in`", and running servers pick up the new sign-in without a restart.

## Layout

```
install.sh                    one-command install / repair (idempotent)
src/sunlighten_mcp/
  cli.py                      sunlighten-mcp: sign-in, status, saunas, stdio, serve, start/stop/restart, audit, doctor
  server.py                   MCP JSON-RPC dispatcher; stdio and localhost Streamable HTTP transports
  tools.py                    tools, caps, confirmation flow
  session.py                  the one signed-in account: REST/GraphQL + on-demand MQTT, re-auth
  state.py                    credentials file (0600, atomic) and SQLite state (confirmations, audit, rate limits)
  linking.py                  verify a captured Google redirect or email+password against Sunlighten
  sunlighten/                 protocol, REST/GraphQL client, MQTT-over-WebSocket client
  devmock.py                  local MOCK Sunlighten (REST, GraphQL, MQTT broker) for tests and dry runs
tests/                        unit, server, HTTP, and clean-checkout install e2e (all against the mock)
```

## Develop

```bash
python3 -m venv .venv && .venv/bin/pip install -e '.[test]' ruff
.venv/bin/python -m pytest -q          # never contacts Sunlighten; everything runs against devmock
python -m sunlighten_mcp.devmock --port 9900   # a mock to point SUNLIGHTEN_*_URL at by hand
```

The hosted, multi-user OAuth version (phase 1) is parked on the `hosted-beta` branch.
