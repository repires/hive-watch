# Hive Watch Redesign Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Attention-first, honest-data Hive Watch: tabbed UI, DB-backed model telemetry, slim 304-friendly snapshot, indexed attribution.

**Architecture:** Same stack (Python stdlib collector/server, vanilla static JS, Cloudflare Worker + SQLite DO). Backend: one SQL pass for LLM windows + per-model usage, one usage index per refresh, slim snapshot. Frontend: tabs (Overview/Fleet/Work/PRs/Models), attention strip, sparkline, memoised section renders, ETag polling.

**Tech Stack:** Python 3.12 stdlib (unittest, sqlite3), vanilla JS/CSS, Cloudflare Workers (syntax-checked only; no deploy in this task).

**Spec:** `docs/superpowers/specs/2026-12-14-hive-watch-redesign-design.md`

## Global Constraints

- No new dependencies, no build step; keep CSP + safe-DOM (no `innerHTML` with data); read-only; no secrets or `requestDetails.data` in payload.
- Keep existing uncommitted `_discover_docker_relays` exited(0) filter and its test.
- Snapshot removals are breaking for API consumers: `prs.groups`, `tasks.successes`, `tasks.failures`, `models[].tokens`, task `started_at` are dropped; JS derives groups/success/failure client-side. Worker ingest accepts any snapshot with `summary`, so no Worker schema change.

## Review Focus

- Window attribution must never be tallied as per-model task/PR counts (exact only) — pinned by attribution tally test via `refresh_now` shape test.
- `attribute_task_models` legacy signature/behaviour must keep passing existing tests when `index` is omitted.
- SQL window boundaries: `today` = UTC midnight; `<` vs `>=` cutoffs must match prior `_q_window` semantics — pinned by in-memory sqlite tests.
- ETag 304 must not break local server `GET /` static or Worker auth; JS must render on 200 only and keep last snapshot on error.
- Tab keyboard pattern: Home/End/arrows, activation on focus, `aria-selected`/`tabindex` roving — verified by headless keyboard screenshot script, not unit test.

---

### Task 1: SQL windows + per-model usage (pure functions)

**Files:**
- Modify: `app/collector.py` (`_collect_9router` DB section)
- Test: `tests/test_collector.py`

**Interfaces:**
- Produces: `query_llm_windows(con, now) -> dict[str, dict]` with keys `today,24h,7d,30d,60d,all`, each `{requests,input_tokens,cached_tokens,output_tokens,tokens,est_cost}` (same shape as prior `_q_window`, one conditional-sum query over `usageHistory`).
- Produces: `query_model_usage(con, configured_models, now) -> list[dict]` rows `{id,provider,requests_24h,requests_1h,tokens_24h,est_cost_24h,last_seen}` sorted by `requests_24h` desc; combo-scoped when list non-empty, else all models that appear in 24h.

- [ ] Write failing tests: in-memory sqlite `usageHistory(timestamp,provider,model,promptTokens,completionTokens,cost,tokens)` fixture with rows across windows; assert window sums and model rows.
- [ ] Run: `python3 -m unittest tests.test_collector` — expect FAIL (functions missing).
- [ ] Implement both functions; wire into `_collect_9router` as `info["llm_windows"]`, `info["model_usage"]`.
- [ ] Run tests — PASS.

### Task 2: Usage index + honest tallies + slim snapshot

**Files:**
- Modify: `app/collector.py` (`attribute_task_models`, `refresh_now`, `CONTAINER_PROBE` activity tail)
- Test: `tests/test_collector.py`, `tests/test_server.py` (snapshot shape if covered)

**Interfaces:**
- Produces: `build_usage_index(usage_rows, key_to_relay) -> dict` with `timestamps` list and `keys_by_relay` map; `attribute_task_models(..., index=None)` uses it when given, legacy path unchanged otherwise.
- `refresh_now` snapshot: no `prs.groups`, no `tasks.successes/failures`; task dicts without `started_at`; `models[]` entries `{id,calls}` only; model task/PR tallies (`tasks_ok/tasks_fail/prs_total` on model rows) count `attribution == "exact"` only.
- Probe: activity read bounded to last 1 MiB, first partial line discarded.

