-- 0003_analysis_status.sql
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
