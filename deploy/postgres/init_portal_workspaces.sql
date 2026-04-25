-- Portal workspaces — persistent named layouts for the Sibyl ops portal.
--
-- Phase F-UX-B (Launchpad-lite). Each row is a saved snapshot of the
-- operator's portal state: active page, sidebar collapse state, table
-- filters, chart time ranges, detached-window roster. The state column
-- is opaque JSON owned by the front-end; the back-end only validates
-- that it parses as JSON before storing.
--
-- Workspaces are operator-specific in spirit, but this MVP is single-
-- tenant: the dashboard runs behind Cloudflare Access and any operator
-- with the ADMIN API key can write workspaces. Multi-tenant evolution
-- (add operator_id to PK) is a future concern.
--
-- Run once against the `sibyl` database on sibyl-db-1:
--   docker exec -i sibyl-db-1 psql -U sibyl -d sibyl < deploy/postgres/init_portal_workspaces.sql

CREATE TABLE IF NOT EXISTS portal_workspaces (
  name TEXT PRIMARY KEY,
  state JSONB NOT NULL,
  created_at TIMESTAMPTZ DEFAULT now(),
  updated_at TIMESTAMPTZ DEFAULT now()
);

-- Index on updated_at for "recent workspaces" queries
CREATE INDEX IF NOT EXISTS idx_portal_workspaces_updated
  ON portal_workspaces (updated_at DESC);
