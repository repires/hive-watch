// Run: node --test worker/test/
import { test, describe } from "node:test";
import assert from "node:assert/strict";
import {
  handleMcpHttp,
  handleMessage,
  listTools,
  runTool,
  SUPPORTED_VERSIONS,
  LATEST_LEGACY_VERSION,
  MAX_BODY_BYTES,
} from "../src/mcp.js";

const ORIGIN = "https://hive.example.com";
const URL_MCP = ORIGIN + "/mcp";

function fixture({ withRanking = true } = {}) {
  const s = {
    title: "Hive Watch",
    generated_at: "2026-12-15T22:00:00.000Z",
    summary: { relays_total: 3, working: 1, waiting: 1, idle: 0, error: 1, hives_total: 2, hives_healthy: 1, prs_open: 1, prs_total: 3 },
    sources: { docker_relays: "ok", ninerouter_gateway: "ok" },
    work_done: { "24h": { tasks_ok: 2, tasks_fail: 1 }, "7d": { tasks_ok: 5, tasks_fail: 2 }, all: { tasks_ok: 9 } },
    concurrency: { current: { working: 1, waiting: 1, idle: 0, error: 1, relays_total: 3, open: 2 }, series: [] },
    quality: {
      windows: { "7d": { runs: 10, concluded: 3, inconclusive: 5 }, today: { runs: 2 } },
      hubs: [{ host: "hub-a.example", name: "Hub A", runs: 7, concluded: 2 }],
      culprits: { "7d": { bad_runs: 7, top_reasons: [{ reason: "idle_no_conclusion", count: 5 }], hints: ["h1"], secret_internal: 1 } },
    },
    model_floor: {
      models: ["9router/alpha-large", "9router/beta-small"],
      excluded_hubs: [{ host: "hub-x.example", name: "Excluded X", reason: "excluded (operator list)", pins: [] }],
      hubs: [
        { host: "hub-a.example", model: "9router/alpha-large", status: "ranked", rank: 1 },
        { host: "hub-b.example", model: "9router/alpha-large", status: "absent", rank: null },
      ],
    },
    pr_kpi: {
      "24h": { models: [{ model: "9router/alpha-large", runs: 4, verified_prs: 1 }], hubs: [{ host: "hub-a.example", runs: 4 }], totals: { runs: 4 }, churn_issues: [], churn_count: 0 },
      "7d": {
        models: [{ model: "9router/alpha-large", runs: 9, verified_prs: 2 }, { model: "9router/beta-small", runs: 3, verified_prs: 0 }],
        hubs: [{ host: "hub-a.example", runs: 9 }],
        totals: { runs: 12 },
        churn_issues: Array.from({ length: 30 }, (_, i) => `o/r#${i}`),
        churn_count: 30,
      },
    },
    testbed: {
      repos: ["o/testbed"],
      kpi: {
        "24h": { models: [{ model: "9router/alpha-large", runs: 2, ci_green_issues: 1, ci_green_rate: 50 }], totals: { runs: 2 } },
        "7d": { models: [{ model: "9router/alpha-large", runs: 5 }], totals: { runs: 5 } },
      },
      offline: { suite: "s", models: [{ model: "9router/alpha-large", attempts: 4, resolved: 2 }] },
    },
    autoscale: { updated_at: "2026-12-15T21:59:00Z", live: 3, working: 1, cap: 10, testbed_live: 1, parked: [], decision: { action: "hold" }, config: { min_live: 1 }, samples: [1, 2, 3] },
    hub_auth: { checked: false, revoked: [] },
    ninerouter: {
      healthy: true,
      status: "ok",
      latency_ms: 12,
      combo_name: "hive-free",
      telemetry: {
        failed_attempts: 3,
        top_errors: [{ model: "alpha-large", status: "429", count: 3 }],
        models: [{ id: "alpha-large", succeeded: 5, failed: 1, extra_field: "x" }],
      },
      model_usage: [{ id: "alpha-large", provider: "p", requests_1h: 10, success_rate_1h: 90 }],
      llm_windows: { "24h": { requests: 10 } },
      timeseries: { hourly: [{ t: "x", requests: 1 }], daily: [] },
      token_saver: { rtk: { enabled: true } },
    },
    relays: [
      { name: "relay-1", state: "working", model: "9router/alpha-large", task: { ref: "o/r#1" }, hives_ready: 2, hives_total: 2 },
      { name: "relay-2", state: "waiting", model: "9router/beta-small" },
      { name: "relay-3", state: "error", model: "9router/alpha-large" },
    ],
    hives: [
      { rank: 1, name: "Hub A", host: "hub-a.example", healthy: true, connected: 3, total: 3 },
      { rank: 2, name: "Hub B", host: "hub-b.example", healthy: false, connected: 0, total: 3 },
    ],
    tasks: {
      total_count: 3,
      all: [
        { relay: "relay-1", outcome: "success", hub: "hub-a.example", ended_at: "2026-12-15T21:00:00.000Z", primary_model: "9router/hive-free", models: [{ id: "alpha-large", calls: 3 }] },
        { relay: "relay-2", outcome: "failure", hub: "hub-b.example", ended_at: "2026-12-14T10:00:00.000Z", primary_model: "9router/beta-small", models: [] },
        { relay: "relay-1", outcome: "success", hub: "hub-a.example", ended_at: "2026-12-01T10:00:00.000Z", primary_model: "9router/alpha-large", models: [] },
      ],
    },
    github_comments: [],
    prs: {
      items: [
        { repo: "o/r", number: 1, state: "open", created_at: "2026-12-15T10:00:00Z", primary_model: "9router/alpha-large", models: [{ id: "alpha-large", calls: 1 }] },
        { repo: "o/r", number: 2, state: "merged", created_at: "2026-12-15T12:00:00Z", primary_model: "9router/beta-small", models: [] },
        { repo: "x/y", number: 3, state: "closed", created_at: "2026-12-10T12:00:00Z", primary_model: "9router/beta-small", models: [] },
      ],
    },
  };
  if (withRanking) {
    s.model_ranking = {
      generated_at: "2026-12-15T21:50:00Z",
      method: { text: "wilson", min_runs: 10 },
      windows: ["7d", "30d", "all"],
      hubs: [{ host: "hub-a.example", name: "Hub A", ok: true, runs: 20, models: 2 }],
      models: [
        { model: "9router/alpha-large", effort: "a", speed: { median_minutes_per_run: 30, verified_prs_per_agent_hour: 0.5, minutes_per_verified_pr: 120 }, merge_rate: 50, merge_ci95: [40, 60], hub_ranks: [{ host: "hub-a.example", runs: 30, verified: 30, merged_prs: 9, closed: 1, closed_reported: true }], repo_counts: [["o/r", 0, 25, 5], ["o/x", 1, 5, 5]], provider: "p", rank: 2, success_rate: 30, cost_per_verified_usd: 0.5, insufficient: false, tier: "B", pareto: true },
        { model: "9router/beta-small", effort: "b", speed: { median_minutes_per_run: 12, verified_prs_per_agent_hour: 0.2, minutes_per_verified_pr: 300 }, merge_rate: 100, merge_ci95: [90, 100], hub_ranks: [{ host: "hub-b.example", runs: 5, verified: 1, merged_prs: 1, closed: 0, closed_reported: false }], repo_counts: [["o/r", 1, 5, 4]], provider: "p", rank: 1, success_rate: 40, cost_per_verified_usd: null, insufficient: false, tier: "A", pareto: false },
        { model: "9router/gamma-tiny", provider: "p", rank: null, success_rate: null, cost_per_verified_usd: 0.1, insufficient: true, tier: "unranked", pareto: false },
      ],
      unit: "model+effort",
      filters: { hubs: [{ host: "hub-a.example" }, { host: "hub-b.example" }], repos: [{ repo: "o/r", runs: 30 }], repo_since: "2026-12-01T00:00:00Z" },
      benchmarks: { ok: true, generated_at: "2026-12-16T00:00:00Z", records: 100, hives: 3, method: { unit: "pr" },
        roles: { author: { models: [{ key: "claude-x", records: 60 }, { key: "glm-5", records: 30 }], harnesses: [{ key: "copilot", records: 70 }] },
                 reviewer: { models: [{ key: "claude-x", records: 40 }], harnesses: [] } } },
    };
  }
  return s;
}

