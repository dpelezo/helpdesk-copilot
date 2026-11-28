import { offline, upstream, visitor } from "@/lib/upstream";

export const dynamic = "force-dynamic";

export async function POST(request: Request) {
  const up = upstream("");
  if (!up) return offline();
  const body = await request.text();
  const r = await fetch(up.url, {
    method: "POST",
    headers: { ...up.headers, "X-Client-IP": visitor(request) },
    body,
  });
  const type = r.headers.get("Content-Type") ?? "application/json";
  return new Response(r.body, { status: r.status, headers: { "Content-Type": type, "Cache-Control": "no-cache" } });
}
