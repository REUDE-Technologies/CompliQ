-- Demo requests sent from the landing page's "Book Your Demo" form, listed in the admin console.
-- Additive: one new table and its indexes; nothing existing changes. (0005 and 0006 are reserved for changes
-- that are still in review.)
-- ip_hash is a SHA-256 of the sender's IP, kept only to limit how many requests one address can send.
CREATE TABLE IF NOT EXISTS demo_requests (
  id           INTEGER PRIMARY KEY AUTOINCREMENT,
  name         TEXT NOT NULL,
  organization TEXT NOT NULL DEFAULT '',
  email        TEXT NOT NULL,
  subject      TEXT NOT NULL,
  message      TEXT NOT NULL DEFAULT '',
  ip_hash      TEXT NOT NULL,
  created_at   TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now'))
);
CREATE INDEX IF NOT EXISTS idx_demo_requests_time ON demo_requests (created_at);
CREATE INDEX IF NOT EXISTS idx_demo_requests_ip_time ON demo_requests (ip_hash, created_at);
