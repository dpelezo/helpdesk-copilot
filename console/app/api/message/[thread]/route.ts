import { offline, upstream, visitor } from "@/lib/upstream";

export const dynamic = "force-dynamic";

// A follow-up in a ticket's thread (#87): streamed like a new ticket, counted against the visitor's rate limit.
export async function POST(request: Request, { params }: { params: Promise<{ thread: string }> }) {
  const { thread } = await params;
  const up = upstream(`/${encodeURIComponent(thread)}/message`);
  if (!up) return offline();
  const r = await fetch(up.url, {
    method: "POST",
    headers: { ...up.headers, "X-Client-IP": visitor(request) },
    body: await request.text(),
  });
  const type = r.headers.get("Content-Type") ?? "application/json";
  return new Response(r.body, { status: r.status, headers: { "Content-Type": type, "Cache-Control": "no-cache" } });
}
