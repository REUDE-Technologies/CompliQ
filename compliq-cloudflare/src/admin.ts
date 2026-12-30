// Admin routes: same paths and shapes as the old server, with the permission holes closed.
import { Hono } from "hono";
import {
  type Env, type User, USER_SELECT, ROLES, publicUser, organizationKey, fail, readJson, str, requireUser,
  requireGlobalAdmin, requireSolarAdmin, isGlobalAdmin, isSolarAdmin, EMAIL, checkText,
} from "./auth";
import { hashPassword, passwordProblem, temporaryPassword } from "./security";
import { publishedInspections, trendStatements } from "./inspections";

export const admin = new Hono<Env>();
admin.use("*", requireUser);

const STATUSES = ["active", "pending", "rejected", "disabled"];
const PLATFORM_KEY = "reudetechnologies";

type OverviewRow = { totalUsers: number; reports: number } & Record<string, number>;
const overviewStmt = (db: D1Database) => db.prepare(
  `SELECT (SELECT COUNT(*) FROM users WHERE global_admin = 0) AS totalUsers,
          (SELECT COUNT(*) FROM users WHERE global_admin = 0 AND status = 'pending') AS pendingUsers,
          (SELECT COUNT(*) FROM organizations) AS totalOrganizations,
          (SELECT COUNT(*) FROM users WHERE global_admin = 0 AND last_login_at >= ?) AS activeUsers30d,
          (SELECT COUNT(*) FROM activity_events WHERE type = 'upload') AS uploads,
          (SELECT COUNT(*) FROM activity_events WHERE type = 'report') AS reports`)
  .bind(new Date(Date.now() - 30 * 86_400_000).toISOString());
const overviewOf = (r: OverviewRow) =>
  ({ ...r, reportsPerUser: r.totalUsers ? Number((r.reports / r.totalUsers).toFixed(1)) : 0 });
const usersStmt = (db: D1Database, where = "") => db.prepare(`${USER_SELECT} ${where} ORDER BY o.name, u.email`);
const allUsers = async (db: D1Database, where = "", ...binds: unknown[]) =>
  (await usersStmt(db, where).bind(...binds).all<User>()).results.map(publicUser);

admin.get("/users", requireGlobalAdmin, async (c) => c.json(await allUsers(c.env.DB)));
// "Book Your Demo" requests from the landing page (src/demo.ts), newest first.
admin.get("/demo-requests", requireGlobalAdmin, async (c) => {
  const { results } = await c.env.DB.prepare(
    `SELECT id, name, organization, email, subject, message, created_at
       FROM demo_requests ORDER BY created_at DESC, id DESC LIMIT 500`).all();
  return c.json({ requests: results });
});
admin.get("/overview", requireGlobalAdmin, async (c) => c.json(overviewOf((await overviewStmt(c.env.DB).first<OverviewRow>())!)));
admin.get("/dashboard", requireGlobalAdmin, async (c) => {
  const db = c.env.DB;
  // One D1 round trip for the three reads.
  const [users, orgs, ov] = await db.batch([
    usersStmt(db),
    db.prepare("SELECT name, org_key AS orgKey FROM organizations ORDER BY name"),
    overviewStmt(db),
  ]);
  return c.json({ users: (users.results as User[]).map(publicUser), organizations: orgs.results,
    overview: { ...overviewOf(ov.results[0] as OverviewRow), totalOrganizations: orgs.results.length } });
});

// ---------- user sync (the admin pages send their user list here) ----------
type SyncInput = Record<string, unknown>;

/**
 * Creates missing users and updates existing ones in ONE D1 batch (all or nothing).
 * Differences from the old server: only fields that are sent are changed (a partial object no longer resets
 * role and status), global administrators can never be changed here, and a solar administrator can only
 * manage solar accounts below Administrator.
 */
