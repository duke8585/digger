import assert from "node:assert/strict";
import fs from "node:fs";
import path from "node:path";
import { describe, it } from "node:test";
import { fileURLToPath } from "node:url";
import { allowlist, authRoutes, normalizeEmail, PUBLIC_PATHS, renewedSessionCookie, safeNext, sessionInfo } from "../worker/auth.ts";
import worker from "../worker/index.ts";
import { SESSION_COOKIE, SESSION_MAX_AGE_S, SESSION_RENEW_AFTER_S, signSession, verifySession } from "../worker/session.ts";

const REPO_ROOT = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "..");

const SECRET = "test-session-secret-0123456789abcdef";
const NOW = Date.UTC(2026, 11, 20, 12, 0, 0);

function makeEnv(overrides = {}) {
  return {
    SESSION_SECRET: SECRET,
    DEV_LOGIN: "true",
    LOGINS: {
      alice: { google: "alice@example.com", github: "1234567" },
    },
    ASSETS: {
      async fetch(req) {
        const { pathname } = new URL(req.url);
        if (pathname === "/" || pathname.endsWith(".html")) {
          return new Response("<!doctype html><title>Digger</title>", {
            headers: { "content-type": "text/html; charset=utf-8" },
          });
        }
        return new Response("ok", { headers: { "content-type": "application/json" } });
      },
    },
    BUCKET: {
      async get() {
        return null;
      },
      async head() {
        return null;
      },
    },
    DB: {
      prepare() {
        return {
          async all() {
            return { results: [] };
          },
          bind() {
            return {
              async first() {
                return null;
              },
            };
          },
        };
      },
    },
    ...overrides,
  };
}

describe("session signing & verification", () => {
  it("round-trips user and auth provider", async () => {
    for (const provider of ["google", "github", "dev"]) {
      const token = await signSession(SECRET, "alice", NOW, provider);
      const verified = await verifySession(token, SECRET, NOW);
      assert.deepEqual(verified, {
        user: "alice",
        provider,
        expiresS: Math.floor(NOW / 1000) + SESSION_MAX_AGE_S,
      });
    }
  });

  it("accepts legacy v1 cookies without a provider", async () => {
    const token = await signSession(SECRET, "alice", NOW);
    assert.equal(token.split(".").length, 3);
    const verified = await verifySession(token, SECRET, NOW);
    assert.deepEqual(verified, {
      user: "alice",
      provider: null,
      expiresS: Math.floor(NOW / 1000) + SESSION_MAX_AGE_S,
    });
  });

  it("rejects expired or tampered cookies", async () => {
    const token = await signSession(SECRET, "alice", NOW, "google");
    const afterExpiry = NOW + (SESSION_MAX_AGE_S + 1) * 1000;
    assert.equal(await verifySession(token, SECRET, afterExpiry), null);
    assert.equal(await verifySession(token.replace("alice", "bob"), SECRET, NOW), null);
    assert.equal(await verifySession(token, "wrong-secret", NOW), null);
  });
});

describe("auth helpers", () => {
  it("normalizes gmail and googlemail addresses", () => {
    assert.equal(normalizeEmail("A.Li.Ce@googlemail.com"), "alice@gmail.com");
    assert.equal(normalizeEmail("Alice.Smith@example.com"), "alice.smith@example.com");
  });

  it("builds provider allowlists and rejects invalid entries", () => {
    const g = allowlist({ alice: { google: "A.Lice@gmail.com", github: "42" } }, "google");
    assert.equal(g.get("alice@gmail.com"), "alice");
    const gh = allowlist({ alice: { github: "not-a-number" } }, "github");
    assert.equal(gh.size, 0);
  });

  it("sanitizes next redirects", () => {
    assert.equal(safeNext("/tracks?q=dub"), "/tracks?q=dub");
    assert.equal(safeNext("https://evil.example"), "/");
    assert.equal(safeNext("//evil.example"), "/");
    assert.equal(safeNext("/login?next=/"), "/");
    assert.equal(safeNext("/auth/google/start"), "/");
    assert.equal(safeNext("/logout"), "/");
  });

  it("preserves provider when renewing a sliding session", async () => {
    const env = makeEnv();
    const token = await signSession(SECRET, "alice", NOW, "github");
    const req = new Request("https://digger.example.com/me", {
      headers: { cookie: `${SESSION_COOKIE}=${token}` },
    });
    assert.equal(await renewedSessionCookie(req, env, NOW + 60_000), null);

    const later = NOW + (SESSION_RENEW_AFTER_S + 60) * 1000;
    const renewed = await renewedSessionCookie(req, env, later);
    assert.ok(renewed);
    const renewedVal = renewed.split(";")[0].split("=")[1];
    const verified = await verifySession(renewedVal, SECRET, later);
    assert.equal(verified?.user, "alice");
    assert.equal(verified?.provider, "github");
  });

  it("sets dev provider on local /auth/dev login and clears cookie on POST /logout", async () => {
    const env = makeEnv();
    const form = new FormData();
    form.set("user", "alice");
    const loginRes = await authRoutes(new Request("http://localhost:8799/auth/dev", { method: "POST", body: form }), env, NOW);
    assert.equal(loginRes?.status, 303);
    const setCookie = loginRes?.headers.get("set-cookie") ?? "";
    const cookieVal = setCookie.split(";")[0].split("=")[1];
    const info = await sessionInfo(
      new Request("http://localhost:8799/me", { headers: { cookie: `${SESSION_COOKIE}=${cookieVal}` } }),
      env,
      NOW,
    );
    assert.deepEqual(info, { user: "alice", provider: "dev" });

    const logoutGet = await authRoutes(new Request("https://digger.example.com/logout", { method: "GET" }), env, NOW);
    assert.equal(logoutGet?.status, 405);

    const logoutPost = await authRoutes(new Request("https://digger.example.com/logout", { method: "POST" }), env, NOW);
    assert.equal(logoutPost?.status, 303);
    assert.equal(logoutPost?.headers.get("location"), "/login");
    assert.match(logoutPost?.headers.get("set-cookie") ?? "", /Max-Age=0/);
  });
});

