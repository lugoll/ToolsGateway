# tools-gateway

One MCP gateway for a household. An admin creates users. Each user connects
their own accounts in a small web UI, generates bearer tokens, and points any
MCP client at their endpoints:

- `/mcp/<user>`: four meta tools (`list_integrations`, `search_tools`,
  `describe_tool`, `call_tool`) that reach every tool of every integration
- `/mcp/<user>/<integration>`: the plain tools of one integration (`mail`,
  `calendar`, `todoist`, ...)

An integration is a **tag**. Every connection has one (the catalog gives the
default, the user may change it), and all connections with the same tag are
served together: `mail` holds the native IMAP tools and Gmail's as
`google_search_threads`, ... One source per tag is unprefixed (a native
connector first); the others are `<prefix>_<tool>`, with the catalog's
`prefix` (kept even when alone in the tag) or else the connector or connection
name.

Two kinds of connection:

- **Native connectors** (Python, in `gateway/connectors/`), for services
  without a usable upstream server. A connector's accounts in one tag form one tool
  set, and the connector speaks each provider's protocol:
  - `mail`: IMAP (iCloud, t-online, any)
  - `calendar`: CalDAV (iCloud, any) and subscribed ICS feeds (`webcal://`,
    read only)
- **Remote MCP servers** (Todoist's hosted server, Google's Gmail and Calendar
  servers, anything speaking streamable HTTP) are proxied as they are. Static headers or MCP OAuth are
  supported, and each tool can be switched on or off.

