// Clients of an organization, the client each turbine belongs to, and each turbine's report cover photo.
// Changes: global admin only (admin console, Fleet tab). Reads: anyone in the organization.
// Sign-in and the wind-sector check come from the path list at the top of inspections.ts ("/clients",
// "/clients/*", "/turbines/*"), which index.ts mounts before this router.
import { Hono } from "hono";
import { type Env, type C, type User, isGlobalAdmin, fail, readJson, str, checkText } from "./auth";
import { readBodyCapped } from "./body";
import { scopeWhere, bindScope } from "./inspections";
import { sendStoredFile } from "./files";

export const clients = new Hono<Env>();

const MAX_COVER_BYTES = 5_000_000;
// Clients, a turbine's client and its report cover photo are managed by the REUDE admin in the admin console
// (Fleet tab). Everyone can still read them: the organization's report shows the client and the cover photo.
const ADMIN_ONLY = "Clients and report cover photos are managed by REUDE in the admin console.";
const NAME_MAX = 120;

/** The organization a request acts on: your own, or for the global admin the one named by ?org_id=. */
function orgFor(c: C, u: User, forWrite: boolean): string | null {
  if (!isGlobalAdmin(u)) return u.org_id;
  const org = c.req.query("org_id") ?? null;
  if (forWrite && !org) fail(400, "Choose an organization (org_id) first.");
  return org;
}

const clientName = (v: unknown) => {
  const name = str(v, NAME_MAX + 1);
  if (!name) fail(400, "Enter the client's name.");
  if (name.length > NAME_MAX) fail(400, `A client name can be at most ${NAME_MAX} characters.`);
  return checkText("Client name", name);
};

const isUnique = (err: unknown) => /UNIQUE constraint failed/i.test(err instanceof Error ? err.message : String(err));

type OwnedTurbine = { id: string; org_id: string; cover_image_key: string | null };
/** A turbine in the caller's organization (any for the global admin); null looks the same as missing. */
const ownedTurbine = (c: C, u: User) =>
  c.env.DB.prepare("SELECT id, org_id, cover_image_key FROM turbines WHERE id = ? AND (? = 1 OR org_id = ?)")
    .bind(c.req.param("id"), isGlobalAdmin(u) ? 1 : 0, u.org_id).first<OwnedTurbine>();

// ---------- clients ----------
clients.get("/clients", async (c) => {
  const org = orgFor(c, c.get("user"), false);
  // One organization: a plain cl.org_id = ?1 that uses idx_clients_org; the global admin without org_id: every client.
  const { results } = await bindScope(c.env.DB.prepare(
    `SELECT cl.id, cl.org_id, cl.name, cl.created_at,
            (SELECT COUNT(*) FROM turbines t WHERE t.client_id = cl.id) AS turbines
       FROM clients cl ${scopeWhere(org, "cl.org_id")} ORDER BY cl.name COLLATE NOCASE`), org).all();
  return c.json({ clients: results });
});

clients.post("/clients", async (c) => {
  const u = c.get("user");
  if (!isGlobalAdmin(u)) fail(403, ADMIN_ONLY);
  const org = orgFor(c, u, true)!;
  const body = await readJson(c);
  const name = clientName(body.name);
  const id = crypto.randomUUID();
  try {
    await c.env.DB.prepare("INSERT INTO clients (id, org_id, name) VALUES (?, ?, ?)").bind(id, org, name).run();
  } catch (err) {
    if (isUnique(err)) fail(409, `There is already a client called ${name}.`);
    throw err;
  }
  return c.json({ client: { id, org_id: org, name, turbines: 0 } }, 201);
});

clients.patch("/clients/:id", async (c) => {
  const u = c.get("user");
  if (!isGlobalAdmin(u)) fail(403, ADMIN_ONLY);
  const name = clientName((await readJson(c)).name);
  let changed = 0;
  try {
    changed = (await c.env.DB.prepare("UPDATE clients SET name = ? WHERE id = ? AND (? = 1 OR org_id = ?)")
      .bind(name, c.req.param("id"), isGlobalAdmin(u) ? 1 : 0, u.org_id).run()).meta.changes;
  } catch (err) {
    if (isUnique(err)) fail(409, `There is already a client called ${name}.`);
    throw err;
  }
  if (!changed) fail(404, "Client not found.");
  return c.json({ ok: true, name });
});