async function syncUsers(db: D1Database, actor: User, inputs: SyncInput[], solarOnly: boolean) {
  if (inputs.length > 500) fail(413, "Send at most 500 users at a time.");
  const orgRows = (await db.prepare("SELECT id, org_key FROM organizations").all<{ id: string; org_key: string }>()).results;
  const orgs = new Map(orgRows.map((o) => [o.org_key, o.id]));
  const emails = [...new Set(inputs.map((i) => str(i.email, 254).toLowerCase()).filter(Boolean))];
  const existing = (await db.prepare(
    `SELECT u.id, u.email, u.sector, u.role, u.status, u.global_admin, u.first_name, u.last_name, u.phone, u.bio, u.gst,
            u.pan, u.provisioned, o.org_key FROM users u JOIN organizations o ON o.id = u.org_id
      WHERE u.email IN (SELECT value FROM json_each(?))`).bind(JSON.stringify(emails))
    .all<Record<string, string | number> & { id: string; role: string; global_admin: number }>()).results;
  const byIdentity = new Map(existing.map((e) => [`${e.email}|${e.org_key}|${e.sector}`, e]));

  const stmts: D1PreparedStatement[] = [];
  let synced = 0;
  for (const input of inputs) {
    const email = str(input.email, 254).toLowerCase();
    const orgName = str(input.org, 120);
    if (!email || !orgName) continue;
    const orgKey = organizationKey(input.orgKey || orgName);
    const sector = solarOnly ? "solar" : input.sector === "solar" ? "solar" : "wind";
    const found = byIdentity.get(`${email}|${orgKey}|${sector}`);
    if (found?.global_admin) continue;                                   // never touched from here
    // The solar admin page sends its whole list, including Administrators (itself too): leave those unchanged.
    if (solarOnly && found?.role === "Administrator") continue;
    if (solarOnly && input.role === "Administrator")
      fail(403, `Only the global administrator can make Administrator accounts (${email}).`);
    if (input.role !== undefined && !ROLES.includes(String(input.role))) fail(400, `Unknown role for ${email}.`);
    if (input.status !== undefined && !STATUSES.includes(String(input.status))) fail(400, `Unknown status for ${email}.`);
    // An entry the page still has but that has no account and no password (e.g. a failed earlier attempt): skip it.
    if (!found && !input.password) continue;
    if (!found && !EMAIL.test(email)) fail(400, `${email} is not a valid email address.`);

    let orgId = orgs.get(orgKey);
    if (!orgId) {
      checkText(`Organization for ${email}`, orgName);
      orgId = crypto.randomUUID();
      orgs.set(orgKey, orgId);
      stmts.push(db.prepare("INSERT INTO organizations (id, name, org_key) VALUES (?, ?, ?)").bind(orgId, orgName, orgKey));
    }
    const fields: Record<string, string | number> = {};
    const map: Record<string, string> = { firstName: "first_name", lastName: "last_name", role: "role", status: "status",
      phone: "phone", bio: "bio", gst: "gst", pan: "pan" };
    for (const [k, col] of Object.entries(map)) {
      if (input[k] === undefined) continue;
      const v = str(input[k], k === "bio" ? 1000 : 120);
      if (found && String(found[col] ?? "") === v) continue;            // unchanged: no check, no write
      fields[col] = checkText(`${k} for ${email}`, v, k === "bio" ? "long" : "short");
    }
    if (input.provisioned !== undefined && (!found || Number(found.provisioned) !== (input.provisioned ? 1 : 0)))
      fields.provisioned = input.provisioned ? 1 : 0;

    if (found) {
      const cols = Object.keys(fields);
      if (cols.length) stmts.push(db.prepare(`UPDATE users SET ${cols.map((k) => `${k} = ?`).join(", ")} WHERE id = ?`)
        .bind(...Object.values(fields), found.id));
    } else {
      const password = String(input.password ?? "");
      const problem = passwordProblem(password, email);
      if (problem) fail(400, `A valid password is required to create ${email}. ${problem}`);
      const row = { id: crypto.randomUUID(), org_id: orgId, email, sector, role: "Fleet Operator", status: "active",
        ...fields, password_hash: await hashPassword(password) };
      const cols = Object.keys(row);
      stmts.push(db.prepare(`INSERT INTO users (${cols.join(", ")}) VALUES (${cols.map(() => "?").join(", ")})`)
        .bind(...Object.values(row)));
      byIdentity.set(`${email}|${orgKey}|${sector}`, { ...row, global_admin: 0, org_key: orgKey } as never);
    }
    synced++;
  }
  stmts.push(db.prepare("INSERT INTO activity_events (org_id, user_id, type, detail_json) VALUES (?, ?, 'users_synced', ?)")
    .bind(actor.org_id, actor.id, JSON.stringify({ count: synced, solarOnly })));
  await db.batch(stmts);
  return synced;
}

