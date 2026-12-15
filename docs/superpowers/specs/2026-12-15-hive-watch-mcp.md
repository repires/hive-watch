# Hive Watch MCP server: requirements, spec and design

Date: 2026-12-15. Code: `worker/src/mcp.js` (routed from `worker/src/index.js`), tests: `worker/test/mcp.test.mjs`.

## Context

Hive Watch already publishes a read-only JSON snapshot of the contributor relay fleet at `GET /api/snapshot` (public on `hive.pires.pro`, `REQUIRE_CF_ACCESS=false`). The MCP endpoint gives LLM clients the same data as typed tools and resources, so an agent can answer "how is the fleet doing" or "which model is cheapest per verified PR" without scraping the dashboard.

Spec sources read on 2026-12-15 (modelcontextprotocol.io): latest revision **2026-07-28** (stateless: no `initialize`, per-request `_meta`, `server/discover`, `Mcp-Method`/`Mcp-Name` headers, no GET stream, no session ids, single message per POST, `resultType`/`ttlMs`/`cacheScope` on results, resource-not-found = -32602). Previous revisions 2025-11-25, 2025-06-18 (batching removed, `MCP-Protocol-Version` header added), 2025-03-26 (Streamable HTTP, batching allowed), 2024-11-05.

## Requirements

- R1. The Worker SHALL serve MCP at `POST /mcp` over Streamable HTTP with `application/json` responses only (no SSE).
- R2. The server SHALL be stateless: it SHALL NOT mint, echo or require `Mcp-Session-Id`, and SHALL NOT depend on earlier requests.
- R3. The server SHALL support both protocol eras on one endpoint. A request whose `params._meta` holds `io.modelcontextprotocol/protocolVersion` SHALL be served as 2026-07-28; anything else SHALL be served with legacy (2024-11-05 to 2025-11-25) semantics.
- R4. Legacy `initialize` SHALL echo the client's `protocolVersion` when it is one of 2025-11-25, 2025-06-18, 2025-03-26, 2024-11-05, and SHALL otherwise answer 2025-11-25 (the newest version that has an `initialize` handshake).
- R5. Legacy requests other than `initialize` with no `MCP-Protocol-Version` header SHALL be treated as 2025-03-26; an unknown header value SHALL get HTTP 400, code -32022, `data.supported` and `data.requested`.
- R6. Modern requests SHALL be rejected with HTTP 400 when `MCP-Protocol-Version`, `Mcp-Method` or (for `tools/call`, `resources/read`, `prompts/get`) `Mcp-Name` is missing or does not match the body (code -32020); when the version is unsupported (-32022); or when `_meta` lacks `clientCapabilities` (-32602).
- R7. Modern results SHALL carry `resultType: "complete"` and `_meta["io.modelcontextprotocol/serverInfo"]`; list/read results SHALL carry `ttlMs` and `cacheScope` (`public` when the site is public, `private` when Cloudflare Access is required).
- R8. Notifications and client-sent JSON-RPC responses SHALL get HTTP 202 with no body.
- R9. JSON-RPC batches SHALL be accepted only for 2025-03-26 (header absent or equal to it), at most 50 messages; otherwise HTTP 400, -32600. A batch with only notifications SHALL get 202.
- R10. Errors: malformed JSON -32700 (400); not a JSON-RPC 2.0 request -32600 (400); unknown method -32601 (404 modern, 200 legacy); bad params or unknown tool -32602; unknown resource -32602. Tool execution and argument errors SHALL be results with `isError: true` so the model can correct itself.
- R11. `GET`, `DELETE` and any other non-POST method SHALL get 405 with `Allow: POST`.
- R12. A present `Origin` header that is neither the Worker's own origin nor in `MCP_ALLOWED_ORIGINS` (comma list, Worker var) SHALL get 403. A missing `Origin` is allowed (non-browser clients).
- R13. Bodies over 256 KiB SHALL get 413; non-JSON `Content-Type` 415; an `Accept` header that excludes JSON 406.
- R14. The endpoint SHALL apply the same viewer auth as `/api/snapshot` (`checkViewerAuth`) and the same `SECURITY_HEADERS`, with `Cache-Control: no-store`.
- R15. Tools and resources SHALL be read-only and SHALL expose only data already present in the snapshot. Every tool SHALL declare `readOnlyHint: true`, `destructiveHint: false`, `idempotentHint: true`, `openWorldHint: false`.
- R16. List outputs SHALL default to 20 rows and SHALL NOT exceed 200.
- R17. When a snapshot section a tool needs is absent (for example `model_ranking` before the collector ships it), the tool SHALL return `isError: true` with a message naming the missing section.

## Methods

`initialize` (legacy), `server/discover` (modern), `ping`, `tools/list`, `tools/call`, `resources/list`, `resources/templates/list` (empty), `resources/read`, `prompts/list` (empty; no `prompts` capability is advertised). Capabilities: `tools: {listChanged: false}`, `resources: {subscribe: false, listChanged: false}`. No pagination: lists are small and returned whole.

## Tools

Every tool returns `structuredContent` (matching its `outputSchema`, always with `generated_at`) plus one text block with the same JSON. `limit` is an integer 1-200, default 20. Substring filters are case-insensitive.