- [ ] Write failing tests: index equivalence (same result with/without index); snapshot-shape test via `refresh_now` with docker/github/9router fetches stubbed at module seams used by existing tests.
- [ ] Run tests — expect FAIL on new assertions.
- [ ] Implement.
- [ ] Run full suite — PASS (existing attribute tests unchanged).

### Task 3: Transport — ETag/gzip local, ETag Worker, Headroom timeout

**Files:**
- Modify: `app/server.py`, `worker/src/index.js`, `app/collector.py` (timeout 6→2)

**Interfaces:**
- `GET /api/snapshot`: `ETag: "<sha256(body)[:32]>"`; matching `If-None-Match` → 304 empty body. Gzip when `Accept-Encoding` includes gzip and body > 1024 bytes.
- Worker `/api/snapshot`: same ETag semantics (subtle digest), 304 on match.
- JS (Task 5) consumes both.

- [ ] Server test: ETag round-trip yields 304 (extend `tests/test_server.py`).
- [ ] Implement + run tests.

### Task 4: HTML/CSS IA — tabs, attention strip, sparkline, mobile

**Files:**
- Modify: `static/index.html`, `static/styles.css`

- Tabs markup: `role="tablist"` buttons `data-tab=overview|fleet|work|prs|models`, panels `role="tabpanel"`; global window control moved to topbar; sections regrouped (Fleet: relays+hives; Work: work-done+detailed; PRs; Models: usage strip + 9router + token-saver row already inside 9router card); delete Recent Tasks panel; add `#attention` section (hidden when clear), `#spark` container on Overview, `<noscript>` note.
- CSS: tab bar sticky under topbar; chips ≥32px; mobile: KPI 2-col, usage 2-col, chip bars `overflow-x:auto; flex-nowrap`, hide `.col-optional` ≤600px; attention item styles; sparkline styles; `new` pill style.

### Task 5: JS — renderers, memo, ETag poll, URL state, keyboard

**Files:**
- Modify: `static/app.js`

- Derive `classifyPrs(items)` and successes/failures from `tasks.all`; `renderModels` uses `snap.ninerouter.model_usage` (columns: Model, Provider, Req 24h, Req 1h, Tokens 24h, Cost 24h, Tasks, PRs) merged with log telemetry pills; drop success-rate bar. KPI 9Router subtext from `llm_windows.today`.
- `renderAttention(snap)`: error relays, disconnected hives, stale, 9R down, headroom down, needs-attention PRs, 24h task rate <75% with ≥20 tasks; items are buttons switching tab/filter.
- `renderSpark(snap)`: hourly buckets last 24h (or daily for 7d+ windows), inline SVG bars, `role="img"`.
- `formatModelBadge`: window attribution adds `pool` mini-pill and `~` before calls.
- Section memo: `memo(key, deps, fn)`; `renderAll` passes slices.
- Fetch: in-memory `etag`, `If-None-Match`, 304 → return; `generated_at` unchanged → skip render.
- Tabs: click + Arrow/Home/End, roving tabindex, `history.replaceState` `#tab=…&window=…`; parse on load. Relay name cell becomes `<button class="relay-name">`.
- Dialog: copy-command button, elapsed time on active task, nothing else changes.
- New-task flag: first-seen key set from first snapshot; later-appearing keys render `new` pill once.

### Task 6: Verify + README

- `python3 -m unittest discover -s tests -v`; `node --check static/app.js`.
- Run local server (no docker sockets needed; collector degrades), `curl /api/snapshot` size + ETag 304 check.
- Headless Chrome screenshots 1440px + 390px (system chromium-headless-shell), full-page; keyboard tab/dialog check via `--dump-dom` smoke where feasible.
- README: tabs/views, per-relay 9Router key naming for exact attribution, snapshot breaking removals, Phase 2 list.
- No commit/deploy (user's uncommitted change in tree; deploy is user's call).