admin.post("/users/sync", requireGlobalAdmin, async (c) => {
  const b = await readJson<{ users?: SyncInput[] }>(c, 2 * 1024 * 1024);
  const synced = await syncUsers(c.env.DB, c.get("user"), Array.isArray(b.users) ? b.users : [], false);
  return c.json({ success: true, synced });
});
admin.post("/solar/users/sync", requireSolarAdmin, async (c) => {
  const b = await readJson<{ users?: SyncInput[] }>(c, 2 * 1024 * 1024);
  const synced = await syncUsers(c.env.DB, c.get("user"), Array.isArray(b.users) ? b.users : [], true);
  return c.json({ success: true, synced });
});

admin.get("/solar/users", requireSolarAdmin, async (c) => c.json(await allUsers(c.env.DB, "WHERE u.sector = 'solar'")));

// DELETE ?email=  (optionally &orgKey= and &sector= to remove only one of several same-email accounts)
async function deleteUsers(c: import("./auth").C, solarOnly: boolean) {
  const email = str(c.req.query("email"), 254).toLowerCase();
  if (!email) fail(400, "A removable account email is required.");
  const orgKey = c.req.query("orgKey");
  const sector = solarOnly ? "solar" : c.req.query("sector");
  const r = await c.env.DB.prepare(
    `DELETE FROM users WHERE email = ?1 AND global_admin = 0 AND id != ?4
        AND (?2 IS NULL OR org_id = (SELECT id FROM organizations WHERE org_key = ?2))
        AND (?3 IS NULL OR sector = ?3)
        AND (?5 = 0 OR role != 'Administrator')`)
    .bind(email, orgKey ? organizationKey(orgKey) : null, sector ?? null, c.get("user").id, solarOnly ? 1 : 0).run();
  return c.json({ success: true, deleted: r.meta.changes });
}
admin.delete("/users", requireGlobalAdmin, (c) => deleteUsers(c, false));
admin.delete("/solar/users", requireSolarAdmin, (c) => deleteUsers(c, true));

// ---------- password reset (new) ----------
admin.post("/users/reset-password", async (c) => {
  const actor = c.get("user");
  if (!isGlobalAdmin(actor) && !isSolarAdmin(actor)) fail(403, "Administrator access is required.");
  const b = await readJson(c);
  const email = str(b.email, 254).toLowerCase();
  const sector = b.sector === "solar" ? "solar" : "wind";
  const target = await c.env.DB.prepare(`${USER_SELECT} WHERE u.email = ? AND o.org_key = ? AND u.sector = ?`)
    .bind(email, organizationKey(b.orgKey), sector).first<User>();
  if (!target) fail(404, "Account not found.");
  if (target!.global_admin && target!.id !== actor.id) fail(403, "Another global administrator cannot be reset here.");
  if (!isGlobalAdmin(actor) && (target!.sector !== "solar" || target!.role === "Administrator"))
    fail(403, "Solar administrators can reset solar accounts below Administrator only.");
  const temp = temporaryPassword();
  await c.env.DB.batch([
    c.env.DB.prepare("UPDATE users SET password_hash = ?, must_change_password = 1 WHERE id = ?").bind(await hashPassword(temp), target!.id),
    c.env.DB.prepare("DELETE FROM sessions WHERE user_id = ?").bind(target!.id),
  ]);
  return c.json({ success: true, temporaryPassword: temp });
});