describe("worker /me and route guards", () => {
  it("rejects unauthenticated GET /me with 401 and no-store", async () => {
    const res = await worker.fetch(new Request("https://digger.example.com/me"), makeEnv());
    assert.equal(res.status, 401);
    assert.equal(res.headers.get("cache-control"), "no-store");
  });

  it("redirects unauthenticated HTML page navigations to /login", async () => {
    const res = await worker.fetch(
      new Request("https://digger.example.com/", { headers: { accept: "text/html" } }),
      makeEnv(),
    );
    assert.equal(res.status, 302);
    assert.equal(res.headers.get("location"), "/login?next=%2F");
  });

  it("allows every PWA asset referenced by manifest.webmanifest and index.html without a session", async () => {
    const manifest = JSON.parse(fs.readFileSync(path.join(REPO_ROOT, "public/manifest.webmanifest"), "utf8"));
    const html = fs.readFileSync(path.join(REPO_ROOT, "public/index.html"), "utf8");
    const expected = new Set(["/manifest.webmanifest"]);
    for (const icon of manifest.icons ?? []) {
      if (typeof icon.src === "string" && icon.src.startsWith("/")) expected.add(icon.src);
    }
    for (const m of html.matchAll(/<link\b[^>]*\brel="(?:manifest|icon|apple-touch-icon)"[^>]*\bhref="([^"]+)"/gi)) {
      if (m[1].startsWith("/")) expected.add(m[1]);
    }
    assert.ok(expected.size >= 4);
    for (const p of expected) {
      assert.ok(PUBLIC_PATHS.has(p), `expected ${p} in PUBLIC_PATHS`);
      const res = await worker.fetch(new Request(`https://digger.example.com${p}`), makeEnv());
      assert.equal(res.status, 200, `expected 200 for public path ${p}`);
    }
  });

  it("marks /api/library responses with Cache-Control: no-store", async () => {
    const token = await signSession(SECRET, "alice", Date.now(), "google");
    const env = makeEnv({
      BUCKET: {
        async get(key) {
          return key === "library.json" ? { body: JSON.stringify({ tracks: [] }) } : null;
        },
        async head() {
          return null;
        },
      },
    });
    const res = await worker.fetch(
      new Request("https://digger.example.com/api/library", {
        headers: { cookie: `${SESSION_COOKIE}=${token}` },
      }),
      env,
    );
    assert.equal(res.status, 200);
    assert.equal(res.headers.get("cache-control"), "no-store");
  });

  it("returns { user, provider, repoUrl } with Cache-Control: no-store on GET /me", async () => {
    const token = await signSession(SECRET, "alice", Date.now(), "google");
    const env = makeEnv({ REPO_URL: "https://github.com/example/digger" });
    const res = await worker.fetch(
      new Request("https://digger.example.com/me", {
        headers: { cookie: `${SESSION_COOKIE}=${token}` },
      }),
      env,
    );
    assert.equal(res.status, 200);
    assert.equal(res.headers.get("cache-control"), "no-store");
    assert.deepEqual(await res.json(), {
      user: "alice",
      provider: "google",
      repoUrl: "https://github.com/example/digger",
    });
  });

  it("returns repoUrl: null when REPO_URL is unset and provider: null for legacy cookies", async () => {
    const token = await signSession(SECRET, "alice", Date.now());
    const res = await worker.fetch(
      new Request("https://digger.example.com/me", {
        headers: { cookie: `${SESSION_COOKIE}=${token}` },
      }),
      makeEnv(),
    );
    assert.equal(res.status, 200);
    assert.deepEqual(await res.json(), {
      user: "alice",
      provider: null,
      repoUrl: null,
    });
  });

  it("rejects sessions whose user was removed from LOGINS", async () => {
    const token = await signSession(SECRET, "alice", Date.now(), "github");
    const res = await worker.fetch(
      new Request("https://digger.example.com/me", {
        headers: { cookie: `${SESSION_COOKIE}=${token}` },
      }),
      makeEnv({ LOGINS: {} }),
    );
    assert.equal(res.status, 401);
  });

  it("sets X-Frame-Options and CSP headers on authenticated HTML responses", async () => {
    const token = await signSession(SECRET, "alice", Date.now(), "github");
    const res = await worker.fetch(
      new Request("https://digger.example.com/", {
        headers: { cookie: `${SESSION_COOKIE}=${token}` },
      }),
      makeEnv(),
    );
    assert.equal(res.status, 200);
    assert.equal(res.headers.get("x-frame-options"), "DENY");
    assert.match(res.headers.get("content-security-policy") ?? "", /frame-ancestors 'none'/);
  });
});
