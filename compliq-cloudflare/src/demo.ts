// Demo requests from the landing page's "Book Your Demo" form. Anyone may send one (no sign-in); they are stored in
// D1 (migration 0007) and listed for the global administrator by GET /api/admin/demo-requests (admin.ts).
import { Hono } from "hono";
import { type Env, checkOrigin, clientIp, fail, readJson, str, checkText, EMAIL } from "./auth";
import { sha256 } from "./security";

export const demo = new Hono<Env>();

const SUBJECTS = ["Platform Demo Request", "Technical Integration Query", "Dataset Partnership", "General Inquiry"];
const PER_IP_PER_HOUR = 5;     // one visitor
const ALL_PER_DAY = 300;       // everyone together, so a flood can't fill the table

demo.post("/demo-requests", async (c) => {
  checkOrigin(c, false);
  const b = await readJson(c, 16 * 1024);
  const name = checkText("Name", str(b.name, 100));
  const organization = checkText("Organisation", str(b.organization, 150));
  const email = str(b.email, 254).toLowerCase();
  const subject = SUBJECTS.includes(String(b.subject)) ? String(b.subject) : SUBJECTS[0];
  const message = checkText("Message", str(b.message, 2000), "long");
  if (!name) fail(400, "Please enter your name.");
  if (!EMAIL.test(email)) fail(400, "Please enter a valid email address.");

  // The limits are checked in the same statement as the insert, so parallel requests can't all pass them.
  const ipHash = await sha256(`demo-request:${clientIp(c)}`);
  const hourAgo = new Date(Date.now() - 3_600_000).toISOString();
  const dayAgo = new Date(Date.now() - 86_400_000).toISOString();
  const r = await c.env.DB.prepare(
    `INSERT INTO demo_requests (name, organization, email, subject, message, ip_hash)
     SELECT ?1, ?2, ?3, ?4, ?5, ?6
      WHERE (SELECT COUNT(*) FROM demo_requests WHERE ip_hash = ?6 AND created_at > ?7) < ${PER_IP_PER_HOUR}
        AND (SELECT COUNT(*) FROM demo_requests WHERE created_at > ?8) < ${ALL_PER_DAY}`)
    .bind(name, organization, email, subject, message, ipHash, hourAgo, dayAgo).run();
  if (!r.meta.changes) fail(429, "Too many requests right now. Please try again later.");
  return c.json({ success: true }, 201);
});
