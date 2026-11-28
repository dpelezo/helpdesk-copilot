import { offline, upstream } from "@/lib/upstream";

export const dynamic = "force-dynamic";

export async function POST(request: Request) {
  const up = upstream("");
  if (!up) return offline();
  const body = await request.text();
  const forwarded = request.headers.get("x-forwarded-for") ?? "";
  const r = await fetch(up.url, {
    method: "POST",
    headers: { ...up.headers, "X-Forwarded-For": forwarded },
    body,
  });
  const type = r.headers.get("Content-Type") ?? "application/json";
  return new Response(r.body, { status: r.status, headers: { "Content-Type": type, "Cache-Control": "no-cache" } });
}
