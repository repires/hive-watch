// Read-only MCP (Model Context Protocol) server for Hive Watch.
//
// Stateless Streamable HTTP endpoint (POST only, JSON responses, no SSE).
// Serves both protocol eras on one endpoint:
//   - modern (2026-07-28): per-request `_meta` with protocolVersion, no
//     initialize handshake, `server/discover`, Mcp-Method / Mcp-Name headers.
//   - legacy (2024-11-05 .. 2025-11-25): initialize + notifications/initialized,
//     MCP-Protocol-Version header after initialize, no session id.
//
// Plain JS, no imports, so it runs unchanged in Workers and in Node's test runner.
// Every tool reads only the public snapshot the dashboard already serves.

export const MODERN_VERSIONS = ["2026-07-28"];
export const LEGACY_VERSIONS = ["2025-11-25", "2025-06-18", "2025-03-26", "2024-11-05"];
export const SUPPORTED_VERSIONS = [...MODERN_VERSIONS, ...LEGACY_VERSIONS];
export const LATEST_LEGACY_VERSION = LEGACY_VERSIONS[0];
export const MAX_BODY_BYTES = 256 * 1024;
export const DEFAULT_LIMIT = 20;
export const MAX_LIMIT = 200;

const META_VERSION = "io.modelcontextprotocol/protocolVersion";
const META_CLIENT_CAPS = "io.modelcontextprotocol/clientCapabilities";
const META_SERVER_INFO = "io.modelcontextprotocol/serverInfo";

export const SERVER_INFO = {
  name: "hive-watch",
  title: "Hive Watch",
  version: "1.0.0",
};

const INSTRUCTIONS =
  "Read-only view of a Hive contributor relay fleet (agents that solve GitHub issues on Hive hubs through a 9Router LLM gateway). " +
  "Start with get_fleet_status, then drill into relays, hubs, models, tasks, PRs or the gateway. " +
  "Data comes from a snapshot refreshed about every 30 seconds; check generated_at for freshness.";

// JSON-RPC and MCP error codes
export const ERR = {
  PARSE: -32700,
  INVALID_REQUEST: -32600,
  METHOD_NOT_FOUND: -32601,
  INVALID_PARAMS: -32602,
  INTERNAL: -32603,
  HEADER_MISMATCH: -32020,
  MISSING_CLIENT_CAPABILITY: -32021,
  UNSUPPORTED_VERSION: -32022,
};

class RpcError extends Error {
  constructor(code, message, data, httpStatus) {
    super(message);
    this.code = code;
    this.data = data;
    this.httpStatus = httpStatus; // overrides the default status mapping
  }
}

// Tool argument errors are reported as tool results with isError:true, so the
// calling model can read the message and retry with corrected arguments.
class ToolError extends Error {}

// ---------------------------------------------------------------------------
// Small helpers

const isObj = (v) => v !== null && typeof v === "object" && !Array.isArray(v);
const arr = (v) => (Array.isArray(v) ? v : []);
const lc = (s) => String(s ?? "").toLowerCase();

function pick(obj, keys) {
  const out = {};
  if (!isObj(obj)) return out;
  for (const k of keys) if (k in obj) out[k] = obj[k];
  return out;
}

function nullsLast(cmp) {
  return (a, b) => {
    if (a == null && b == null) return 0;
    if (a == null) return 1;
    if (b == null) return -1;
    return cmp(a, b);
  };
}

const LIMIT_SCHEMA = {
  type: "integer",
  minimum: 1,
  maximum: MAX_LIMIT,
  default: DEFAULT_LIMIT,
  description: `Maximum rows to return (1-${MAX_LIMIT}, default ${DEFAULT_LIMIT}).`,
};

// Minimal validator for the schema subset used by the tool input schemas.
function validateArgs(schema, args) {
  if (args === undefined || args === null) args = {};
  if (!isObj(args)) throw new ToolError("arguments must be an object");
  const props = schema.properties || {};
  for (const key of Object.keys(args)) {
    if (!(key in props)) throw new ToolError(`unknown argument "${key}"; allowed: ${Object.keys(props).join(", ") || "none"}`);
  }
  for (const req of schema.required || []) {
    if (args[req] === undefined) throw new ToolError(`missing required argument "${req}"`);
  }
  const out = {};
  for (const [key, ps] of Object.entries(props)) {
    let v = args[key];
    if (v === undefined) {
      if (ps.default !== undefined) out[key] = ps.default;
      continue;
    }
    checkValue(key, ps, v);
    out[key] = v;
  }
  return out;
}

function checkValue(key, ps, v) {
  switch (ps.type) {
    case "integer":
      if (!Number.isInteger(v)) throw new ToolError(`"${key}" must be an integer`);
      if (ps.minimum !== undefined && v < ps.minimum) throw new ToolError(`"${key}" must be >= ${ps.minimum}`);
      if (ps.maximum !== undefined && v > ps.maximum) throw new ToolError(`"${key}" must be <= ${ps.maximum}`);
      break;
    case "boolean":
      if (typeof v !== "boolean") throw new ToolError(`"${key}" must be a boolean`);
      break;
    case "string":
      if (typeof v !== "string") throw new ToolError(`"${key}" must be a string`);
      if (ps.maxLength !== undefined && v.length > ps.maxLength) throw new ToolError(`"${key}" is longer than ${ps.maxLength} characters`);
      if (ps.minLength !== undefined && v.length < ps.minLength) throw new ToolError(`"${key}" must not be empty`);
      if (ps.enum && !ps.enum.includes(v)) throw new ToolError(`"${key}" must be one of: ${ps.enum.join(", ")}`);
      break;
    case "array":
      if (!Array.isArray(v)) throw new ToolError(`"${key}" must be an array`);
      if (ps.minItems !== undefined && v.length < ps.minItems) throw new ToolError(`"${key}" needs at least ${ps.minItems} item(s)`);
      if (ps.maxItems !== undefined && v.length > ps.maxItems) throw new ToolError(`"${key}" allows at most ${ps.maxItems} items`);
      v.forEach((item, i) => checkValue(`${key}[${i}]`, ps.items || {}, item));
      break;
    default:
      break;
  }
}

function requireSection(snapshot, key, label) {
  const v = snapshot[key];
  if (v === undefined || v === null) {
    throw new ToolError(`${label || key} is not present in the current snapshot (the collector has not published it yet).`);
  }
  return v;
}

function windowCutoff(snapshot, window) {
  if (!window || window === "all") return null;
  const now = Date.parse(snapshot.generated_at) || Date.now();
  if (window === "today") {
    const d = new Date(now);
    return Date.UTC(d.getUTCFullYear(), d.getUTCMonth(), d.getUTCDate());
  }
  const hours = { "24h": 24, "7d": 168, "30d": 720, "60d": 1440 }[window];
  return hours ? now - hours * 3600 * 1000 : null;
}

