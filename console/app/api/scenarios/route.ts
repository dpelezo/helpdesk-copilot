import { offline, upstream } from "@/lib/upstream";

export const dynamic = "force-dynamic";

export async function GET() {
  const up = upstream("/scenarios");
  if (!up) return offline();
  const r = await fetch(up.url, { headers: up.headers, cache: "no-store" });
  return new Response(r.body, { status: r.status, headers: { "Content-Type": "application/json" } });
}
