-- Tags (0.4.1): a connection is served at /mcp/<user>/<tag> with every
-- connection of that tag. `integration` was the path (the connector for native
-- connections, the name for remote ones); it becomes `connector`, empty for
-- remote connections. SQL does not know the catalog, so the gateway fills
-- `tag` and clears remote connectors on start (Connections._upgrade_rows).
ALTER TABLE connections RENAME COLUMN integration TO connector;
ALTER TABLE connections ADD COLUMN tag TEXT NOT NULL DEFAULT '';

-- Held only the instance-wide Google client (removed in 002).
DROP TABLE instance_secrets;