function matchesAny(haystacks, needle) {
  const n = lc(needle);
  return haystacks.some((h) => lc(h).includes(n));
}

function slimMatches(rows, field, query, cap = 10) {
  return arr(rows).filter((r) => lc(r?.[field]).includes(lc(query))).slice(0, cap);
}

const ANNOTATIONS = {
  readOnlyHint: true,
  destructiveHint: false,
  idempotentHint: true,
  openWorldHint: false,
};

const BASE_OUTPUT = (props, required = []) => ({
  type: "object",
  properties: { generated_at: { type: ["string", "null"] }, ...props },
  required: ["generated_at", ...required],
});

// ---------------------------------------------------------------------------
// Tools

const TOOL_DEFS = [
  {
    name: "get_fleet_status",
    title: "Fleet status",
    description:
      "Start here. One-call overview of the Hive contributor fleet: relay counts by state (working/waiting/idle/error), hub health totals, open PR counts, the autoscaler's last decision and limits, current concurrency, tasks and PRs done in the last 24h and 7d, and which data sources are healthy.",
    inputSchema: { type: "object", properties: {}, additionalProperties: false },
    outputSchema: BASE_OUTPUT({
      summary: { type: "object" },
      relay_states: { type: "object" },
      concurrency_current: { type: ["object", "null"] },
      autoscale: { type: ["object", "null"] },
      work_done: { type: "object" },
      sources: { type: ["object", "null"] },
    }, ["summary", "relay_states"]),
    run(s) {
      const relays = arr(s.relays);
      const states = {};
      for (const r of relays) states[r?.state ?? "unknown"] = (states[r?.state ?? "unknown"] || 0) + 1;
      const a = s.autoscale;
      return {
        generated_at: s.generated_at ?? null,
        summary: s.summary ?? {},
        relay_states: states,
        concurrency_current: s.concurrency?.current ?? null,
        autoscale: isObj(a)
          ? pick(a, ["updated_at", "live", "working", "cap", "testbed_live", "parked", "decision", "config"])
          : null,
        work_done: pick(s.work_done, ["24h", "7d"]),
        sources: s.sources ?? null,
      };
    },
  },
  {
    name: "list_relays",
    title: "List relays",
    description:
      "List contributor relay agents (one container each) with state, the model it declares, its current task (repo/issue) if working, hubs ready/total and why it is idle or blocked. Filter by state or by model substring.",
    inputSchema: {
      type: "object",
      properties: {
        state: { type: "string", enum: ["working", "waiting", "idle", "error"], description: "Only relays in this state." },
        model: { type: "string", maxLength: 200, description: "Case-insensitive substring of the relay's declared model." },
        limit: LIMIT_SCHEMA,
      },
      additionalProperties: false,
    },
    outputSchema: BASE_OUTPUT({
      total: { type: "integer" },
      matched: { type: "integer" },
      relays: { type: "array", items: { type: "object" } },
    }, ["total", "matched", "relays"]),
    run(s, a) {
      const all = arr(s.relays);
      let rows = all;
      if (a.state) rows = rows.filter((r) => r?.state === a.state);
      if (a.model) rows = rows.filter((r) => matchesAny([r?.model, ...arr(r?.model_rotation)], a.model));
      return {
        generated_at: s.generated_at ?? null,
        total: all.length,
        matched: rows.length,
        relays: rows.slice(0, a.limit).map((r) =>
          pick(r, ["name", "state", "state_label", "model", "model_rotation", "backend", "provider", "task", "subagents", "hives_ready", "hives_total", "hubs_blocked", "idle_reason", "started_at"]),
        ),
      };
    },
  },
  {
    name: "list_hubs",
    title: "List hubs",
    description:
      "List the Hive hubs (issue sources) the fleet is subscribed to, ranked, with connected relays, health, model policy (allow-list, strict mode, minimum reasoning effort) and queue counts. Also lists hubs the operator excluded. Use get_hub for one hub's detail.",
    inputSchema: {
      type: "object",
      properties: {
        unhealthy_only: { type: "boolean", default: false, description: "Only hubs that are not healthy." },
        limit: LIMIT_SCHEMA,
      },
      additionalProperties: false,
    },
    outputSchema: BASE_OUTPUT({
      total: { type: "integer" },
      hubs: { type: "array", items: { type: "object" } },
      excluded_hubs: { type: "array", items: { type: "object" } },
    }, ["total", "hubs"]),
    run(s, a) {
      let rows = arr(s.hives);
      if (a.unhealthy_only) rows = rows.filter((h) => !h?.healthy);
      return {
        generated_at: s.generated_at ?? null,
        total: arr(s.hives).length,
        hubs: rows.slice(0, a.limit).map((h) =>
          pick(h, ["rank", "name", "host", "healthy", "connected", "total", "eligible_relays", "blocked_relays", "blocked_connected", "policy_strict", "policy_available", "allow_models", "reject_unknown_models", "min_reasoning_effort", "queues", "issues", "actionable_items"]),
        ),
        excluded_hubs: arr(s.model_floor?.excluded_hubs).map((h) => pick(h, ["host", "name", "reason"])),
      };
    },
  },
  {
    name: "get_hub",
    title: "Hub detail",
    description:
      "Everything known about one hub: its registry entry, how the hub ranks each declared relay model (model floor: ranked/insufficient/absent, rank, score, pin state), run quality counts, and per-window PR effectiveness. Match by exact host, or by a substring of host or name.",
    inputSchema: {
      type: "object",
      properties: {
        hub: { type: "string", minLength: 1, maxLength: 300, description: "Hub host (e.g. school.tunaos.org) or a substring of its host or name." },
      },
      required: ["hub"],
      additionalProperties: false,
    },
    outputSchema: BASE_OUTPUT({
      host: { type: "string" },
      hive: { type: ["object", "null"] },
      model_floor: { type: "array", items: { type: "object" } },
      quality: { type: ["object", "null"] },
      pr_kpi: { type: "object" },
      excluded: { type: ["object", "null"] },
    }, ["host"]),
    run(s, a) {
      const hubs = arr(s.hives);
      const known = [
        ...hubs.map((h) => ({ host: h?.host, name: h?.name })),
        ...arr(s.model_floor?.excluded_hubs).map((h) => ({ host: h?.host, name: h?.name })),
        ...arr(s.quality?.hubs).map((h) => ({ host: h?.host, name: h?.name })),
      ].filter((h) => h.host);
      let found = known.find((h) => lc(h.host) === lc(a.hub));
      if (!found) {
        const cands = [...new Map(known.filter((h) => matchesAny([h.host, h.name], a.hub)).map((h) => [h.host, h])).values()];
        if (cands.length === 0) throw new ToolError(`no hub matches "${a.hub}". Known hosts: ${[...new Set(known.map((h) => h.host))].slice(0, 30).join(", ")}`);
        if (cands.length > 1) throw new ToolError(`"${a.hub}" matches several hubs; use one exact host: ${cands.map((h) => h.host).slice(0, 30).join(", ")}`);
        found = cands[0];
      }
      const host = found.host;
      const pr_kpi = {};
      for (const [w, block] of Object.entries(isObj(s.pr_kpi) ? s.pr_kpi : {})) {
        const row = arr(block?.hubs).find((h) => h?.host === host);
        if (row) pr_kpi[w] = row;
      }
      return {
        generated_at: s.generated_at ?? null,
        host,
        hive: hubs.find((h) => h?.host === host) ?? null,
        model_floor: arr(s.model_floor?.hubs).filter((r) => r?.host === host).slice(0, MAX_LIMIT),
        quality: arr(s.quality?.hubs).find((h) => h?.host === host) ?? null,
        pr_kpi,
        excluded: arr(s.model_floor?.excluded_hubs).find((h) => h?.host === host) ?? null,
      };
    },
  },
  {
    name: "get_model_ranking",
    title: "Model ranking",
    description:
      "Cross-hub ranking of LLM models from every registered Hive hub's public effective-models data (all contributors): runs, verified-PR yield, maintainer merge rate, success_rate = expected merged PR per run with a 95% interval, rank (by the interval's lower bound; tie_with_above marks overlaps), tier A-D, tokens per run, cost per run and per merged PR at list price (upper bound, no cache discount), and whether the model is on the cost/quality Pareto frontier. Every model with runs is ranked (thin samples sink because the rank uses the interval's lower bound); confidence = high/low says how far to trust a row, and include_insufficient=false keeps only high-confidence rows. merge_rank ranks every model with decided PRs by merge rate, including a hive's own agents. Data: each hub's full history (window=all). Unattributed buckets (unknown, router aliases) are never ranked. Models with too few runs are flagged insufficient and hidden unless include_insufficient is true. Each row is one model + reasoning effort combination (model, effort = low/medium/high/xhigh/max/minimal, default or unknown = not reported, key = model@effort, label); merge_rate_source = model marks a merge rate taken from the model over all efforts because the hub split has no closed-PR count (yield, runs, tokens and cost are the combination's own). Filter with model (substring) and effort; hub and repo re-rank within one hive hub or one repository (filters.repos lists repos with run counts). Speed is a separate knob: speed = {timed_runs, minutes_per_verified_pr (all timed agent-minutes, failed runs included, per verified PR), median_minutes_per_run, median_minutes_to_verified_pr, verified_prs_per_agent_hour} from the hubs' run feed, and speed_pareto marks the speed x accuracy frontier. evaluation = {target_runs: 50, runs, status known|evaluating, contributors, top_contributor_runs}: a combination needs 50 runs (ideally one contributor's) before it counts as known, so high confidence needs 50+ runs. A hub that failed the last refresh keeps its previous data with stale=true. Decision support for an operator's explicit choice: nothing here allows or denies models automatically. Hub data only, independent of the forge (GitHub, GitLab, Forgejo) the hives target.",
    inputSchema: {
      type: "object",
      properties: {
        sort_by: { type: "string", enum: ["rank", "cost", "success_rate", "speed", "per_hour"], default: "rank", description: "rank = best overall first; cost = cheapest per merged PR first; success_rate = highest rate first; speed = fewest agent-minutes per verified PR first; per_hour = most verified PRs per agent-hour first." },
        include_insufficient: { type: "boolean", default: false, description: "Include models with too few runs to rank." },
        model: { type: "string", description: "Keep only combinations whose model contains this text (case-insensitive)." },
        hub: { type: "string", description: "Rank within one hive hub (host, as in list_hubs / filters.hubs): that hub's full history." },
        repo: { type: "string", description: "Rank within one repository (owner/name as the hub reports it), from the collector's accumulated hub run history: runs and verified PRs per run; merge rate stays the combination's." },
        effort: { type: "string", description: "Keep only this effort (low, medium, high, xhigh, max, minimal, default, unknown)." },
        limit: LIMIT_SCHEMA,
      },
      additionalProperties: false,
    },
    outputSchema: BASE_OUTPUT({
      ranking_generated_at: { type: ["string", "null"] },
      method: {},
      windows: { type: "array" },
      hubs: { type: "array", items: { type: "object" } },
      total: { type: "integer" },
      models: { type: "array", items: { type: "object" } },
      unit: { type: ["string", "null"] },
      filter: {},
      repos: { type: "array", items: { type: "object" } },
    }, ["total", "models"]),
    run(s, a) {
      const mr = requireSection(s, "model_ranking", "model_ranking");
      let rows = a.hub || a.repo ? sliceRanking(mr, a.hub || "", a.repo || "") : arr(mr.models);
      if (a.effort) rows = rows.filter((m) => String(m?.effort || "") === String(a.effort).toLowerCase());
      if (a.model) rows = rows.filter((m) => String(m?.model || "").toLowerCase().includes(String(a.model).toLowerCase()));
      const total = rows.length;
      if (!a.include_insufficient) rows = rows.filter((m) => !m?.insufficient);
      const cmp = {
        rank: nullsLast((x, y) => x - y),
        cost: nullsLast((x, y) => x - y),
        success_rate: nullsLast((x, y) => y - x),
        speed: nullsLast((x, y) => x - y),
        per_hour: nullsLast((x, y) => y - x),
      }[a.sort_by];
      const keyOf = {
        rank: (m) => m?.rank,
        cost: (m) => m?.cost_per_merged_usd ?? m?.cost_per_verified_usd,
        success_rate: (m) => m?.success_rate,
        speed: (m) => m?.speed?.minutes_per_verified_pr,
        per_hour: (m) => m?.speed?.verified_prs_per_agent_hour,
      }[a.sort_by];
      rows = [...rows].sort((x, y) => cmp(keyOf(x), keyOf(y)));
      return {
        generated_at: s.generated_at ?? null,
        ranking_generated_at: mr.generated_at ?? null,
        method: mr.method ?? null,
        windows: arr(mr.windows),
        hubs: arr(mr.hubs).map((h) => pick(h, ["host", "name", "ok", "stale", "data_as_of", "runs", "models", "effort_split"])),
        total,
        models: rows.slice(0, a.limit),
        unit: mr.unit ?? null,
        filter: a.hub || a.repo ? { hub: a.hub || null, repo: a.repo || null, repo_since: mr.filters?.repo_since ?? null } : null,
        repos: a.repo || a.hub ? undefined : arr(mr.filters?.repos).slice(0, 30),
      };
    },
  },
  {
    name: "get_benchmarks",
    title: "Hive Commons benchmarks (per PR)",
    description:
      "Per-PR leaderboard from hivecommons.dev/benchmarks (data/index.json, CC-BY-4.0), aggregated like its site: one record = one PR of agent work from a hive's signed evidence bundle. role=author (agent-authored PRs, default) or reviewer (agent reviews; never rank these against authors). Per model or harness: records, merged, merge_rate (merged / PRs opened, 95% Wilson, sufficient when n >= 10), ci_green_first_try, revert_rate_14d, cost_per_merged_usd (sufficient with 30 merged PRs with a cost; cost_coverage, cost_attributed_share), median_hours_to_merge, hives, harnesses. Effort is not split in this index. A different unit from get_model_ranking (runs): a PR that exists vs a run that ends in a merged PR.",
    inputSchema: {
      type: "object",
      properties: {
        role: { type: "string", enum: ["author", "reviewer"], default: "author", description: "author = agent-authored PRs; reviewer = agent reviews of someone's PR." },
        group: { type: "string", enum: ["model", "harness"], default: "model", description: "Leaderboard by model or by agent harness." },
        model: { type: "string", description: "Keep only rows whose key contains this text (case-insensitive)." },
        limit: LIMIT_SCHEMA,
      },
      additionalProperties: false,
    },
    outputSchema: BASE_OUTPUT({
      benchmarks_generated_at: { type: ["string", "null"] },
      records: { type: "integer" },
      hives: { type: "integer" },
      method: {},
      total: { type: "integer" },
      rows: { type: "array", items: { type: "object" } },
    }, ["total", "rows"]),
    run(s, a) {
      const mr = requireSection(s, "model_ranking", "model_ranking");
      const bs = mr.benchmarks;
      if (!isObj(bs) || !bs.ok) throw new ToolError("benchmarks are not present in this snapshot (index not fetched yet or unavailable)");
      const R = (bs.roles || {})[a.role] || {};
      let rows = arr(a.group === "harness" ? R.harnesses : R.models);
      if (a.model) rows = rows.filter((r) => String(r?.key || "").toLowerCase().includes(String(a.model).toLowerCase()));
      return {
        generated_at: s.generated_at ?? null,
        benchmarks_generated_at: bs.generated_at ?? null,
        records: bs.records ?? 0,
        hives: bs.hives ?? 0,
        method: bs.method ?? null,
        total: rows.length,
        rows: rows.slice(0, a.limit),
      };
    },
  },
  {
    name: "compare_models",
    title: "Compare models",
    description:
      "Side-by-side evidence for specific models. For each query string (case-insensitive substring of the model id, e.g. \"nemotron-3-ultra\"), returns matching rows from the cross-hub ranking, hub PR effectiveness per window, testbed results (live KPI and offline benchmark) and gateway usage/error rates.",
    inputSchema: {
      type: "object",
      properties: {
        models: { type: "array", minItems: 1, maxItems: 10, items: { type: "string", minLength: 2, maxLength: 200 }, description: "1-10 model id substrings." },
      },
      required: ["models"],
      additionalProperties: false,
    },
    outputSchema: BASE_OUTPUT({
      model_ranking_available: { type: "boolean" },
      comparisons: { type: "array", items: { type: "object" } },
    }, ["comparisons"]),
    run(s, a) {
      const perWindow = (block) => {
        const out = {};
        return (q) => {
          for (const [w, b] of Object.entries(isObj(block) ? block : {})) out[w] = slimMatches(b?.models, "model", q);
          return { ...out };
        };
      };
      return {
        generated_at: s.generated_at ?? null,
        model_ranking_available: isObj(s.model_ranking),
        comparisons: a.models.map((q) => ({
          query: q,
          ranking: slimMatches(s.model_ranking?.models, "model", q),
          pr_kpi: perWindow(s.pr_kpi)(q),
          testbed_kpi: perWindow(s.testbed?.kpi)(q),
          testbed_offline: slimMatches(s.testbed?.offline?.models, "model", q),
          gateway_usage: slimMatches(s.ninerouter?.model_usage, "id", q).map((m) =>
            pick(m, ["id", "provider", "requests", "tokens", "cost", "requests_1h", "attempts_1h", "failed_attempts_1h", "final_failures_1h", "success_rate_1h", "error_codes_1h", "last_seen"]),
          ),
          declared_by_relays: arr(s.model_floor?.models).filter((m) => lc(m).includes(lc(q))),
        })),
      };
    },
  },
  {
    name: "get_testbed_results",
    title: "Testbed results",
    description:
      "Results from the controlled testbed: live per-model KPIs on the testbed repos (issues, verified PRs, rate with 95% CI, CI-green rate when available) per window, and the offline fail-to-pass benchmark (attempts, resolved, rate, outcomes) per model.",
    inputSchema: {
      type: "object",
      properties: {
        window: { type: "string", enum: ["24h", "7d", "all"], default: "all", description: "Live KPI window; all returns every window present." },
      },
      additionalProperties: false,
    },
    outputSchema: BASE_OUTPUT({
      repos: { type: "array" },
      kpi: { type: "object" },
      offline: { type: ["object", "null"] },
    }, ["kpi"]),
    run(s, a) {
      const tb = requireSection(s, "testbed", "testbed");
      const kpi = isObj(tb.kpi) ? tb.kpi : {};
      const sel = a.window === "all" ? kpi : a.window in kpi ? { [a.window]: kpi[a.window] } : {};
      if (a.window !== "all" && !(a.window in kpi)) {
        throw new ToolError(`testbed window "${a.window}" not present; available: ${Object.keys(kpi).join(", ") || "none"}`);
      }
      return {
        generated_at: s.generated_at ?? null,
        repos: arr(tb.repos),
        kpi: sel,
        offline: tb.offline ?? null,
      };
    },
  },
  {
    name: "get_effectiveness",
    title: "Effectiveness",
    description:
      "How well the fleet turns runs into verified results in one time window: hub-verified PR effectiveness by model and by hub (pr_kpi), run quality (concluded vs inconclusive vs failed, artifact rate, median duration), the main failure reasons and data-derived hints (culprits), and task/PR/LLM totals.",
    inputSchema: {
      type: "object",
      properties: {
        window: { type: "string", enum: ["today", "24h", "7d", "30d", "60d", "all"], default: "7d", description: "Time window. pr_kpi only exists for some windows; missing parts are null." },
      },
      additionalProperties: false,
    },
    outputSchema: BASE_OUTPUT({
      window: { type: "string" },
      pr_kpi: { type: ["object", "null"] },
      quality: { type: ["object", "null"] },
      culprits: { type: ["object", "null"] },
      work_done: { type: ["object", "null"] },
      available_windows: { type: "object" },
    }, ["window"]),
    run(s, a) {
      const w = a.window;
      const pk = s.pr_kpi?.[w];
      const cul = s.quality?.culprits?.[w];
      return {
        generated_at: s.generated_at ?? null,
        window: w,
        pr_kpi: isObj(pk)
          ? { ...pick(pk, ["totals", "models", "hubs", "churn_count", "truncated", "truncated_hubs"]), churn_issues: arr(pk.churn_issues).slice(0, 20) }
          : null,
        quality: s.quality?.windows?.[w] ?? null,
        culprits: isObj(cul) ? pick(cul, ["bad_runs", "top_reasons", "hints", "tokens_per_verified_pr", "verified_pr_count", "top_repos", "by_effort", "by_duration"]) : null,
        work_done: s.work_done?.[w] ?? null,
        available_windows: {
          pr_kpi: Object.keys(isObj(s.pr_kpi) ? s.pr_kpi : {}),
          quality: Object.keys(isObj(s.quality?.windows) ? s.quality.windows : {}),
        },
      };
    },
  },
  {
    name: "list_tasks",
    title: "List tasks",
    description:
      "Recent finished relay tasks (newest first): relay, hub, repo/issue ref and URL, outcome, duration, model attribution, LLM calls and the GitHub result (comment, PR opened/updated). Filter by window (relative to the snapshot time), outcome, model substring or hub substring.",
    inputSchema: {
      type: "object",
      properties: {
        window: { type: "string", enum: ["today", "24h", "7d", "30d", "all"], default: "all" },
        outcome: { type: "string", enum: ["success", "failure", "cancelled"] },
        model: { type: "string", maxLength: 200, description: "Substring of primary_model or any model in the task's model list." },
        hub: { type: "string", maxLength: 300, description: "Substring of the hub host." },
        limit: LIMIT_SCHEMA,
      },
      additionalProperties: false,
    },
    outputSchema: BASE_OUTPUT({
      total_in_snapshot: { type: "integer" },
      matched: { type: "integer" },
      tasks: { type: "array", items: { type: "object" } },
    }, ["matched", "tasks"]),
    run(s, a) {
      const all = arr(s.tasks?.all);
      const cutoff = windowCutoff(s, a.window);
      let rows = all;
      if (cutoff !== null) rows = rows.filter((t) => (Date.parse(t?.ended_at) || 0) >= cutoff);
      if (a.outcome) rows = rows.filter((t) => t?.outcome === a.outcome);
      if (a.model) rows = rows.filter((t) => matchesAny([t?.primary_model, ...arr(t?.models).map((m) => m?.id)], a.model));
      if (a.hub) rows = rows.filter((t) => lc(t?.hub).includes(lc(a.hub)));
      rows = [...rows].sort((x, y) => (Date.parse(y?.ended_at) || 0) - (Date.parse(x?.ended_at) || 0));
      return {
        generated_at: s.generated_at ?? null,
        total_in_snapshot: s.tasks?.total_count ?? all.length,
        matched: rows.length,
        tasks: rows.slice(0, a.limit),
      };
    },
  },
  {
    name: "list_prs",
    title: "List pull requests",
    description:
      "Pull requests the fleet opened on GitHub (newest first) with state (open/draft/merged/closed), repo, title, URL, labels, referenced issues, relay and model attribution. Filter by state, repo substring or model substring.",
    inputSchema: {
      type: "object",
      properties: {
        state: { type: "string", enum: ["open", "draft", "merged", "closed", "all"], default: "all" },
        repo: { type: "string", maxLength: 200, description: "Substring of owner/repo." },
        model: { type: "string", maxLength: 200, description: "Substring of primary_model or any attributed model." },
        limit: LIMIT_SCHEMA,
      },
      additionalProperties: false,
    },
    outputSchema: BASE_OUTPUT({
      total: { type: "integer" },
      matched: { type: "integer" },
      counts_by_state: { type: "object" },
      prs: { type: "array", items: { type: "object" } },
    }, ["matched", "prs"]),
    run(s, a) {
      const all = arr(s.prs?.items);
      const counts = {};
      for (const p of all) counts[p?.state ?? "unknown"] = (counts[p?.state ?? "unknown"] || 0) + 1;
      let rows = all;
      if (a.state !== "all") rows = rows.filter((p) => p?.state === a.state);
      if (a.repo) rows = rows.filter((p) => lc(p?.repo).includes(lc(a.repo)));
      if (a.model) rows = rows.filter((p) => matchesAny([p?.primary_model, ...arr(p?.models).map((m) => (isObj(m) ? m.id : m))], a.model));
      rows = [...rows].sort((x, y) => (Date.parse(y?.created_at) || 0) - (Date.parse(x?.created_at) || 0));
      return {
        generated_at: s.generated_at ?? null,
        total: all.length,
        matched: rows.length,
        counts_by_state: counts,
        prs: rows.slice(0, a.limit),
      };
    },
  },
  {
    name: "get_gateway_status",
    title: "Gateway status",
    description:
      "Health of the 9Router LLM gateway: up/down, latency, combo name and routing strategy, request/failover/failure telemetry for the log window, top upstream errors by model, per-model usage (requests, tokens, cost, 1h success rate, error codes), LLM token/cost totals per window and token-saver stats. Set include_timeseries for hourly/daily request history.",
    inputSchema: {
      type: "object",
      properties: {
        include_timeseries: { type: "boolean", default: false, description: "Add hourly (48) and daily (60) request/token/cost series." },
      },
      additionalProperties: false,
    },
    outputSchema: BASE_OUTPUT({
      healthy: { type: ["boolean", "null"] },
      status: { type: ["string", "null"] },
      latency_ms: { type: ["number", "null"] },
      telemetry: { type: ["object", "null"] },
      model_usage: { type: "array", items: { type: "object" } },
      llm_windows: { type: ["object", "null"] },
    }, ["model_usage"]),
    run(s, a) {
      const nr = requireSection(s, "ninerouter", "ninerouter (gateway) section");
      const t = isObj(nr.telemetry) ? nr.telemetry : null;
      const out = {
        generated_at: s.generated_at ?? null,
        ...pick(nr, ["healthy", "status", "latency_ms", "combo_name", "combo_strategy", "active_providers", "headroom_enabled", "log_window", "combo_models"]),
        telemetry: t
          ? {
              ...pick(t, ["succeeded", "failed_over", "failed_attempts", "final_failures", "success_rate", "avg_latency_ms", "headroom_calls", "headroom_errors", "headroom_tokens_saved", "rtk_hits"]),
              top_errors: arr(t.top_errors).slice(0, 20),
              models: arr(t.models).slice(0, 50).map((m) =>
                pick(m, ["id", "provider", "in_combo", "succeeded", "failed", "success_rate", "failed_attempts", "final_failures", "error_codes", "task_rate", "prs_total", "active_relays"]),
              ),
            }
          : null,
        model_usage: arr(nr.model_usage).slice(0, 50),
        llm_windows: nr.llm_windows ?? null,
        token_saver: nr.token_saver ?? null,
      };
      if (a.include_timeseries) out.timeseries = nr.timeseries ?? null;
      return out;
    },
  },
];

