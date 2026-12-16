# Hive Watch

Real-time, read-only monitoring dashboard for **Hive Contributor** agent fleets (`ghcr.io/hivecommons/hive-contributor`) and **9Router** LLM gateways.

## Features

- **Attention-first Overview**: KPIs, a Needs Attention strip (error relays, disconnected hives, gateway/Headroom down, labelled PRs, failure spikes, stale snapshot), an hourly throughput sparkline (OK/failure buckets derived from `tasks.all`), and recent failures + recent successes (per-item model badges) above the fold — the first screen answers "does anything need me?"
- **Tabbed views**: Overview, Fleet, Work, Effectiveness, PRs, and Models & Cost, with one global task window (24h / 7d / 30d / all) and shareable `#tab=<tab>&window=<window>` URLs. Fleet keeps relay search, state filter pills (`All`, `Working`, `Waiting`, `Error`), active issue links, subagent counts, `tmux attach` inspection, and the hives readiness matrix (`connected N/M`, `discovery-unavailable`).
- **Concurrent-working capacity**: the Overview card "Concurrent Working Relays" reconstructs exact task intervals (completed activity plus currently-running tasks) and shows a peak/average concurrency graph against the current fleet size, with per-window peak, p95, mean, spare-at-peak, and distinct hives worked at once in the `concurrency` snapshot block. Peak is the fleet size that would have covered every moment in the window; windows older than the retained relay activity are flagged truncated.
- **Run quality (concluded vs exited-empty)**: the Effectiveness tab "Run Quality" card separates runs that actually concluded from runs that exited without a conclusion. The collector joins local relay activity to each hub's public per-run records (`/api/contribute/runs`, verdict/scenario/outcome) and to verified GitHub artifacts (matched PRs, `pr_opened` events, comment events), and reports per-window concluded / inconclusive / artifact / fast-exit rates plus by-hub and by-relay breakdowns. Note the honesty caveat this exposes: task `gh_status` values `comment` and `pr_updated` are relay-reported assumptions, not verified artifacts — only the quality block's verified counts are GitHub-checked. A Needs Attention item fires when at least 30% of 24h runs (10+) are inconclusive.
- **Model floor watch**: each hub's `/api/contribute/effective-models` ranking is polled for the relays' declared model(s) (including every `AGENT_MODEL_ROTATION` entry, so router fleets can declare concrete per-task models instead of a combo alias); the Effectiveness tab shows per-hub status (ranked/insufficient/absent), rank, score, verified-PR rate, and the hub's top accepted models, with a Needs Attention warning when the declared model is unranked — ahead of the maintainer's model floor, which will refuse unlisted models at contributor start.
- **DB-backed per-model usage**: `ninerouter.model_usage` rows (`{id, provider, requests_24h, requests_1h, tokens_24h, est_cost_24h, last_seen}`) come from the 9Router `usageHistory` table — real requests/tokens/cost per model. `usageHistory` logs successful calls only, so it has no honest denominator on its own.
- **Model success / failure view** (Models & Cost tab): per-model OK calls (DB, last hour) vs failed upstream attempts and final failures (parsed from 9Router logs over `NINEROUTER_LOG_SINCE`, default 1h). Attempt success = OK / (OK + failed attempts), with top error codes per model. Final failures are requests that still failed after all combo failover.
- **Honest model attribution**: precedence is `resolved` (hub/relay-reported) > `exact` (per-relay key) > `window` (shared pool); per-task/PR tallies count `exact`/`resolved` only. In `window` mode `primary_model` is the declared combo alias (e.g. `9router/hive-free`), never the pool top model — ranked pool models stay in `models[]` labelled `~ pool` (pool-wide activity during the window, not that task's own calls). `resolved` is ready but unused today: the hub returns `model_source=unknown` for this fleet and relay activity carries only the combo alias.
- **ETag polling & cached snapshot**: the background collector caches the snapshot; `/api/snapshot` serves the cached copy with an `ETag`, and clients sending `If-None-Match` get a `304` on unchanged polls (no re-render).
- **Zero-dependency Python 3.12 backend**: stdlib only, vanilla JS, no build step, strict CSP & security headers, read-only by design.

### Per-relay 9Router keys (exact attribution)

Create one API key per relay in 9Router, named exactly like its container (e.g. `hive-omp-relay-1`), and use that key in that relay. When a key's name equals the relay name, attribution for that relay switches from shared-pool window to `exact`, and its calls start tallying per-model task/PR stats. Until then, every relay shares the pool key: `primary_model` is the declared combo alias and `models[]` shows pool-wide activity labelled `~ pool`.

## Snapshot API (`/api/snapshot`)

`GET /api/snapshot` returns an `ETag` header (local server and Worker alike); send it back as `If-None-Match` to receive `304 Not Modified` when nothing changed. **Breaking change for snapshot consumers** — the slimmed snapshot no longer includes:

- `prs.groups` — removed; clients derive Needs Attention / Open / Merged / Closed groupings from `prs.items`.
- `tasks.successes` / `tasks.failures` — removed; derive from `tasks.all` (filter by `outcome`).
- `models[].tokens` — per-model entries are now `{id, calls}` only.
- task `started_at` — entries in `tasks.all` no longer carry it (use `ended_at` / `duration_sec`).

New: `concurrency` — `{coverage_start, coverage_end, bucket_seconds, series: [{t, peak, avg}], windows: {today, 24h, 7d, 30d, 60d, all}, current}` with exact sweep-line concurrency from task intervals. Per-window metrics: `peak`, `peak_at`, `p50`, `p95`, `mean`, `busy_pct`, `saturated_pct`, `utilization_pct`, `spare_at_peak`, `peak_hives`, `mean_hives`, `tasks`, `truncated`.

New: `quality` — `{coverage_start, coverage_end, hub_runs, local_runs, matched_local, hubs_ok, hubs_total, comment_events, windows: {today, 24h, 7d, 30d, 60d, all}, hubs: [{host, name, runs, inconclusive, concluded, failed, abandoned}], relays: [{name, runs, verified_artifact, inconclusive, fast_exit, median_duration_sec}]}`. Per-window metrics: `runs`, `hub_matched`, `concluded`/`concluded_rate`, `inconclusive`/`inconclusive_rate` (hub idle exit with no verified artifact), `idle_complete`, `verified_pr`, `verified_comment`, `verified_artifact`, `artifact_rate`, `failed`, `abandoned`, `cancelled`, `fast_exit` (under 120s), `stash_exit`, `median_duration_sec`, `truncated`, plus per-window `culprits` (reason taxonomy, effort/duration/repeat/concurrency cohorts, token burn by class, tokens per verified PR, top repos, data-derived hints). Hub records are fetched per subscribed hub for the configured GitHub author only, throttled to 2 minutes, allowlisted fields only.

New: `model_floor` — `{models: [declared relay models], hubs_ok, hubs_total, hubs: [{host, name, model, status (ranked|insufficient|absent), rank, score, merged_prs, runs, verified_pr_run_rate, nothing_to_ship_rate, setup_reliability, accepted_top}]}` from each subscribed hub's effective-models ranking, throttled to 2 minutes.

New: `model_ranking` — cross-hub model ranking, refreshed every 15 min in a background thread (`MODEL_RANKING=false` turns it off; `MODEL_RANKING_INTERVAL`, `MODEL_RANKING_TIMEOUT`, `PRICE_LIST_URL`). The collector reads `/api/contribute/effective-models?window=all` (each hub's full history) from every host in the Hive registry plus every hub our relays subscribe to (private test hubs excluded), sums each canonical model's rows over all contributors, and reports `{generated_at, method, hubs_ok, hubs_total, hubs: [{host, name, ok, error, models, runs, window, runs_since}], models: [...]}`. Per model: Ranking unit: model + reasoning effort. A second request per hub with `group_by=model_effort_config` gives one row per model × effort × run configuration; the collector folds configurations into `models` rows keyed `model@effort` (`model`, `effort`: minimal, low, medium, high, xhigh, max, `default` = harness default, `unknown` = not reported; `label`; an effort suffix in the model id such as `gemini-4-neon-medium` counts as the effort). A hub that does not answer the split still counts, with its rows as effort not reported. The hub split view does not count closed-unmerged PRs, so a combination's merge rate is its model's over all efforts (`merge_rate_source: model`; `model_rollup` holds those per-model rows); yield, runs, tokens and cost are the combination's own. `hubs[].effort_split` says whether a hub answered the split. The ranking reads only hub APIs and the price list, never a forge API, so it works the same for hives on GitHub, GitLab or Forgejo; own-run token usage comes from `/api/contribute/runs?username=$HIVE_USERNAME` (falls back to `GITHUB_AUTHOR`). Each row also carries hub-reported quality (`ci_green_first_push`, `revert_rate_14d`, `median_pr_to_merge_minutes`, `harnesses`) and the sample-size rules of hivecommons/benchmarks METHODOLOGY.md (rates need n ≥ 10; cost per merged PR needs 30 merged PRs with a cost, shown with `cost_coverage`; only `cost_sufficient` rows go on the Pareto frontier). `model_ranking.benchmarks` summarises the public Hive Commons benchmarks index (`BENCHMARKS_URL`, default `https://hivecommons.dev/benchmarks/data/index.json`, empty disables): per-PR leaderboards by model and harness for agent-authored PRs and agent reviews (merge rate = merged ÷ PRs opened, CI green first try, revert 14d, cost per merged PR with coverage, median hours to merge), and each ranking row gets `benchmark` = that model's per-PR figures (all efforts; joined on the canonical id with a version `v` dropped). The tab adds a compare-two-combinations card and a benchmarks card. Filters: the tab (and MCP `get_model_ranking` `hub` / `repo`) re-ranks within one hive hub or one repository. Each row's `hub_ranks` carries every hub's runs, verified PRs, merged and closed counts (full history; a hub's own merge rate is used only where it counts closed PRs). Repos come from each hub's public `/api/contribute/runs` (every contributor, newest 500 runs, no merge outcome); the collector keeps every run it sees in `RUN_HISTORY_PATH` (default `/data/hub-run-history.json`, mounted from `/mnt/user/appdata/hive-watch`; one year, deduplicated), and rows carry `repo_counts` `[repo, hub index, runs, verified, timed runs, agent hours, verified among timed]`. `filters` lists hubs and repos with run counts and the history start. In a repo view the merge rate is the combination's across all repos, and cost and the Pareto frontier are never recomputed for a slice.
- `yield_rate` is verified-PR runs ÷ runs.
- `merge_rate` is merged ÷ (merged + closed unmerged).
- `success_rate` is yield × merge rate, the expected merged PR per run. `ci95` multiplies the Wilson bounds of the two rates.
- `rank` orders models by the lower bound of `ci95`. `tie_with_above` is set when a model's interval overlaps the row above.
- Every attributed model with runs gets a `rank`; thin samples sink on their own. `confidence` is `high` (50+ runs and 10+ decided PRs, or the whole interval already below tier C) or `low`.
- `tier` is A from 45%, B from 30%, C from 15%, and D below that, for high-confidence rows only.
- `merge_rank` ranks every model with decided PRs by the lower bound of merge rate, including a hive's own agents that have no contributor runs.
- Spelling variants are folded: a trailing dot, `-free` and `-contributor` suffixes.
- `tokens_per_run` comes from runs that reported usage (only omp runs report tokens to hubs). Where no hub has any, our own relays' runs fill it, and `tokens_source` says which.
- `cost_per_run_usd` and `cost_per_merged_usd` use list prices from the OpenRouter price list. The input share is measured from our runs, and no cache discount is applied, so both are upper bounds. `hub_cost_per_merged_usd` is set where a hub reports cost.
- `pareto` marks the cost/quality frontier.
- Hub buckets that are not a model (`unknown`, `router-alias-unresolved`, and combo aliases such as `hive-free`) carry `unattributed: true` and are never ranked.

The method follows akitaonrails.com's LLM benchmarks v4/v5: quality, cost and speed stay separate columns, and small gaps count as ties.

Speed is the second knob, kept apart from accuracy (merged PR per run). The hubs' own `median_claim_to_pr_minutes` is 0 for every row, so speed comes from `duration_s` in the hubs' run feed kept in the run history. Each row gets `speed` = `{timed_runs, minutes_per_verified_pr, median_minutes_per_run, median_minutes_to_verified_pr, agent_hours, verified_prs_per_agent_hour}`. `minutes_per_verified_pr` (every timed agent-minute, failed runs included, ÷ verified PRs) is the speed axis, so a model that fails in seconds does not look fast. `speed_pareto` marks the speed × accuracy frontier (high confidence, 10+ timed runs, at least one verified PR). The tab draws it as a numbered scatter: 1 = most accurate, and every point is listed in the table under the chart. MCP `get_model_ranking` sorts with `sort_by: speed` (fewest agent-minutes per verified PR) or `per_hour`.

New models: a maintainer's bar (2026-12-16) is 50 runs, ideally one contributor's, before a model counts as known, so `confidence: high` needs 50+ runs (testbed KPIs use the same floor). Each row carries `evaluation` = `{target_runs: 50, runs, status: known|evaluating, contributors, top_contributor_runs, history_runs, runs_without_user}`. Contributors are counted from the run history, which keeps a 12-character SHA-256 of each hub username (never the name) and covers only the runs we hold run-level records for (`history_runs`). The tab shows `evaluating n/50` in place of a tier. Only hive data is used, never benchmark numbers from the web.

Hub outages: a hub that fails a refresh keeps its last good answer for up to 72 hours (`hubs[].stale`, `data_as_of`, `hubs_stale`; cache in `/data/hub-last-good.json.gz`), so one bad refresh no longer drops its models from the ranking.

All of this is decision support. Nothing in hive-watch allows, denies or switches models automatically. Hive maintainers asked for exactly this on 2026-12-15: stats inform an operator's explicit choice.

New: `testbed.kpi.*.models[].ci_green_issues` / `ci_green_rate` / `gate` — issues whose verified PR also passed the `testbed/quality-gate` commit status. That status is posted by the test repo's own workflow (`.github/workflows/testbed-quality-gate.yml` on `repires/hive-testbed`), which runs syntax, gofmt and go build/vet/test checks on the touched packages. A hub "verified" PR only proves the PR exists and is ours.

New: `ninerouter.model_usage` — per-model `{id, provider, requests_24h, requests_1h, tokens_24h, est_cost_24h, last_seen}` rows aggregated from `usageHistory` (combo-scoped when the combo's models are known).

New: `tasks.all[].subagents` and `relays[].task.subagents` — total subagents spawned during the task's OMP parent session (0 when none). `relays[].subagents` remains the live running count. Historical totals are derived from the session files retained in each relay container, so they cover finished tasks back to the retained activity window.

Attribution semantics on tasks/PRs (`attribution`, `primary_model`, `models[]`): precedence is `resolved` (hub/relay-reported `resolved_model`) > `exact` (per-relay key) > `window` (shared pool). In `window` mode `primary_model` is now the declared alias/combo, never the pool top model; ranked pool models remain in `models[]` as `pool` context. `resolved` is ready but unused today — the hub fleet API returns `model_source=unknown` for this fleet.

## Security Model (Cloudflare Tunnel + Access)

Hive Watch is designed to be exposed safely behind **Cloudflare Tunnel + Cloudflare Access**:

- **Strictly read-only**: No container control, shell exec, or write endpoints are exposed.
- **Zero secrets exposed**: Never returns API keys, tokens, or credentials in API payloads or logs.
- **Defense-in-depth auth**:
  - Set `REQUIRE_CF_ACCESS=true` (and optionally `CF_ACCESS_ALLOWED_EMAILS=you@example.com`) to enforce Cloudflare Access headers (`Cf-Access-Jwt-Assertion` + `Cf-Access-Authenticated-User-Email`).
  - Optionally set `DASHBOARD_BASIC_AUTH=user:pass` or `DASHBOARD_API_TOKEN=...` for LAN or API protection.
- **Security headers**: `Content-Security-Policy`, `X-Frame-Options: DENY`, `X-Content-Type-Options: nosniff`, `Referrer-Policy: no-referrer`.

## Quick Start (Docker)

```bash
docker build -t hive-watch:latest .
docker run -d --name hive-watch \
  --restart unless-stopped \
  -p 8785:8785 \
  -v /var/run/docker.sock:/var/run/docker.sock:ro \
  -v /path/to/9router/db:/9router-db:ro \
  -e NINEROUTER_URL=http://172.17.0.1:20128 \
  -e NINEROUTER_COMBO=hive-free \
  -e GITHUB_AUTHOR=your-username \
  -e HIVE_USERNAME=your-hub-username \
  -e REQUIRE_CF_ACCESS=true \
  hive-watch:latest
```

Mounting the 9Router DB read-only (as above) enables the DB-backed `model_usage` telemetry; without it, the Models & Cost tab falls back to log-window counts. See [`.env.example`](.env.example) for all configuration options.

## Cloudflare Workers + Durable Object Mode (Recommended)

Instead of opening an inbound Cloudflare Tunnel into your host, you can deploy the dashboard UI and API to **Cloudflare Workers** (`worker/`) and have the local `hive-watch` collector push sanitized JSON snapshots outbound every 15–20 seconds:

- **Zero inbound network path** to your host or Docker socket.
- **Free-tier friendly**: uses a SQLite-backed Durable Object (`SnapshotStore`), avoiding KV's 1,000 writes/day free limit.
- **Offline resilience**: if your host reboots, the dashboard still loads from Cloudflare's edge and displays a stale-data indicator.
- **Fail-closed**: `REQUIRE_CF_ACCESS=true` by default on the Worker; attach a Cloudflare Access policy to your custom domain.

```bash
cd worker
npx wrangler deploy
npx wrangler secret put INGEST_TOKEN
```

Deploying `hive.pires.pro` specifically: use the gitignored local config, not the committed template above, so the custom-domain route and viewer allowlist are applied:

```bash
cd worker
npx wrangler deploy -c wrangler.local.toml
```

Plain `wrangler deploy` uses `wrangler.toml` (template domain, no route) and its fail-closed `REQUIRE_CF_ACCESS=true`. The `hive.pires.pro` deployment intentionally diverges: by owner decision the dashboard is open to anyone with the link, so `wrangler.local.toml` sets `REQUIRE_CF_ACCESS=false` and no Cloudflare Access application covers the hostname. Do not flip the local config to `true` without also creating an Access app (self-hosted, hostname = custom domain, `allow` policy for the viewer emails): the flag alone injects no headers, and without an Access app the Worker returns `401 {"error":"Cloudflare Access authentication required"}` for every viewer instead of a login redirect. That mismatch broke the site on 2026-12-14 (Worker v26).

Then set `PUSH_URL=https://<your-domain>/api/ingest` and `PUSH_TOKEN=<INGEST_TOKEN>` on the host `hive-watch` container.

## MCP server (`/mcp`)

The Worker also serves a read-only [Model Context Protocol](https://modelcontextprotocol.io) server at `POST /mcp`, so LLM clients can query the fleet as tools instead of parsing the snapshot. Design and requirements: `docs/superpowers/specs/2026-12-15-hive-watch-mcp.md`.

- **Transport**: stateless Streamable HTTP, JSON responses only (no SSE, no session id). `GET`/`DELETE` return `405`.
- **Protocol versions**: 2026-07-28 (per-request `_meta`, `server/discover`, `Mcp-Method`/`Mcp-Name` headers) and the legacy `initialize` handshake for 2025-11-25, 2025-06-18, 2025-03-26 and 2024-11-05. JSON-RPC batches only for 2025-03-26.
- **Security**: same viewer auth as `/api/snapshot`; it exposes nothing beyond the snapshot. A browser `Origin` other than the Worker's own gets `403`; add trusted origins as a comma list in the Worker var `MCP_ALLOWED_ORIGINS`. Bodies over 256 KiB get `413`.
- **Tools** (all `readOnlyHint`, row limit default 20, max 200): `get_fleet_status`, `list_relays`, `list_hubs`, `get_hub`, `get_model_ranking`, `get_benchmarks`, `compare_models`, `get_testbed_results`, `get_effectiveness`, `list_tasks`, `list_prs`, `get_gateway_status`. `get_model_ranking` returns model + effort combinations and takes `model` and `effort` filters, `hub` and `repo` slices, and `sort_by` rank / cost / success_rate / speed / per_hour; it reports an error until the collector publishes `model_ranking`.
- **Resources**: `hive-watch://snapshot/<section>` for each snapshot section (`summary`, `relays`, `prs`, `model_ranking`, ...).

Add it to Claude Code:

```bash
claude mcp add --transport http hive-watch https://hive.pires.pro/mcp
```

Other clients: register a remote/"Streamable HTTP" MCP server with URL `https://hive.pires.pro/mcp` and no auth (for example in a client's `mcp.json`: `{"mcpServers": {"hive-watch": {"type": "http", "url": "https://hive.pires.pro/mcp"}}}`). If `REQUIRE_CF_ACCESS` is on, send `Authorization: Bearer <VIEWER_TOKEN>` as a header. Quick check with curl:

```bash
curl -s https://hive.pires.pro/mcp -H 'Content-Type: application/json' -H 'Accept: application/json, text/event-stream' \
  -d '{"jsonrpc":"2.0","id":1,"method":"tools/call","params":{"name":"get_fleet_status","arguments":{}}}'
```

## Running Tests

```bash
python3 -m unittest discover -s tests -v
node --test worker/test/*.test.mjs
```

## License

MIT