| Tool | Arguments | Output (main fields) | Source |
|---|---|---|---|
| `get_fleet_status` | none | `summary`, `relay_states` (count by state), `concurrency_current`, `autoscale` (live, working, cap, testbed_live, parked, decision, config), `work_done` (24h, 7d), `sources` | summary, relays, concurrency.current, autoscale, work_done, sources |
| `list_relays` | `state` (working/waiting/idle/error), `model`, `limit` | `total`, `matched`, `relays[]` (name, state, model, task, hubs ready/total, blocked hubs, idle reason) | relays |
| `list_hubs` | `unhealthy_only`, `limit` | `total`, `hubs[]` (rank, host, health, connected, policy, queues), `excluded_hubs[]` | hives, model_floor.excluded_hubs |
| `get_hub` | `hub` (required; exact host or unique substring of host/name) | `host`, `hive`, `model_floor[]`, `quality`, `pr_kpi` per window, `excluded` | hives, model_floor.hubs, quality.hubs, pr_kpi.*.hubs |
| `get_model_ranking` | `sort_by` (rank/cost/success_rate, default rank), `include_insufficient` (default false), `limit` | `ranking_generated_at`, `method`, `windows`, `hubs[]`, `total`, `models[]` | model_ranking |
| `compare_models` | `models` (1-10 substrings, required) | `model_ranking_available`, `comparisons[]` per query: `ranking`, `pr_kpi` per window, `testbed_kpi` per window, `testbed_offline`, `gateway_usage`, `declared_by_relays` (max 10 rows each) | model_ranking, pr_kpi, testbed, ninerouter.model_usage, model_floor.models |
| `get_testbed_results` | `window` (24h/7d/all, default all) | `repos`, `kpi` (per window, includes `ci_green_*` when present), `offline` | testbed |
| `get_effectiveness` | `window` (today/24h/7d/30d/60d/all, default 7d) | `pr_kpi` (churn issues capped at 20), `quality`, `culprits` (top reasons, hints, cohorts), `work_done`, `available_windows` | pr_kpi, quality.windows, quality.culprits, work_done |
| `list_tasks` | `window` (today/24h/7d/30d/all, relative to `generated_at`), `outcome` (success/failure/cancelled), `model`, `hub`, `limit` | `total_in_snapshot`, `matched`, `tasks[]` newest first | tasks.all |
| `list_prs` | `state` (open/draft/merged/closed/all), `repo`, `model`, `limit` | `total`, `matched`, `counts_by_state`, `prs[]` newest first | prs.items |
| `get_gateway_status` | `include_timeseries` (default false) | healthy, status, latency, combo, `telemetry` (totals, top_errors, slim per-model rows), `model_usage`, `llm_windows`, `token_saver`, optional `timeseries` | ninerouter |

## Resources

`hive-watch://snapshot/<section>` for each snapshot section (summary, sources, work_done, concurrency, quality, model_floor, model_ranking, pr_kpi, testbed, autoscale, hub_auth, ninerouter, relays, hives, tasks, github_comments, prs). `resources/read` returns `{generated_at, <section>}` as `application/json` text. Unknown URI or a section absent from the snapshot gives -32602 (never empty `contents`). Modern reads carry `ttlMs: 15000` (the collector pushes every ~30 s).

## Security model

- Read-only by construction: the module has no write path and no bindings except a `loadSnapshot()` callback that reads the Durable Object. Data is the same public snapshot; tool outputs only select or trim fields.
- Auth: routed after `checkViewerAuth`, so if `REQUIRE_CF_ACCESS` is turned back on, `/mcp` requires Access (or the viewer bearer token) like the dashboard.
- DNS rebinding: Origin check per R12. No CORS headers are sent, so browsers cannot read responses cross-origin anyway.
- Abuse bounds: 256 KiB body cap, batch cap 50, row caps, the snapshot is parsed once per HTTP request and only for methods that need it.
- No secrets: `INGEST_TOKEN`/`VIEWER_TOKEN` are never read by the MCP module.

## Test plan

`node --test worker/test/*.test.mjs` (Node 20+; Node 24 does not accept a bare directory argument). `mcp.js` has no imports, so tests load it directly with a synthetic snapshot fixture. Coverage: legacy negotiation for each version and unknown version, no session id, 202 for notifications and client responses, ping, header validation in both eras, `server/discover`, `resultType`/`ttlMs`/`cacheScope`, each error code and HTTP status, 405 for GET/DELETE/PUT, Origin 403 and allow-list, 415/406/413, batching rules, single snapshot load per request, `tools/list` annotations and name format, every tool (filters, sorting, limits, bad arguments), absent `model_ranking`, absent snapshot, loader failure, resources list/read/unknown/absent. Build check: `npx wrangler deploy --dry-run -c wrangler.toml --outdir <tmp>` inside `worker/`. Post-deploy check: `claude mcp add --transport http hive-watch https://hive.pires.pro/mcp`, then list tools and call `get_fleet_status`.

## Decisions and open points

- Dual era instead of 2026-07-28 only: current Claude Code and most SDK clients still send `initialize`, and dropping them would make the server unusable today.
- `ping` is kept for legacy clients even though 2026-07-28 removed it; it is harmless for modern clients.
- `supportedVersions` in `server/discover` lists all supported versions, legacy included. The spec example lists only modern ones; this is a reading, not a quoted rule.
- Legacy JSON-RPC errors for valid requests use HTTP 200 (what legacy SDK clients expect); modern errors use the 400/404 statuses the 2026-07-28 transport page specifies.
- Tool input errors are `isError` results rather than -32602, following the tools page guidance that the model should see and fix them.
