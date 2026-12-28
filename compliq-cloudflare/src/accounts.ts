// Sign-up, sign-in, account and the dashboard JSON store: same paths and shapes as the old Express server.
import { Hono } from "hono";
import { setCookie, deleteCookie } from "hono/cookie";
import {
  type Env, type User, USER_SELECT, SELF_SERVICE_ROLES, publicUser, organizationKey, now, clientIp, fail, readJson,
  str, checkOrigin, sessionToken, requireUser, isGlobalAdmin, isSolarAdmin, canWriteFleetData, tooManyFailures,
  recordFailure, EMAIL, checkText, unsafeJson, type C,
} from "./auth";
import { hashPassword, verifyPassword, dummyVerify, randomToken, sha256, passwordProblem } from "./security";

export const accounts = new Hono<Env>();

accounts.get("/health", async (c) => {
  await c.env.DB.prepare("SELECT 1").first();
  return c.json({ status: "ok", database: "connected" });
});

// Organization list for the platform admins (the solar admin page uses it). It used to be public and fill the
// login page's organization dropdown; sign-in now finds the organization from the email, so the list is private.
accounts.get("/organizations", requireUser, async (c) => {
  const u = c.get("user");
  if (!isGlobalAdmin(u) && !isSolarAdmin(u)) fail(404, "Not found.");
  const { results } = await c.env.DB.prepare(
    `SELECT o.name, o.org_key AS orgKey FROM organizations o
      WHERE EXISTS (SELECT 1 FROM users u WHERE u.org_id = o.id AND u.status = 'active') ORDER BY o.name`).all();
  return c.json(results);
});

accounts.post("/auth/register", async (c) => {
  checkOrigin(c, false);
  const b = await readJson(c);
  const email = str(b.email, 254).toLowerCase();
  const password = String(b.password ?? "");
  const org = str(b.org, 120);
  const ip = clientIp(c);
  if (!email || !password) fail(400, "Email and password are required.");
  if (!EMAIL.test(email)) fail(400, "Enter a valid email address.");
  if (!org || organizationKey(org) === "organization") fail(400, "Organization is required.");
  checkText("Organization", org);
  const firstName = checkText("First name", str(b.firstName, 100));
  const lastName = checkText("Last name", str(b.lastName, 100));
  const problem = passwordProblem(password, email);
  if (problem) fail(400, problem);
  const db = c.env.DB;
  if (await tooManyFailures(db, "register", email, ip)) fail(429, "Too many sign-up attempts. Try again in an hour.");
  await recordFailure(db, "register", email, ip).run();          // every sign-up attempt counts toward the hourly cap

  const orgKey = organizationKey(org);
  const sector = b.sector === "solar" ? "solar" : "wind";
  const role = SELF_SERVICE_ROLES.includes(String(b.role)) ? String(b.role) : "Fleet Operator";
  const existingOrg = await db.prepare("SELECT id FROM organizations WHERE org_key = ?").bind(orgKey).first<{ id: string }>();
  const orgId = existingOrg?.id ?? crypto.randomUUID();
  const userId = crypto.randomUUID();
  const stmts = [];
  if (!existingOrg) stmts.push(db.prepare("INSERT INTO organizations (id, name, org_key) VALUES (?, ?, ?)").bind(orgId, org, orgKey));
  stmts.push(db.prepare(
    `INSERT INTO users (id, org_id, email, first_name, last_name, role, sector, status, password_hash)
     VALUES (?, ?, ?, ?, ?, ?, ?, 'pending', ?)`)
    .bind(userId, orgId, email, firstName, lastName, role, sector, await hashPassword(password)));
  stmts.push(db.prepare("INSERT INTO activity_events (org_id, user_id, sector, type) VALUES (?, ?, ?, 'register')")
    .bind(orgId, userId, sector));
  try {
    await db.batch(stmts);
  } catch (e) {
    if (String(e).includes("UNIQUE")) fail(409, "An account with this email already exists for this organization and sector.");
    throw e;
  }
  const u = await db.prepare(`${USER_SELECT} WHERE u.id = ?`).bind(userId).first<User>();
  return c.json({ user: publicUser(u!) }, 201);
});

