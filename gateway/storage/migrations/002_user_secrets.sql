-- Encrypted per-user values: the user's own Google OAuth client (Google's quick
-- setup for personal use makes one that works only for its owner's account) and
-- the one Google sign-in that all of the user's Google connections share.
CREATE TABLE user_secrets (
    user_id     INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    name        TEXT NOT NULL,
    value       TEXT NOT NULL,
    updated     TEXT NOT NULL,
    updated_by  TEXT NOT NULL,
    PRIMARY KEY (user_id, name)
);

-- The instance-wide Google client is replaced by the per-user one.
DELETE FROM instance_secrets WHERE name IN ('google_client_id', 'google_client_secret');

-- The native Gmail and Google Calendar connectors are gone (Google requires AI
-- agents to use its MCP servers from 2027-02-01); their connections cannot work.
DELETE FROM connections WHERE catalog_id IN ('gmail', 'google-calendar');

-- Google MCP connections use the user's sign-in now, not one token each.
DELETE FROM secrets WHERE name = 'oauth_token'
    AND connection_id IN (SELECT id FROM connections WHERE catalog_id IN ('gmail-mcp', 'google-calendar-mcp'));
