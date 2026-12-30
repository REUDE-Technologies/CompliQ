// Inspection routes from the ML / backend plan: turbines, blade map points, images, upload and review.
import { Hono } from "hono";
import { type Env, type C, type User, requireUser, requestToken, acceptSession, isGlobalAdmin, canReview, now, fail, readJson } from "./auth";
import { sha256 } from "./security";
import { readBodyCapped } from "./body";
import { sendStoredFile } from "./files";

export const inspections = new Hono<Env>();
// GET /points/:id/image is not in this list: it makes the same checks itself, in one query with its own lookup.
for (const path of ["/classes", "/severity-levels", "/turbines", "/turbines/*", "/analytics/*", "/fleet/*", "/inspections",
  "/inspections/*", "/detections/*", "/clients", "/clients/*"]) {
  inspections.use(path, requireUser);
  // Blade inspections belong to the wind dashboard; solar accounts get 404 here.
  inspections.use(path, async (c, next) => {
    const u = c.get("user");
    if (u.sector !== "wind" && !isGlobalAdmin(u)) return c.json({ error: "Not found" }, 404);
    await next();
  });
}

// ---------- reference data ----------
// Defect names and CAT levels change only with a migration: the browser may keep them for an hour.
const REFERENCE_CACHE = "private, max-age=3600";
inspections.get("/classes", async (c) => {
  c.header("cache-control", REFERENCE_CACHE);
  return c.json({ classes: (await c.env.DB.prepare("SELECT code, label, cat_min, cat_max FROM defect_classes").all()).results });
});
inspections.get("/severity-levels", async (c) => {
  c.header("cache-control", REFERENCE_CACHE);
  return c.json({ levels: (await c.env.DB.prepare("SELECT cat, name, condition, action, colour FROM severity_levels ORDER BY cat").all()).results });
});

// ---------- reading inspections (organization-scoped) ----------
type InspectionRow = { id: string; org_id: string; turbine_id: string; status: string; inspection_date: string };

async function ownedInspection(db: D1Database, u: User, id: string) {
  return db.prepare(`SELECT i.*, t.code AS turbine_code, t.blade_length_m FROM inspections i JOIN turbines t ON t.id = i.turbine_id
                      WHERE i.id = ? AND (? = 1 OR i.org_id = ?)`)
    .bind(id, isGlobalAdmin(u) ? 1 : 0, u.org_id).first<InspectionRow>();
}
// Only published inspections are shown, to everyone (admins included). Drafts belong to the Inspection Studio, which
// uploads photos first and publishes once the model has run and the findings are approved.
const visible = (_u: User, i: InspectionRow | null) => !!i && i.status === "published";

// ---------- turbines and fleet ----------
// Global admin sees every organization (or one with ?org_id=); everyone else only their own.
const orgScope = (c: C, u: User) => (isGlobalAdmin(u) ? c.req.query("org_id") ?? null : u.org_id);
// The one definition of a turbine's latest inspection (INSTRUCTIONS.md): newest inspection date, then newest publish,
// then id, so a tie always picks the same row. Matches idx_inspections_latest. The Studio (cloud.py LATEST_ORDER /
// CURRENT_SQL) must use the same order: change both together.
const LATEST_ORDER = "inspection_date DESC, published_at DESC, id DESC";
const LATEST = `(SELECT id FROM inspections WHERE turbine_id = t.id AND status = 'published'
                  ORDER BY ${LATEST_ORDER} LIMIT 1)`;

/**
 * The latest published inspection of each turbine in scope (org = null: every organization), then its non-rejected
 * findings read ONCE and grouped per inspection. The old query read each turbine's findings five times.
 * `where` filters turbines by organization with a plain `t.org_id = ?1`, which can use an index (the old
 * `(? IS NULL OR t.org_id = ?)` could not).
 */
export const scopeWhere = (org: string | null, col = "t.org_id") => (org == null ? "" : `WHERE ${col} = ?1`);
export const bindScope = (stmt: D1PreparedStatement, org: string | null) => (org == null ? stmt : stmt.bind(org));

