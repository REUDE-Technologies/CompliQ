-- 0003_clients.sql
-- Clients of an organization, and what the inspection report needs per turbine:
--   1. clients: the organizations a customer inspects turbines for (e.g. RS Wind inspects for ABT and RAMCO).
--      Managed by the organization's Administrator on the dashboard's Clients page.
--   2. turbines.client_id: which client a turbine belongs to. Shown on the report cover and details page.
--      Deleting a client leaves its turbines without one (ON DELETE SET NULL).
--   3. turbines.cover_image_key: R2 key of the photo on the report cover (org/<orgId>/turbines/<turbineId>/cover.jpg|png).

CREATE TABLE clients (
  id          TEXT PRIMARY KEY,
  org_id      TEXT NOT NULL REFERENCES organizations(id) ON DELETE CASCADE,
  name        TEXT NOT NULL,
  created_at  TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
  UNIQUE (org_id, name COLLATE NOCASE)
);
CREATE INDEX idx_clients_org ON clients(org_id);

ALTER TABLE turbines ADD COLUMN client_id TEXT REFERENCES clients(id) ON DELETE SET NULL;
ALTER TABLE turbines ADD COLUMN cover_image_key TEXT;
