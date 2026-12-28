-- 0006_points_severity_index.sql
-- Index only: no table, column or row is changed or removed, so it is safe on the live database.
-- IF NOT EXISTS, so running it twice does nothing. The Worker works without it (just with more rows read).

-- A turbine's inspection list (GET /api/turbines/:id/inspections) shows each inspection's worst CAT from the stored
-- inspection_points.max_severity: with this index that is one index entry per inspection, instead of reading every
-- finding (or all 240 points) of every inspection the turbine ever had.
CREATE INDEX IF NOT EXISTS idx_points_severity ON inspection_points(inspection_id, max_severity);