// ---------- organizations ----------
/**
 * Every organization gets its own random one-time operator password (the old server gave all of them the same one).
 * The login email is the one the admin typed; without one it falls back to the old operator@<orgKey>.tech.
 * must_change_password = 1, so the first sign-in asks for a new password.
 */
async function createOperator(db: D1Database, orgId: string, orgKey: string, email = `operator@${orgKey}.tech`) {
  const temp = temporaryPassword();
  const id = crypto.randomUUID();
  const stmt = db.prepare(
    `INSERT INTO users (id, org_id, email, first_name, last_name, role, sector, status, provisioned, must_change_password, password_hash)
     VALUES (?, ?, ?, 'Fleet', 'Operator', 'Fleet Operator', 'wind', 'active', 1, 1, ?)`)
    .bind(id, orgId, email, await hashPassword(temp));
  return { id, temp, stmt };
}
const userById = (db: D1Database, id: string) => db.prepare(`${USER_SELECT} WHERE u.id = ?`).bind(id).first<User>();

// Organization list for the admin console and the dashboard's "Viewing" switcher (global admin only).
admin.get("/organizations", requireGlobalAdmin, async (c) => {
  const { results } = await c.env.DB.prepare(
    `SELECT o.id, o.name, o.org_key AS orgKey, o.is_platform AS isPlatform, o.created_at AS createdAt,
            (SELECT COUNT(*) FROM users u WHERE u.org_id = o.id) AS members,
            (SELECT COUNT(*) FROM users u WHERE u.org_id = o.id AND u.status = 'active') AS activeMembers,
            (SELECT COUNT(*) FROM turbines t WHERE t.org_id = o.id) AS turbines,
            (SELECT COUNT(*) FROM inspections i WHERE i.org_id = o.id AND i.status = 'published') AS inspectionsPublished,
            (SELECT MAX(e.created_at) FROM activity_events e WHERE e.org_id = o.id) AS lastActivity
       FROM organizations o ORDER BY o.is_platform DESC, o.name`).all<Record<string, unknown>>();
  return c.json({ organizations: results.map((o) => ({ ...o, isPlatform: o.isPlatform === 1 })) });
});

admin.post("/organizations", requireGlobalAdmin, async (c) => {
  const db = c.env.DB;
  const body = await readJson(c);
  const name = str(body.name, 120);
  if (!name) fail(400, "Organization name is required.");
  checkText("Organization name", name);         // the admin pages show it as HTML
  // Login email for the organization's first account (any address); optional for older callers.
  const email = str(body.email, 254).toLowerCase();
  if (email && !EMAIL.test(email)) fail(400, "Enter a valid email address for the organization's login.");
  const orgKey = organizationKey(name);
  if (orgKey === PLATFORM_KEY || orgKey === "organization") fail(409, "This organization already exists.");
  if (await db.prepare("SELECT 1 FROM organizations WHERE org_key = ?").bind(orgKey).first())
    fail(409, "An organization with this name already exists.");
  const orgId = crypto.randomUUID();
  const op = await createOperator(db, orgId, orgKey, email || undefined);
  await db.batch([db.prepare("INSERT INTO organizations (id, name, org_key) VALUES (?, ?, ?)").bind(orgId, name, orgKey), op.stmt]);
  return c.json({ organization: { name, orgKey }, operator: publicUser((await userById(db, op.id))!), defaultPassword: op.temp }, 201);
});

