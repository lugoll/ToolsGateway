# Catalog

One YAML file per entry; the file name is the entry's `id`. Users pick an entry
in the web UI ("Add connection") and fill in its `fields`; the result is a
connection stored in the database. The catalog itself holds no secrets and no
per-user values. It is validated at start (`gateway check`); a broken file stops
the gateway with a message naming it.

There are two kinds of entry. Every connection has a **tag**, the user may
change it: all connections with the same tag are served together at
`/mcp/<user>/<tag>`. One source per tag is unprefixed (a native connector
first); the others are `<prefix>_<tool>`, with `prefix` (remote entries; kept
even when alone in the tag) or else the connector or connection name.

## `kind: native`: an account of a native connector

```yaml
id: icloud-mail
label: iCloud Mail
description: Read, file and draft mail in an iCloud mailbox.
kind: native
connector: mail            # in gateway/connectors/ (mail, calendar); also the default tag
# name: icloud             # optional: default connection name (else the id's first part)
# tag: personal            # optional: default tag (else the connector)
backend: imap              # protocol the connector speaks for this provider
settings:                  # fixed values, not asked
  host: imap.mail.me.com
  port: 993
fields:                    # asked in the UI
  - {name: email, label: Apple ID, type: email}
  - {name: password, label: App-specific password, type: secret, help: "appleid.apple.com → …"}
capabilities:
  default: [read, attachments, mark_read, draft, move]   # what the agent may do; the user can change it
```

A user's connections of one connector with the same tag are the accounts of
one tool set (`/mcp/<user>/mail`); tools take an `account` argument. What a
connector reads from `settings` + `fields` is listed in its `config.py`
(mail: `gateway/connectors/mail/config.py`, calendar: `gateway/connectors/calendar/config.py`).
`capabilities` must be a subset of the connector's `CAPABILITIES`.

## `kind: remote`: an MCP server that is proxied

```yaml
id: todoist
label: Todoist
kind: remote
# name: todoist            # optional: default connection name (else the id); may not be a connector's
# tag: tasks               # optional: default tag (else the connection's name)
# prefix: todo             # optional: its tools as todo_<tool> in its tag, always
url: https://ai.todoist.net/mcp   # or a field named `url`
headers:                   # optional; {name} is replaced by a field value
  Authorization: "Bearer {token}"
oauth:                     # optional: MCP authorization (discovery, client registration, PKCE)
  provider: mcp            # or `google`: the user's one Google sign-in must allow `scopes`
  scopes: []
tools:
  deny: ["delete*"]        # off by default, the user may switch them on
  forbid: ["send*"]        # never served, whatever the user does
approvals:                 # optional: the server asks a person (MCP form elicitation)
  allow: {approval_choice: ALLOW_TOOL_ALWAYS}   # what "Allow" on the gateway answers
  note: Google then allows this tool for 90 days
timeout: 60
```

Streamable HTTP only: the gateway starts no processes. A header whose
placeholder has no value (an optional token left empty) is not sent.

With `provider: google` the entry belongs to the user's Google account and
needs `service` (`Mail`, `Calendar`): the name of its switch on the Accounts
page. Such entries are not offered under "Add connection"; switching one on
creates its connection (named `name`, tagged `tag`), switching it off disables
it. `scopes` must be granted by the one Google sign-in, which asks for the
scopes of all Google entries.

A server's questions to a person never reach the agent. Without `approvals`
they are declined. With it, the call fails with a pointer to the connection
page, where the user sees the question and can **Allow**: the gateway repeats
the call and answers with `allow`.

## Fields

| key | meaning |
|---|---|
| `name` | value name (`[a-z_][a-z0-9_]*`), unique in the entry |
| `label`, `help` | what the UI shows |
| `type` | `text` (default), `email`, `url`, `number`, `bool`, `secret` |
| `required` | default `true` |
| `default` | prefilled value |

`secret` values are encrypted in the database (AES-GCM under
GATEWAY_MASTER_KEY) and can be replaced in the UI but never shown again.

## Least privilege

Entries are where the write restrictions of remote servers live: anything that
sends, forwards or permanently deletes goes to `forbid`, anything destructive
but sometimes wanted goes to `deny`. Native connectors enforce their own
rules (no send tool in mail; no guests and no recurring-event changes in
calendar) and use `capabilities` for the rest, with destructive ones off by
default.