// Same slice recompute as the dashboard's ranking filters (static/app.js
// rankingRows): runs and verified PRs from the hub's or repo's slice, the
// slice's own merge rate only for a hub that counts closed PRs.
function wilsonCi(k, n) {
  if (!n) return null;
  const z = 1.96, p = k / n, d = 1 + (z * z) / n;
  const c = p + (z * z) / (2 * n), h = z * Math.sqrt((p * (1 - p) + (z * z) / (4 * n)) / n);
  return [Math.max(0, (c - h) / d), Math.min(1, (c + h) / d)];
}
function sliceRanking(mr, hub, repo) {
  const hubs = arr(mr?.filters?.hubs).map((h) => h?.host);
  const hubIx = hub ? hubs.indexOf(hub) : -1;
  const pc = (v) => (v == null ? null : Math.round(v * 1000) / 10);
  const out = [];
  for (const m of arr(mr.models)) {
    if (!isObj(m) || m.unattributed) continue;
    let runs = 0, ver = 0, merged = null, closed = null, own = false;
    if (repo) {
      for (const rc of arr(m.repo_counts)) {
        if (!Array.isArray(rc) || rc[0] !== repo || (hub && rc[1] !== hubIx)) continue;
        runs += rc[2] || 0; ver += rc[3] || 0;
      }
    } else {
      const h = arr(m.hub_ranks).find((x) => x?.host === hub);
      if (!h) continue;
      runs = h.runs || 0; ver = h.verified || 0;
      if (h.closed_reported && (h.merged_prs || 0) + (h.closed || 0) > 0) { merged = h.merged_prs; closed = h.closed; own = true; }
    }
    if (!runs) continue;
    const yCi = wilsonCi(ver, runs);
    const mrate = own ? merged / (merged + closed) : m.merge_rate != null ? m.merge_rate / 100 : null;
    const mCi = own ? wilsonCi(merged, merged + closed) : Array.isArray(m.merge_ci95) ? [m.merge_ci95[0] / 100, m.merge_ci95[1] / 100] : mrate != null ? [mrate, mrate] : null;
    const y = ver / runs;
    const succ = y === 0 ? 0 : mrate != null ? y * mrate : null;
    const ci = yCi && mCi ? [yCi[0] * mCi[0], yCi[1] * mCi[1]] : null;
    out.push({ model: m.model, effort: m.effort, key: m.key, label: m.label, runs, verified_prs: ver,
      yield_rate: pc(y), merge_rate: pc(mrate), merge_rate_source: own ? "slice" : "combination",
      success_rate: pc(succ), ci95: ci ? ci.map(pc) : null, score: ci ? ci[0] : null,
      confidence: runs >= 50 && succ != null ? "high" : "low", insufficient: !(runs >= 50 && succ != null),
      cost_per_merged_usd: m.cost_per_merged_usd ?? null, cost_note: "combination-wide, not recomputed", speed: m.speed ?? null, speed_note: "combination-wide, not recomputed" });
  }
  out.sort((a, b) => (b.score ?? -1) - (a.score ?? -1) || b.runs - a.runs);
  out.forEach((m, i) => { m.rank = m.score != null ? i + 1 : null; });
  return out;
}