// Create the organization, or repair it by adding its missing operator. (Solar admin route kept from the old server.)
// A solar administrator can no longer repair an organization that already exists (only a global administrator who
// also passes the solar check can): otherwise a solar administrator could type any customer's name and receive the
// password of a new Fleet Operator account inside that organization.
admin.post("/solar/organizations", requireSolarAdmin, async (c) => {
  const db = c.env.DB;
  const name = str((await readJson(c)).name, 120);
  if (!name) fail(400, "Organization name is required.");
  checkText("Organization name", name);         // the admin pages show it as HTML
  const orgKey = organizationKey(name);
  if (orgKey === PLATFORM_KEY || orgKey === "organization") fail(409, "This organization already exists.");
  const existing = await db.prepare("SELECT id, name FROM organizations WHERE org_key = ?").bind(orgKey).first<{ id: string; name: string }>();
  if (existing && !isGlobalAdmin(c.get("user"))) {
    const operator = await db.prepare(`${USER_SELECT} WHERE u.org_id = ? AND u.email = ? AND u.sector = 'wind'`)
      .bind(existing.id, `operator@${orgKey}.tech`).first<User>();
    return c.json({ organization: { name: existing.name, orgKey }, operator: operator ? publicUser(operator) : null, repaired: false });
  }
  const orgId = existing?.id ?? crypto.randomUUID();
  const stmts: D1PreparedStatement[] = [];
  if (!existing) stmts.push(db.prepare("INSERT INTO organizations (id, name, org_key) VALUES (?, ?, ?)").bind(orgId, name, orgKey));
  const current = await db.prepare("SELECT id FROM users WHERE org_id = ? AND email = ? AND sector = 'wind'")
    .bind(orgId, `operator@${orgKey}.tech`).first<{ id: string }>();
  let operatorId = current?.id;
  let defaultPassword: string | undefined;
  if (!current) {
    const op = await createOperator(db, orgId, orgKey);
    stmts.push(op.stmt);
    operatorId = op.id;
    defaultPassword = op.temp;
  }
  if (stmts.length) await db.batch(stmts);
  return c.json({ organization: { name: existing?.name ?? name, orgKey }, operator: publicUser((await userById(db, operatorId!))!),
    defaultPassword, repaired: Boolean(existing) }, existing ? 200 : 201);
});

admin.delete("/organizations/:orgKey", requireGlobalAdmin, async (c) => {
  const db = c.env.DB;
  const orgKey = organizationKey(c.req.param("orgKey"));
  const org = await db.prepare("SELECT id, name, is_platform FROM organizations WHERE org_key = ?").bind(orgKey)
    .first<{ id: string; name: string; is_platform: number }>();
  if (!org) fail(404, "Organization not found.");
  if (org!.is_platform) fail(400, "The built-in organization cannot be removed.");
  const counts = await db.prepare(
    `SELECT (SELECT COUNT(*) FROM users WHERE org_id = ?1) AS users,
            (SELECT COUNT(*) FROM sessions s JOIN users u ON u.id = s.user_id WHERE u.org_id = ?1) AS sessions,
            (SELECT COUNT(*) FROM fleet_data WHERE org_id = ?1) AS data`).bind(org!.id)
    .first<{ users: number; sessions: number; data: number }>();
  // Rows first, in one batch with a note of the org's file folder: the organization disappears at once (ON DELETE
  // CASCADE removes users, sessions, inspections) and no row is ever left pointing at a deleted photo. Its files
  // (inspection images, JSON store, covers) are then deleted here as far as one request allows, and the daily cron
  // (cleanupDeletedFiles) finishes the folder however large it is.
  const prefix = `org/${org!.id}/`;
  let queued = true;
  try {
    await db.batch([
      db.prepare("INSERT OR IGNORE INTO r2_cleanup (prefix, reason) VALUES (?, ?)").bind(prefix, `organization ${orgKey} deleted`),
      db.prepare("DELETE FROM organizations WHERE id = ?").bind(org!.id),
    ]);
  } catch (e) {
    if (!/no such table/i.test(e instanceof Error ? e.message : String(e))) throw e;
    queued = false;   // migration 0006 not applied yet: the old order, files first and then the rows
  }
  if (queued) {
    try { await drainR2Prefix(db, c.env.FILES, prefix, ORG_DELETE_PAGES); }
    catch (e) { console.error("Organization files left for the daily clean-up:", e instanceof Error ? e.message : e); }
  } else {
    let cursor: string | undefined;
    for (let page = 0; page < 40; page++) {
      const list = await c.env.FILES.list({ prefix, cursor, limit: 1000 });
      if (list.objects.length) await c.env.FILES.delete(list.objects.map((o) => o.key));
      if (!list.truncated) break;
      cursor = list.cursor;
    }
    await db.prepare("DELETE FROM organizations WHERE id = ?").bind(org!.id).run();
  }
  return c.json({ success: true, organization: org!.name, removedUsers: counts!.users, revokedSessions: counts!.sessions,
    removedDataRecords: counts!.data });
});