inspections.get("/turbines", async (c) => {
  const org = orgScope(c, c.get("user"));
  // Turbine details come from migration 0002 (added by the ML team's Inspection Studio); the dashboard merges
  // these turbines into its fleet list and shows their inspections on the Inspections tab.
  const { results } = await bindScope(c.env.DB.prepare(
    `WITH latest AS MATERIALIZED (   -- computed once, then used twice below
       SELECT t.id AS turbine_id, ${LATEST} AS inspection_id FROM turbines t ${scopeWhere(org)}
     ),
     -- Non-rejected findings of those inspections. cat = reviewer's CAT, else the model's, else 1 (as before);
     -- raw_cat has no fallback, for worst_cat (as before).
     f AS (
       SELECT d.inspection_id, COALESCE(d.severity, d.severity_suggested) AS raw_cat,
              COALESCE(d.severity, d.severity_suggested, 1) AS cat, d.trend, p.blade
         FROM detections d JOIN inspection_points p ON p.id = d.point_id
        WHERE d.inspection_id IN (SELECT inspection_id FROM latest) AND d.review_status != 'rejected'
     ),
     -- For the dashboard's health index (docs/analytics.md, section 3): findings per CAT 1-5, how many of them are
     -- worsening, and each blade's worst CAT (A, B, C).
     agg AS (
       SELECT inspection_id, MAX(raw_cat) AS worst_cat, COUNT(*) AS defects,
              json_array(SUM(cat = 1), SUM(cat = 2), SUM(cat = 3), SUM(cat = 4), SUM(cat = 5)) AS cat_counts,
              json_array(SUM(cat = 1 AND trend = 'worsening'), SUM(cat = 2 AND trend = 'worsening'),
                         SUM(cat = 3 AND trend = 'worsening'), SUM(cat = 4 AND trend = 'worsening'),
                         SUM(cat = 5 AND trend = 'worsening')) AS worsening_counts,
              json_array(MAX(CASE WHEN blade = 1 THEN cat END), MAX(CASE WHEN blade = 2 THEN cat END),
                         MAX(CASE WHEN blade = 3 THEN cat END)) AS blade_worst
         FROM f GROUP BY inspection_id
     )
     SELECT t.id, t.org_id, o.name AS org_name, t.code, t.name, t.site, t.state, t.latitude, t.longitude,
            t.manufacturer, t.model, t.blade_length_m, t.rotor_diameter_m, t.hub_height_m, t.rated_power_mw,
            t.commissioned_year, t.status, t.client_id, cl.name AS client_name,
            (t.cover_image_key IS NOT NULL) AS has_cover,
            (SELECT json_group_array(serial) FROM (SELECT serial FROM blades b WHERE b.turbine_id = t.id ORDER BY b.blade))
              AS blade_serials,
            li.id AS latest_inspection_id, li.inspection_date AS latest_inspection_date,
            li.image_count AS latest_image_count, li.package_status AS latest_package_status,
            a.worst_cat, COALESCE(a.defects, 0) AS defects,
            COALESCE(a.cat_counts, json_array(0, 0, 0, 0, 0)) AS cat_counts,
            COALESCE(a.worsening_counts, json_array(0, 0, 0, 0, 0)) AS worsening_counts,
            COALESCE(a.blade_worst, json_array(NULL, NULL, NULL)) AS blade_worst
       FROM latest l JOIN turbines t ON t.id = l.turbine_id JOIN organizations o ON o.id = t.org_id
                     LEFT JOIN clients cl ON cl.id = t.client_id
                     LEFT JOIN inspections li ON li.id = l.inspection_id
                     LEFT JOIN agg a ON a.inspection_id = li.id
      ORDER BY o.name, t.code`), org).all();
  const json = (v: unknown, empty: unknown[]) => { try { return v == null ? empty : JSON.parse(String(v)); } catch { return empty; } };
  return c.json({ turbines: results.map((t) => ({
    ...t,
    blade_serials: json(t.blade_serials, []),
    cat_counts: json(t.cat_counts, [0, 0, 0, 0, 0]),
    worsening_counts: json(t.worsening_counts, [0, 0, 0, 0, 0]),
    blade_worst: json(t.blade_worst, [null, null, null]),
  })) });
});

// Analytics uses the most recent published inspection per turbine so old inspections don't inflate active counts.
// The organization scope comes from the authenticated user (global admins may request an org_id filter).
// The latest inspection is looked up once per turbine (index idx_inspections_latest) instead of once per finding,
// and only for the turbines in scope: the organization filter is applied at the first read of turbines.
inspections.get("/analytics/anomalies", async (c) => {
  const org = orgScope(c, c.get("user"));
  const { results } = await bindScope(c.env.DB.prepare(
    `WITH latest AS (
       SELECT ${LATEST} AS id FROM turbines t ${scopeWhere(org)}
     )
     SELECT d.id, d.class AS type, COALESCE(d.severity, d.severity_suggested, 1) AS severity,
            d.review_status AS status, d.source, i.turbine_id AS turbineId, t.code AS assetCode,
            i.inspection_date AS inspDate
       FROM latest l
       JOIN inspections i ON i.id = l.id
       JOIN detections d ON d.inspection_id = i.id
       JOIN turbines t ON t.id = i.turbine_id
      ${scopeWhere(org, "i.org_id")} ${org == null ? "WHERE" : "AND"} COALESCE(d.review_status, 'pending') != 'rejected'
      ORDER BY i.inspection_date DESC, t.code, d.id`), org).all();
  return c.json({ defects: results });
});

