import { DurableObject } from "cloudflare:workers";
import { handleMcpHttp } from "./mcp.js";

const SECURITY_HEADERS = {
  "Content-Security-Policy":
    "default-src 'self'; style-src 'self' 'unsafe-inline'; script-src 'self'; img-src 'self' data:; connect-src 'self'; base-uri 'self'; form-action 'self'; frame-ancestors 'none'",
  "X-Content-Type-Options": "nosniff",
  "X-Frame-Options": "DENY",
  "Referrer-Policy": "no-referrer",
  "Permissions-Policy": "geolocation=(), microphone=(), camera=()",
  "X-Robots-Tag": "noindex, nofollow",
};

const MAX_INGEST_BYTES = 2 * 1024 * 1024;

function timingSafeEqualStr(a, b) {
  if (!a || !b) return false;
  const enc = new TextEncoder();
  const ab = enc.encode(a);
  const bb = enc.encode(b);
  if (ab.byteLength !== bb.byteLength) return false;
  return crypto.subtle.timingSafeEqual(ab, bb);
}

function jsonResponse(payload, status = 200, extraHeaders = {}) {
  return new Response(JSON.stringify(payload), {
    status,
    headers: {
      "Content-Type": "application/json; charset=utf-8",
      "Cache-Control": "no-store",
      ...SECURITY_HEADERS,
      ...extraHeaders,
    },
  });
}

function withSecurityHeaders(response) {
  const headers = new Headers(response.headers);
  for (const [k, v] of Object.entries(SECURITY_HEADERS)) {
    headers.set(k, v);
  }
  return new Response(response.body, {
    status: response.status,
    statusText: response.statusText,
    headers,
  });
}

function checkViewerAuth(request, env) {
  // Optional Bearer viewer token for scripts/tests
  const auth = request.headers.get("Authorization") || "";
  if (env.VIEWER_TOKEN && auth.startsWith("Bearer ")) {
    if (timingSafeEqualStr(auth.slice(7).trim(), env.VIEWER_TOKEN)) {
      return { ok: true };
    }
  }

  const requireCfAccess = String(env.REQUIRE_CF_ACCESS ?? "true").toLowerCase() !== "false";
  if (requireCfAccess) {
    const cfJwt = (request.headers.get("Cf-Access-Jwt-Assertion") || "").trim();
    const cfEmail = (request.headers.get("Cf-Access-Authenticated-User-Email") || "").trim().toLowerCase();
    if (!cfJwt || !cfEmail) {
      return { ok: false, status: 401, error: "Cloudflare Access authentication required" };
    }
    const allowedRaw = (env.CF_ACCESS_ALLOWED_EMAILS || "").trim();
    if (allowedRaw) {
      const allowed = allowedRaw.split(",").map((e) => e.trim().toLowerCase()).filter(Boolean);
      if (allowed.length > 0 && !allowed.includes(cfEmail)) {
        return { ok: false, status: 403, error: "User not authorized for this dashboard" };
      }
    }
  }

  return { ok: true };
}

export class SnapshotStore extends DurableObject {
  constructor(ctx, env) {
    super(ctx, env);
    this.cachedText = null;
  }

  async fetch(request) {
    const url = new URL(request.url);
    if (request.method === "PUT" && url.pathname === "/snapshot") {
      const text = await request.text();
      this.cachedText = text;
      await this.ctx.storage.put("snapshot", text);
      return new Response("ok", { status: 200 });
    }
    if (request.method === "GET" && url.pathname === "/snapshot") {
      if (this.cachedText === null) {
        this.cachedText = (await this.ctx.storage.get("snapshot")) || null;
      }
      if (!this.cachedText) {
        return new Response(JSON.stringify({ error: "No snapshot ingested yet" }), {
          status: 503,
          headers: { "Content-Type": "application/json; charset=utf-8" },
        });
      }
      return new Response(this.cachedText, {
        status: 200,
        headers: { "Content-Type": "application/json; charset=utf-8" },
      });
    }
    return new Response("Not found", { status: 404 });
  }
}

