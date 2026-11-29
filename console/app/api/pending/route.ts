import { offline, upstream } from "@/lib/upstream";

export const dynamic = "force-dynamic";

// The helpdesk inbox (#71): tickets waiting for an agent's approval.
export async function GET() {
  const up = upstream("/pending");
  if (!up) return offline();
  try {
    const r = await fetch(up.url, { headers: up.headers, cache: "no-store", signal: AbortSignal.timeout(8000) });
    return new Response(r.body, { status: r.status, headers: { "Content-Type": "application/json" } });
  } catch {
    return offline();
  }
}
