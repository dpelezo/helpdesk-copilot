// Server-side only: the API address and key, read in route handlers, never in a client component.

export function upstream(path: string): { url: string; headers: Record<string, string> } | null {
  const base = process.env.COPILOT_API_URL;
  const key = process.env.COPILOT_API_KEY;
  if (!base || !key) return null;
  return {
    url: `${base.replace(/\/$/, "")}/api/v1/assist${path}`,
    headers: { Authorization: `Bearer ${key}`, "Content-Type": "application/json" },
  };
}

export const offline = () =>
  Response.json({ detail: "The live copilot is not connected. Replay a recorded run instead." }, { status: 503 });

// The visitor's address, for the API's per-visitor rate limit. On Vercel both headers are set by the
// platform, not the browser; x-forwarded-for's first entry is the client.
export function visitor(request: Request): string {
  const real = request.headers.get("x-real-ip");
  const first = (request.headers.get("x-forwarded-for") ?? "").split(",")[0];
  return (real ?? first).trim() || "unknown";
}