const LEGACY_HDRS = { "Content-Type": "application/json", Accept: "application/json, text/event-stream" };

function post(body, headers = {}, raw = false) {
  return new Request(URL_MCP, {
    method: "POST",
    headers: { ...LEGACY_HDRS, ...headers },
    body: raw ? body : JSON.stringify(body),
  });
}

async function call(body, { headers = {}, snapshot = fixture(), raw = false, opts = {} } = {}) {
  const res = await handleMcpHttp(post(body, headers, raw), { loadSnapshot: async () => snapshot, ...opts });
  const text = await res.text();
  return { res, status: res.status, json: text ? JSON.parse(text) : null, text };
}

function rpc(method, params, id = 1) {
  return { jsonrpc: "2.0", id, method, ...(params !== undefined ? { params } : {}) };
}

async function tool(name, args, snapshot = fixture()) {
  const { json, status } = await call(rpc("tools/call", { name, arguments: args }), { snapshot });
  assert.equal(status, 200);
  return json.result;
}

describe("lifecycle (legacy era)", () => {
  for (const v of ["2025-11-25", "2025-06-18", "2025-03-26", "2024-11-05"]) {
    test(`initialize echoes supported version ${v}`, async () => {
      const { json, status } = await call(rpc("initialize", { protocolVersion: v, capabilities: {}, clientInfo: { name: "t", version: "1" } }));
      assert.equal(status, 200);
      assert.equal(json.result.protocolVersion, v);
      assert.equal(json.result.serverInfo.name, "hive-watch");
      assert.ok(json.result.capabilities.tools);
      assert.ok(json.result.capabilities.resources);
      assert.equal(json.result.capabilities.prompts, undefined);
      assert.ok(json.result.instructions);
    });
  }

  test("initialize with unknown version returns latest legacy version", async () => {
    const { json } = await call(rpc("initialize", { protocolVersion: "1999-01-01", capabilities: {} }));
    assert.equal(json.result.protocolVersion, LATEST_LEGACY_VERSION);
  });

  test("no session id is minted", async () => {
    const { res } = await call(rpc("initialize", { protocolVersion: "2025-06-18", capabilities: {} }));
    assert.equal(res.headers.get("Mcp-Session-Id"), null);
    assert.equal(res.headers.get("Content-Type"), "application/json; charset=utf-8");
  });

  test("notifications/initialized -> 202 with empty body", async () => {
    const { status, text } = await call({ jsonrpc: "2.0", method: "notifications/initialized" }, { headers: { "MCP-Protocol-Version": "2025-06-18" } });
    assert.equal(status, 202);
    assert.equal(text, "");
  });

  test("client JSON-RPC response -> 202", async () => {
    const { status } = await call({ jsonrpc: "2.0", id: 9, result: {} });
    assert.equal(status, 202);
  });

  test("ping", async () => {
    const { json } = await call(rpc("ping"), { headers: { "MCP-Protocol-Version": "2025-11-25" } });
    assert.deepEqual(json.result, {});
  });

  test("unsupported MCP-Protocol-Version header -> 400", async () => {
    const { status, json } = await call(rpc("tools/list"), { headers: { "MCP-Protocol-Version": "2030-01-01" } });
    assert.equal(status, 400);
    assert.equal(json.error.code, -32022);
    assert.deepEqual(json.error.data.supported, SUPPORTED_VERSIONS);
  });

  test("modern header without _meta -> 400 -32602", async () => {
    const { status, json } = await call(rpc("tools/list"), { headers: { "MCP-Protocol-Version": "2026-07-28" } });
    assert.equal(status, 400);
    assert.equal(json.error.code, -32602);
  });
});