const TOOLS_BY_NAME = new Map(TOOL_DEFS.map((t) => [t.name, t]));

export function listTools() {
  return TOOL_DEFS.map(({ name, title, description, inputSchema, outputSchema }) => ({
    name,
    title,
    description,
    inputSchema,
    outputSchema,
    annotations: { title, ...ANNOTATIONS },
  }));
}

export function toolErrorResult(message) {
  return { content: [{ type: "text", text: message }], isError: true };
}

// Runs a tool against an already-loaded snapshot. Unknown tool -> RpcError
// (protocol error); bad arguments, missing data -> isError result.
export function runTool(name, rawArgs, snapshot) {
  const tool = TOOLS_BY_NAME.get(name);
  if (!tool) throw new RpcError(ERR.INVALID_PARAMS, `Unknown tool: ${name}`);
  let args;
  try {
    args = validateArgs(tool.inputSchema, rawArgs);
    if (!isObj(snapshot)) throw new ToolError("No snapshot has been ingested yet; the collector has not pushed data.");
    const data = tool.run(snapshot, args);
    return { content: [{ type: "text", text: JSON.stringify(data) }], structuredContent: data };
  } catch (e) {
    if (e instanceof ToolError) return toolErrorResult(e.message);
    return toolErrorResult(`Tool failed: ${e?.message || String(e)}`);
  }
}

