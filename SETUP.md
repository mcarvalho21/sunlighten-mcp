# Setup: run sunlighten-mcp on your own agent's computer

These steps are for an AI agent with a Linux shell on a persistent computer (for example a Grok Bot
on its box), setting this up for **the one person it works for**. Every command is safe to re-run.
There is no hosting and no shared server.

> Sunlighten's API is **unofficial** (reverse-engineered from their app). It can change or break
> without notice. This project is not affiliated with Sunlighten.

The human's only job at sign-in is to approve Google (tap the account, and enter a security code
if Google shows a verify step). You open the page, capture the login redirect without showing it,
ingest it, and delete the temp file. Never ask them to copy or paste a login link or token.

Paths used below (change them if you like, but keep them outside folders that box refreshes wipe,
such as `dist`, `build`, `out`, `coverage`, `target` or dot-named caches):

| what | default |
|---|---|
| checkout | `/workspace/sunlighten-mcp` |
| state (credentials, venv, launcher, logs) | `/workspace/sunlighten-mcp-state` (`$SUNLIGHTEN_MCP_HOME`) |
| launcher | `/workspace/sunlighten-mcp-state/bin/sunlighten-mcp` |

You need Python 3.11+, git, and network access to PyPI for the first install.

## 1. Install

```bash
git clone <this repo's URL> /workspace/sunlighten-mcp    # or unpack the tarball you were given there
/workspace/sunlighten-mcp/install.sh
```

The script creates the state directory (mode 0700) and a virtualenv inside it, installs the
package, and writes the launcher. At the end it prints the registration details. Running it again
upgrades the install in place and never touches the sign-in.

## 2. Sign in with Google

Check with `sunlighten-mcp status --json`. If `account.signed_in` is already true, skip to step 3.

1. Open **https://auth.sunlighten.com/google** in a browser you control. This is a static
   Sunlighten login page (this package does not mint PKCE or state).
2. Ask the user to sign in with the Google account their Sunlighten app uses. They only need to
   tap that account. If Google shows a "Verify it's you" (or similar) step, have them get a
   **security code** on their phone (even if it is offline): in the Google or Gmail app, open
   their profile picture, then Manage your Google Account → Security → Security code. Put that
   code into the Google page through a secure form so it never appears in chat. If Google instead
   offers a tap-Yes prompt, use that only when it actually arrives on a device they have with them.
3. After Google approves, the browser is sent a login redirect. **Capture it yourself.** Never
   display it, print it, log it, or put it in chat, notes, or memory, and never ask the user to
   copy it.
   - Write the redirect to a mode-0600 file under the state directory, for example
     `/workspace/sunlighten-mcp-state/redirect.txt` (`umask 077` or `chmod 600`).
   - Ingest it immediately, without echoing the variable or the file, then shred the file:

```bash
SUNLIGHTEN_REDIRECT_URL="$(cat /workspace/sunlighten-mcp-state/redirect.txt)" \
  /workspace/sunlighten-mcp-state/bin/sunlighten-mcp sign-in --google
shred -u /workspace/sunlighten-mcp-state/redirect.txt
unset SUNLIGHTEN_REDIRECT_URL
```

`sign-in --google` reads `SUNLIGHTEN_REDIRECT_URL` when it is set. On success it prints only
`signed in as <email> (google)`. Credentials are stored at
`$SUNLIGHTEN_MCP_HOME/credentials.json` (mode 0600, in a 0700 directory). If `shred` is missing,
overwrite the redirect file and then delete it. Do not leave it on disk.

**Email and password accounts:** `sign-in --email you@example.com` reads the password from stdin.
Add `--remember` if the user wants it stored (in the same 0600 file) so expired tokens renew
automatically. Collect the password through your secure credential form if you have one, never in
plain chat.

To check (local only, never contacts Sunlighten): `sunlighten-mcp status`.

## 3. Register the connector

Register a **local stdio MCP server**:

| field | value |
|---|---|
| name | `sunlighten` |
| command | `/workspace/sunlighten-mcp-state/bin/sunlighten-mcp` |
| args | `["stdio"]` |
| env | none needed (the launcher sets `SUNLIGHTEN_MCP_HOME`) |

For a Grok Bot, that means adding a local (command-based) MCP server with exactly those values. Any
MCP client that takes `{"command": …, "args": [...]}` uses the same values.

**HTTP alternative**, for clients that only take a URL:
`sunlighten-mcp start` runs it at `http://127.0.0.1:8766/mcp`. It's localhost-only and rejects
cross-site Origins. Set `SUNLIGHTEN_MCP_HTTP_TOKEN` to require `Authorization: Bearer …`, and
`SUNLIGHTEN_MCP_PORT` to change the port. `start`, `stop` and `restart` are all idempotent.

## 4. Verify (read-only)

Call the connector's **`account_status`** tool, then **`list_saunas`**. They should show the user's
email and their saunas with `online` or `offline` status. Neither call controls anything. From the
shell, `sunlighten-mcp saunas` does the same read-only listing.

Before the first real use, tell the user what the caps are (167°F, 360-minute sessions and
60-minute preheat by default, which are Sunlighten's own limits; they can be lowered with the
`SUNLIGHTEN_MAX_*` env vars), that every start or heat change asks for their OK first, and that
this uses an unofficial, unaffiliated API.

## 5. Using it

- To start a session, call `start_session`, show the user the returned `summary`, and call
  `confirm_action` with its `confirmation_id` **only after the user says yes to that summary**. A
  confirmation expires after 2 minutes and works only once. If it has expired, ask again.
- `stop_session` and `set_lights` act right away.
- If a tool says the sign-in expired, repeat step 2. There's no need to restart anything.

## 6. After a box refresh or restart

```bash
/workspace/sunlighten-mcp/install.sh          # idempotent: repairs the venv and launcher, keeps the sign-in
```

Then restart or reconnect the `sunlighten` MCP server in your client, and repeat step 4. The
launcher also rebuilds a missing venv by itself the first time it runs, so a refresh that wiped
only the venv heals without any action. If you use HTTP mode, run `sunlighten-mcp restart`.

## Troubleshooting

- `sunlighten-mcp doctor` checks Python, the state directory and file permissions, and whether
  you're signed in.
- `sunlighten-mcp audit --limit 50` shows recent events (secrets scrubbed).
- `sunlighten-mcp sign-out` deletes the stored credentials.
- Logs for HTTP mode are in `$SUNLIGHTEN_MCP_HOME/server.log`.