// ---------- files of deleted organizations (r2_cleanup, migration 0006) ----------
const ORG_DELETE_PAGES = 10;     // pages of 1000 files deleted inside the delete request itself
const CLEANUP_PAGES = 20;        // pages per daily run, over all folders (each page: one list + one delete)

/**
 * Deletes up to `pages` pages of files under a queued prefix. Always lists from the start (deleted keys are gone),
 * so it can stop and resume anywhere. When the folder is empty its r2_cleanup line is removed. Returns the pages used.
 */
async function drainR2Prefix(db: D1Database, files: R2Bucket, prefix: string, pages: number) {
  let used = 0;
  let deleted = 0;
  let empty = false;
  try {
    while (used < pages) {
      const list = await files.list({ prefix, limit: 1000 });
      used++;
      if (list.objects.length) {
        await files.delete(list.objects.map((o) => o.key));
        deleted += list.objects.length;
      }
      if (!list.truncated) { empty = true; break; }
    }
  } finally {
    if (empty) await db.prepare("DELETE FROM r2_cleanup WHERE prefix = ?").bind(prefix).run();
    else if (deleted) await db.prepare("UPDATE r2_cleanup SET deleted = deleted + ? WHERE prefix = ?").bind(deleted, prefix).run();
  }
  return used;
}

/** Daily cron: keeps deleting the queued folders of deleted organizations until each is empty. */
export async function cleanupDeletedFiles(db: D1Database, files: R2Bucket) {
  let rows: { prefix: string }[];
  try {
    // Only folders that can be drained (an organization's own folder, organization gone) count towards the 20, so a
    // line that never qualifies cannot hold the queue up.
    rows = (await db.prepare(
      `SELECT c.prefix FROM r2_cleanup c
        WHERE c.prefix LIKE 'org/%/'
          AND NOT EXISTS (SELECT 1 FROM organizations o WHERE o.id = substr(c.prefix, 5, length(c.prefix) - 5))
        ORDER BY c.created_at LIMIT 20`).all<{ prefix: string }>()).results;
  } catch (e) {
    if (/no such table/i.test(e instanceof Error ? e.message : String(e))) return;   // migration 0006 not applied yet
    throw e;
  }
  let budget = CLEANUP_PAGES;
  for (const { prefix } of rows) {
    // only an organization's own folder, and only once that organization is gone
    const id = /^org\/([^/]+)\/$/.exec(prefix)?.[1];
    if (!id || await db.prepare("SELECT 1 FROM organizations WHERE id = ?").bind(id).first()) continue;
    if (budget <= 0) break;
    budget -= await drainR2Prefix(db, files, prefix, budget);
  }
}

// ---------- fleet details of another organization's turbines (global admin only; REUDE's turbines stay untouched) ----------
// The dashboard reloads these columns from D1 on every visit, so this is where location, megawatts and the rest are fixed.
const TURBINE_TEXT = { name: "Turbine name", site: "Site", state: "State", manufacturer: "Manufacturer", model: "Model" } as const;
const TURBINE_NUMBERS = {
  latitude: { label: "Latitude", min: -90, max: 90 },
  longitude: { label: "Longitude", min: -180, max: 180 },
  rated_power_mw: { label: "Rated power (MW)", min: 0, max: 50 },
  rotor_diameter_m: { label: "Rotor diameter (m)", min: 0, max: 400 },
  hub_height_m: { label: "Hub height (m)", min: 0, max: 300 },
  blade_length_m: { label: "Blade length (m)", min: 0, max: 200 },
} as const;