// ---------------------------------------------------------------------------
// Resources: one read-only resource per snapshot section.

export const RESOURCE_SECTIONS = {
  summary: "Headline counts: relays by state, hubs healthy/total, PRs open/total.",
  sources: "Health of each collector data source.",
  work_done: "Tasks, PRs and LLM totals per window.",
  concurrency: "Concurrent working relays: series and per-window peak/p95/mean.",
  quality: "Run quality per window, by hub, by relay, with failure culprits.",
  model_floor: "Per-hub ranking status of each declared relay model.",
  model_ranking: "Cross-hub model ranking with success rate, cost and tiers.",
  pr_kpi: "Hub-verified PR effectiveness by model and by hub per window.",
  testbed: "Testbed live KPIs and offline benchmark results.",
  autoscale: "Autoscaler state, decision and configuration.",
  hub_auth: "Hub authorization check results.",
  ninerouter: "9Router gateway health, telemetry, usage and cost.",
  relays: "All relay agents and their current state.",
  hives: "Subscribed hubs, health and model policy.",
  tasks: "Recent finished tasks.",
  github_comments: "Recent GitHub comments by the fleet.",
  prs: "Pull requests opened by the fleet.",
};

const RESOURCE_PREFIX = "hive-watch://snapshot/";

export function listResources() {
  return Object.entries(RESOURCE_SECTIONS).map(([key, description]) => ({
    uri: RESOURCE_PREFIX + key,
    name: key,
    title: `Snapshot: ${key}`,
    description,
    mimeType: "application/json",
  }));
}