/** Sessions, cookie and audit rows for a verified, active account (shared by both sign-in paths). */
async function signIn(c: C, user: User, password: string, rehash: boolean) {
  const db = c.env.DB;
  const ip = clientIp(c);
  const token = randomToken();
  const hours = Math.min(Math.max(Number(c.env.SESSION_TTL_HOURS ?? 24) || 24, 1), 24 * 7);
  const expires = new Date(Date.now() + hours * 3_600_000);
  const stamp = now();
  const stmts = [
    db.prepare("INSERT INTO sessions (token_hash, user_id, expires_at, user_agent, ip) VALUES (?, ?, ?, ?, ?)")
      .bind(await sha256(token), user.id, expires.toISOString(), str(c.req.header("user-agent"), 300), ip),
    db.prepare("UPDATE users SET last_login_at = ? WHERE id = ?").bind(stamp, user.id),
    db.prepare("DELETE FROM auth_failures WHERE kind = 'login' AND email = ?").bind(user.email),
    db.prepare("INSERT INTO activity_events (org_id, user_id, sector, type) VALUES (?, ?, ?, 'login')").bind(user.org_id, user.id, user.sector),
  ];
  if (rehash) stmts.push(db.prepare("UPDATE users SET password_hash = ? WHERE id = ?").bind(await hashPassword(password), user.id));
  await db.batch(stmts);
  user.last_login_at = stamp;

  // HttpOnly cookie: page scripts cannot read it, so an injected script cannot steal the session.
  // The token is still returned for the current dashboard code, which sends it as a Bearer header.
  setCookie(c, "sid", token, { httpOnly: true, secure: true, sameSite: "Strict", path: "/", expires });
  return c.json({ token, user: publicUser(user) });
}

const statusProblem = (u: User) => u.status === "rejected" ? "This account has been rejected."
  : u.status === "disabled" ? "This account has been disabled." : "This account is awaiting administrator approval.";

accounts.post("/auth/login", async (c) => {
  checkOrigin(c, false);
  const b = await readJson(c);
  const email = str(b.email, 254).toLowerCase();
  const password = String(b.password ?? "");
  const sector = b.sector === "solar" ? "solar" : "wind";
  const organization = String(b.organization ?? "");
  const ip = clientIp(c);
  const db = c.env.DB;

  // ---- Email + password only (current login page): the organization comes from the account itself. ----
  if (!organization) {
    const wrong = "Invalid email or password.";
    if (!email || !password || password.length > 128) fail(401, wrong);
    if (await tooManyFailures(db, "login", email, ip)) fail(429, "Too many sign-in attempts. Try again in 15 minutes.");
    // One email can be an account in several organizations and in wind and solar (UNIQUE email+org+sector), each
    // with its own password. Try the password on each; only accounts it opens are ever used or shown.
    const { results } = await db.prepare(`${USER_SELECT} WHERE u.email = ? ORDER BY u.global_admin DESC, o.name, u.sector LIMIT 10`)
      .bind(email).all<User>();
    const account = str(b.account, 64);
    const candidates = account ? results.filter((u) => u.id === account) : results;
    const opened: { u: User; rehash: boolean }[] = [];
    for (const u of candidates) {
      const check = await verifyPassword(password, u.password_hash);
      if (check.ok) opened.push({ u, rehash: check.rehash });
    }
    if (!candidates.length) await dummyVerify(password);   // same work for an unknown email
    if (!opened.length) {
      await recordFailure(db, "login", email, ip).run();
      fail(401, wrong);
    }
    const active = opened.filter((x) => x.u.status === "active");
    if (!active.length) fail(403, statusProblem(opened[0].u));     // only after the password is proven
    if (active.length > 1) {
      // The same person with the same password in several places: let them pick (their own accounts only).
      return c.json({
        choose: active.map(({ u }) => ({ id: u.id, org: u.org_name, sector: u.sector, role: u.role, globalAdmin: isGlobalAdmin(u) })),
      });
    }
    return signIn(c, active[0].u, password, active[0].rehash);
  }

  // ---- Older login page (organization + dashboard type picked from a list); kept so a cached copy still works. ----
  const wrong = "Invalid email, password, organization, or dashboard type.";
  if (!email || !password || password.length > 128) fail(401, wrong);
  if (await tooManyFailures(db, "login", email, ip)) fail(429, "Too many sign-in attempts. Try again in 15 minutes.");

  const u = organization === "__admin__"
    ? await db.prepare(`${USER_SELECT} WHERE u.email = ? AND u.global_admin = 1 AND o.is_platform = 1`).bind(email).first<User>()
    : await db.prepare(`${USER_SELECT} WHERE u.email = ? AND o.org_key = ? AND u.sector = ?`)
        .bind(email, organizationKey(organization), sector).first<User>();
  const check = u ? await verifyPassword(password, u.password_hash) : await dummyVerify(password);
  if (!u || !check.ok) {
    await recordFailure(db, "login", email, ip).run();
    fail(401, wrong);
  }
  const user = u!;
  if (user.status !== "active") fail(403, statusProblem(user));
  return signIn(c, user, password, check.rehash);
});

