import { afterEach, describe, expect, it, vi } from "vitest";
import { onRequest, type Env } from "./api/[[path]]";
import { onRequestPost as weighInRoute } from "./weigh-in";

const env: Env = {
  API_ORIGIN: "https://origin.test",
  ACCESS_CLIENT_ID: "id",
  ACCESS_CLIENT_SECRET: "secret",
  APP_HOST: "app.test",
};

function stubUpstream(response = new Response("{}", { headers: { "content-type": "application/json" } })) {
  const upstream = vi.fn<typeof fetch>(async () => response);
  vi.stubGlobal("fetch", upstream);
  return upstream;
}

function sent(upstream: ReturnType<typeof stubUpstream>): { url: string; headers: Headers } {
  const [url, init] = upstream.mock.calls[0]!;
  return { url: String(url), headers: new Headers(init?.headers) };
}

const request = (path: string, headers: Record<string, string> = {}, host = "app.test") =>
  new Request(`https://${host}${path}`, { headers });

afterEach(() => vi.unstubAllGlobals());

describe("API proxy", () => {
  it("returns 503 without an origin, as in previews", async () => {
    const upstream = stubUpstream();
    const response = await onRequest({ request: request("/api/recipes"), env: {} });
    expect(response.status).toBe(503);
    expect(upstream).not.toHaveBeenCalled();
  });

  it("refuses any other hostname and any route the web app doesn't use", async () => {
    const upstream = stubUpstream();
    for (const [path, host] of [["/api/recipes", "gezond.pages.dev"], ["/api/sync", "app.test"],
                                ["/api/recipesx", "app.test"], ["/api/healthz", "app.test"],
                                ["/api/planx", "app.test"], ["/api/plan/1", "app.test"]] as const) {
      expect((await onRequest({ request: request(path, {}, host), env })).status).toBe(404);
    }
    expect(upstream).not.toHaveBeenCalled();
  });

  it("drops inbound headers and sets its own", async () => {
    const upstream = stubUpstream();
    await onRequest({
      request: request("/api/recipes/abc?x=1", {
        "cf-connecting-ip": "198.51.100.9",
        "x-forwarded-for": "203.0.113.7",
        "x-client-ip": "203.0.113.7",
        authorization: "Bearer nope",
        "cf-access-client-id": "attacker",
        "cf-access-client-secret": "attacker",
        "x-viewer-assertion": "forged",
        origin: "https://app.test",
      }),
      env,
    });
    const { url, headers } = sent(upstream);
    expect(url).toBe("https://origin.test/api/recipes/abc?x=1");
    expect(headers.get("x-client-ip")).toBe("198.51.100.9");
    expect(headers.get("cf-access-client-id")).toBe("id");
    expect(headers.get("cf-access-client-secret")).toBe("secret");
    expect(headers.get("origin")).toBe("https://app.test");
    for (const name of ["x-forwarded-for", "authorization", "x-viewer-assertion"]) {
      expect(headers.has(name)).toBe(false);
    }
  });

  it("forwards only the session cookie and turns the Access JWT into the viewer assertion", async () => {
    const upstream = stubUpstream();
    await onRequest({
      request: request("/api/auth/enroll/options", {
        cookie: "other=1; __Host-ah_session=abc; CF_Authorization=jwt-from-cookie",
      }),
      env,
    });
    const { headers } = sent(upstream);
    expect(headers.get("cookie")).toBe("__Host-ah_session=abc");
    expect(headers.get("x-viewer-assertion")).toBe("jwt-from-cookie");
  });

  it("passes the Shortcut's token to the weigh-in route only", async () => {
    let upstream = stubUpstream();
    await onRequest({ request: request("/api/health/weigh-in", { authorization: "Bearer t0k" }), env });
    expect(sent(upstream).headers.get("authorization")).toBe("Bearer t0k");
    upstream = stubUpstream();
    await onRequest({ request: request("/api/health/token", { authorization: "Bearer t0k" }), env });
    expect(sent(upstream).headers.get("authorization")).toBeNull();
  });

  it("takes the Shortcut's weigh-ins at /weigh-in on a host of its own, never on pages.dev", async () => {
    const weighIn = (host: string) =>
      new Request(`https://${host}/weigh-in`, {
        method: "POST",
        body: '{"kg": 80}',
        headers: { authorization: "Bearer t0k", "cf-connecting-ip": "198.51.100.9" },
      });
    const upstream = stubUpstream();
    expect((await weighInRoute({ request: weighIn("health.test"), env })).status).toBe(200);
    const { url, headers } = sent(upstream);
    expect(url).toBe("https://origin.test/api/health/weigh-in");
    expect(headers.get("authorization")).toBe("Bearer t0k");
    expect(headers.get("x-client-ip")).toBe("198.51.100.9");
    expect(await new Response(upstream.mock.calls[0]![1]?.body).text()).toBe('{"kg": 80}');
    for (const host of ["gezond.pages.dev", "abc123.gezond.pages.dev"]) {
      expect((await weighInRoute({ request: weighIn(host), env })).status).toBe(404);
    }
    for (const path of ["/api/health/weigh-in", "/api/recipes", "/api/plan"]) {
      expect((await onRequest({ request: request(path, {}, "health.test"), env })).status).toBe(404);
    }
    expect(upstream).toHaveBeenCalledTimes(1);
  });

  it("lets the app read the meal plan", async () => {
    const upstream = stubUpstream();
    expect((await onRequest({ request: request("/api/plan"), env })).status).toBe(200);
    expect(sent(upstream).url).toBe("https://origin.test/api/plan");
  });

  it("passes on only the app's session cookie, never Access's own", async () => {
    const session = "__Host-ah_session=s1; Max-Age=60; Path=/; Secure; HttpOnly; SameSite=Strict";
    const headers = new Headers({ "content-type": "application/json" });
    headers.append("set-cookie", "CF_Authorization=api-token; Path=/; Secure; SameSite=none");
    headers.append("set-cookie", session);
    stubUpstream(new Response("{}", { headers }));
    const response = await onRequest({ request: request("/api/auth/login/verify"), env });
    expect(response.headers.getSetCookie()).toEqual([session]);
  });

  it("maps an upstream redirect to 502", async () => {
    stubUpstream(new Response(null, { status: 302, headers: { location: "https://login" } }));
    const response = await onRequest({ request: request("/api/recipes"), env });
    expect(response.status).toBe(502);
  });
});
