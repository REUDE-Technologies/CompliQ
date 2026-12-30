// CompliQ on Cloudflare: one Worker serves the API, the login-only files and the dashboard's static files.
import { Hono } from "hono";
import { HTTPException } from "hono/http-exception";
import { type Env, type Bindings, corsHeaders, sessionToken, userFromToken, isGlobalAdmin } from "./auth";
import { accounts } from "./accounts";
import { admin, cleanupDeletedFiles } from "./admin";
import { inspections } from "./inspections";
import { clients } from "./clients";
import { demo } from "./demo";
import { sendStoredFile } from "./files";

const app = new Hono<Env>();

// Security headers on every Worker response (static files get theirs from public/_headers).
app.use("*", async (c, next) => {
  if (c.req.method === "OPTIONS" && c.req.path.startsWith("/api/")) {
    const cors = corsHeaders(c);
    return new Response(null, { status: Object.keys(cors).length ? 204 : 403, headers: cors });
  }
  await next();
  const h = c.res.headers;
  for (const [k, v] of Object.entries(corsHeaders(c))) h.set(k, v);
  h.set("x-content-type-options", "nosniff");
  h.set("referrer-policy", "strict-origin-when-cross-origin");
  h.set("x-frame-options", "DENY");
  h.set("strict-transport-security", "max-age=31536000; includeSubDomains");
  if (c.req.path.startsWith("/api/")) {
    h.set("content-security-policy", "default-src 'none'; frame-ancestors 'none'");
    if (!h.has("cache-control")) h.set("cache-control", "no-store");
  }
});

app.route("/api", accounts);
app.route("/api/admin", admin);
app.route("/api", inspections);
app.route("/api", clients); // after inspections: its sign-in and wind-sector checks cover /clients and /turbines/*
app.route("/api", demo);    // POST /demo-requests from the landing page's "Book Your Demo" form (no sign-in)
app.all("/api/*", (c) => c.json({ error: "API route not found." }, 404));

// Files that were public on Vercel but hold client data: now only for signed-in users.
// They stay in public/; wrangler.jsonc sends these paths to the Worker first, so they cannot be fetched directly.
// REUDE's client report and its defect boxes are for the platform organization (and the global admin) only, as the
// dashboard already shows them; the report cover template is used in every organization's PDF reports.
const loginOnly = (platformOnly: boolean) => async (c: import("hono").Context<Env>) => {
  const { token } = sessionToken(c);                 // the cookie set at sign-in is sent automatically with links and fetch()
  const found = token ? await userFromToken(c.env.DB, token) : null;
  if (!found) {
    if ((c.req.header("accept") ?? "").includes("text/html")) return c.redirect("/auth.html", 302);
    return c.json({ error: "Please sign in to continue." }, 401);
  }
  if (platformOnly && !found.u.is_platform && !isGlobalAdmin(found.u)) return c.json({ error: "Not found" }, 404);
  const res = await c.env.ASSETS.fetch(c.req.raw);
  const out = new Response(res.body, res);
  // The report cover template changes only with a deploy: the browser may keep it for an hour (no lookup per report).
  out.headers.set("cache-control", c.req.path === "/reports/cover-template.pdf" ? "private, max-age=3600" : "private, no-store");
  return out;
};
app.get("/reports/cover-template.pdf", loginOnly(false));
app.get("/reports/*", loginOnly(true));
app.get("/station_boxes.json", loginOnly(true));

// Protected dashboard media is served from the same bucket as inspection images.
const MEDIA_PREFIXES = ["Kayathar_Gamesa_G97/"];
const TYPES: Record<string, string> = { jpg: "image/jpeg", jpeg: "image/jpeg", png: "image/png", webp: "image/webp",
  csv: "text/csv; charset=utf-8", json: "application/json", pdf: "application/pdf", mp4: "video/mp4" };
app.get("/media/*", async (c) => {
  const { token } = sessionToken(c);
  const found = token ? await userFromToken(c.env.DB, token) : null;
  if (!found) return c.json({ error: "Please sign in to continue." }, 401);
  if (!found.u.is_platform && !isGlobalAdmin(found.u)) return c.json({ error: "Not found" }, 404);
  let key = "";
  try { key = decodeURIComponent(c.req.path.slice("/media/".length)); } catch { /* bad escape */ }
  if (!key || key.split("/").some((part) => part === ".." || part === "")) return c.json({ error: "Not found" }, 404);
  // Only the shared demo media. The same bucket holds every organization's fleet store and inspection photos, which
  // have their own routes with organization checks.
  if (!MEDIA_PREFIXES.some((prefix) => key.startsWith(prefix))) return c.json({ error: "Not found" }, 404);
  const ext = key.split(".").pop()!.toLowerCase();
  return (await sendStoredFile(c, key, (obj) => obj.httpMetadata?.contentType || TYPES[ext] || "application/octet-stream"))
    ?? c.json({ error: "Not found" }, 404);
});

app.all("*", async (c) => {
  const res = await c.env.ASSETS.fetch(c.req.raw);
  return new Response(res.body, res);               // copy: asset responses have read-only headers
});

// D1 refusing work because of its own limits (daily rows read/written, storage size, overload, too many queries
// in one request), as opposed to a bug or an ordinary SQL error such as a UNIQUE constraint.
const D1_SOURCE = /\bD1\b|\bD1_ERROR\b/i;
const D1_LIMIT = /overloaded|exceeded|too many (api )?requests|requests queued|rows (read|written)|\blimit\b/i;
const SQL_ERROR = /constraint|syntax|no such|too many (sql )?(variables|terms|columns)|too big|mismatch|SQLITE_(?!BUSY|FULL)/i;
const isD1LimitError = (err: unknown) => {
  const messages: string[] = [];
  for (let e: unknown = err, depth = 0; e && depth < 3; e = (e as { cause?: unknown }).cause, depth++)
    messages.push(e instanceof Error ? e.message : String(e));
  const text = messages.join(" | ");
  return D1_SOURCE.test(text) && D1_LIMIT.test(text) && !SQL_ERROR.test(text);
};

app.onError((err, c) => {
  if (err instanceof HTTPException) return err.getResponse();
  console.error("API error:", err instanceof Error ? err.message : err);
  if (isD1LimitError(err))
    return c.json({ error: "The database is busy or over its limit. Please try again in a few minutes." }, 503,
      { "Retry-After": "300" });
  return c.json({ error: "The server could not complete that request." }, 500);
});

export default {
  fetch: app.fetch,
  // Daily clean-up (cron in wrangler.jsonc): expired sessions and old rate-limit rows.
  async scheduled(_event: ScheduledController, env: Bindings) {
    const stamp = new Date().toISOString();
    const dayAgo = new Date(Date.now() - 86_400_000).toISOString();
    await env.DB.batch([
      env.DB.prepare("DELETE FROM sessions WHERE expires_at < ?").bind(stamp),
      env.DB.prepare("DELETE FROM auth_failures WHERE created_at < ?").bind(dayAgo),
    ]);
    // Keep the query planner's statistics current so it picks the indexes. Separate from the clean-up above,
    // so a failure here can never undo or block it.
    try { await env.DB.exec("PRAGMA optimize"); } catch (e) { console.error("PRAGMA optimize failed:", e instanceof Error ? e.message : e); }
    // Files of deleted organizations, a bounded number of pages per day until each folder is empty.
    try { await cleanupDeletedFiles(env.DB, env.FILES); }
    catch (e) { console.error("R2 clean-up failed:", e instanceof Error ? e.message : e); }
  },
} satisfies ExportedHandler<Bindings>;