inspections.get("/turbines/:id", async (c) => {
  const org = orgScope(c, c.get("user"));
  const id = c.req.param("id");
  const t = await c.env.DB.prepare("SELECT * FROM turbines WHERE id = ? AND (? IS NULL OR org_id = ?)").bind(id, org, org).first();
  if (!t) return c.json({ error: "Not found" }, 404);
  const { results } = await c.env.DB.prepare("SELECT blade, serial FROM blades WHERE turbine_id = ? ORDER BY blade").bind(id).all();
  return c.json({ turbine: t, blades: results });
});

inspections.get("/turbines/:id/inspections", async (c) => {
  const u = c.get("user");
  const org = orgScope(c, u);
  // worst_cat is read from the findings, not from inspection_points.max_severity / detection_count: older rows can
  // have those unset (NULL / 0) on points that do have findings, and a review then sets only the reviewed point.
  const { results } = await c.env.DB.prepare(
    `SELECT i.id, i.inspection_date, i.status, i.package_status, i.model_name, i.model_version, i.image_count,
            i.detection_count, i.published_at,
            (SELECT MAX(COALESCE(d.severity, d.severity_suggested)) FROM detections d
              WHERE d.inspection_id = i.id AND d.review_status != 'rejected') AS worst_cat
       FROM inspections i JOIN turbines t ON t.id = i.turbine_id
      WHERE i.turbine_id = ? AND (? IS NULL OR t.org_id = ?) AND i.status = 'published'
      ORDER BY i.inspection_date DESC, i.published_at DESC, i.id DESC`)
    .bind(c.req.param("id"), org, org).all();
  return c.json({ inspections: results });
});

inspections.get("/fleet/summary", async (c) => {
  const org = orgScope(c, c.get("user"));
  const latest = `SELECT ${LATEST} AS id FROM turbines t ${scopeWhere(org)}`;
  const live = `FROM detections d WHERE d.inspection_id IN (${latest}) AND d.review_status != 'rejected'`;
  const [byCat, byClass, turbines] = await c.env.DB.batch([
    bindScope(c.env.DB.prepare(`SELECT COALESCE(d.severity, d.severity_suggested) AS cat, COUNT(*) AS n ${live} GROUP BY 1 ORDER BY 1`), org),
    bindScope(c.env.DB.prepare(`SELECT d.class, COUNT(*) AS n ${live} GROUP BY 1 ORDER BY 2 DESC`), org),
    bindScope(c.env.DB.prepare(`SELECT COUNT(*) AS total, SUM(${LATEST} IS NOT NULL) AS inspected FROM turbines t
                       ${scopeWhere(org)}`), org),
  ]);
  return c.json({ by_cat: byCat.results, by_class: byClass.results, turbines: turbines.results[0] });
});

inspections.get("/inspections/:id/points", async (c) => {
  const u = c.get("user");
  const id = c.req.param("id");
  const insp = await ownedInspection(c.env.DB, u, id);
  if (!visible(u, insp)) return c.json({ error: "Not found" }, 404);   // same answer for "other org" and "missing"
  const [points, detections, blades] = await c.env.DB.batch([
    c.env.DB.prepare(
      `SELECT id, position_code, component, blade, side, point, zone, distance_m, captured_at, drone_altitude_m,
              status, reason, image_width, image_height, mm_per_px, detection_count, max_severity,
              (image_key IS NOT NULL) AS has_image
         FROM inspection_points WHERE inspection_id = ?
        ORDER BY CASE component WHEN 'blade' THEN 0 WHEN 'nacelle' THEN 1 ELSE 2 END, blade,
                 CASE side WHEN 'SS' THEN 0 WHEN 'LE' THEN 1 WHEN 'PS' THEN 2 ELSE 3 END, point`).bind(id),
    c.env.DB.prepare(
      `SELECT id, point_id, class, confidence, x_min, y_min, x_max, y_max, length_mm, width_mm,
              severity_suggested, severity_reason, severity, trend, review_status, source
         FROM detections WHERE inspection_id = ?`).bind(id),
    c.env.DB.prepare("SELECT blade, serial FROM blades WHERE turbine_id = ? ORDER BY blade").bind(insp!.turbine_id),
  ]);
  const { source_video, ...publicFields } = insp as InspectionRow & { source_video?: string | null };
  const inspection = canReview(u) ? { ...publicFields, source_video } : publicFields;
  return c.json({ inspection, blades: blades.results, points: points.results, detections: detections.results });
});