Python only: the gateway starts no processes and there is no Node in the
image. Built on [FastMCP](https://gofastmcp.com) (`fastmcp==4.1.6`) and
Starlette. Templates of what can be connected live in the [catalog](catalog/README.md),
and state lives in one SQLite file.

## Endpoints

| Path | Auth | What |
|---|---|---|
| `/mcp/<user>` | Bearer | meta tools; stateless streamable HTTP (no session ids, so restarts never wedge a client) |
| `/mcp/<user>/<integration>` | Bearer | the tools of every connection with that tag |
| `/api/v1/<user>/tools[?integration=]` | Bearer | `{"tools": [{integration, name, description, input_schema}], "errors": {integration: reason}}` |
| `/api/v1/<user>/tool-invocations` | Bearer | `POST {"tool": "<integration>/<tool>", "args": {}}` → `{"result": {"content", "isError", "structuredContent"}}` or `{"error"}` (404 unknown, 409 not running, 502 upstream failure, 504 timeout) |
| `/api/v1/<user>/status[?fresh=1]` | Bearer | per integration `ok` / `off` (why) / `error`, with tool counts, accounts and `sources` (each with its `prefix` and state); `connections`: the same per connection id; 503 if a source fails |
| `/health/live`, `/health/ready` | none | process up; database and catalog usable |
| everything else | session | the web UI |

A token opens only its owner's paths: a valid token on another user's path
gets 403. Tokens are `tgw_…`, shown once, stored as SHA-256, revocable, and a
user can have several (one per client).

## Configuration

The environment holds only what is needed before the database opens
(`gateway/settings.py`):

| Variable | |
|---|---|
| `GATEWAY_MASTER_KEY` (or `_FILE`) | 32 random bytes, base64 (`gateway keygen`). Encrypts every stored secret. **Required.** |
| `GATEWAY_PUBLIC_URL` | how browsers reach the UI, e.g. `https://tools.pi.home` (cookies, cross-site check, OAuth redirect) |
| `GATEWAY_ADMIN_USER`, `GATEWAY_ADMIN_PASSWORD` | the first admin, created only while no admin exists |
| `GATEWAY_DATA` | writable directory for `gateway.db` (image: `/data`) |
| `GATEWAY_CATALOG` | catalog directory (image: `/app/catalog`) |
| `GATEWAY_AUDIT_DAYS`, `GATEWAY_AUDIT_MAX_ROWS` | audit retention, default 90 days / 100 000 rows |
| `GATEWAY_MASTER_KEY_OLD` | previous key while rotating |

Everything else (users, connections, secrets, tokens, each user's Google client)
is managed in the web UI and stored in `gateway.db`.

### Secrets

Passwords, OAuth tokens and the users' Google client secrets are encrypted with
AES-256-GCM under the master key. Each value is bound to its row, so a
ciphertext copied elsewhere does not decrypt. A key check makes a wrong or
missing key fail at start. The UI can set and replace secrets but never shows
them. Users set their own; an admin may overwrite a user's secret (a forgotten
app password), and that shows up in the user's activity log.

To rotate the key, set the new key as `GATEWAY_MASTER_KEY` and the old one as
`GATEWAY_MASTER_KEY_OLD`, run `gateway rotate-key`, then remove the old key.
Back up `gateway.db` and the key separately: the database is useless without
the key, and losing the key means entering every secret again.

## Web UI

Pages are server-rendered with plain HTML forms and no JavaScript.

- **Overview:** waiting approvals on top; the endpoint for all tools; one card
  per tag with its endpoint and connections, each with its status and an
  on/off switch.
- **Accounts:** accounts you sign in to once (Google): the client and sign-in,
  and switches for what the agent may use (Mail, Calendar).
- **Add connection:** pick a catalog entry, fill in its fields (everything
  except the services of an account).
- **Connection page:**
  - settings, write-only secrets and "Test connection" (a real round trip to the provider)
  - what the agent may do (native capabilities) or which tools are on (remote servers)
  - "Connect" for OAuth
  - disable or delete
- **Tokens:** create (shown once) and revoke.
- **Activity:** your audit log. Admins see everyone's.
- **Users** (admin): create, disable, reset password, make admin, delete.
- **Account** (your name, top right): your password.
- **Settings** (admin): the OAuth redirect address for remote MCP servers.

### Security

- Passwords are hashed with Argon2id.
- Sessions are server-side behind an HttpOnly, SameSite=Strict cookie, named
  `__Host-session` (Secure) when the public URL is https. A session ends
  after 3 idle days, 30 days at most, at logout, and when the password changes
  or the user is disabled.
- Every form carries a per-session CSRF token. Every POST must come from the
  public origin.
- Logins are throttled per address and per name, with backoff after 5 failures.
- Response headers: a strict CSP (`default-src 'none'`; no scripts at all),
  `frame-ancestors 'none'`, nosniff, a referrer policy, and `no-store` on pages.
- TLS and HSTS come from Caddy (`deploy/Caddyfile`).

## Native connectors

### mail

- **Tools:** `list_accounts`, `list_mailboxes`, `list_emails`, `search_emails`,
  `get_email`, `get_attachment`, `get_thread`, `mark_email`, `move_email`,
  `save_draft`. There is
  no code that sends, forwards or permanently deletes, and a test asserts the
  tool set.
- **Capabilities** (default all): `read`, `attachments`, `mark_read`, `draft`,
  `move`. Accounts whose capabilities were changed before `attachments` existed
  get it only when switched on.
- **get_attachment(id, index):** one attachment, by its `index` in `get_email`'s
  `attachments` list, up to 10 MB. The result is a JSON text block (`filename`,
  sanitised: no directories, no control characters; `content_type`, `size`),
  then the bytes: an `image` block for images, otherwise an embedded `resource`
  with a base64 `blob` (uri `mail-attachment://<account>/<id>/<index>/<filename>`);
  text-like files (text/*, JSON, XML, ICS, attached mails) also as a text block.
  `as_base64_text: true` returns the bytes as a plain base64 text block instead,
  for clients (agents that save files, e.g. Hermes) that keep only text content.
  `drafts: reply-only` limits drafts to replies to people already in the thread.
- **move_email:** to any folder, or `archive`. Trash and Spam are
  allowed and flagged in the log.
  - IMAP uses MOVE. Servers without it (iCloud) get COPY, then `\Deleted` and
    `UID EXPUNGE` of that one UID (UIDPLUS required).
- **IMAP:** one kept connection per account, checked with NOOP before reuse and
  replaced by one fresh login when the provider has reset it; logged out after
  5 idle minutes. Ids are `<mailbox>|<uidvalidity>|<uid>`.

### calendar

- **Tools:** `list_accounts`, `list_calendars`, `list_events`, `get_event`,
  `search_events`, `create_event`, `update_event`, `delete_event`.
  - Reading can span all accounts at once.
  - Times are `YYYY-MM-DD` (all day) or `YYYY-MM-DDTHH:MM` in the account's
    time zone.
- **Capabilities:** `read`, `write`, `delete` (delete is off by default).
- **Never sends:** guests cannot be added. Events that have guests are not
  changed or deleted, because providers email guests on changes. Recurring
  events are read-only.
- **CalDAV:** iCloud with an app-specific password, or any server.
- **ICS subscriptions** (`ics-subscription`): one `.ics` / `webcal://` link per
  connection, read only (no other capability can be switched on). Subscriptions
  made in Apple Calendar are not served over iCloud CalDAV, so each one is added
  here with its link. The link is a secret (it often carries a token) and never
  shows up in errors or logs. The feed is cached in memory for 15 minutes, then
  revalidated with ETag / Last-Modified; at most 10 MB per feed.

Every change made through a tool (moved mail, saved draft, created event, ...)
is an audit entry with what a person needs to find it again.

## OAuth

### Google (Gmail, Google Calendar)

Gmail and Google Calendar run through Google's hosted MCP servers (GA since
2026-11-24; from 2027-02-01 Google requires AI agents to use them, or its CLI,
instead of the REST APIs). The catalog entries `gmail-mcp` and
`google-calendar-mcp` proxy them as remote servers (Gmail on `/mcp/v1`,
Calendar on `/mcp/v1self`), tagged `mail` and `calendar` with the prefix
`google`; their tools are Google's, passed through as they are (see the comments in the catalog files for what is
forbidden and what is off by default).

**Per user, one sign-in.** Google's
[quick setup for personal use](https://developers.google.com/workspace/guides/configure-mcp-servers#quick-setup)
makes an OAuth client without consent screen, verification or publishing, but
that works only for its owner's account. So every user brings their own,
under **Accounts → Google**, which shows what to enter at Google:

1. In the quick setup, create a client of type **Web application** with
   **Use this client for an AI-powered agent** ticked (without it Google answers
   with a bare `invalid token`). Authorized JavaScript origin:
   `<GATEWAY_PUBLIC_URL>`; authorized redirect URI:
   `<GATEWAY_PUBLIC_URL>/oauth/google/callback`. One client can hold the values
   of several gateways (e.g. local and the Pi).
2. Enter its id and secret on the Accounts page.
3. **Connect with Google** once: it asks for the scopes of every Google catalog
   entry, plus `openid` and `email`. Google sends the browser back to the
   callback, which finishes the sign-in.

Then the page switches the services on: each Google catalog entry is one
(`oauth.service`: Mail, Calendar). Switching one on creates its connection the
first time (`googlemail`, `googlecalendar`) and enables it later; switching it
off disables it and keeps its tool choices. These connections are not added,
disabled or deleted on the connection pages; their tools are still chosen
there. All of them use the one sign-in; a service whose scopes were not
granted (a box left unticked) says what is missing. The
callback carries no session (the browser arrives from Google); the one-time
`state`, bound to the user who started, identifies the attempt. The gateway
saves the sign-in only if Google granted no more than was asked, returned a
refresh token, and named the account in the id_token (no REST call). Stored
encrypted per user: client id and secret, and `{refresh_token, scopes, email}`.

**Approvals.** Gmail runs on `/mcp/v1`, where Google asks a person (MCP form
elicitation) before a tool reads mail from an external sender. The agent is
never asked: it could just say yes. The gateway declines, keeps the question
in memory (a day at most, 20 per user, gone on restart) and tells the agent to
have its user approve at `/connections/<id>#approvals`; the Overview and the
Accounts page point there too. **Allow** repeats the waiting call and answers
Google "Always allow this tool", which Google keeps for 90 days; then the agent
calls again. Google's question names what it guards (mail subjects), so it is
shown only on that page, never to the agent or in the audit log (which records
`approval_granted` / `approval_dismissed` with the tool name). Any remote entry
can declare this with `approvals` (catalog/README.md); without it such questions
are declined. Calendar stays on `/mcp/v1self`.

### Remote MCP servers (Todoist)

"Connect" runs the MCP authorization flow through the MCP SDK: discovery,
dynamic client registration, PKCE. The server sends the browser back to
`<GATEWAY_PUBLIC_URL>/oauth/mcp/callback`. Tokens are stored encrypted per
connection and refreshed on their own. A server that wants a new sign-in fails
calls with a hint to connect again.

## Audit log

Each entry is one of:

- a tool call: who, integration (tag), connection, tool (its source's own name), argument **names** (never values),
  duration, ok
- a change made through a tool
- an account action: login, token, connection or secret changes, admin actions

Entries are buffered, written in batches, and pruned to the retention limits
daily, so the SD card is spared. They are also printed to stdout as JSON
lines; bound Docker's log size (see `deploy/compose.yaml`).

## Deployment (Raspberry Pi behind Caddy)

`deploy/compose.yaml` and `deploy/Caddyfile` are a complete example:

```bash
cd deploy
docker run --rm ghcr.io/lugoll/tools-gateway:0.4.3 keygen    # -> GATEWAY_MASTER_KEY in .env
docker compose up -d
```

Then open `https://tools.pi.home`, log in as the admin, create the users, and
let each of them add connections and a token.

## CLI

```bash
gateway serve                       # the container's default command
gateway check                       # settings, master key, database, catalog, users
gateway keygen                      # a new master key
gateway rotate-key                  # see "Secrets"
gateway reset-password lukas        # prompts; for a locked-out admin
gateway tools lukas [mail]          # a user's tools, in-process
gateway call lukas mail/list_emails --args '{"account":"icloud","seen":false}'
```

In the container: `docker compose exec tools-gateway gateway check`.

## Layout

```
gateway/
  settings.py   app.py   cli.py      environment, wiring, command line
  catalog/                           loads and validates catalog/*.yaml
  storage/                           SQLite + migrations, encryption, secrets, connections, audit log
  auth/                              users + passwords, API tokens, sessions, login throttling
  mcp/                               registry (builds runtimes) + runtime (tags of sources), routing, meta tools,
                                     tool filters, approvals, audit middleware
  connectors/                        native connectors: mail/, calendar/
  outbound/                          leaving the box: remote MCP proxy, oauth/ (Google, MCP)
  web/                               UI routes, templates, static CSS, HTTP hardening
catalog/                             what users can connect (format: catalog/README.md)
deploy/                              example compose file and Caddyfile
scripts/scan.sh                      security scans (Semgrep rules in .semgrep/, Trivy settings in trivy.yaml)
tests/
```

Adding things:

- **A remote MCP server:** a catalog entry with `kind: remote`. No code.
- **A provider for an existing connector** (another IMAP host): a catalog
  entry with `kind: native`.
- **A new native connector:** a package in `gateway/connectors/<name>/`
  exposing `BACKENDS`, `CAPABILITIES`, `CHECK` and
  `build(accounts, ctx) -> FastMCP`, registered in `gateway/connectors/__init__.py`,
  with tests, plus catalog entries.

## Development

```bash
uv sync && uv run pytest              # CalDAV tests run against an in-process Radicale; IMAP tests skip
docker run -d --rm --name gateway-greenmail \
  -e GREENMAIL_OPTS='-Dgreenmail.setup.test.all -Dgreenmail.hostname=0.0.0.0 -Dgreenmail.auth.disabled' \
  -p 127.0.0.1:3025:3025 -p 127.0.0.1:3143:3143 greenmail/standalone:2.1.14
GATEWAY_TEST_IMAP=127.0.0.1:3143 GATEWAY_TEST_SMTP=127.0.0.1:3025 uv run pytest
docker build -t tools-gateway:dev .
```

To run it locally:

```bash
GATEWAY_MASTER_KEY=$(uv run gateway keygen) GATEWAY_ADMIN_USER=admin GATEWAY_ADMIN_PASSWORD=change-me-now \
  uv run gateway serve
```

Then open http://localhost:3050.

Releases: bump `version` in `pyproject.toml` and push to `main`. When that
version has no tag `vX.Y.Z` yet, CI runs the tests, builds `linux/amd64` and
`linux/arm64`, scans the image (below), pushes `ghcr.io/lugoll/tools-gateway:X.Y.Z`
and tags the commit `vX.Y.Z`. A released version is never rebuilt; pushes
without a version bump only run the tests and scans.

### Security scans

`scripts/scan.sh` runs the same scans locally and in CI (needs `uv` and `docker`;
Semgrep and Trivy versions are pinned in the script):

```bash
scripts/scan.sh code                 # Semgrep: project rules (.semgrep/) + python, OWASP, GitHub Actions packs
scripts/scan.sh deps                 # Trivy: uv.lock vulnerabilities, secrets, Dockerfile misconfig
scripts/scan.sh image [REF]          # Trivy: the image (default: builds the Dockerfile; or e.g. ghcr.io/lugoll/tools-gateway:0.4.3)
scripts/scan.sh                      # all three
```

A scan fails on any Semgrep finding and on HIGH/CRITICAL Trivy findings that
have a fix (settings: `trivy.yaml`). `.semgrep/gateway.yml` turns the rules of
this project into checks: no mail sending or permanent deletes, forms only
through the CSRF check, the environment read only in `settings.py`, no secrets
in logs or the audit log, autoescaped templates.

- **Fix:** usually `uv lock --upgrade-package <name>` or a rebuild of the image
  (it installs Debian security updates).
- **Accept:** an ID in `.trivyignore` with a reason and an `exp:` date, or
  `# nosemgrep: <rule id>` on the line, with the reason next to it.

`.github/workflows/security.yml` runs code and deps on every push and PR, and
daily also scans the latest released image, since new CVEs show up without any
change here. Dependabot (`.github/dependabot.yml`) opens weekly update PRs for
`uv.lock`, the base images and the (SHA-pinned) actions.
