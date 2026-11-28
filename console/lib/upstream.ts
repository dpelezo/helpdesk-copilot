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
