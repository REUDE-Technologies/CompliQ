// Serving stored photos and media from R2 with browser revalidation.
import type { Context } from "hono";
import type { Env } from "./auth";

/**
 * Sends an R2 object, or 304 Not Modified when the browser's cached copy (If-None-Match) is still current, so a
 * photo the browser already has is not downloaded again. The caller has already checked the user may see it.
 * Returns null when the object does not exist.
 */
export async function sendStoredFile(c: Context<Env>, key: string, contentType: (obj: R2Object) => string,
  cacheControl = "private, max-age=86400") {
  const ifNoneMatch = c.req.header("if-none-match");
  const obj = await c.env.FILES.get(key, ifNoneMatch ? { onlyIf: { etagDoesNotMatch: ifNoneMatch.replace(/^W\//, "").replace(/"/g, "") } } : undefined);
  if (!obj) return null;
  const headers = { "content-type": contentType(obj), "cache-control": cacheControl, etag: obj.httpEtag };
  // A failed condition returns the object's metadata without a body: the cached copy is current.
  if (!("body" in obj)) return new Response(null, { status: 304, headers });
  return new Response((obj as R2ObjectBody).body, { headers });
}