clients.delete("/clients/:id", async (c) => {
  const u = c.get("user");
  if (!isGlobalAdmin(u)) fail(403, ADMIN_ONLY);
  // Turbines of this client are left without one (turbines.client_id ON DELETE SET NULL).
  const { changes } = (await c.env.DB.prepare("DELETE FROM clients WHERE id = ? AND (? = 1 OR org_id = ?)")
    .bind(c.req.param("id"), isGlobalAdmin(u) ? 1 : 0, u.org_id).run()).meta;
  if (!changes) fail(404, "Client not found.");
  return c.json({ ok: true });
});

// ---------- a turbine's client ----------
clients.put("/turbines/:id/client", async (c) => {
  const u = c.get("user");
  if (!isGlobalAdmin(u)) fail(403, ADMIN_ONLY);
  const turbine = await ownedTurbine(c, u);
  if (!turbine) fail(404, "Turbine not found.");
  const raw = (await readJson(c)).client_id;
  const clientId = raw === null || raw === undefined || raw === "" ? null : str(raw, 64);
  if (clientId) {
    // The client must belong to the turbine's own organization.
    const ok = await c.env.DB.prepare("SELECT 1 FROM clients WHERE id = ? AND org_id = ?").bind(clientId, turbine!.org_id).first();
    if (!ok) fail(404, "Client not found.");
  }
  await c.env.DB.prepare("UPDATE turbines SET client_id = ? WHERE id = ?").bind(clientId, turbine!.id).run();
  return c.json({ ok: true, client_id: clientId });
});

// ---------- a turbine's report cover photo ----------
function imageType(bytes: Uint8Array): { ext: "jpg" | "png"; type: string } | null {
  if (bytes.length > 3 && bytes[0] === 0xff && bytes[1] === 0xd8 && bytes[2] === 0xff) return { ext: "jpg", type: "image/jpeg" };
  const png = [0x89, 0x50, 0x4e, 0x47, 0x0d, 0x0a, 0x1a, 0x0a];
  if (bytes.length > 8 && png.every((b, i) => bytes[i] === b)) return { ext: "png", type: "image/png" };
  return null;
}

clients.put("/turbines/:id/cover", async (c) => {
  const u = c.get("user");
  if (!isGlobalAdmin(u)) fail(403, ADMIN_ONLY);
  const turbine = await ownedTurbine(c, u);
  if (!turbine) fail(404, "Turbine not found.");
  const buf = await readBodyCapped(c.req.raw, MAX_COVER_BYTES);   // stops reading at the cap, even without Content-Length
  if (buf === null) fail(413, "The photo is over 5 MB. Please use a smaller one.");
  const body = new Uint8Array(buf!);
  const kind = imageType(body);
  if (!kind) fail(422, "The cover photo must be a JPEG or PNG image.");
  const key = `org/${turbine!.org_id}/turbines/${turbine!.id}/cover.${kind!.ext}`;
  await c.env.FILES.put(key, body, { httpMetadata: { contentType: kind!.type } });
  await c.env.DB.prepare("UPDATE turbines SET cover_image_key = ? WHERE id = ?").bind(key, turbine!.id).run();
  if (turbine!.cover_image_key && turbine!.cover_image_key !== key) await c.env.FILES.delete(turbine!.cover_image_key);
  return c.json({ ok: true });
});

clients.get("/turbines/:id/cover", async (c) => {
  const turbine = await ownedTurbine(c, c.get("user"));
  if (!turbine?.cover_image_key) return c.json({ error: "Not found" }, 404);
  // ETag / 304: after the 5 minutes the browser revalidates instead of downloading the photo (up to 5 MB) again.
  return (await sendStoredFile(c, turbine.cover_image_key, (obj) => obj.httpMetadata?.contentType || "image/jpeg",
    "private, max-age=300")) ?? c.json({ error: "Not found" }, 404);
});

clients.delete("/turbines/:id/cover", async (c) => {
  const u = c.get("user");
  if (!isGlobalAdmin(u)) fail(403, ADMIN_ONLY);
  const turbine = await ownedTurbine(c, u);
  if (!turbine) fail(404, "Turbine not found.");
  if (turbine!.cover_image_key) {
    await c.env.DB.prepare("UPDATE turbines SET cover_image_key = NULL WHERE id = ?").bind(turbine!.id).run();
    await c.env.FILES.delete(turbine!.cover_image_key);
  }
  return c.json({ ok: true });
});