/** A number field from the form: blank clears it (NULL), anything else must be a number inside the range. */
function turbineNumber(v: unknown, f: { label: string; min: number; max: number }) {
  if (v === null || v === undefined || String(v).trim() === "") return null;
  const n = Number(String(v).trim());
  if (!Number.isFinite(n) || n < f.min || n > f.max) fail(400, `${f.label} must be a number from ${f.min} to ${f.max}.`);
  return n;
}

admin.patch("/turbines/:id", requireGlobalAdmin, async (c) => {
  const db = c.env.DB;
  const turbine = await db.prepare(
    `SELECT t.id, t.org_id, t.code, o.name AS org_name, o.is_platform FROM turbines t JOIN organizations o ON o.id = t.org_id
      WHERE t.id = ?`).bind(c.req.param("id")).first<{ id: string; org_id: string; code: string; org_name: string; is_platform: number }>();
  if (!turbine) fail(404, "Turbine not found.");
  if (turbine!.is_platform) fail(403, `Turbines of ${turbine!.org_name} are not edited here.`);
  const body = await readJson(c);

  // Only the fields sent are changed. The turbine code is not editable: inspection packages find the turbine by it.
  const sets: string[] = [];
  const binds: unknown[] = [];
  for (const [col, label] of Object.entries(TURBINE_TEXT)) {
    if (!(col in body)) continue;
    const v = str(body[col], 121);
    if (v.length > 120) fail(400, `${label} can be at most 120 characters.`);
    sets.push(`${col} = ?`);
    binds.push(v ? checkText(label, v) : null);
  }
  for (const [col, f] of Object.entries(TURBINE_NUMBERS)) {
    if (!(col in body)) continue;
    sets.push(`${col} = ?`);
    binds.push(turbineNumber(body[col], f));
  }
  if ("commissioned_year" in body) {
    const y = turbineNumber(body.commissioned_year, { label: "Commissioned year", min: 1980, max: new Date().getUTCFullYear() + 1 });
    if (y !== null && !Number.isInteger(y)) fail(400, "Commissioned year must be a whole year, e.g. 2015.");
    sets.push("commissioned_year = ?");
    binds.push(y);
  }

  const stmts: D1PreparedStatement[] = [];
  if (sets.length) stmts.push(db.prepare(`UPDATE turbines SET ${sets.join(", ")} WHERE id = ?`).bind(...binds, turbine!.id));
  if ("blade_serials" in body) {
    // Blade serials A, B, C (blades 1-3); a blank one is removed.
    const serials = body.blade_serials;
    if (!Array.isArray(serials) || serials.length > 3) fail(400, "Blade serials must be a list of up to 3 values (A, B, C).");
    // The dashboard reads serials by position (first = A), so a blank blade cannot sit before a filled one.
    const filled = (serials as unknown[]).map((s) => !!str(s, 61));
    if (filled.some((f, i) => !f && filled.slice(i + 1).some(Boolean))) fail(400, "Fill blade serials in order: A, then B, then C.");
    [0, 1, 2].forEach((i) => {                         // a blade left out of the list is removed too
      const serial = str((serials as unknown[])[i], 61);
      if (serial.length > 60) fail(400, `Blade ${"ABC"[i]} serial can be at most 60 characters.`);
      if (serial) checkText(`Blade ${"ABC"[i]} serial`, serial);
      stmts.push(serial
        ? db.prepare(`INSERT INTO blades (turbine_id, blade, serial) VALUES (?, ?, ?)
                        ON CONFLICT (turbine_id, blade) DO UPDATE SET serial = excluded.serial`).bind(turbine!.id, i + 1, serial)
        : db.prepare("DELETE FROM blades WHERE turbine_id = ? AND blade = ?").bind(turbine!.id, i + 1));
    });
  }
  if (!stmts.length) fail(400, "Nothing to change.");
  stmts.push(db.prepare("INSERT INTO activity_events (org_id, user_id, type, detail_json) VALUES (?, ?, 'turbine_edited', ?)")
    .bind(turbine!.org_id, c.get("user").id, JSON.stringify({ turbine: turbine!.code, fields: Object.keys(body) })));
  await db.batch(stmts);                                  // one transaction

  const row = await db.prepare(
    `SELECT t.id, t.org_id, t.code, t.name, t.site, t.state, t.latitude, t.longitude, t.manufacturer, t.model,
            t.blade_length_m, t.rotor_diameter_m, t.hub_height_m, t.rated_power_mw, t.commissioned_year,
            (SELECT json_group_array(serial) FROM (SELECT serial FROM blades b WHERE b.turbine_id = t.id ORDER BY b.blade))
              AS blade_serials
       FROM turbines t WHERE t.id = ?`).bind(turbine!.id).first<Record<string, unknown>>();
  return c.json({ turbine: { ...row, blade_serials: JSON.parse(String(row!.blade_serials ?? "[]")) } });
});