accounts.post("/auth/logout", async (c) => {
  const { token, viaCookie } = sessionToken(c);
  checkOrigin(c, viaCookie);
  if (token) await c.env.DB.prepare("DELETE FROM sessions WHERE token_hash = ?").bind(await sha256(token)).run();
  deleteCookie(c, "sid", { path: "/", secure: true });
  return c.json({ success: true });
});

// ---------- everything below needs a signed-in, active user ----------
accounts.use("/auth/me", requireUser);
accounts.use("/account", requireUser);
accounts.use("/account/*", requireUser);
accounts.use("/activity", requireUser);
accounts.use("/data/*", requireUser);

accounts.get("/auth/me", (c) => c.json({ user: publicUser(c.get("user")) }));

const ACTIVITY_LIMIT = 30;
const ACTIVITY_WINDOW_MIN = 10;
accounts.post("/activity", async (c) => {
  const u = c.get("user");
  const b = await readJson(c);
  const type = String(b.type ?? "");
  if (!["upload", "report"].includes(type)) fail(400, "Unsupported activity type.");
  const details: Record<string, unknown> = {};
  if (type === "upload") {
    details.fileName = str(b.fileName, 180);
    details.fileType = str(b.fileType, 100);
    details.fileSize = Math.max(0, Math.min(Number(b.fileSize) || 0, 100 * 1024 * 1024));
    details.assetId = str(b.assetId, 100);
  }
  // activity_events is never pruned (it holds login history), so what one user can add is capped instead:
  // at most ACTIVITY_LIMIT upload/report events per user in ACTIVITY_WINDOW_MIN minutes. One statement: the count
  // reads only the last minutes of these two types (idx_activity_type_time; +user_id keeps that index in use).
  const since = new Date(Date.now() - ACTIVITY_WINDOW_MIN * 60_000).toISOString();
  const r = await c.env.DB.prepare(
    `INSERT INTO activity_events (org_id, user_id, sector, type, detail_json)
     SELECT ?1, ?2, ?3, ?4, ?5
      WHERE (SELECT COUNT(*) FROM activity_events
              WHERE type IN ('upload', 'report') AND created_at > ?6 AND +user_id = ?2) < ${ACTIVITY_LIMIT}`)
    .bind(u.org_id, u.id, u.sector, type, JSON.stringify(details), since).run();
  if (!r.meta.changes) fail(429, "Too many activity events. Please try again in a few minutes.");
  return c.json({ success: true }, 201);
});

accounts.get("/account", (c) => c.json(publicUser(c.get("user"))));

