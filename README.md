# Hive Watch

Real-time, read-only monitoring dashboard for **Hive Contributor** agent fleets (`ghcr.io/hivecommons/hive-contributor`) and **9Router** LLM gateways.

## Features

- **Fleet Overview (40+ relays)**: Single-pass parallel Docker inspection with search, state filter pills (`All`, `Working`, `Waiting`, `Error`), active GitHub issue links, subagent counts, and one-click `tmux attach` command inspection.
- **9Router & Free-Model Telemetry**: Live `/api/health` latency, active combo pool (`hive-free`), per-model success/failover counts, success-rate bars, average response latency, and Headroom error detection.
- **Hives & Queue Matrix**: Aggregated readiness (`connected N/M`, `discovery-unavailable`) and queue state across all subscribed hives, resolved via the Hive registry.
- **PRs Progress & Recent Tasks**: Tracks Hive-authored PRs (grouped by Needs Attention, Open, Merged, Closed) plus recent task successes and failures across the fleet.
- **Zero-dependency Python 3.12 backend**: Cached background polling (`<5ms` API responses), strict CSP & security headers, read-only by design.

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
  -e REQUIRE_CF_ACCESS=true \
  hive-watch:latest
```

See [`.env.example`](.env.example) for all configuration options.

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

Then set `PUSH_URL=https://<your-domain>/api/ingest` and `PUSH_TOKEN=<INGEST_TOKEN>` on the host `hive-watch` container.

## Running Tests

```bash
python3 -m unittest discover -s tests -v
```

## License

MIT