// One D1 query per photo (a blade map loads many): the session, its user and the point are read together, instead of
// requireUser's session lookup followed by the point lookup. The checks are requireUser's (acceptSession), the
// wind-sector check above, then the same organization and published checks as before.
inspections.get("/points/:id/image", async (c) => {
  const tokenHash = await sha256(requestToken(c));
  const row = await c.env.DB.prepare(
    `SELECT u.*, o.org_key, o.name AS org_name, o.is_platform,
            p.image_key AS point_image_key, i.org_id AS point_org_id, i.status AS point_status
       FROM users u JOIN organizations o ON o.id = u.org_id JOIN sessions s ON s.user_id = u.id
            LEFT JOIN inspection_points p ON p.id = ?3 LEFT JOIN inspections i ON i.id = p.inspection_id
      WHERE s.token_hash = ?1 AND s.expires_at > ?2 AND u.status = 'active'`)
    .bind(tokenHash, now(), Number(c.req.param("id")))
    .first<User & { point_image_key: string | null; point_org_id: string | null; point_status: string | null }>();
  const u = acceptSession(c, row ? { u: row, tokenHash } : null);
  if (u.sector !== "wind" && !isGlobalAdmin(u)) return c.json({ error: "Not found" }, 404);
  if (!u.point_image_key || u.point_status !== "published" || !(isGlobalAdmin(u) || u.point_org_id === u.org_id))
    return c.json({ error: "Not found" }, 404);
  return (await sendStoredFile(c, u.point_image_key, () => "image/webp")) ?? c.json({ error: "Image missing" }, 404);
});

// ---------- trend (new / stable / worsening) ----------
// Same rule as TREND_SQL in compliq_studio/compliq_studio/cloud.py: change both in one PR. Each finding of inspection ?2
// is compared with the same class at the same position code in inspection ?1, the turbine's previous published
// inspection, which the caller looks up once. The previous point is found through UNIQUE(inspection_id, position_code)
// and its findings through idx_detections_point, so a finding reads a few rows instead of every same-class finding of
// the previous inspection. An unknown length on either side is 'stable', never 'worsening'.
const TREND_SQL = `UPDATE detections SET trend = (
  SELECT CASE WHEN prev.id IS NULL THEN 'new'
              WHEN detections.length_mm IS NULL OR prev.length_mm IS NULL THEN 'stable'
              WHEN detections.length_mm > prev.length_mm * 1.1 THEN 'worsening'
              ELSE 'stable' END
    FROM (SELECT 1) LEFT JOIN (
      SELECT d2.id, d2.length_mm FROM inspection_points p1
        JOIN inspection_points p2 ON p2.inspection_id = ?1 AND p2.position_code = p1.position_code
        JOIN detections d2 ON d2.point_id = p2.id AND d2.class = detections.class AND d2.review_status != 'rejected'
       WHERE p1.id = detections.point_id
       ORDER BY d2.length_mm DESC LIMIT 1) prev)
WHERE inspection_id = ?2`;

export type TrendInspection = { id: string; inspection_date: string; published_at: string | null };

/** A turbine's published inspections, for trendStatements. */
export async function publishedInspections(db: D1Database, turbineId: string) {
  return (await db.prepare("SELECT id, inspection_date, published_at FROM inspections WHERE turbine_id = ? AND status = 'published'")
    .bind(turbineId).all<TrendInspection>()).results;
}

/** SQLite's ascending order for TEXT values (NULL first). */
const textOrder = (a: string | null, b: string | null) => (a === b ? 0 : a == null ? -1 : b == null ? 1 : a < b ? -1 : 1);

/**
 * Trend statements for every published inspection of one turbine (`rows`, with any change being saved already
 * applied). Each inspection is compared with its previous one: the latest, in the shared order
 * (inspection_date, published_at, id), of those with an earlier inspection date. No previous inspection: all 'new'.
 * Run after an inspection date change (the Inspection Studio does the same after a publish or a delete), so a
 * re-dated inspection never leaves the later ones with stale labels.
 */