export default {
  async fetch(request, env) {
    const url = new URL(request.url);
    const path = url.pathname;

    // Public lightweight health check
    if (path === "/api/health" && (request.method === "GET" || request.method === "HEAD")) {
      return jsonResponse({ status: "ok", service: "hive-watch-worker" });
    }

    // Authenticated outbound snapshot ingest from host collector
    if (path === "/api/ingest" && request.method === "POST") {
      if (!env.INGEST_TOKEN) {
        return jsonResponse({ error: "INGEST_TOKEN secret not configured" }, 503);
      }
      const auth = request.headers.get("Authorization") || "";
      if (!auth.startsWith("Bearer ") || !timingSafeEqualStr(auth.slice(7).trim(), env.INGEST_TOKEN)) {
        return jsonResponse({ error: "Unauthorized" }, 401);
      }
      const contentLen = Number(request.headers.get("Content-Length") || "0");
      if (contentLen > MAX_INGEST_BYTES) {
        return jsonResponse({ error: "Payload too large" }, 413);
      }
      const raw = await request.text();
      if (raw.length > MAX_INGEST_BYTES) {
        return jsonResponse({ error: "Payload too large" }, 413);
      }
      try {
        const parsed = JSON.parse(raw);
        if (!parsed || typeof parsed !== "object" || !parsed.summary) {
          return jsonResponse({ error: "Invalid snapshot payload" }, 400);
        }
      } catch {
        return jsonResponse({ error: "Malformed JSON" }, 400);
      }

      const id = env.SNAPSHOT_DO.idFromName("primary");
      const stub = env.SNAPSHOT_DO.get(id);
      await stub.fetch("https://do/snapshot", { method: "PUT", body: raw });
      return jsonResponse({ status: "ingested" }, 200);
    }

    // Viewer authentication for dashboard UI and snapshot API
    const authRes = checkViewerAuth(request, env);
    if (!authRes.ok) {
      return jsonResponse({ error: authRes.error }, authRes.status);
    }

    // Read-only MCP endpoint (stateless Streamable HTTP, POST only). Same viewer
    // auth as /api/snapshot; tools only read the public snapshot.
    if (path === "/mcp") {
      const requireCfAccess = String(env.REQUIRE_CF_ACCESS ?? "true").toLowerCase() !== "false";
      const allowedOrigins = String(env.MCP_ALLOWED_ORIGINS || "")
        .split(",")
        .map((o) => o.trim())
        .filter(Boolean);
      return handleMcpHttp(request, {
        headers: SECURITY_HEADERS,
        allowedOrigins,
        cacheScope: requireCfAccess ? "private" : "public",
        loadSnapshot: async () => {
          const stub = env.SNAPSHOT_DO.get(env.SNAPSHOT_DO.idFromName("primary"));
          const res = await stub.fetch("https://do/snapshot");
          if (res.status !== 200) return null;
          return JSON.parse(await res.text());
        },
      });
    }

    if (path === "/api/snapshot" && request.method === "GET") {
      const cacheKey = new Request(url.origin + "/api/snapshot", { method: "GET" });
      const cache = caches.default;
      const requireCfAccess = String(env.REQUIRE_CF_ACCESS ?? "true").toLowerCase() !== "false";
      if (!requireCfAccess) {
        const cached = await cache.match(cacheKey);
        if (cached) {
          const cachedEtag = cached.headers.get("ETag");
          if (cachedEtag && request.headers.get("If-None-Match") === cachedEtag) {
            return new Response(null, { status: 304, headers: { ETag: cachedEtag, "Cache-Control": "public, max-age=0, s-maxage=15", ...SECURITY_HEADERS } });
          }
          return cached;
        }
      }
      const id = env.SNAPSHOT_DO.idFromName("primary");
      const stub = env.SNAPSHOT_DO.get(id);
      const res = await stub.fetch("https://do/snapshot");
      const body = await res.text();
      const digest = await crypto.subtle.digest("SHA-256", new TextEncoder().encode(body));
      const etag = `"${[...new Uint8Array(digest)].map((b) => b.toString(16).padStart(2, "0")).join("").slice(0, 32)}"`;
      if (res.status === 200 && request.headers.get("If-None-Match") === etag) {
        return new Response(null, { status: 304, headers: { ETag: etag, "Cache-Control": requireCfAccess ? "no-store" : "public, max-age=0, s-maxage=15", ...SECURITY_HEADERS } });
      }
      const response = new Response(body, {
        status: res.status,
        headers: {
          "Content-Type": "application/json; charset=utf-8",
          "Cache-Control": requireCfAccess ? "no-store" : "public, max-age=0, s-maxage=15",
          ...(res.status === 200 ? { ETag: etag } : {}),
          ...SECURITY_HEADERS,
        },
      });
      if (!requireCfAccess && res.status === 200) {
        await cache.put(cacheKey, response.clone());
      }
      return response;
    }

    // Serve static assets from ../static via Workers Static Assets
    if (request.method === "GET" || request.method === "HEAD") {
      const assetRes = await env.ASSETS.fetch(request);
      return withSecurityHeaders(assetRes);
    }

    return jsonResponse({ error: "Method not allowed" }, 405);
  },
};
