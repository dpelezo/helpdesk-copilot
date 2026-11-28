import { offline, upstream } from "@/lib/upstream";

export const dynamic = "force-dynamic";

export async function POST(request: Request, { params }: { params: Promise<{ thread: string }> }) {
  const { thread } = await params;
  const up = upstream(`/${encodeURIComponent(thread)}/approval`);
  if (!up) return offline();
  const r = await fetch(up.url, { method: "POST", headers: up.headers, body: await request.text() });
  const type = r.headers.get("Content-Type") ?? "application/json";
  return new Response(r.body, { status: r.status, headers: { "Content-Type": type, "Cache-Control": "no-cache" } });
}