export function readResource(uri, snapshot) {
  if (typeof uri !== "string" || !uri.startsWith(RESOURCE_PREFIX)) {
    throw new RpcError(ERR.INVALID_PARAMS, `Resource not found: ${uri}`, { uri });
  }
  const key = uri.slice(RESOURCE_PREFIX.length);
  if (!Object.prototype.hasOwnProperty.call(RESOURCE_SECTIONS, key)) {
    throw new RpcError(ERR.INVALID_PARAMS, `Resource not found: ${uri}`, { uri });
  }
  if (!isObj(snapshot)) throw new RpcError(ERR.INVALID_PARAMS, "No snapshot has been ingested yet", { uri });
  if (snapshot[key] === undefined || snapshot[key] === null) {
    throw new RpcError(ERR.INVALID_PARAMS, `Section "${key}" is not present in the current snapshot`, { uri });
  }
  return {
    contents: [{ uri, mimeType: "application/json", text: JSON.stringify({ generated_at: snapshot.generated_at ?? null, [key]: snapshot[key] }) }],
  };
}

// ---------------------------------------------------------------------------
// JSON-RPC dispatch

function capabilities() {
  return {
    tools: { listChanged: false },
    resources: { subscribe: false, listChanged: false },
  };
}

function negotiateLegacy(requested) {
  return LEGACY_VERSIONS.includes(requested) ? requested : LATEST_LEGACY_VERSION;
}