describe("modern era (2026-07-28)", () => {
  const meta = { "io.modelcontextprotocol/protocolVersion": "2026-07-28", "io.modelcontextprotocol/clientCapabilities": {} };
  const hdr = (method, name) => ({ "MCP-Protocol-Version": "2026-07-28", "Mcp-Method": method, ...(name ? { "Mcp-Name": name } : {}) });

  test("server/discover", async () => {
    const { json, status } = await call(rpc("server/discover", { _meta: meta }), { headers: hdr("server/discover") });
    assert.equal(status, 200);
    assert.equal(json.result.resultType, "complete");
    assert.ok(json.result.supportedVersions.includes("2026-07-28"));
    assert.ok(json.result.capabilities.tools);
    assert.equal(json.result._meta["io.modelcontextprotocol/serverInfo"].name, "hive-watch");
    assert.equal(typeof json.result.ttlMs, "number");
    assert.equal(json.result.cacheScope, "public");
  });

  test("tools/list carries resultType, ttlMs, cacheScope", async () => {
    const { json } = await call(rpc("tools/list", { _meta: meta }), { headers: hdr("tools/list"), opts: { cacheScope: "private" } });
    assert.equal(json.result.resultType, "complete");
    assert.equal(json.result.cacheScope, "private");
    assert.ok(json.result.tools.length >= 11);
  });

  test("tools/call with Mcp-Name", async () => {
    const { json, status } = await call(rpc("tools/call", { _meta: meta, name: "get_fleet_status", arguments: {} }), { headers: hdr("tools/call", "get_fleet_status") });
    assert.equal(status, 200);
    assert.equal(json.result.resultType, "complete");
    assert.equal(json.result.structuredContent.relay_states.working, 1);
  });

  test("resources/read with Mcp-Name = uri", async () => {
    const uri = "hive-watch://snapshot/summary";
    const { json } = await call(rpc("resources/read", { _meta: meta, uri }), { headers: hdr("resources/read", uri) });
    assert.equal(json.result.contents[0].uri, uri);
    assert.equal(json.result.ttlMs, 15000);
  });

  test("missing Mcp-Method -> 400 -32020", async () => {
    const { json, status } = await call(rpc("tools/list", { _meta: meta }), { headers: { "MCP-Protocol-Version": "2026-07-28" } });
    assert.equal(status, 400);
    assert.equal(json.error.code, -32020);
  });

  test("Mcp-Name mismatch -> 400 -32020", async () => {
    const { json, status } = await call(rpc("tools/call", { _meta: meta, name: "list_prs" }), { headers: hdr("tools/call", "list_relays") });
    assert.equal(status, 400);
    assert.equal(json.error.code, -32020);
  });

  test("header/meta version mismatch -> 400 -32020", async () => {
    const { json } = await call(rpc("tools/list", { _meta: meta }), { headers: { ...hdr("tools/list"), "MCP-Protocol-Version": "2025-11-25" } });
    assert.equal(json.error.code, -32020);
  });

  test("unsupported modern version -> 400 -32022 with data", async () => {
    const m = { ...meta, "io.modelcontextprotocol/protocolVersion": "2099-01-01" };
    const { json, status } = await call(rpc("tools/list", { _meta: m }), { headers: { ...hdr("tools/list"), "MCP-Protocol-Version": "2099-01-01" } });
    assert.equal(status, 400);
    assert.equal(json.error.code, -32022);
    assert.equal(json.error.data.requested, "2099-01-01");
  });

  test("missing clientCapabilities -> 400 -32602", async () => {
    const m = { "io.modelcontextprotocol/protocolVersion": "2026-07-28" };
    const { json, status } = await call(rpc("tools/list", { _meta: m }), { headers: hdr("tools/list") });
    assert.equal(status, 400);
    assert.equal(json.error.code, -32602);
  });

  test("unknown method -> 404 -32601", async () => {
    const { json, status } = await call(rpc("nope/x", { _meta: meta }), { headers: hdr("nope/x") });
    assert.equal(status, 404);
    assert.equal(json.error.code, -32601);
  });
});