accounts.patch("/account", async (c) => {
  const u = c.get("user");
  const b = await readJson(c);
  const limits: Record<string, [string, number]> = {
    firstName: ["first_name", 100], lastName: ["last_name", 100], phone: ["phone", 30], bio: ["bio", 1000],
    gst: ["gst", 15], pan: ["pan", 10],
  };
  const sets: string[] = [];
  const values: string[] = [];
  for (const [field, [column, max]] of Object.entries(limits)) {
    if (b[field] === undefined) continue;
    let v = String(b[field]).trim();
    if (v.length > max) fail(400, `${field} is too long.`);
    if (field === "gst" || field === "pan") v = v.toUpperCase();
    if (field === "gst" && v && !/^[0-9]{2}[A-Z0-9]{13}$/.test(v)) fail(400, "GST number should be 15 characters, e.g. 33ABCDE1234F1Z5.");
    if (field === "pan" && v && !/^[A-Z]{5}[0-9]{4}[A-Z]$/.test(v)) fail(400, "PAN should look like ABCDE1234F.");
    if (field === "phone" && v && !/^[0-9+()\-\s]{6,30}$/.test(v)) fail(400, "Phone number has invalid characters.");
    if (field === "firstName" || field === "lastName") checkText(field === "firstName" ? "First name" : "Last name", v);
    if (field === "bio") checkText("Bio", v, "long");
    sets.push(`${column} = ?`);
    values.push(v);
  }
  if (sets.length) await c.env.DB.prepare(`UPDATE users SET ${sets.join(", ")} WHERE id = ?`).bind(...values, u.id).run();
  return c.json({ success: true });
});

accounts.post("/account/password", async (c) => {
  const u = c.get("user");
  const b = await readJson(c);
  const currentPassword = String(b.currentPassword ?? "");
  const newPassword = String(b.newPassword ?? "");
  const problem = passwordProblem(newPassword, u.email);
  if (problem) fail(400, `New password does not meet the requirements. ${problem}`);
  if (newPassword === currentPassword) fail(400, "New password must be different from the current one.");
  const row = await c.env.DB.prepare("SELECT password_hash FROM users WHERE id = ?").bind(u.id).first<{ password_hash: string }>();
  if (currentPassword.length > 128 || !(await verifyPassword(currentPassword, row!.password_hash)).ok)
    fail(400, "Current password is incorrect.");
  await c.env.DB.batch([
    c.env.DB.prepare("UPDATE users SET password_hash = ?, must_change_password = 0 WHERE id = ?").bind(await hashPassword(newPassword), u.id),
    c.env.DB.prepare("DELETE FROM sessions WHERE user_id = ? AND token_hash != ?").bind(u.id, c.get("tokenHash")),
  ]);
  return c.json({ success: true });
});

accounts.delete("/account", async (c) => {
  const u = c.get("user");
  if (isGlobalAdmin(u)) fail(403, "The global administrator account cannot be deleted here.");
  await c.env.DB.prepare("DELETE FROM users WHERE id = ?").bind(u.id).run();   // sessions go with it (ON DELETE CASCADE)
  deleteCookie(c, "sid", { path: "/", secure: true });
  return c.json({ success: true });
});

// ---------- the dashboard's JSON store (was the fleetData collection) ----------
// Kept in R2 because D1 rows are limited to 2 MB. Wind users get reude_fleet_db, solar users reude_solar_db.
const KEY_FOR_SECTOR = { wind: "reude_fleet_db", solar: "reude_solar_db" } as const;
const MAX_DATA_BYTES = 15 * 1024 * 1024;

function dataKey(u: User, key: string) {
  const allowed = isGlobalAdmin(u) ? Object.values(KEY_FOR_SECTOR) as string[] : [KEY_FOR_SECTOR[u.sector]];
  if (!allowed.includes(key)) fail(404, "Unknown data store.");
  return key;
}

accounts.get("/data/:key", async (c) => {
  const u = c.get("user");
  const key = dataKey(u, c.req.param("key"));
  // The global admin may READ another organization's store (dashboard "Viewing" switcher). PUT never takes org_id.
  const orgId = isGlobalAdmin(u) && c.req.query("org_id") ? str(c.req.query("org_id"), 64) : u.org_id;
  const row = await c.env.DB.prepare("SELECT r2_key, version FROM fleet_data WHERE org_id = ? AND key = ?")
    .bind(orgId, key).first<{ r2_key: string; version: number }>();
  if (!row) return c.json(null);
  const obj = await c.env.FILES.get(row.r2_key);
  // The ETag is the store's version; the dashboard sends it back as If-Match when it saves.
  if (!obj) return c.json(null, 200, { etag: `"v${row.version}"` });
  return new Response(obj.body, { headers: { "content-type": "application/json", etag: `"v${row.version}"` } });
});

