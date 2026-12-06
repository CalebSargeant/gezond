import { onRequest as api, type Env } from "./api/[[path]]";

/** The phones' Shortcut posts here on a weigh-in host of its own; it is the app's /api/health/weigh-in. */
export async function onRequestPost({ request, env }: { request: Request; env: Env }): Promise<Response> {
  if (!env.APP_HOST || new URL(request.url).hostname.endsWith(".pages.dev")) {
    return new Response(null, { status: 404 });
  }
  const forwarded = new Request(`https://${env.APP_HOST}/api/health/weigh-in`, {
    method: "POST",
    headers: request.headers,
    body: await request.arrayBuffer(),
  });
  return api({ request: forwarded, env });
}