export function trendStatements(db: D1Database, rows: TrendInspection[]) {
  const sorted = [...rows].sort((a, b) => textOrder(a.inspection_date, b.inspection_date)
    || textOrder(a.published_at, b.published_at) || textOrder(a.id, b.id));
  let firstOfDate = 0;                                    // index of the first inspection with the current date
  return sorted.map((row, i) => {
    if (i > 0 && sorted[i - 1].inspection_date !== row.inspection_date) firstOfDate = i;
    const prev = firstOfDate > 0 ? sorted[firstOfDate - 1] : null;
    return prev
      ? db.prepare(TREND_SQL).bind(prev.id, row.id)
      : db.prepare("UPDATE detections SET trend = 'new' WHERE inspection_id = ?").bind(row.id);
  });
}

// ---------- review ----------
inspections.patch("/detections/:id", async (c) => {
  const u = c.get("user");
  if (!canReview(u)) return c.json({ error: "Not allowed" }, 403);
  const b = await readJson<{ class?: string; severity?: number; review_status?: string; note?: string }>(c);
  if (b.review_status !== undefined && !["pending", "confirmed", "rejected", "corrected"].includes(String(b.review_status)))
    return c.json({ error: "review_status must be pending, confirmed, rejected or corrected" }, 400);
  if (b.severity != null && !Number.isInteger(b.severity)) return c.json({ error: "severity must be a whole CAT number" }, 400);
  if (b.note != null) b.note = String(b.note).slice(0, 2000);
  const d = await c.env.DB.prepare(
    `SELECT d.* FROM detections d JOIN inspections i ON i.id = d.inspection_id
      WHERE d.id = ? AND i.status = 'published' AND (? = 1 OR i.org_id = ?)`).bind(c.req.param("id"), isGlobalAdmin(u) ? 1 : 0, u.org_id)
    .first<{ id: string; point_id: number; inspection_id: string; class: string; severity: number | null;
            severity_suggested: number | null; review_status: string }>();
  if (!d) return c.json({ error: "Not found" }, 404);
  const range = await c.env.DB.prepare("SELECT cat_min, cat_max FROM defect_classes WHERE code = ?")
    .bind(b.class ?? d.class).first<{ cat_min: number; cat_max: number }>();
  if (!range) return c.json({ error: "Unknown class" }, 400);
  if (b.severity != null && (b.severity < range.cat_min || b.severity > range.cat_max))
    return c.json({ error: `CAT must be ${range.cat_min}-${range.cat_max} for this class` }, 400);
  // A new class without a CAT: a CAT (the reviewer's, else the model's) outside the new class's range is clamped
  // into it. A CAT that already fits is kept as it is.
  let severity = b.severity ?? d.severity;
  const current = d.severity ?? d.severity_suggested;
  if (b.class != null && b.severity == null && current != null && (current < range.cat_min || current > range.cat_max))
    severity = Math.min(range.cat_max, Math.max(range.cat_min, current));
  const after = { class: b.class ?? d.class, severity, review_status: b.review_status ?? "confirmed" };
  // Rejecting or un-rejecting changes how many findings the point and the inspection have: recount both in the same
  // batch (non-rejected findings, as the Studio wrote them at publish). Other reviews leave the counts alone.
  const recount = (d.review_status === "rejected") !== (after.review_status === "rejected");
  await c.env.DB.batch([
    c.env.DB.prepare("UPDATE detections SET class = ?, severity = ?, review_status = ?, updated_by = ?, updated_at = ? WHERE id = ?")
      .bind(after.class, after.severity, after.review_status, u.id, now(), d.id),
    c.env.DB.prepare(
      `UPDATE inspection_points SET max_severity = (SELECT MAX(COALESCE(severity, severity_suggested)) FROM detections
         WHERE point_id = inspection_points.id AND review_status != 'rejected')${recount ? `,
         detection_count = (SELECT COUNT(*) FROM detections WHERE point_id = inspection_points.id AND review_status != 'rejected')` : ""}
       WHERE id = ?`).bind(d.point_id),
    ...(recount ? [c.env.DB.prepare(
      `UPDATE inspections SET detection_count = (SELECT COUNT(*) FROM detections WHERE inspection_id = ?1 AND review_status != 'rejected')
        WHERE id = ?1`).bind(d.inspection_id)] : []),
    c.env.DB.prepare("INSERT INTO reviews (detection_id, user_id, action, before_json, after_json, note) VALUES (?, ?, ?, ?, ?, ?)")
      .bind(d.id, u.id, after.review_status === "rejected" ? "reject" : b.class ? "correct" : b.severity ? "set_severity" : "confirm",
        JSON.stringify({ class: d.class, severity: d.severity, review_status: d.review_status }), JSON.stringify(after), b.note ?? null),
  ]);
  return c.json({ detection: { id: d.id, ...after } });
});