// Returns {status, body} where body is a JSON-RPC response object or null (202).
// ctx: { headers: Headers, loadSnapshot: async () => object|null, cacheScope }
export async function handleMessage(msg, ctx) {
  const headers = ctx.headers || new Headers();
  if (!isObj(msg) || msg.jsonrpc !== "2.0") {
    return errorReply(null, new RpcError(ERR.INVALID_REQUEST, "Invalid Request: expected a JSON-RPC 2.0 object"), false);
  }
  const hasId = "id" in msg;
  // A client-sent response (result/error without method) or a notification: accept, no body.
  if (typeof msg.method !== "string") {
    if (hasId && ("result" in msg || "error" in msg)) return { status: 202, body: null };
    return errorReply(hasId ? msg.id : null, new RpcError(ERR.INVALID_REQUEST, "Invalid Request: missing method"), false);
  }
  if (!hasId) {
    // Notifications (notifications/initialized, notifications/cancelled, ...)
    return { status: 202, body: null };
  }
  const id = msg.id;
  if (!(typeof id === "string" || (typeof id === "number" && Number.isFinite(id)))) {
    return errorReply(null, new RpcError(ERR.INVALID_REQUEST, "Invalid Request: id must be a string or number"), false);
  }
  if (msg.params !== undefined && !isObj(msg.params)) {
    return errorReply(id, new RpcError(ERR.INVALID_PARAMS, "params must be an object"), false);
  }
  const params = msg.params || {};
  const meta = isObj(params._meta) ? params._meta : {};
  const modern = META_VERSION in meta;

  try {
    if (modern) validateModern(msg.method, params, meta, headers);
    else validateLegacyHeader(msg.method, headers);
    const result = await dispatch(msg.method, params, ctx, modern);
    if (modern) {
      result.resultType = "complete";
      result._meta = { ...(result._meta || {}), [META_SERVER_INFO]: SERVER_INFO };
    }
    return { status: 200, body: { jsonrpc: "2.0", id, result } };
  } catch (e) {
    if (e instanceof RpcError) return errorReply(id, e, modern);
    return errorReply(id, new RpcError(ERR.INTERNAL, "Internal error"), modern);
  }
}

function validateModern(method, params, meta, headers) {
  const v = meta[META_VERSION];
  if (!MODERN_VERSIONS.includes(v)) {
    throw new RpcError(ERR.UNSUPPORTED_VERSION, `Unsupported protocol version: ${v}`, { supported: SUPPORTED_VERSIONS, requested: v });
  }
  const hv = headers.get("MCP-Protocol-Version");
  if (hv === null) throw new RpcError(ERR.HEADER_MISMATCH, "Missing MCP-Protocol-Version header");
  if (hv.trim() !== v) throw new RpcError(ERR.HEADER_MISMATCH, "MCP-Protocol-Version header does not match _meta protocolVersion");
  const hm = headers.get("Mcp-Method");
  if (hm === null) throw new RpcError(ERR.HEADER_MISMATCH, "Missing Mcp-Method header");
  if (hm.trim() !== method) throw new RpcError(ERR.HEADER_MISMATCH, "Mcp-Method header does not match the request method");
  const nameField = { "tools/call": "name", "resources/read": "uri", "prompts/get": "name" }[method];
  if (nameField) {
    const hn = headers.get("Mcp-Name");
    if (hn === null) throw new RpcError(ERR.HEADER_MISMATCH, "Missing Mcp-Name header");
    if (hn.trim() !== String(params[nameField] ?? "")) throw new RpcError(ERR.HEADER_MISMATCH, `Mcp-Name header does not match params.${nameField}`);
  }
  if (!isObj(meta[META_CLIENT_CAPS])) {
    throw new RpcError(ERR.INVALID_PARAMS, `Missing required _meta field ${META_CLIENT_CAPS}`, undefined, 400);
  }
}

function validateLegacyHeader(method, headers) {
  if (method === "initialize") return;
  const hv = headers.get("MCP-Protocol-Version");
  if (hv === null) return; // MAY be treated as 2025-03-26
  const v = hv.trim();
  if (MODERN_VERSIONS.includes(v)) {
    throw new RpcError(ERR.INVALID_PARAMS, `Missing required _meta field ${META_VERSION} for protocol version ${v}`, undefined, 400);
  }
  if (!LEGACY_VERSIONS.includes(v)) {
    throw new RpcError(ERR.UNSUPPORTED_VERSION, `Unsupported MCP-Protocol-Version: ${v}`, { supported: SUPPORTED_VERSIONS, requested: v });
  }
}