// ---------- inspection date (admin console, Fleet tab) ----------
// Fixes the date of an inspection of another organization. The latest published date is the "last inspection" on the
// dashboard and the report, so a change can make a different inspection the latest. The trend labels (new / stable /
// worsening) of the turbine's published inspections are worked out again in the same transaction, because the order
// of its inspections may have changed.
admin.patch("/inspections/:id", requireGlobalAdmin, async (c) => {
  const db = c.env.DB;
  const insp = await db.prepare(
    `SELECT i.id, i.org_id, i.turbine_id, i.inspection_date, i.status, t.code, o.name AS org_name, o.is_platform
       FROM inspections i JOIN turbines t ON t.id = i.turbine_id JOIN organizations o ON o.id = i.org_id
      WHERE i.id = ?`).bind(c.req.param("id"))
    .first<{ id: string; org_id: string; turbine_id: string; inspection_date: string; status: string; code: string;
      org_name: string; is_platform: number }>();
  // Drafts are the Inspection Studio's until they are published; only published inspections are edited here.
  if (!insp || insp.status !== "published") fail(404, "Inspection not found.");
  if (insp!.is_platform) fail(403, `Inspections of ${insp!.org_name} are not edited here.`);
  const date = str((await readJson(c)).inspection_date, 11);
  const parsed = /^\d{4}-\d{2}-\d{2}$/.test(date) ? new Date(`${date}T00:00:00Z`) : null;
  if (!parsed || Number.isNaN(parsed.getTime()) || parsed.toISOString().slice(0, 10) !== date)
    fail(400, "Enter the inspection date as a real date, e.g. 2026-11-17.");
  const today = new Date().toISOString().slice(0, 10);
  if (date > today) fail(400, "The inspection date cannot be in the future.");
  if (date < "2000-01-01") fail(400, "The inspection date must be in 2000 or later.");
  const before = String(insp!.inspection_date).slice(0, 10);
  if (date === before) return c.json({ inspection: { id: insp!.id, inspection_date: insp!.inspection_date } });
  // Only the day changes: a stored time and offset (Inspection Studio dates are ISO timestamps) are kept, so the
  // turbine's dates stay in one format and still sort correctly as text.
  const stored = String(insp!.inspection_date);
  const value = date + (/^\d{4}-\d{2}-\d{2}[T ]/.test(stored) ? stored.slice(10) : "");
  const published = (await publishedInspections(db, insp!.turbine_id))
    .map((r) => (r.id === insp!.id ? { ...r, inspection_date: value } : r));
  await db.batch([
    db.prepare("UPDATE inspections SET inspection_date = ? WHERE id = ?").bind(value, insp!.id),
    ...trendStatements(db, published),
    db.prepare("INSERT INTO activity_events (org_id, user_id, type, detail_json) VALUES (?, ?, 'inspection_edited', ?)")
      .bind(insp!.org_id, c.get("user").id, JSON.stringify({ inspection_id: insp!.id, turbine: insp!.code, from: before, to: date })),
  ]);
  return c.json({ inspection: { id: insp!.id, inspection_date: value } });
});