describe("JSON-RPC errors and HTTP rules", () => {
  test("parse error -> 400 -32700", async () => {
    const { status, json } = await call("{not json", { raw: true });
    assert.equal(status, 400);
    assert.equal(json.error.code, -32700);
    assert.equal(json.id, null);
  });

  test("invalid request -> -32600", async () => {
    const { status, json } = await call({ jsonrpc: "1.0", id: 1, method: "ping" });
    assert.equal(status, 400);
    assert.equal(json.error.code, -32600);
  });

  test("bad id type -> -32600", async () => {
    const { json } = await call({ jsonrpc: "2.0", id: { a: 1 }, method: "ping" });
    assert.equal(json.error.code, -32600);
  });

  test("legacy unknown method -> 200 with -32601", async () => {
    const { status, json } = await call(rpc("foo/bar"));
    assert.equal(status, 200);
    assert.equal(json.error.code, -32601);
  });

  test("unknown tool -> -32602 protocol error", async () => {
    const { json } = await call(rpc("tools/call", { name: "delete_everything", arguments: {} }));
    assert.equal(json.error.code, -32602);
  });

  test("tools/call missing name -> -32602", async () => {
    const { json } = await call(rpc("tools/call", {}));
    assert.equal(json.error.code, -32602);
  });

  test("params not an object -> -32602", async () => {
    const { json } = await call({ jsonrpc: "2.0", id: 1, method: "tools/list", params: [1] });
    assert.equal(json.error.code, -32602);
  });

  for (const m of ["GET", "DELETE", "PUT"]) {
    test(`${m} -> 405 Allow: POST`, async () => {
      const res = await handleMcpHttp(new Request(URL_MCP, { method: m }), {});
      assert.equal(res.status, 405);
      assert.equal(res.headers.get("Allow"), "POST");
    });
  }

  test("foreign Origin -> 403", async () => {
    const { status } = await call(rpc("ping"), { headers: { Origin: "https://evil.example" } });
    assert.equal(status, 403);
  });

  test("foreign Origin on GET still 403 (origin first)", async () => {
    const res = await handleMcpHttp(new Request(URL_MCP, { method: "GET", headers: { Origin: "http://localhost:1234" } }), {});
    assert.equal(res.status, 403);
  });

  test("same Origin and allow-listed Origin pass", async () => {
    assert.equal((await call(rpc("ping"), { headers: { Origin: ORIGIN } })).status, 200);
    const r = await call(rpc("ping"), { headers: { Origin: "https://claude.ai" }, opts: { allowedOrigins: ["https://claude.ai"] } });
    assert.equal(r.status, 200);
  });

  test("wrong Content-Type -> 415", async () => {
    const { status } = await call(rpc("ping"), { headers: { "Content-Type": "text/plain" } });
    assert.equal(status, 415);
  });

  test("Accept without json -> 406", async () => {
    const { status } = await call(rpc("ping"), { headers: { Accept: "text/event-stream" } });
    assert.equal(status, 406);
  });

  test("body over cap -> 413", async () => {
    const big = JSON.stringify({ jsonrpc: "2.0", id: 1, method: "ping", params: { pad: "x".repeat(MAX_BODY_BYTES) } });
    const { status } = await call(big, { raw: true });
    assert.equal(status, 413);
  });

  test("security headers are passed through", async () => {
    const { res } = await call(rpc("ping"), { opts: { headers: { "X-Frame-Options": "DENY" } } });
    assert.equal(res.headers.get("X-Frame-Options"), "DENY");
    assert.equal(res.headers.get("Cache-Control"), "no-store");
  });
});