accounts.put("/data/:key", async (c) => {
  const u = c.get("user");
  const key = dataKey(u, c.req.param("key"));
  if (!canWriteFleetData(u)) fail(403, "Your role can view this data but not change it.");
  if (Number(c.req.header("content-length") ?? 0) > MAX_DATA_BYTES) fail(413, "Data is larger than 15 MB. Store images separately.");
  const text = await c.req.text();
  if (text.length > MAX_DATA_BYTES) fail(413, "Data is larger than 15 MB. Store images separately.");
  let value: unknown;
  try { value = JSON.parse(text); } catch { fail(400, "Data must be a JSON object."); }
  if (!value || typeof value !== "object" || Array.isArray(value)) fail(400, "Data must be a JSON object.");
  // The dashboard renders these values as HTML, so markup in them would run in every colleague's browser.
  const unsafe = unsafeJson(value);
  if (unsafe) fail(400, `Not saved: ${unsafe}`);

  const db = c.env.DB;
  // If-Match "v<n>": save only if the store is still version n (Cloudflare may weaken the ETag to W/"v<n>").
  // If-None-Match *: save only if there is no store yet. Neither: overwrite (older pages that send no header).
  const ifMatch = c.req.header("if-match")?.trim().replace(/^W\//, "");
  const createOnly = c.req.header("if-none-match")?.trim() === "*";
  const conflict = () =>
    c.json({ error: "Someone else saved changes after you loaded this data. Reload and try again." }, 412);
  const row = await db.prepare("SELECT r2_key, version FROM fleet_data WHERE org_id = ? AND key = ?")
    .bind(u.org_id, key).first<{ r2_key: string; version: number }>();
  if (ifMatch && (!row || ifMatch !== `"v${row.version}"`)) return conflict();
  if (createOnly && row) return conflict();

  // Every save is a new R2 object, and one D1 statement switches the row to it and bumps the version. The version
  // check and the switch are therefore atomic, and a reader never gets new content with an old version (or the reverse).
  const r2Key = `org/${u.org_id}/data/${key}-${crypto.randomUUID()}.json`;
  await c.env.FILES.put(r2Key, text, { httpMetadata: { contentType: "application/json" } });
  const stamp = now();
  const saved = ifMatch
    ? await db.prepare(
        `UPDATE fleet_data SET r2_key = ?, bytes = ?, version = version + 1, updated_at = ?, updated_by = ?
          WHERE org_id = ? AND key = ? AND version = ? RETURNING version`)
        .bind(r2Key, text.length, stamp, u.id, u.org_id, key, row!.version).first<{ version: number }>()
    : await db.prepare(
        `INSERT INTO fleet_data (org_id, key, r2_key, bytes, version, updated_at, updated_by) VALUES (?, ?, ?, ?, 1, ?, ?)
         ON CONFLICT (org_id, key) DO ${createOnly ? "NOTHING" : `UPDATE SET r2_key = excluded.r2_key, bytes = excluded.bytes,
           version = fleet_data.version + 1, updated_at = excluded.updated_at, updated_by = excluded.updated_by`}
         RETURNING version`)
        .bind(u.org_id, key, r2Key, text.length, stamp, u.id).first<{ version: number }>();
  if (!saved) {
    await c.env.FILES.delete(r2Key);              // lost the race: someone saved in between
    return conflict();
  }
  const version = saved.version;
  // The previous object is no longer referenced. Remove it a little later so a download already under way can finish.
  if (row && row.r2_key !== r2Key) {
    const old = row.r2_key;
    c.executionCtx.waitUntil(new Promise((r) => setTimeout(r, 20_000)).then(() => c.env.FILES.delete(old)).catch(() => {}));
  }
  c.header("etag", `"v${version}"`);
  return c.json({ success: true, version });
});
