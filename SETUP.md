# Setup: run sunlighten-mcp on your own agent's computer

These steps are for an AI agent with a Linux shell on a persistent computer (for example a Grok Bot
on its box), setting this up for **the one person it works for**. Every command is safe to re-run.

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

## 2. Sign in (paste link)

Ask the user to:

1. Open **https://auth.sunlighten.com/google** in a browser and sign in with the Google account
   that their Sunlighten app uses. This URL is a static Sunlighten login page. This package does
   not mint PKCE or state, so the URL does not expire and does not need to be regenerated.
2. When the browser tries to open a `sunlighten://login?token=…` link (it may show "can't open
   this page" or ask to open the Sunlighten app), copy that whole link from the address bar or
   the prompt. Pasting just the token also works. Do not put the link in chat if you can avoid
   it — it holds a live session token. Have the user (or a trusted form) set it as the
   `SUNLIGHTEN_REDIRECT_URL` environment variable instead.

Then run (do not echo the variable):

```bash
/workspace/sunlighten-mcp-state/bin/sunlighten-mcp sign-in --google
```

`sign-in --google` reads `SUNLIGHTEN_REDIRECT_URL` when it is set. If the variable is unset, it
falls back to stdin (a quoted heredoc or a TTY prompt). Agents should prefer the environment
variable so the link never appears in chat, command lines, logs, or notes.

On success it prints only `signed in as <email> (google)`. The copied `sunlighten://` link holds
a live session token, so:

- never repeat it back, log it, save it to notes or memory, or put it in a file outside the state
  directory;
- ingest it promptly after the user copies it, then unset `SUNLIGHTEN_REDIRECT_URL` and tell the
  user they can discard the copied link.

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

Before the first real use, tell the user what the caps are (150°F, 60 min and 30 min preheat by
default) and that every start or heat change asks for their OK first.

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