describe("batching", () => {
  test("batch allowed for 2025-03-26 (no header)", async () => {
    const { status, json } = await call([rpc("ping", undefined, 1), { jsonrpc: "2.0", method: "notifications/initialized" }, rpc("tools/list", undefined, 2)]);
    assert.equal(status, 200);
    assert.equal(json.length, 2);
    assert.deepEqual(json.map((r) => r.id), [1, 2]);
  });

  test("batch of only notifications -> 202", async () => {
    const { status, text } = await call([{ jsonrpc: "2.0", method: "notifications/initialized" }], { headers: { "MCP-Protocol-Version": "2025-03-26" } });
    assert.equal(status, 202);
    assert.equal(text, "");
  });

  test("batch rejected for 2025-06-18 and later", async () => {
    for (const v of ["2025-06-18", "2025-11-25", "2026-07-28"]) {
      const { status, json } = await call([rpc("ping")], { headers: { "MCP-Protocol-Version": v } });
      assert.equal(status, 400, v);
      assert.equal(json.error.code, -32600);
    }
  });

  test("empty batch -> 400", async () => {
    const { status } = await call([]);
    assert.equal(status, 400);
  });

  test("snapshot loaded once per HTTP request", async () => {
    let n = 0;
    const res = await handleMcpHttp(
      post([rpc("tools/call", { name: "list_relays" }, 1), rpc("tools/call", { name: "list_prs" }, 2)]),
      { loadSnapshot: async () => (n++, fixture()) },
    );
    assert.equal(res.status, 200);
    assert.equal(n, 1);
  });
});

describe("tools/list", () => {
  test("every tool is read-only with schemas", () => {
    const tools = listTools();
    const names = tools.map((t) => t.name).sort();
    assert.deepEqual(names, [
      "compare_models", "get_benchmarks", "get_effectiveness", "get_fleet_status", "get_gateway_status", "get_hub",
      "get_model_ranking", "get_testbed_results", "list_hubs", "list_prs", "list_relays", "list_tasks",
    ]);
    for (const t of tools) {
      assert.match(t.name, /^[A-Za-z0-9_.-]{1,128}$/);
      assert.equal(t.inputSchema.type, "object");
      assert.equal(t.outputSchema.type, "object");
      assert.equal(t.annotations.readOnlyHint, true);
      assert.equal(t.annotations.openWorldHint, false);
      assert.equal(t.annotations.destructiveHint, false);
      assert.ok(t.description.length > 40);
    }
  });
});

