-- 0005_r2_cleanup.sql
-- Files still to be deleted from R2 after the rows that pointed to them are gone (deleting an organization).
-- The org's rows are deleted first, so it disappears at once; its photo/data folder is listed here and the daily
-- cron deletes it page by page until it is empty, then removes the line. Nothing else reads this table.
--
-- Additive and safe to re-run: one new table, IF NOT EXISTS; no existing table, column or row changes.
-- The Worker works without it (organization delete then falls back to deleting the files first, as before).

CREATE TABLE IF NOT EXISTS r2_cleanup (
  prefix      TEXT PRIMARY KEY,                     -- e.g. org/<org id>/ (always ends with a slash)
  reason      TEXT NOT NULL,
  created_at  TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
  deleted     INTEGER NOT NULL DEFAULT 0            -- objects deleted so far
);
