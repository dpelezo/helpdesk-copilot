import { offline, upstream } from "@/lib/upstream";

export const dynamic = "force-dynamic";

export async function GET() {
  const up = upstream("/scenarios");
  if (!up) return offline();
  try {
    // The cards are generated on the API and answer at once; a slow answer means the API is down.
    const r = await fetch(up.url, { headers: up.headers, cache: "no-store", signal: AbortSignal.timeout(8000) });
    return new Response(r.body, { status: r.status, headers: { "Content-Type": "application/json" } });
  } catch {
    return offline();
  }
}