describe("tools", () => {
  test("get_fleet_status", async () => {
    const r = await tool("get_fleet_status", {});
    const s = r.structuredContent;
    assert.deepEqual(s.relay_states, { working: 1, waiting: 1, error: 1 });
    assert.equal(s.concurrency_current.working, 1);
    assert.equal(s.autoscale.cap, 10);
    assert.equal(s.autoscale.samples, undefined);
    assert.deepEqual(Object.keys(s.work_done).sort(), ["24h", "7d"]);
    assert.deepEqual(JSON.parse(r.content[0].text), s);
    assert.equal(r.isError, undefined);
  });

  test("list_relays filters and limit", async () => {
    let s = (await tool("list_relays", { state: "error" })).structuredContent;
    assert.equal(s.matched, 1);
    assert.equal(s.relays[0].name, "relay-3");
    s = (await tool("list_relays", { model: "ALPHA" })).structuredContent;
    assert.equal(s.matched, 2);
    s = (await tool("list_relays", { limit: 1 })).structuredContent;
    assert.equal(s.relays.length, 1);
    assert.equal(s.total, 3);
  });

  test("list_relays rejects bad args with isError", async () => {
    for (const args of [{ limit: 0 }, { limit: 201 }, { limit: 1.5 }, { state: "sleeping" }, { bogus: 1 }]) {
      const r = await tool("list_relays", args);
      assert.equal(r.isError, true, JSON.stringify(args));
      assert.equal(r.structuredContent, undefined);
    }
  });

  test("list_hubs", async () => {
    let s = (await tool("list_hubs", {})).structuredContent;
    assert.equal(s.hubs.length, 2);
    assert.equal(s.excluded_hubs[0].host, "hub-x.example");
    assert.equal(s.excluded_hubs[0].pins, undefined);
    s = (await tool("list_hubs", { unhealthy_only: true })).structuredContent;
    assert.deepEqual(s.hubs.map((h) => h.host), ["hub-b.example"]);
  });

  test("get_hub exact, substring, ambiguous, unknown, excluded", async () => {
    let r = await tool("get_hub", { hub: "hub-a.example" });
    assert.equal(r.structuredContent.hive.name, "Hub A");
    assert.equal(r.structuredContent.model_floor.length, 1);
    assert.equal(r.structuredContent.quality.runs, 7);
    assert.deepEqual(Object.keys(r.structuredContent.pr_kpi).sort(), ["24h", "7d"]);
    r = await tool("get_hub", { hub: "Hub B" });
    assert.equal(r.structuredContent.host, "hub-b.example");
    r = await tool("get_hub", { hub: "hub-" });
    assert.equal(r.isError, true);
    assert.match(r.content[0].text, /several hubs/);
    r = await tool("get_hub", { hub: "nowhere" });
    assert.equal(r.isError, true);
    r = await tool("get_hub", { hub: "hub-x.example" });
    assert.equal(r.structuredContent.excluded.reason, "excluded (operator list)");
    r = await tool("get_hub", {});
    assert.equal(r.isError, true);
  });

  test("get_model_ranking sort orders", async () => {
    let s = (await tool("get_model_ranking", {})).structuredContent;
    assert.deepEqual(s.models.map((m) => m.model), ["9router/beta-small", "9router/alpha-large"]);
    assert.equal(s.total, 3);
    assert.equal(s.method.min_runs, 10);
    s = (await tool("get_model_ranking", { sort_by: "cost", include_insufficient: true })).structuredContent;
    assert.deepEqual(s.models.map((m) => m.model), ["9router/gamma-tiny", "9router/alpha-large", "9router/beta-small"]);
    s = (await tool("get_model_ranking", { sort_by: "success_rate", include_insufficient: true, limit: 2 })).structuredContent;
    assert.deepEqual(s.models.map((m) => m.model), ["9router/beta-small", "9router/alpha-large"]);
  });

  test("get_model_ranking filters by effort and model", async () => {
    let s = (await tool("get_model_ranking", { effort: "B", include_insufficient: true })).structuredContent;
    assert.deepEqual(s.models.map((m) => m.model), ["9router/beta-small"]);
    s = (await tool("get_model_ranking", { model: "ALPHA" })).structuredContent;
    assert.deepEqual(s.models.map((m) => m.model), ["9router/alpha-large"]);
    assert.equal(s.unit, "model+effort");
  });

  test("get_model_ranking speed sorts", async () => {
    // speed = agent-minutes per verified PR: beta runs are shorter but fail more, so alpha is faster per PR
    let s = (await tool("get_model_ranking", { sort_by: "speed" })).structuredContent;
    assert.deepEqual(s.models.map((m) => m.model), ["9router/alpha-large", "9router/beta-small"]);
    s = (await tool("get_model_ranking", { sort_by: "per_hour" })).structuredContent;
    assert.deepEqual(s.models.map((m) => m.model), ["9router/alpha-large", "9router/beta-small"]);
  });

  test("get_model_ranking hub and repo slices", async () => {
    let s = (await tool("get_model_ranking", { hub: "hub-a.example", include_insufficient: true })).structuredContent;
    assert.deepEqual(s.models.map((m) => [m.model, m.runs, m.merge_rate, m.merge_rate_source]), [["9router/alpha-large", 30, 90, "slice"]]);
    s = (await tool("get_model_ranking", { repo: "o/r", include_insufficient: true })).structuredContent;
    assert.deepEqual(s.models.map((m) => [m.model, m.runs, m.verified_prs]), [["9router/beta-small", 5, 4], ["9router/alpha-large", 25, 5]]);  // 4/5 beats 5/25 on the lower bound
    assert.equal(s.models[0].merge_rate_source, "combination");
    assert.equal(s.filter.repo, "o/r");
    s = (await tool("get_model_ranking", { repo: "o/r", hub: "hub-b.example", include_insufficient: true })).structuredContent;
    assert.deepEqual(s.models.map((m) => m.model), ["9router/beta-small"]);
  });

  test("get_benchmarks roles, groups and filter", async () => {
    let s = (await tool("get_benchmarks", {})).structuredContent;
    assert.deepEqual(s.rows.map((r) => r.key), ["claude-x", "glm-5"]);
    assert.equal(s.records, 100);
    s = (await tool("get_benchmarks", { group: "harness" })).structuredContent;
    assert.deepEqual(s.rows.map((r) => r.key), ["copilot"]);
    s = (await tool("get_benchmarks", { role: "reviewer", model: "CLAUDE" })).structuredContent;
    assert.equal(s.rows[0].records, 40);
    const r = await tool("get_benchmarks", {}, fixture({ withRanking: false }));
    assert.equal(r.isError, true);
  });

  test("get_model_ranking without model_ranking -> isError with clear message", async () => {
    const r = await tool("get_model_ranking", {}, fixture({ withRanking: false }));
    assert.equal(r.isError, true);
    assert.match(r.content[0].text, /model_ranking is not present/);
  });

  test("compare_models", async () => {
    const s = (await tool("compare_models", { models: ["alpha", "beta"] })).structuredContent;
    assert.equal(s.model_ranking_available, true);
    const [a, b] = s.comparisons;
    assert.equal(a.ranking[0].model, "9router/alpha-large");
    assert.equal(a.pr_kpi["7d"].length, 1);
    assert.equal(a.testbed_kpi["24h"][0].ci_green_rate, 50);
    assert.equal(a.testbed_offline[0].resolved, 2);
    assert.equal(a.gateway_usage[0].success_rate_1h, 90);
    assert.deepEqual(a.declared_by_relays, ["9router/alpha-large"]);
    assert.equal(b.pr_kpi["24h"].length, 0);
    assert.equal(b.pr_kpi["7d"][0].model, "9router/beta-small");
  });

  test("compare_models without ranking still works; validates args", async () => {
    const s = (await tool("compare_models", { models: ["alpha"] }, fixture({ withRanking: false }))).structuredContent;
    assert.equal(s.model_ranking_available, false);
    assert.deepEqual(s.comparisons[0].ranking, []);
    assert.equal((await tool("compare_models", { models: [] })).isError, true);
    assert.equal((await tool("compare_models", { models: [5] })).isError, true);
    assert.equal((await tool("compare_models", {})).isError, true);
  });

  test("get_testbed_results", async () => {
    let s = (await tool("get_testbed_results", {})).structuredContent;
    assert.deepEqual(Object.keys(s.kpi).sort(), ["24h", "7d"]);
    assert.equal(s.offline.suite, "s");
    s = (await tool("get_testbed_results", { window: "24h" })).structuredContent;
    assert.deepEqual(Object.keys(s.kpi), ["24h"]);
    const snap = fixture();
    delete snap.testbed;
    assert.equal((await tool("get_testbed_results", {}, snap)).isError, true);
  });

  test("get_effectiveness", async () => {
    let s = (await tool("get_effectiveness", {})).structuredContent;
    assert.equal(s.window, "7d");
    assert.equal(s.pr_kpi.churn_issues.length, 20);
    assert.equal(s.quality.runs, 10);
    assert.deepEqual(s.culprits.hints, ["h1"]);
    assert.equal(s.culprits.secret_internal, undefined);
    s = (await tool("get_effectiveness", { window: "today" })).structuredContent;
    assert.equal(s.pr_kpi, null);
    assert.equal(s.quality.runs, 2);
    assert.deepEqual(s.available_windows.pr_kpi, ["24h", "7d"]);
    assert.equal((await tool("get_effectiveness", { window: "1y" })).isError, true);
  });

  test("list_tasks windows and filters", async () => {
    let s = (await tool("list_tasks", {})).structuredContent;
    assert.equal(s.matched, 3);
    assert.equal(s.tasks[0].ended_at, "2026-12-15T21:00:00.000Z");
    s = (await tool("list_tasks", { window: "24h" })).structuredContent;
    assert.equal(s.matched, 1);
    s = (await tool("list_tasks", { window: "7d" })).structuredContent;
    assert.equal(s.matched, 2);
    s = (await tool("list_tasks", { window: "today" })).structuredContent;
    assert.equal(s.matched, 1);
    s = (await tool("list_tasks", { outcome: "failure" })).structuredContent;
    assert.equal(s.tasks[0].relay, "relay-2");
    s = (await tool("list_tasks", { model: "alpha-large" })).structuredContent;
    assert.equal(s.matched, 2);
    s = (await tool("list_tasks", { hub: "hub-b" })).structuredContent;
    assert.equal(s.matched, 1);
  });

  test("list_prs", async () => {
    let s = (await tool("list_prs", {})).structuredContent;
    assert.equal(s.matched, 3);
    assert.deepEqual(s.counts_by_state, { open: 1, merged: 1, closed: 1 });
    assert.equal(s.prs[0].number, 2);
    s = (await tool("list_prs", { state: "open" })).structuredContent;
    assert.deepEqual(s.prs.map((p) => p.number), [1]);
    s = (await tool("list_prs", { repo: "x/" })).structuredContent;
    assert.deepEqual(s.prs.map((p) => p.number), [3]);
    s = (await tool("list_prs", { model: "alpha" })).structuredContent;
    assert.deepEqual(s.prs.map((p) => p.number), [1]);
  });

  test("get_gateway_status", async () => {
    let s = (await tool("get_gateway_status", {})).structuredContent;
    assert.equal(s.healthy, true);
    assert.equal(s.telemetry.failed_attempts, 3);
    assert.equal(s.telemetry.models[0].extra_field, undefined);
    assert.equal(s.timeseries, undefined);
    assert.equal(s.model_usage.length, 1);
    s = (await tool("get_gateway_status", { include_timeseries: true })).structuredContent;
    assert.equal(s.timeseries.hourly.length, 1);
  });

  test("no snapshot ingested -> isError", async () => {
    const r = await tool("get_fleet_status", {}, null);
    assert.equal(r.isError, true);
    assert.match(r.content[0].text, /No snapshot/);
  });

  test("snapshot loader failure -> isError, not 500", async () => {
    const res = await handleMcpHttp(post(rpc("tools/call", { name: "list_prs" })), { loadSnapshot: async () => { throw new Error("DO down"); } });
    const j = await res.json();
    assert.equal(res.status, 200);
    assert.equal(j.result.isError, true);
  });

  test("tool output stays bounded to the limit cap", () => {
    const snap = fixture();
    snap.relays = Array.from({ length: 500 }, (_, i) => ({ name: `r${i}`, state: "waiting" }));
    const r = runTool("list_relays", { limit: 200 }, snap);
    assert.equal(r.structuredContent.relays.length, 200);
    assert.equal(runTool("list_relays", {}, snap).structuredContent.relays.length, 20);
  });
});

