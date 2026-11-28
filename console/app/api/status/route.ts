import { offline, upstream } from "@/lib/upstream";

export const dynamic = "force-dynamic";

// Is live mode ready, still starting after a deploy, or failed? The console shows it beside the mode switch.
export async function GET() {
  const up = upstream("/status");
  if (!up) return offline();
  try {
    const r = await fetch(up.url, { headers: up.headers, cache: "no-store", signal: AbortSignal.timeout(5000) });
    return new Response(r.body, { status: r.status, headers: { "Content-Type": "application/json" } });
  } catch {
    return offline();
  }
}
