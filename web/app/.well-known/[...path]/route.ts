/** Proxy OAuth discovery to the API so the public web origin can host MCP. */

export const dynamic = "force-dynamic";
export const runtime = "nodejs";

export async function GET(request: Request): Promise<Response> {
  const incoming = new URL(request.url);
  const allowed = new Set([
    "/.well-known/oauth-protected-resource",
    "/.well-known/oauth-protected-resource/api/mcp",
    "/.well-known/oauth-authorization-server",
  ]);
  if (!allowed.has(incoming.pathname)) return new Response(null, { status: 404 });

  const backend = (process.env.BACKEND_URL ?? "http://127.0.0.1:8000").replace(/\/$/, "");
  try {
    const response = await fetch(`${backend}${incoming.pathname}`, { cache: "no-store" });
    return new Response(response.body, {
      status: response.status,
      headers: { "Content-Type": response.headers.get("content-type") ?? "application/json" },
    });
  } catch {
    return Response.json({ detail: "API service unavailable." }, { status: 503 });
  }
}