describe("resources", () => {
  test("resources/list", async () => {
    const { json } = await call(rpc("resources/list"));
    const uris = json.result.resources.map((r) => r.uri);
    assert.ok(uris.includes("hive-watch://snapshot/summary"));
    assert.ok(uris.includes("hive-watch://snapshot/model_ranking"));
    for (const r of json.result.resources) assert.equal(r.mimeType, "application/json");
  });

  test("resources/read section", async () => {
    const { json } = await call(rpc("resources/read", { uri: "hive-watch://snapshot/summary" }));
    const body = JSON.parse(json.result.contents[0].text);
    assert.equal(body.summary.relays_total, 3);
    assert.equal(body.generated_at, "2026-12-15T22:00:00.000Z");
  });

  test("resources/read unknown or absent -> -32602", async () => {
    for (const uri of ["hive-watch://snapshot/secrets", "file:///etc/passwd", "hive-watch://snapshot/__proto__"]) {
      const { json } = await call(rpc("resources/read", { uri }));
      assert.equal(json.error.code, -32602, uri);
    }
    const { json } = await call(rpc("resources/read", { uri: "hive-watch://snapshot/model_ranking" }), { snapshot: fixture({ withRanking: false }) });
    assert.equal(json.error.code, -32602);
    assert.match(json.error.message, /not present/);
  });

  test("resources/templates/list and prompts/list are empty", async () => {
    assert.deepEqual((await call(rpc("resources/templates/list"))).json.result.resourceTemplates, []);
    assert.deepEqual((await call(rpc("prompts/list"))).json.result.prompts, []);
  });
});

test("handleMessage is usable directly", async () => {
  const r = await handleMessage(rpc("ping"), { headers: new Headers(), loadSnapshot: async () => null });
  assert.equal(r.status, 200);
  assert.deepEqual(r.body.result, {});
});