async function dispatch(method, params, ctx, modern) {
  const cache = () => ({ ttlMs: 3600000, cacheScope: ctx.cacheScope || "public" });
  const snapCache = () => ({ ttlMs: 15000, cacheScope: ctx.cacheScope || "public" });
  switch (method) {
    case "initialize": {
      return {
        protocolVersion: negotiateLegacy(params.protocolVersion),
        capabilities: capabilities(),
        serverInfo: SERVER_INFO,
        instructions: INSTRUCTIONS,
      };
    }
    case "server/discover":
      return { supportedVersions: SUPPORTED_VERSIONS, capabilities: capabilities(), instructions: INSTRUCTIONS, ...cache() };
    case "ping":
      return {};
    case "tools/list":
      return { tools: listTools(), ...(modern ? cache() : {}) };
    case "tools/call": {
      if (typeof params.name !== "string") throw new RpcError(ERR.INVALID_PARAMS, "tools/call requires params.name");
      if (!TOOLS_BY_NAME.has(params.name)) throw new RpcError(ERR.INVALID_PARAMS, `Unknown tool: ${params.name}`);
      if (params.arguments !== undefined && !isObj(params.arguments)) throw new RpcError(ERR.INVALID_PARAMS, "params.arguments must be an object");
      const snapshot = await ctx.loadSnapshot();
      return runTool(params.name, params.arguments, snapshot);
    }
    case "resources/list":
      return { resources: listResources(), ...(modern ? cache() : {}) };
    case "resources/templates/list":
      return { resourceTemplates: [], ...(modern ? cache() : {}) };
    case "resources/read": {
      if (typeof params.uri !== "string") throw new RpcError(ERR.INVALID_PARAMS, "resources/read requires params.uri");
      const snapshot = await ctx.loadSnapshot();
      return { ...readResource(params.uri, snapshot), ...(modern ? snapCache() : {}) };
    }
    case "prompts/list":
      return { prompts: [], ...(modern ? cache() : {}) };
    default:
      throw new RpcError(ERR.METHOD_NOT_FOUND, `Method not found: ${method}`);
  }
}

function errorStatus(code, modern) {
  if (code === ERR.PARSE || code === ERR.INVALID_REQUEST) return 400;
  if (code === ERR.INTERNAL) return 500;
  if (code === ERR.HEADER_MISMATCH || code === ERR.UNSUPPORTED_VERSION || code === ERR.MISSING_CLIENT_CAPABILITY) return 400;
  if (!modern) return 200; // legacy clients read JSON-RPC errors from a 200 body
  if (code === ERR.METHOD_NOT_FOUND) return 404;
  return 400;
}

function errorReply(id, err, modern) {
  const error = { code: err.code, message: err.message };
  if (err.data !== undefined) error.data = err.data;
  return { status: err.httpStatus || errorStatus(err.code, modern), body: { jsonrpc: "2.0", id, error } };
}

// ---------------------------------------------------------------------------
// HTTP layer

function originAllowed(request, allowedOrigins) {
  const origin = request.headers.get("Origin");
  if (origin === null || origin === "") return true; // non-browser clients send none
  let self;
  try {
    self = new URL(request.url).origin;
  } catch {
    self = null;
  }
  if (origin === self) return true;
  return (allowedOrigins || []).includes(origin);
}

function acceptsJson(request) {
  const accept = request.headers.get("Accept");
  if (accept === null || accept.trim() === "") return true;
  return /(^|,)\s*(application\/json|application\/\*|\*\/\*)\s*(;|,|$)/i.test(accept);
}

// opts: { loadSnapshot, allowedOrigins: string[], headers: object, cacheScope }
export async function handleMcpHttp(request, opts = {}) {
  const baseHeaders = { "Cache-Control": "no-store", ...(opts.headers || {}) };
  const json = (payload, status = 200, extra = {}) =>
    new Response(JSON.stringify(payload), {
      status,
      headers: { "Content-Type": "application/json; charset=utf-8", ...baseHeaders, ...extra },
    });
  const rpcErr = (status, code, message, extra) => json({ jsonrpc: "2.0", id: null, error: { code, message } }, status, extra);

  if (!originAllowed(request, opts.allowedOrigins)) {
    return rpcErr(403, ERR.INVALID_REQUEST, "Forbidden: Origin not allowed");
  }
  if (request.method !== "POST") {
    return rpcErr(405, ERR.INVALID_REQUEST, "Method not allowed: this MCP endpoint is stateless and accepts POST only (no SSE stream)", { Allow: "POST" });
  }
  const ctype = (request.headers.get("Content-Type") || "").toLowerCase();
  if (!ctype.startsWith("application/json")) {
    return rpcErr(415, ERR.INVALID_REQUEST, "Content-Type must be application/json");
  }
  if (!acceptsJson(request)) {
    return rpcErr(406, ERR.INVALID_REQUEST, "Accept must include application/json");
  }
  const declared = Number(request.headers.get("Content-Length") || "0");
  if (declared > MAX_BODY_BYTES) return rpcErr(413, ERR.INVALID_REQUEST, "Request body too large");
  const buf = await request.arrayBuffer();
  if (buf.byteLength > MAX_BODY_BYTES) return rpcErr(413, ERR.INVALID_REQUEST, "Request body too large");

  let parsed;
  try {
    parsed = JSON.parse(new TextDecoder().decode(buf));
  } catch {
    return rpcErr(400, ERR.PARSE, "Parse error");
  }

  // Snapshot is loaded at most once per HTTP request, and only if a method needs it.
  let snapPromise = null;
  const loadSnapshot = () => {
    if (!snapPromise) snapPromise = Promise.resolve(opts.loadSnapshot ? opts.loadSnapshot() : null).catch(() => null);
    return snapPromise;
  };
  const ctx = { headers: request.headers, loadSnapshot, cacheScope: opts.cacheScope };

  if (Array.isArray(parsed)) {
    // Batching existed only in 2025-03-26; later revisions require one message per POST.
    const hv = (request.headers.get("MCP-Protocol-Version") || "2025-03-26").trim();
    if (hv !== "2025-03-26") {
      return rpcErr(400, ERR.INVALID_REQUEST, `JSON-RPC batches are not allowed for protocol version ${hv}; send one message per POST`);
    }
    if (parsed.length === 0) return rpcErr(400, ERR.INVALID_REQUEST, "Invalid Request: empty batch");
    if (parsed.length > 50) return rpcErr(400, ERR.INVALID_REQUEST, "Batch too large (max 50 messages)");
    const replies = [];
    for (const m of parsed) {
      const r = await handleMessage(m, ctx);
      if (r.body) replies.push(r.body);
    }
    if (replies.length === 0) return new Response(null, { status: 202, headers: baseHeaders });
    return json(replies, 200);
  }

  const r = await handleMessage(parsed, ctx);
  if (!r.body) return new Response(null, { status: r.status, headers: baseHeaders });
  return json(r.body, r.status);
}
