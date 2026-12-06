export interface Env {
  API_ORIGIN?: string;
  ACCESS_CLIENT_ID?: string;
  ACCESS_CLIENT_SECRET?: string;
  APP_HOST?: string;
}

const SESSION = "__Host-ah_session";
const ROUTES = /^\/api\/(auth\/|recipes(\/|$)|health(\/|$)|plan$)/;
// The phone Shortcut signs weigh-ins with its own token; no other route gets an Authorization header through.
const TOKEN_ROUTE = "/api/health/weigh-in";

function cookieValue(cookies: string, name: string): string | undefined {
  for (const part of cookies.split(";")) {
    const separator = part.indexOf("=");
    if (separator > 0 && part.slice(0, separator).trim() === name) {
      return part.slice(separator + 1).trim();
    }
  }
  return undefined;
}

export async function onRequest({ request, env }: { request: Request; env: Env }): Promise<Response> {
  // Previews have no API_ORIGIN and so never reach production data.
  if (!env.API_ORIGIN || !env.ACCESS_CLIENT_ID || !env.ACCESS_CLIENT_SECRET || !env.APP_HOST) {
    return new Response(null, { status: 503 });
  }
  const url = new URL(request.url);
  if (url.hostname !== env.APP_HOST || !ROUTES.test(url.pathname)) {
    return new Response(null, { status: 404 });
  }

  // Built from scratch: no inbound header may reach the API unless named here.
  const headers = new Headers({
    "CF-Access-Client-Id": env.ACCESS_CLIENT_ID,
    "CF-Access-Client-Secret": env.ACCESS_CLIENT_SECRET,
    "X-Client-Ip": request.headers.get("cf-connecting-ip") ?? "",
  });
  for (const name of ["content-type", "origin"]) {
    const value = request.headers.get(name);
    if (value) headers.set(name, value);
  }
  const token = request.headers.get("authorization");
  if (token && url.pathname === TOKEN_ROUTE) headers.set("authorization", token);
  const cookies = request.headers.get("cookie") ?? "";
  const session = cookieValue(cookies, SESSION);
  if (session) headers.set("cookie", `${SESSION}=${session}`);
  const viewer = request.headers.get("cf-access-jwt-assertion") ?? cookieValue(cookies, "CF_Authorization");
  if (viewer) headers.set("x-viewer-assertion", viewer);

  const hasBody = request.method !== "GET" && request.method !== "HEAD";
  const upstream = await fetch(`${env.API_ORIGIN}${url.pathname}${url.search}`, {
    method: request.method,
    headers,
    redirect: "manual",
    ...(hasBody ? { body: request.body } : {}),
  });
  // A redirect here is Access rejecting the service token, never an API answer.
  if (upstream.status >= 300 && upstream.status < 400) {
    return new Response(null, { status: 502 });
  }

  const response = new Headers({
    "Cache-Control": "no-store",
    "X-Content-Type-Options": "nosniff",
    "X-Robots-Tag": "noindex",
  });
  const contentType = upstream.headers.get("content-type");
  if (contentType) response.set("content-type", contentType);
  // Access answers the service token with its own CF_Authorization, which would let the caller skip this Function.
  for (const cookie of upstream.headers.getSetCookie()) {
    if (cookie.startsWith(`${SESSION}=`)) response.append("set-cookie", cookie);
  }
  return new Response(upstream.body, { status: upstream.status, headers: response });
}
