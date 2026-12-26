import { type AuthEnv, authRoutes, PUBLIC_PATHS, renewedSessionCookie, sessionInfo, unauthenticated } from "./auth.ts";
import type { AuthProvider, User } from "./session.ts";

export interface Env extends AuthEnv {
  ASSETS: Fetcher;
  BUCKET: R2Bucket;
  DB: D1Database;
  /** Optional link to the source repository, shown as a GitHub icon in the top bar (wrangler.jsonc vars). */
  REPO_URL?: string;
}

type SessionIdentity = { user: User; provider: AuthProvider | null };

const NO_STORE = { "cache-control": "no-store" };

type Tags = {
  id: string;
  energy: 1 | 2 | 3 | null;
  mood: "warm" | "cold" | null;
  bassweight: 1 | 2 | 3 | null;
  free: string[];
  updated_at: number;
};

const FREE_TAG = /^[a-z0-9]+$/;

function parseTags(body: unknown): Tags | string {
  if (typeof body !== "object" || body === null) return "body must be an object";
  const b = body as Record<string, unknown>;
  if (typeof b.id !== "string" || !/^[0-9a-f]{16}$/.test(b.id)) return "bad id";
  if (![null, 1, 2, 3].includes(b.energy as number)) return "bad energy";
  if (![null, "warm", "cold"].includes(b.mood as string)) return "bad mood";
  if (![null, 1, 2, 3].includes(b.bassweight as number)) return "bad bassweight";
  if (!Array.isArray(b.free) || !b.free.every((t) => typeof t === "string" && FREE_TAG.test(t))) return "bad free tags";
  if (typeof b.updated_at !== "number") return "bad updated_at";
  return {
    id: b.id,
    energy: b.energy as Tags["energy"],
    mood: b.mood as Tags["mood"],
    bassweight: b.bassweight as Tags["bassweight"],
    free: [...new Set(b.free as string[])].sort(),
    updated_at: b.updated_at,
  };
}

async function listTags(env: Env): Promise<Response> {
  const { results } = await env.DB.prepare("select * from tags").all<Omit<Tags, "free"> & { free: string }>();
  return Response.json(results.map((r) => ({ ...r, free: JSON.parse(r.free) })), { headers: NO_STORE });
}

async function saveTags(request: Request, env: Env): Promise<Response> {
  const parsed = parseTags(await request.json().catch(() => null));
  if (typeof parsed === "string") return new Response(parsed, { status: 400, headers: NO_STORE });
  const stored = await env.DB.prepare(
    `insert into tags (id, energy, mood, bassweight, free, updated_at) values (?1, ?2, ?3, ?4, ?5, ?6)
     on conflict (id) do update set energy = ?2, mood = ?3, bassweight = ?4, free = ?5, updated_at = ?6
     where excluded.updated_at >= tags.updated_at
     returning *`,
  )
    .bind(parsed.id, parsed.energy, parsed.mood, parsed.bassweight, JSON.stringify(parsed.free), parsed.updated_at)
    .first<{ free: string }>();
  if (!stored) return Response.json({ stale: true }, { status: 409, headers: NO_STORE });
  return Response.json({ ...stored, free: JSON.parse(stored.free) }, { headers: NO_STORE });
}

function parseRange(header: string | null, size: number): { offset: number; length: number } | null {
  const m = header?.match(/^bytes=(\d*)-(\d*)$/);
  if (!m || (m[1] === "" && m[2] === "")) return null;
  if (m[1] === "") {
    const length = Math.min(Number(m[2]), size);
    return { offset: size - length, length };
  }
  const offset = Number(m[1]);
  const end = m[2] === "" ? size - 1 : Math.min(Number(m[2]), size - 1);
  return offset <= end ? { offset, length: end - offset + 1 } : null;
}

async function audio(request: Request, env: Env, id: string): Promise<Response> {
  const key = `audio/${id}.m4a`;
  const head = await env.BUCKET.head(key);
  if (!head) return new Response("not found", { status: 404 });
  const headers = new Headers({
    "content-type": "audio/mp4",
    "accept-ranges": "bytes",
    "cache-control": "private, max-age=31536000, immutable",
    etag: head.httpEtag,
  });
  const range = parseRange(request.headers.get("range"), head.size);
  if (request.headers.has("range") && !range) {
    headers.set("content-range", `bytes */${head.size}`);
    return new Response(null, { status: 416, headers });
  }
  const object = await env.BUCKET.get(key, range ? { range } : undefined);
  if (!object) return new Response("not found", { status: 404 });
  if (range) {
    headers.set("content-range", `bytes ${range.offset}-${range.offset + range.length - 1}/${head.size}`);
    headers.set("content-length", String(range.length));
    return new Response(object.body, { status: 206, headers });
  }
  headers.set("content-length", String(head.size));
  return new Response(object.body, { headers });
}

function withHtmlSecurityHeaders(res: Response): Response {
  const ct = res.headers.get("content-type") ?? "";
  if (!ct.toLowerCase().includes("text/html")) return res;
  const out = new Response(res.body, res);
  out.headers.set("x-frame-options", "DENY");
  out.headers.set("content-security-policy", "default-src 'self'; form-action 'self'; frame-ancestors 'none'");
  return out;
}

async function route(request: Request, env: Env, session: SessionIdentity): Promise<Response> {
  const url = new URL(request.url);
  if (url.pathname === "/me" && request.method === "GET") {
    return Response.json(
      {
        user: session.user,
        provider: session.provider,
        repoUrl: env.REPO_URL || null,
      },
      { headers: NO_STORE },
    );
  }
  if (url.pathname === "/api/library") {
    const object = await env.BUCKET.get("library.json");
    return object
      ? new Response(object.body, { headers: { "content-type": "application/json", ...NO_STORE } })
      : new Response("library.json missing", { status: 404, headers: NO_STORE });
  }
  if (url.pathname === "/api/tags" && request.method === "GET") return listTags(env);
  if (url.pathname === "/api/tags" && request.method === "POST") return saveTags(request, env);
  const audioMatch = url.pathname.match(/^\/audio\/([0-9a-f]{16})$/);
  if (audioMatch) return audio(request, env, audioMatch[1]);
  return withHtmlSecurityHeaders(await env.ASSETS.fetch(request));
}

export default {
  async fetch(request: Request, env: Env): Promise<Response> {
    const handled = await authRoutes(request, env);
    if (handled) return handled;
    if (PUBLIC_PATHS.has(new URL(request.url).pathname)) return env.ASSETS.fetch(request);
    const session = await sessionInfo(request, env);
    if (!session) return unauthenticated(request);
    const [res, renewed] = await Promise.all([route(request, env, session), renewedSessionCookie(request, env)]);
    if (!renewed) return res;
    const out = new Response(res.body, res);
    out.headers.append("set-cookie", renewed);
    return out;
  },
} satisfies ExportedHandler<Env>;
