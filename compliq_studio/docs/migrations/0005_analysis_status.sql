-- 0005_analysis_status.sql (called 0003_analysis_status.sql in older copies of the Studio docs; 0003 in
-- compliq-cloudflare/migrations is 0003_clients.sql)
--
-- Apply ONLY in the same deploy as the Worker/dashboard change that returns analysis_status and never shows a
-- not_analysed photo as clean (docs/CLOUDFLARE_CHANGES.md). Once the column exists the Studio publishes partly
-- analysed inspections; without that change their unchecked photos would look clean.
-- What the CompliQ Inspection Studio needs to publish inspections in which only some photos went through the model.
--
-- inspection_points.analysis_status says whether the model looked at a point's photo:
--   analysed       the model ran on the photo; its detections (possibly none) are in `detections`
--   not_analysed   the photo is there (image_key set) but the model was not run on it: NOT the same as clean
--   failed         status = 'failed' (photo unusable)
--   unavailable    status = 'unavailable' (no photo)
--
-- Additive: one column with a default, so existing rows and the current Worker keep working. Every existing
-- inspected point becomes 'analysed' (they all were), the others take their status.

ALTER TABLE inspection_points ADD COLUMN analysis_status TEXT NOT NULL DEFAULT 'analysed'
  CHECK (analysis_status IN ('analysed', 'not_analysed', 'failed', 'unavailable'));

UPDATE inspection_points SET analysis_status = 'unavailable' WHERE status = 'unavailable';
UPDATE inspection_points SET analysis_status = 'failed' WHERE status = 'failed';
