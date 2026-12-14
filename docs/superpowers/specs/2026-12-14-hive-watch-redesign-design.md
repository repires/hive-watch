# Hive Watch Redesign — Design

Date: 2026-12-14. Status: implemented Phase 1 (this doc is the record).

## Why now (evidence from live hive.pires.pro, 2026-12-14)

- Snapshot payload 498,201 bytes every poll (gzip 50,601). `tasks` = 78% (354 KB
  for 406 tasks, ~932 B/task); `prs.groups` duplicates `prs.items` (+30 KB);
  `tasks.successes/failures` duplicate the top 20 of `tasks.all` (+35 KB);
  per-task `models[]` entries carry an unused `tokens` field.
- `collect_ms` 7,870–8,470 shown in the topbar. `attribute_task_models()` rebuilds
  a 60k-element timestamp list and rescans a window on every call (~450 calls per
  refresh: 406 tasks + PRs + relays), against 69,389 `usageHistory` rows.
- 9Router model telemetry is dead data: log regex `[COMBO] Model … succeeded`
  yields succeeded=0 / failed=0 for all 18 models while `usageHistory` logged
  24,421 requests today. Table shows 18 "idle" rows in prime bento space.
- Model attribution is pool-wide, presented as per-task: every relay shares one
  9Router key (`Default Key`, 1 distinct key in 24h), so "exact" never fires.
  One task shows 2,144 calls / 4 models; relay-10's active task shows 10,714
  calls. Same pool calls counted once per overlapping task/relay.
- Page is a 7-section scroll marathon; KPI strip, Work Done table, and Detailed
  Tasks repeat the same numbers; Needs Attention PRs sit below the fold; three
  independent time-window controls (usage strip, global window) are coupled
  inconsistently; `renderAll()` rebuilds every table on every poll/keystroke;
  relay rows are mouse-only (`onclick` on `<tr>`); filters are not shareable.

## Intent

Answer, in order, on one screen: (1) does anything need me? (2) is the fleet
working? (3) what shipped? (4) what did it cost? Detail on demand, not by default.

## Goals / non-goals / anti-goals

Goals: attention-first Overview; honest data (no fabricated per-task calls, no
dead success-rate); snapshot <400 KB raw and 304s on unchanged polls; collect
CPU dominated by one indexed attribution pass; keyboard-operable rows/tabs;
shareable tab+window URLs; usable at 390px without horizontal page scroll.
Non-goals Phase 1: framework migration, build step, charts library, alerts/
webhooks, control/write actions (read-only is a security feature, keep it),
time-series history store (Phase 2: Durable Object rollups), CSP `unsafe-inline`
removal (needs class refactor of ~40 inline styles; Phase 2).
Anti-goals: hiding failures behind tabs without an attention signal; renaming
snapshot fields the Worker/tests depend on without migration; exposing any
`requestDetails.data` payload (contains prompts/responses — aggregate SQL only).

## Constraints (unchanged, deliberate)

Zero-dependency Python 3.12 stdlib + vanilla JS static + Cloudflare Worker with
SQLite Durable Object. No build step. Strict CSP, safe DOM construction (no
`innerHTML` with data), read-only, no secrets in payload. Deploys: Docker image
or `wrangler deploy`. Existing uncommitted change (exclude cleanly-exited
relays) is kept.

## Approaches considered

1. **Evolve in place, phased (chosen).** Fix data truth + payload/perf, then
   tabbed attention-first IA on the same stack. Moderate diff, deploy unchanged,
   18 existing tests keep guarding behavior. Cost: vanilla-JS tab/memo code is
   hand-rolled.
2. **Framework rebuild (rejected).** Vite + Solid/Svelte + chart lib. Nicer
   components, but new build/CSP asset hashing, Worker asset changes, and
   migration risk for a read-only 25-relay dashboard. Revisit only if Phase 2
   history/exploration needs grow.
3. **CSS facelift only (rejected).** Cheap, but leaves 498 KB polls, misleading
   attribution, dead telemetry, and full-DOM re-renders intact.

## Design decisions (builder's calls, flagged for review)

- **Views (tabs):** Overview / Fleet / Work / PRs / Models. KPIs + Needs
  Attention + throughput sparkline + recent failures live on Overview. Fleet =
  relays + hives. Work = Work Done rollup + Detailed Tasks (the old
  Successes/Failures panel is deleted — Detailed filters cover it). Models =
  9Router DB usage strip + per-model usage + token-saver pills.
- **One global task window** (24h/7d/30d/all) for KPIs, Work Done, PRs, Detailed.
  The 9Router usage strip keeps its DB windows (today…60d/all) inside Models only.
- **Model telemetry from `usageHistory`**: per-model 24h requests/tokens/cost +
  1h requests + last_seen, combo-scoped when combo models known. Log parsing
  remains only for token-saver counters and average latency. Success-rate column
  removed: no honest source (`usageHistory.status` is all `ok`;
  `requestDetails` is a ~1,000-row recent ring — not a rate denominator).
- **Attribution honesty**: per-model task/PR tallies count `exact` only. Window
  attribution = "pool activity during this task", labeled `pool` in UI, calls
  shown with `~`. Real fix is operational: one 9Router API key per relay named
  `hive-omp-relay-N` (key name == relay name already switches mode to exact) —
  documented in README, not done by this code.
- **Payload**: drop `prs.groups` (JS derives), drop `tasks.successes/failures`
  (JS derives), drop `models[].tokens` and task `started_at` from snapshot.
- **Perf**: `build_usage_index()` once per refresh (timestamps list + relay→keys
  map) passed to `attribute_task_models(index=…)`; one conditional-sum SQL query
  replaces six window scans; container probe reads only the last 1 MB of
  `relay-activity.jsonl`; Headroom `/livez` timeout 6s→2s (container-state
  fallback is the reliable signal; 6s+2s ≈ the observed 8.5s collect).
- **Transport**: ETag/304 on `/api/snapshot` (local server + Worker); JS sends
  `If-None-Match`, skips render on 304. Gzip on the local server when accepted.
- **Rendering**: per-section signature memo (JSON of slice + filter state);
  unchanged sections are not rebuilt. New task keys since first load get a
  one-cycle `new` pill.
- **A11y**: relay name is a real `<button>`; tabs use the ARIA tabs pattern with
  arrow keys; removed `aria-live` from the 30s-updating timestamp; chips/buttons
  ≥32px, primary ≥40px where space allows; `prefers-reduced-motion` kept; all
  status remains text+color, never color-only.
- **Sparkline**: hourly OK/fail buckets from `tasks.all` (already in payload),
  inline SVG, `role="img"` with text summary. No history store needed.

## Phase 2 (explicitly deferred)

Durable-Object time-series rollups (per-relay uptime, failure streaks, PR aging);
per-relay API-key provisioning guide/automation; CSP without `unsafe-inline`;
server-side task pagination if `tasks.all` cap (500) starts binding.

## Success measures

`python3 -m unittest` green incl. new tests; live-shaped snapshot <400 KB;
collect path no longer O(tasks × usage_rows); headless screenshots at 1440px and
390px show attention state above the fold; keyboard-only path: tabs → relay →
dialog → copy command.
