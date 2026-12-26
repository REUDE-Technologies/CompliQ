-- 0004_perf_indexes.sql
-- Indexes only: no table, column or row is changed or removed, so it is safe on the live database.
-- Every statement is IF NOT EXISTS, so running it twice does nothing.

-- "Latest published inspection of a turbine" (fleet list, analytics, fleet summary): one index lookup per turbine
-- instead of reading and sorting all of the turbine's inspections.
CREATE INDEX IF NOT EXISTS idx_inspections_latest
  ON inspections(turbine_id, status, inspection_date DESC, published_at DESC);

-- Foreign keys without an index: deleting a user or a client had to scan these tables to clear the references.
CREATE INDEX IF NOT EXISTS idx_activity_user ON activity_events(user_id);
CREATE INDEX IF NOT EXISTS idx_reviews_user ON reviews(user_id);
CREATE INDEX IF NOT EXISTS idx_detections_updated_by ON detections(updated_by);
CREATE INDEX IF NOT EXISTS idx_inspections_uploaded_by ON inspections(uploaded_by);
CREATE INDEX IF NOT EXISTS idx_turbines_client ON turbines(client_id);
