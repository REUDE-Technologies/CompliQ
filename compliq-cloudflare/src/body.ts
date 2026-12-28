// Request bodies with a size cap that never buffers more than the cap.
// A too-large Content-Length is refused before reading; without Content-Length (chunked uploads) the stream is
// counted as it arrives and reading stops at the cap, so an oversized body is never held in memory.

/** The body as an ArrayBuffer, or null when it is larger than maxBytes (the caller answers 413). */
export async function readBodyCapped(req: Request, maxBytes: number): Promise<ArrayBuffer | null> {
  if (Number(req.headers.get("content-length") ?? 0) > maxBytes) return null;
  if (!req.body) return new ArrayBuffer(0);
  const reader = req.body.getReader();
  const chunks: Uint8Array[] = [];
  let total = 0;
  for (;;) {
    const { done, value } = await reader.read();
    if (done) break;
    total += value.byteLength;
    if (total > maxBytes) {
      reader.releaseLock();
      return null;
    }
    chunks.push(value);
  }
  const out = new Uint8Array(total);
  let at = 0;
  for (const chunk of chunks) { out.set(chunk, at); at += chunk.byteLength; }
  return out.buffer;
}

/** The body as UTF-8 text, or null when it is larger than maxBytes. */
export async function readTextCapped(req: Request, maxBytes: number): Promise<string | null> {
  const buf = await readBodyCapped(req, maxBytes);
  return buf === null ? null : new TextDecoder().decode(buf);
}
