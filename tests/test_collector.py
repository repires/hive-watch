"""Unit tests for relay normalization, hive aggregation, PR grouping, and 9Router log parsing."""

from __future__ import annotations

import datetime as dt
import sqlite3
import time
import unittest
from unittest.mock import patch

from app.collector import (
    Collector,
    _apply_last_known_hive_stats,
    _find_token_rejections,
    _hub_policy_from_fleet,
    _match_effective_model,
    _model_allowed_by_policy,
    _relay_eligible_for_policy,
    _wildcard_match,
    aggregate_hives,
    attribute_pr_models,
    build_usage_index,
    attribute_task_models,
    compute_concurrency,
    compute_pin_status,
    compute_pr_kpi,
    excluded_hub_rows,
    hub_api_base,
    load_autoscale_state,
    load_bench_summary,
    split_testbed_runs,
    wilson_ci,
    compute_quality,
    compute_work_done,
    omitted_revoked_hosts,
    roll_window_for,
    merge_model_failures,
    natural_key,
    normalize_relay,
    parse_9router_logs,
    query_llm_windows,
    query_model_usage,
    query_usage_timeseries,
    resolve_task_github_status,
    subagents_for_window,
)
from app.config import Config


class TestCollector(unittest.TestCase):
    @patch("app.collector.subprocess.run")
    def test_discover_excludes_cleanly_stopped_relays(self, docker_run) -> None:
        image = "ghcr.io/hivecommons/hive-contributor:edge"
        docker_run.return_value.stdout = "\n".join(
            [
                f"{image}\thive-omp-relay-1\trunning\tUp 10 minutes",
                f"{image}\thive-omp-relay-2\texited\tExited (0) 2 minutes ago",
                f"{image}\thive-omp-relay-3\texited\tExited (1) 2 minutes ago",
                f"{image}\thive-omp-relay-4\trestarting\tRestarting (1) 2 seconds ago",
            ]
        )
        self.assertEqual(
            Collector(Config())._discover_docker_relays(),
            [("hive-omp-relay-1", "running"), ("hive-omp-relay-3", "exited"), ("hive-omp-relay-4", "restarting")],
        )

    @patch("app.collector.subprocess.run")
    def test_discover_includes_managed_relays_by_image_id(self, docker_run) -> None:
        # Candidate builds run by image ID: docker ps reports the short ID,
        # not the repository prefix. Managed names must still be discovered.
        docker_run.return_value.stdout = "\n".join(
            [
                "0be35fe9a232\thive-omp-relay-1\trunning\tUp 10 minutes",
                "0be35fe9a232\thive-omp-relay-2\tdead\tDead",
                "0be35fe9a232\thive-omp-relay-3\texited\tExited (0) 2 minutes ago",
                "0be35fe9a232\tother-app\trunning\tUp 10 minutes",
                "ghcr.io/hivecommons/hive-contributor:edge\tvibe-relay-1\trunning\tUp 10 minutes",
            ]
        )
        self.assertEqual(
            Collector(Config())._discover_docker_relays(),
            [
                ("hive-omp-relay-1", "running"),
                ("hive-omp-relay-2", "dead"),
                ("vibe-relay-1", "running"),
            ],
        )

    @patch("app.collector.subprocess.run")
    def test_discover_skips_benchmark_containers(self, docker_run) -> None:
        # Offline benchmark containers run the contributor image but are not relays.
        docker_run.return_value.stdout = "\n".join(
            [
                "ghcr.io/hivecommons/hive-contributor:edge\thive-omp-relay-1\trunning\tUp 10 minutes",
                "ghcr.io/hivecommons/hive-contributor:edge\thivebench-hive-23950-9router_x-1\trunning\tUp 3 minutes",
            ]
        )
        self.assertEqual(Collector(Config())._discover_docker_relays(), [("hive-omp-relay-1", "running")])

    def test_start_does_not_block_on_first_refresh(self) -> None:
        collector = Collector(Config())

        def slow_refresh(force_prs: bool = False) -> dict:
            time.sleep(3)
            return {}

        with patch.object(Collector, "refresh_now", side_effect=slow_refresh):
            t0 = time.monotonic()
            collector.start()
            elapsed = time.monotonic() - t0
            try:
                self.assertLess(elapsed, 1.5)
                self.assertTrue(collector._thread is not None and collector._thread.is_alive())
            finally:
                collector.stop()

    def test_natural_key_orders_relays_numerically(self) -> None:
        names = ["hive-omp-relay-10", "hive-omp-relay-2", "hive-omp-relay-1", "hive-omp-relay-20"]
        self.assertEqual(
            sorted(names, key=natural_key),
            ["hive-omp-relay-1", "hive-omp-relay-2", "hive-omp-relay-10", "hive-omp-relay-20"],
        )

    def test_parse_9router_logs(self) -> None:
        sample = "\n".join(
            [
                "[21:05:15] ℹ️  [COMBO] Model nvidia/poolside/laguna-xs-2.1 succeeded",
                "[21:05:15] 🟢 📊 DONE 1200ms · TTFT 300ms · IN 100 · OUT 50",
                "[21:05:16] ℹ️  [COMBO] Model openrouter/meta/muse-ember-1.1:free succeeded",
                "[21:05:16] 🟢 📊 DONE 1800ms · TTFT 400ms · IN 100 · OUT 50",
                '[21:05:17] ⚠️  [COMBO] Model nvidia/poolside/laguna-xs-2.1 failed, trying next {"status":503}',
                '[21:05:17] ⚠️  [COMBO] Model oc/big-pickle failed, trying next {"status":429}',
                "[21:05:17] ⚪ ✗ ERROR 429 · nvidia/poolside/laguna-xs-2.1 · 200ms",
                "[21:05:18] ⚠️  [HEADROOM] skipped: request failed: ECONNREFUSED",
            ]
        )
        res = parse_9router_logs(
            sample,
            configured_models=["nvidia/poolside/laguna-xs-2.1", "openrouter/meta/muse-ember-1.1:free"],
        )
        self.assertEqual(res["succeeded"], 2)
        self.assertEqual(res["failed_over"], 1)
        self.assertEqual(res["success_rate"], 66.7)
        self.assertEqual(res["avg_latency_ms"], 1500)
        self.assertEqual(res["headroom_errors"], 1)
        self.assertEqual(len(res["models"]), 2)
        self.assertEqual(res["top_errors"][0]["status"], "429")

    def test_parse_9router_logs_failures_per_model(self) -> None:
        sample = "\n".join(
            [
                "[11:00:00] 🔴 ✗ ERROR 429 · nvidia/moonshotai/kimi-k3.1-pro · 1200ms",
                "[11:00:01] 🔴 ✗ ERROR 429 · nvidia/moonshotai/kimi-k3.1-pro · 1300ms",
                "[11:00:02] 🟠 ✗ ERROR 502 · nvidia/moonshotai/kimi-k3.1-pro · 90000ms",
                "[11:00:03] ⚠️  [CHAT] [nvidia/moonshotai/kimi-k3.1-pro] [429]: Too Many Requests",
                "[11:00:04] 🔴 ✗ ERROR 503 · nvidia/stepfun-ai/step-5-preview · 5000ms",
                "[11:00:05] 🔴 ✗ ERROR 500 · other/provider-model · 100ms",
            ]
        )
        res = parse_9router_logs(
            sample,
            configured_models=[
                "nvidia/moonshotai/kimi-k3.1-pro",
                "nvidia/stepfun-ai/step-5-preview",
            ],
        )
        by_id = {m["id"]: m for m in res["models"]}
        self.assertEqual(len(res["models"]), 2)
        self.assertEqual(by_id["nvidia/moonshotai/kimi-k3.1-pro"]["failed_attempts"], 3)
        self.assertEqual(by_id["nvidia/moonshotai/kimi-k3.1-pro"]["final_failures"], 1)
        self.assertEqual(
            by_id["nvidia/moonshotai/kimi-k3.1-pro"]["error_codes"], {"429": 2, "502": 1}
        )
        self.assertEqual(by_id["nvidia/stepfun-ai/step-5-preview"]["failed_attempts"], 1)
        self.assertEqual(by_id["nvidia/stepfun-ai/step-5-preview"]["final_failures"], 0)
        self.assertEqual(res["failed_attempts"], 4)
        self.assertEqual(res["final_failures"], 1)

    def test_merge_model_failures_success_rate(self) -> None:
        usage = [
            {"id": "nvidia/a", "requests_1h": 90},
            {"id": "nvidia/b", "requests_1h": 0},
            {"id": "nvidia/c", "requests_1h": 5},
        ]
        telemetry_models = [
            {"id": "nvidia/a", "failed_attempts": 10, "final_failures": 2, "error_codes": {"429": 10}},
            {"id": "nvidia/b", "failed_attempts": 4, "final_failures": 4, "error_codes": {"502": 4}},
        ]
        merged = merge_model_failures(usage, telemetry_models)
        self.assertEqual(merged[0]["success_rate_1h"], 90.0)
        self.assertEqual(merged[0]["attempts_1h"], 100)
        self.assertEqual(merged[0]["final_failures_1h"], 2)
        self.assertEqual(merged[0]["error_codes_1h"], {"429": 10})
        self.assertEqual(merged[1]["success_rate_1h"], 0.0)
        self.assertEqual(merged[2]["success_rate_1h"], 100.0)

    def test_normalize_relay_working_and_stopped(self) -> None:
        working = normalize_relay(
            {
                "session": "hive-omp-relay-4",
                "runtime": "Docker",
                "ok": True,
                "env": {"AGENT_BACKEND": "omp", "AGENT_MODEL": "9router/hive-free"},
                "subagents": 2,
                "has_tmux": True,
                "status": {
                    "subscriptions": [
                        {"hive": "https://a.example", "readiness": "connected", "queue_state": "working"}
                    ],
                    "current_task": {"repository": "github/org/repo", "issue": 42},
                    "started_at": "2026-12-14T01:00:00.000Z",
                    "idle_reason": None,
                },
            }
        )
        self.assertEqual(working["state"], "working")
        self.assertEqual(working["backend"], "OMP")
        self.assertEqual(working["provider"], "9Router")
        self.assertEqual(working["task"]["url"], "https://github.com/org/repo/issues/42")
        self.assertEqual(working["subagents"], 2)
        self.assertEqual(working["started_at"], "2026-12-14T01:00:00.000Z")
        self.assertIsNone(working["idle_reason"])

        stopped = normalize_relay({"session": "hive-omp-relay-99", "ok": False, "reason": "exited"})
        self.assertEqual(stopped["state"], "error")
        self.assertEqual(stopped["state_label"], "exited")
        self.assertEqual(working["model_rotation"], [])

    def test_normalize_relay_rotation(self) -> None:
        relay = normalize_relay(
            {
                "session": "hive-omp-relay-5",
                "runtime": "Docker",
                "ok": True,
                "env": {
                    "AGENT_BACKEND": "omp",
                    "AGENT_MODEL_ROTATION": "9router/nvidia/nemotron-3-ultra-550b-a55b, 9router/openrouter/meta/muse-ember-1.1:free",
                },
                "subagents": 0,
                "has_tmux": True,
                "status": {
                    "subscriptions": [],
                    "current_task": None,
                    "queue_state": "queue-empty",
                    "started_at": "2026-12-14T01:00:00.000Z",
                    "idle_reason": None,
                },
            }
        )
        self.assertEqual(relay["model"], "rotation (2 models)")
        self.assertEqual(relay["provider"], "9Router")
        self.assertEqual(
            relay["model_rotation"],
            ["9router/nvidia/nemotron-3-ultra-550b-a55b", "9router/openrouter/meta/muse-ember-1.1:free"],
        )

    def test_aggregate_hives(self) -> None:
        relays = [
            {
                "subscriptions": [
                    {"hive": "https://h1.example/ws", "readiness": "connected", "queue_state": "working", "actionable_items": 3},
                    {"hive": "https://h2.example/ws", "readiness": "discovery-unavailable", "queue_state": None},
                ]
            },
            {
                "subscriptions": [
                    {"hive": "https://h1.example/ws", "readiness": "connected", "queue_state": "no-match", "actionable_items": 1},
                    {"hive": "https://h2.example/ws", "readiness": "connected", "queue_state": "queue-empty"},
                ]
            },
        ]
        hives = aggregate_hives(relays, {"h1.example": "Hive One (org)"})
        self.assertEqual(len(hives), 2)
        self.assertEqual(hives[0]["name"], "Hive One (org)")
        self.assertTrue(hives[0]["healthy"])
        self.assertEqual(hives[0]["actionable_items"], 3)
        self.assertFalse(hives[1]["healthy"])
        self.assertEqual(hives[1]["issues"], {"discovery-unavailable": 1})

    def test_last_known_hives_hold_total_discovery_flap(self) -> None:
        previous = [
            {
                "rank": 1,
                "name": "Hive One (org)",
                "host": "h1.example",
                "connected": 2,
                "total": 2,
                "healthy": True,
                "issues": {},
                "queues": [{"state": "no-match", "count": 2}],
                "actionable_items": 3,
            }
        ]
        relays = [
            {
                "subscriptions": [
                    {"hive": "https://h1.example/ws", "readiness": "discovery-unavailable", "queue_state": "working"},
                    {"hive": "https://h1.example/ws", "readiness": "discovery-unavailable", "queue_state": "no-match"},
                ]
            }
        ]
        hives = _apply_last_known_hive_stats(aggregate_hives(relays, {}), previous)
        self.assertEqual(hives[0]["connected"], 2)
        self.assertEqual(hives[0]["total"], 2)
        self.assertFalse(hives[0]["healthy"])
        self.assertEqual(hives[0]["issues"], {"discovery-unavailable": 2})
        self.assertEqual(hives[0]["queues"], [{"state": "no-match", "count": 2}])
        self.assertEqual(hives[0]["actionable_items"], 3)

    def test_last_known_hives_partial_flap_and_no_previous_unchanged(self) -> None:
        previous = [
            {
                "rank": 1,
                "name": "Hive One (org)",
                "host": "h1.example",
                "connected": 2,
                "total": 2,
                "healthy": True,
                "issues": {},
                "queues": [{"state": "no-match", "count": 2}],
                "actionable_items": 3,
            }
        ]
        partial = [
            {
                "subscriptions": [
                    {"hive": "https://h1.example/ws", "readiness": "connected", "queue_state": "working"},
                    {"hive": "https://h1.example/ws", "readiness": "discovery-unavailable", "queue_state": None},
                ]
            }
        ]
        hives = _apply_last_known_hive_stats(aggregate_hives(partial, {}), previous)
        self.assertEqual(hives[0]["connected"], 1)
        self.assertEqual(hives[0]["issues"], {"discovery-unavailable": 1})

        down = _apply_last_known_hive_stats(aggregate_hives(partial, {}), None)
        self.assertEqual(down[0]["connected"], 1)
        flat = _apply_last_known_hive_stats(
            aggregate_hives(
                [{"subscriptions": [{"hive": "https://h1.example/ws", "readiness": "discovery-unavailable", "queue_state": None}]}],
                {},
            ),
            [{"host": "h1.example", "connected": 0, "queues": [], "actionable_items": None}],
        )
        self.assertEqual(flat[0]["connected"], 0)

    def test_resolve_task_github_status(self) -> None:
        prs = [
            {"repo": "repires/ohio", "ref": "repires/ohio#2", "url": "https://github.com/repires/ohio/pull/2", "state": "draft", "draft": True, "referenced_issues": [163], "created_at": "2026-12-14T02:01:00Z"},
            {"repo": "repires/app", "ref": "repires/app#9", "url": "https://github.com/repires/app/pull/9", "state": "merged", "draft": False, "referenced_issues": [50], "created_at": "2026-12-14T03:01:00Z"},
        ]
        r_draft = resolve_task_github_status({"repo": "tuna-os/ohio", "number": 163, "kind": "issue", "outcome": "success", "ended_at": "2026-12-14T02:00:00Z"}, prs)
        self.assertEqual(r_draft["gh_status"], "pr_draft")
        self.assertEqual(r_draft["pr_ref"], "repires/ohio#2")

        r_merged = resolve_task_github_status({"repo": "org/app", "number": 50, "kind": "issue", "outcome": "success", "ended_at": "2026-12-14T03:00:00Z"}, prs)
        self.assertEqual(r_merged["gh_status"], "pr_merged")

        r_comment = resolve_task_github_status({"repo": "org/other", "number": 1, "kind": "issue", "outcome": "success", "ended_at": "2026-12-14T03:00:00Z"}, prs)
        self.assertEqual(r_comment["gh_status"], "comment")

        r_cancel = resolve_task_github_status({"repo": "org/other", "number": 2, "kind": "issue", "outcome": "cancelled", "ended_at": "2026-12-14T03:00:00Z"}, prs)
        self.assertEqual(r_cancel["gh_status"], "cancelled")

    def test_compute_work_done_windows(self) -> None:
        now = dt.datetime(2026, 12, 14, 4, 0, 0, tzinfo=dt.timezone.utc)
        runs = [
            {"outcome": "success", "ended_at": "2026-12-14T02:00:00Z"},   # within 24h
            {"outcome": "failure", "ended_at": "2026-12-11T02:00:00Z"},   # within 7d
            {"outcome": "success", "ended_at": "2026-11-25T02:00:00Z"},   # within 30d
            {"outcome": "success", "ended_at": "2026-10-01T02:00:00Z"},   # all only
        ]
        prs = [
            {"state": "open", "created_at": "2026-12-14T01:00:00Z"},
            {"state": "merged", "created_at": "2026-12-10T01:00:00Z"},
            {"state": "closed", "created_at": "2026-11-01T01:00:00Z"},
        ]
        wd = compute_work_done(runs, prs, {"24h": {"requests": 10, "tokens": 5000}}, now=now)
        self.assertEqual(wd["24h"]["tasks_total"], 1)
        self.assertEqual(wd["24h"]["prs_total"], 1)
        self.assertEqual(wd["24h"]["llm_requests"], 10)
        self.assertEqual(wd["7d"]["tasks_total"], 2)
        self.assertEqual(wd["7d"]["prs_total"], 2)
        self.assertEqual(wd["30d"]["tasks_total"], 3)
        self.assertEqual(wd["all"]["tasks_total"], 4)
        self.assertEqual(wd["all"]["prs_total"], 3)
        self.assertEqual(wd["today"]["tasks_total"], 1)
        self.assertEqual(wd["today"]["prs_total"], 1)
        self.assertEqual(wd["60d"]["tasks_total"], 3)
        self.assertEqual(wd["60d"]["prs_total"], 3)

    def test_attribute_task_models_exact_and_window(self) -> None:
        t0 = dt.datetime(2026, 12, 14, 2, 0, 0, tzinfo=dt.timezone.utc).timestamp()
        usage_rows = [
            (t0 + 10, "openrouter/meta/muse-ember-1.1:free", "key-r1", 1000),
            (t0 + 20, "nvidia/poolside/laguna-xs-2.1", "key-r2", 2000),
            (t0 + 30, "openrouter/meta/muse-ember-1.1:free", "key-r1", 1500),
        ]
        # Exact attribution via dedicated relay key
        exact = attribute_task_models(
            usage_rows,
            {"key-r1": "hive-omp-relay-1"},
            "hive-omp-relay-1",
            "2026-12-14T02:00:00Z",
            "2026-12-14T02:01:00Z",
        )
        self.assertEqual(exact["attribution"], "exact")
        self.assertEqual(exact["primary_model"], "openrouter/meta/muse-ember-1.1:free")
        self.assertEqual(exact["llm_calls"], 2)
        self.assertEqual(exact["llm_tokens"], 2500)

        # Window attribution when relay shares default key
        win = attribute_task_models(
            usage_rows,
            {"key-r1": "Default Key"},
            "hive-omp-relay-9",
            "2026-12-14T02:00:00Z",
            "2026-12-14T02:01:00Z",
        )
        self.assertEqual(win["attribution"], "window")
        self.assertEqual(win["primary_model"], "openrouter/meta/muse-ember-1.1:free")
        self.assertEqual(win["llm_calls"], 3)

    def test_attribute_window_prefers_declared_alias_over_pool_top(self) -> None:
        t0 = dt.datetime(2026, 12, 14, 2, 0, 0, tzinfo=dt.timezone.utc).timestamp()
        rows = [
            (t0 + 60, "openrouter/meta/muse-ember-1.1:free", "k-other", 100),
            (t0 + 120, "openrouter/meta/muse-ember-1.1:free", "k-other", 100),
            (t0 + 180, "nvidia/poolside/laguna-xs-2.1", "k-other", 50),
        ]
        win = attribute_task_models(
            rows,
            {"k-other": "Default Key"},
            "hive-omp-relay-9",
            "2026-12-14T02:00:00Z",
            "2026-12-14T02:04:00Z",
            fallback_model="9router/hive-free",
        )
        self.assertEqual(win["attribution"], "window")
        self.assertEqual(win["primary_model"], "9router/hive-free")
        self.assertEqual(win["models"][0]["id"], "openrouter/meta/muse-ember-1.1:free")
        self.assertEqual(win["llm_calls"], 3)

    def test_attribute_resolved_model_takes_precedence(self) -> None:
        t0 = dt.datetime(2026, 12, 14, 2, 0, 0, tzinfo=dt.timezone.utc).timestamp()
        rows = [(t0 + 60, "openrouter/meta/muse-ember-1.1:free", "k-other", 100)]
        res = attribute_task_models(
            rows,
            {"k-other": "Default Key"},
            "hive-omp-relay-9",
            "2026-12-14T02:00:00Z",
            "2026-12-14T02:01:00Z",
            fallback_model="9router/hive-free",
            resolved_model="anthropic/claude-sonnet-5-5",
        )
        self.assertEqual(res["attribution"], "resolved")
        self.assertEqual(res["primary_model"], "anthropic/claude-sonnet-5-5")
        self.assertEqual(res["models"][0]["id"], "anthropic/claude-sonnet-5-5")

    def test_attribute_resolved_exact_keeps_all_models_and_summed_calls(self) -> None:
        t0 = dt.datetime(2026, 12, 14, 2, 0, 0, tzinfo=dt.timezone.utc).timestamp()
        rows = [
            (t0 + 60, "anthropic/claude-sonnet-5-5", "k-relay1", 100),
            (t0 + 120, "anthropic/claude-sonnet-5-5", "k-relay1", 100),
            (t0 + 180, "nvidia/poolside/laguna-xs-2.1", "k-relay1", 50),
            (t0 + 240, "nvidia/poolside/laguna-xs-2.1", "k-relay1", 50),
            (t0 + 300, "nvidia/poolside/laguna-xs-2.1", "k-relay1", 50),
        ]
        res = attribute_task_models(
            rows,
            {"k-relay1": "hive-omp-relay-1"},
            "hive-omp-relay-1",
            "2026-12-14T02:00:00Z",
            "2026-12-14T02:06:00Z",
            resolved_model="anthropic/claude-sonnet-5-5",
        )
        self.assertEqual(res["attribution"], "resolved")
        self.assertEqual(res["call_scope"], "exact")
        self.assertEqual(res["primary_model"], "anthropic/claude-sonnet-5-5")
        self.assertEqual(res["llm_calls"], 5)
        self.assertEqual({m["id"] for m in res["models"]}, {"anthropic/claude-sonnet-5-5", "nvidia/poolside/laguna-xs-2.1"})

    def test_attribute_pr_models_matches_task_and_falls_back_to_window(self) -> None:
        runs = [
            {
                "relay": "hive-omp-relay-5",
                "repo": "tuna-os/ohio",
                "ended_at": "2026-12-14T02:00:00Z",
                "primary_model": "nvidia/poolside/laguna-xs-2.1",
                "models": [{"id": "nvidia/poolside/laguna-xs-2.1", "calls": 4, "tokens": 5000}],
                "model_attribution": "exact",
            }
        ]
        # Fork repo repires/ohio matches upstream tuna-os/ohio within 2m
        matched = attribute_pr_models(
            {"repo": "repires/ohio", "created_at": "2026-12-14T02:02:00Z"},
            runs,
            [],
            {},
        )
        self.assertEqual(matched["primary_model"], "nvidia/poolside/laguna-xs-2.1")
        self.assertEqual(matched["relay"], "hive-omp-relay-5")

        # Older PR falls back to 15m usageHistory window
        t_pr = dt.datetime(2026, 12, 13, 12, 0, 0, tzinfo=dt.timezone.utc).timestamp()
        fallback = attribute_pr_models(
            {"repo": "repires/other", "created_at": "2026-12-13T12:00:00Z"},
            runs,
            [(t_pr - 60, "openrouter/meta/muse-ember-1.1:free", "k", 900)],
            {},
        )
        self.assertEqual(fallback["primary_model"], "openrouter/meta/muse-ember-1.1:free")
        self.assertEqual(fallback["attribution"], "window")


def _usage_con(rows: list[tuple]) -> sqlite3.Connection:
    con = sqlite3.connect(":memory:")
    con.execute(
        "CREATE TABLE usageHistory (timestamp TEXT, provider TEXT, model TEXT, "
        "promptTokens INTEGER, completionTokens INTEGER, cost REAL, tokens TEXT)"
    )
    con.executemany("INSERT INTO usageHistory VALUES (?,?,?,?,?,?,?)", rows)
    return con


class TestUsageQueries(unittest.TestCase):
    NOW = dt.datetime(2026, 12, 14, 12, 0, 0, tzinfo=dt.timezone.utc)

    def test_query_llm_windows(self) -> None:
        con = _usage_con(
            [
                ("2026-12-14T01:00:00.000Z", "nvidia", "m/a", 100, 50, 1.5, '{"cached_tokens": 10}'),
                ("2026-12-14T00:00:00.000Z", "nvidia", "m/a", 1, 1, 0.1, "{}"),
                ("2026-12-13T13:00:00.000Z", "nvidia", "m/a", 200, 20, 2.5, "{}"),
                ("2026-12-11T12:00:00.000Z", "nvidia", "m/a", 300, 30, 3.0, "{}"),
                ("2026-11-04T12:00:00.000Z", "nvidia", "m/a", 400, 40, 4.0, "{}"),
                ("2026-10-05T12:00:00.000Z", "nvidia", "m/a", 500, 50, 5.0, "{}"),
            ]
        )
        w = query_llm_windows(con, self.NOW)
        self.assertEqual(w["today"], {"requests": 2, "input_tokens": 101, "cached_tokens": 10, "output_tokens": 51, "tokens": 152, "est_cost": 1.6})
        self.assertEqual(w["24h"]["requests"], 3)
        self.assertEqual(w["24h"]["input_tokens"], 301)
        self.assertEqual(w["7d"]["requests"], 4)
        self.assertEqual(w["30d"]["requests"], 4)
        self.assertEqual(w["60d"]["requests"], 5)
        self.assertEqual(w["all"]["requests"], 6)
        self.assertEqual(w["all"]["input_tokens"], 1501)
        self.assertEqual(w["all"]["est_cost"], 16.1)

    def test_query_model_usage_combo_scoped(self) -> None:
        con = _usage_con(
            [
                ("2026-12-14T11:30:00.000Z", "openrouter", "meta/muse-ember-1.1:free", 100, 50, 0.5, "{}"),
                ("2026-12-14T11:00:00.000Z", "openrouter", "meta/muse-ember-1.1:free", 100, 50, 0.5, "{}"),
                ("2026-12-14T09:00:00.000Z", "openrouter", "meta/muse-ember-1.1:free", 10, 10, 0.1, "{}"),
                ("2026-12-14T10:00:00.000Z", "nvidia", "poolside/laguna-xs-2.1", 20, 5, 0.2, "{}"),
                ("2026-12-13T10:00:00.000Z", "nvidia", "poolside/laguna-xs-2.1", 999, 999, 9.9, "{}"),
                ("2026-12-14T11:45:00.000Z", "nvidia", "other/model", 5, 5, 0.05, "{}"),
            ]
        )
        rows = query_model_usage(
            con,
            ["openrouter/meta/muse-ember-1.1:free", "nvidia/poolside/laguna-xs-2.1", "nvidia/absent/model"],
            self.NOW,
        )
        self.assertEqual([r["id"] for r in rows], ["openrouter/meta/muse-ember-1.1:free", "nvidia/poolside/laguna-xs-2.1", "nvidia/absent/model"])
        muse = rows[0]
        self.assertEqual(muse["provider"], "openrouter")
        self.assertEqual(muse["requests"]["24h"], 3)
        self.assertEqual(muse["requests"]["today"], 3)
        self.assertEqual(muse["requests"]["all"], 3)
        self.assertEqual(muse["requests_1h"], 2)
        self.assertEqual(muse["tokens"]["24h"], 320)
        self.assertEqual(muse["cost"]["24h"], 1.1)
        self.assertEqual(muse["last_seen"], "2026-12-14T11:30:00.000Z")
        laguna = rows[1]
        self.assertEqual(laguna["requests"]["24h"], 1)
        self.assertEqual(laguna["requests"]["today"], 1)
        self.assertEqual(laguna["requests"]["7d"], 2)
        self.assertEqual(laguna["requests"]["all"], 2)
        self.assertEqual(rows[2]["requests"]["all"], 0)
        self.assertEqual(rows[2]["tokens"]["60d"], 0)
        self.assertIsNone(rows[2]["last_seen"])

        unscoped = query_model_usage(con, [], self.NOW)
        self.assertIn("nvidia/other/model", [r["id"] for r in unscoped])


class TestUsageIndexAndSnapshotShape(unittest.TestCase):
    def _rows(self):
        base = dt.datetime(2026, 12, 14, 10, 0, 0, tzinfo=dt.timezone.utc).timestamp()
        return [
            (base + 60, "prov/model-a", "k-relay1", 100),
            (base + 120, "prov/model-b", "k-other", 50),
            (base + 180, "prov/model-a", "k-relay1", 100),
        ]

    def test_index_matches_legacy_attribution(self) -> None:
        rows = self._rows()
        keymap = {"k-relay1": "hive-omp-relay-1"}
        idx = build_usage_index(rows, keymap)
        start = dt.datetime(2026, 12, 14, 10, 0, 0, tzinfo=dt.timezone.utc).isoformat()
        end = dt.datetime(2026, 12, 14, 10, 10, 0, tzinfo=dt.timezone.utc).isoformat()
        legacy = attribute_task_models(rows, keymap, "hive-omp-relay-1", start, end)
        indexed = attribute_task_models(rows, keymap, "hive-omp-relay-1", start, end, index=idx)
        self.assertEqual(indexed, legacy)
        self.assertEqual(indexed["attribution"], "exact")

    def test_refresh_snapshot_shape_and_exact_only_tallies(self) -> None:
        usage = [
            (dt.datetime(2026, 12, 14, 10, 1, tzinfo=dt.timezone.utc).timestamp(), "prov/model-a", "k-relay1", 100),
            (dt.datetime(2026, 12, 14, 10, 2, tzinfo=dt.timezone.utc).timestamp(), "prov/model-a", "k-relay1", 100),
            (dt.datetime(2026, 12, 14, 10, 3, tzinfo=dt.timezone.utc).timestamp(), "prov/model-b", "k-other", 50),
            (dt.datetime(2026, 12, 14, 11, 3, tzinfo=dt.timezone.utc).timestamp(), "prov/model-b", "k-other", 50),
        ]
        raw_relay = {
            "session": "hive-omp-relay-1",
            "runtime": "Docker",
            "ok": True,
            "status": {
                "subscriptions": [],
                "current_task": {
                    "repository": "o/r",
                    "issue": 9,
                    "started_at": "2026-12-14T10:00:00Z",
                },
            },
            "env": {"AGENT_BACKEND": "OMP", "AGENT_MODEL": "9router/hive-free"},
            "subagents": 0,
            "has_tmux": True,
            "activity": [
                {"outcome": "success", "kind": "issue", "repo": "o/r", "number": 1,
                 "started_at": "2026-12-14T10:00:00Z", "ended_at": "2026-12-14T10:10:00Z", "model": ""},
                {"outcome": "failure", "kind": "issue", "repo": "o/r", "number": 2,
                 "started_at": "2026-12-14T11:00:00Z", "ended_at": "2026-12-14T11:10:00Z", "model": ""},
            ],
        }
        collector = Collector(Config())
        with (
            patch.object(Collector, "_discover_docker_relays", return_value=[("hive-omp-relay-1", "running")]),
            patch.object(Collector, "_probe_docker_relay", return_value=raw_relay),
            patch.object(Collector, "_fetch_registry", return_value={}),
            patch.object(Collector, "_fetch_prs", return_value=([], None)),
            patch.object(
                Collector,
                "_collect_9router",
                return_value={
                    "healthy": True,
                    "telemetry": {"models": [{"id": "prov/model-a"}, {"id": "prov/model-b"}]},
                    "llm_windows": {},
                    "_usage_rows": usage,
                    "_key_to_relay": {"k-relay1": "hive-omp-relay-1", "k-other": "Default Key"},
                },
            ),
        ):
            snap = collector.refresh_now(force_prs=True)

        self.assertEqual(set(snap["sources"]), {"docker_relays", "hive_registry", "github_prs", "ninerouter_db", "ninerouter_gateway", "hub_runs", "effective_models", "hub_policies", "hub_auth"})
        self.assertEqual(snap["sources"]["hub_runs"], "skipped")
        self.assertEqual(snap["sources"]["effective_models"], "skipped")
        self.assertEqual(snap["sources"]["hub_auth"], "unknown")
        self.assertEqual(snap["hub_auth"], {"checked": False, "revoked": [], "omitted": []})
        self.assertEqual(set(snap["pr_kpi"]), {"24h", "7d"})
        self.assertEqual(set(snap["model_floor"]), {"models", "hubs_ok", "hubs_total", "hubs", "excluded_hubs", "plan_generated_at"})
        self.assertEqual(snap["model_floor"]["models"], ["9router/hive-free"])
        self.assertEqual(set(snap["quality"]["windows"]), {"today", "24h", "7d", "30d", "60d", "all"})
        self.assertEqual(snap["quality"]["windows"]["all"]["runs"], 2)
        self.assertEqual(snap["quality"]["hub_runs"], 0)
        self.assertEqual(set(snap["quality"]["culprits"]), {"today", "24h", "7d", "all"})
        self.assertIn("hints", snap["quality"]["culprits"]["all"])
        self.assertNotIn("groups", snap["prs"])
        self.assertNotIn("successes", snap["tasks"])
        self.assertNotIn("failures", snap["tasks"])
        self.assertEqual(len(snap["tasks"]["all"]), 2)
        for task in snap["tasks"]["all"]:
            self.assertNotIn("started_at", task)
            for m in task["models"]:
                self.assertEqual(set(m), {"id", "calls"})

        models = {m["id"]: m for m in snap["ninerouter"]["telemetry"]["models"]}
        self.assertEqual(models["prov/model-a"]["tasks_ok"], 1)
        self.assertEqual(models["prov/model-b"]["tasks_ok"], 0)
        self.assertEqual(models["prov/model-b"]["tasks_fail"], 0)
        self.assertEqual(
            set(snap["concurrency"]),
            {"coverage_start", "coverage_end", "bucket_seconds", "series", "windows", "current"},
        )
        # 2 completed activity intervals + 1 currently-running task.
        self.assertEqual(snap["concurrency"]["windows"]["all"]["tasks"], 3)
        self.assertEqual(snap["concurrency"]["current"]["working"], 1)


    def test_refresh_attaches_subagent_totals_to_tasks(self) -> None:
        raw_relay = {
            "session": "hive-omp-relay-1",
            "runtime": "Docker",
            "ok": True,
            "status": {
                "subscriptions": [],
                "current_task": {
                    "repository": "github/o/r",
                    "issue": 9,
                    "started_at": "2026-12-14T12:00:00Z",
                },
            },
            "env": {"AGENT_BACKEND": "omp", "AGENT_MODEL": "9router/hive-free"},
            "subagents": 1,
            "has_tmux": True,
            "sessions": [
                {"started_at": "2026-12-14T09:54:34Z", "ended_at": "2026-12-14T10:10:00Z", "subagents": 2, "subagents_running": 0},
                {"started_at": "2026-12-14T11:58:00Z", "ended_at": "2026-12-14T12:05:00Z", "subagents": 3, "subagents_running": 1},
            ],
            "activity": [
                {"outcome": "success", "kind": "issue", "repo": "o/r", "number": 1,
                 "started_at": "2026-12-14T10:00:00Z", "ended_at": "2026-12-14T10:10:00Z", "model": ""},
                {"outcome": "failure", "kind": "issue", "repo": "o/r", "number": 2,
                 "started_at": "2026-12-14T11:00:00Z", "ended_at": "2026-12-14T11:10:00Z", "model": ""},
            ],
        }
        collector = Collector(Config())
        with (
            patch.object(Collector, "_discover_docker_relays", return_value=[("hive-omp-relay-1", "running")]),
            patch.object(Collector, "_probe_docker_relay", return_value=raw_relay),
            patch.object(Collector, "_fetch_registry", return_value={}),
            patch.object(Collector, "_fetch_prs", return_value=([], None)),
            patch.object(
                Collector,
                "_collect_9router",
                return_value={"healthy": True, "telemetry": {"models": []}, "llm_windows": {}, "_usage_rows": [], "_key_to_relay": {}},
            ),
        ):
            snap = collector.refresh_now(force_prs=True)

        by_number = {t["number"]: t for t in snap["tasks"]["all"]}
        self.assertEqual(by_number[1]["subagents"], 2)
        self.assertEqual(by_number[2]["subagents"], 0)
        relay = snap["relays"][0]
        self.assertEqual(relay["task"]["subagents"], 3)
        self.assertEqual(relay["subagents"], 1)
        self.assertEqual(snap["summary"]["subagents"], 1)


class TestUsageTimeseries(unittest.TestCase):
    NOW = dt.datetime(2026, 12, 14, 12, 30, 0, tzinfo=dt.timezone.utc)

    def test_query_usage_timeseries(self) -> None:
        con = _usage_con(
            [
                ("2026-12-14T11:15:00.000Z", "nvidia", "m/a", 100, 50, 1.0, "{}"),
                ("2026-12-14T11:45:00.000Z", "nvidia", "m/a", 10, 5, 0.5, "{}"),
                ("2026-12-14T10:05:00.000Z", "nvidia", "m/a", 20, 5, 0.2, "{}"),
                ("2026-12-12T23:59:00.000Z", "nvidia", "m/a", 7, 3, 0.1, "{}"),
                ("2026-10-01T00:00:00.000Z", "nvidia", "m/a", 999, 999, 9.0, "{}"),
            ]
        )
        ts = query_usage_timeseries(con, self.NOW)
        hourly = {b["t"]: b for b in ts["hourly"]}
        self.assertEqual(hourly["2026-12-14T11:00:00.000Z"], {"t": "2026-12-14T11:00:00.000Z", "requests": 2, "tokens": 165, "est_cost": 1.5})
        self.assertEqual(hourly["2026-12-14T10:00:00.000Z"]["requests"], 1)
        self.assertEqual(len(ts["hourly"]), 48)
        self.assertEqual(ts["hourly"][-1]["t"], "2026-12-14T12:00:00.000Z")
        daily = {b["t"]: b for b in ts["daily"]}
        self.assertEqual(daily["2026-12-14"]["requests"], 3)
        self.assertEqual(daily["2026-12-12"]["tokens"], 10)
        self.assertNotIn("2026-10-01", daily)
        self.assertEqual(len(ts["daily"]), 60)


class Test9RouterHealthProbe(unittest.TestCase):
    def _ok_response(self):
        from unittest.mock import MagicMock

        ctx = MagicMock()
        ctx.__enter__.return_value.read.return_value = b'{"ok":true}'
        return ctx

    def test_retries_then_succeeds(self) -> None:
        collector = Collector(Config())
        with (
            patch(
                "app.collector.urllib.request.urlopen",
                side_effect=[TimeoutError(), self._ok_response()],
            ) as urlopen,
            patch("app.collector.time.sleep") as sleep,
        ):
            healthy, status, latency = collector._probe_9router_health()
        self.assertTrue(healthy)
        self.assertEqual(status, "ok")
        self.assertIsInstance(latency, int)
        self.assertEqual(urlopen.call_count, 2)
        self.assertEqual(urlopen.call_args_list[0].kwargs["timeout"], 5)
        sleep.assert_called_once_with(0.5)

    def test_all_attempts_fail_reports_last_error_type(self) -> None:
        import urllib.error

        collector = Collector(Config())
        err = urllib.error.URLError("connection refused")
        with (
            patch(
                "app.collector.urllib.request.urlopen",
                side_effect=[err, err, err],
            ) as urlopen,
            patch("app.collector.time.sleep"),
        ):
            healthy, status, latency = collector._probe_9router_health()
        self.assertFalse(healthy)
        self.assertEqual(status, "URLError")
        self.assertIsNone(latency)
        self.assertEqual(urlopen.call_count, 3)


class TestFetchPrsRetries(unittest.TestCase):
    def _ok_response(self, body: bytes):
        from unittest.mock import MagicMock

        ctx = MagicMock()
        ctx.__enter__.return_value.read.return_value = body
        return ctx

    def _collector(self) -> Collector:
        return Collector(Config(github_author="repires", pr_poll_interval_seconds=60))

    def test_transient_urlerror_retries_then_succeeds(self) -> None:
        import urllib.error

        collector = self._collector()
        with (
            patch(
                "app.collector.urllib.request.urlopen",
                side_effect=[
                    urllib.error.URLError("timed out"),
                    self._ok_response(b'{"items": []}'),
                    self._ok_response(b"[]"),
                ],
            ) as urlopen,
            patch("app.collector.time.sleep") as sleep,
        ):
            items, error = collector._fetch_prs()
        self.assertEqual(items, [])
        self.assertIsNone(error)
        self.assertEqual(urlopen.call_count, 3)
        sleep.assert_called_once_with(0.5)

    def test_persistent_urlerror_reports_reason_and_retries_soon(self) -> None:
        import urllib.error

        collector = self._collector()
        err = urllib.error.URLError("timed out")
        with (
            patch(
                "app.collector.urllib.request.urlopen",
                side_effect=[err, err, err],
            ) as urlopen,
            patch("app.collector.time.sleep"),
        ):
            _, error = collector._fetch_prs()
            self.assertEqual(error, "GitHub API error: URLError: timed out")
            self.assertEqual(urlopen.call_count, 3)
            # Failure is cached only briefly: an unforced call right away
            # does not hit GitHub again (and events are skipped), but the
            # next attempt comes due within 15s, not a full PR poll later.
            _, error2 = collector._fetch_prs()
            self.assertEqual(urlopen.call_count, 3)
            self.assertEqual(error2, error)
            self.assertGreater(collector._prs_next_attempt_at, time.monotonic())
            self.assertLessEqual(collector._prs_next_attempt_at - time.monotonic(), 15)

    def test_http_403_is_not_retried(self) -> None:
        import urllib.error

        collector = self._collector()
        err = urllib.error.HTTPError(
            "https://api.github.com/search/issues", 403, "Forbidden", None, None
        )
        with patch(
            "app.collector.urllib.request.urlopen", side_effect=[err]
        ) as urlopen:
            _, error = collector._fetch_prs()
        self.assertEqual(error, "GitHub API error: HTTPError 403")
        self.assertEqual(urlopen.call_count, 1)

    def test_events_pagination_reaches_comment_events(self) -> None:
        import json as json_mod

        comment_ev = {
            "type": "IssueCommentEvent",
            "repo": {"name": "o/r"},
            "created_at": "2026-12-14T00:05:00Z",
            "payload": {
                "issue": {"number": 7, "title": "t", "html_url": "https://github.com/o/r/issues/7"},
                "comment": {"html_url": "https://github.com/o/r/issues/7#issuecomment-1"},
            },
        }
        page1 = json_mod.dumps([{"type": "CreateEvent"}] * 100).encode()
        page2 = json_mod.dumps([comment_ev]).encode()
        collector = self._collector()
        with patch(
            "app.collector.urllib.request.urlopen",
            side_effect=[
                self._ok_response(b'{"items": []}'),
                self._ok_response(page1),
                self._ok_response(page2),
            ],
        ) as urlopen:
            collector._fetch_prs()
        self.assertEqual(urlopen.call_count, 3)
        self.assertEqual(len(collector._gh_comments), 1)
        self.assertEqual(collector._gh_comments[0]["number"], 7)
        self.assertEqual(collector._gh_comments[0]["kind"], "issue_comment")

    def test_events_fetch_throttled(self) -> None:
        collector = self._collector()
        with patch(
            "app.collector.urllib.request.urlopen",
            side_effect=[
                self._ok_response(b'{"items": []}'),
                self._ok_response(b"[]"),
                self._ok_response(b'{"items": []}'),
            ],
        ) as urlopen:
            collector._fetch_prs()
            self.assertEqual(urlopen.call_count, 2)
            # Forced refresh re-runs the PR search but skips the events call.
            collector._fetch_prs(force=True)
            self.assertEqual(urlopen.call_count, 3)


class TestSubagentsForWindow(unittest.TestCase):
    def test_matches_session_that_started_before_task_window(self) -> None:
        # Relay-14 pattern: the OMP parent session was created ~9.5m before
        # the task's started_at (idle in-session wait) but covers the window.
        sessions = [
            {"started_at": "2026-12-14T00:54:34.271Z", "ended_at": "2026-12-14T01:34:13.122Z", "subagents": 1, "subagents_running": 0}
        ]
        self.assertEqual(
            subagents_for_window(sessions, "2026-12-14T01:04:03.554Z", "2026-12-14T01:34:13.723Z"),
            1,
        )

    def test_no_overlap_returns_zero(self) -> None:
        sessions = [
            {"started_at": "2026-12-14T10:00:00Z", "ended_at": "2026-12-14T10:10:00Z", "subagents": 4}
        ]
        self.assertEqual(subagents_for_window(sessions, "2026-12-14T11:00:00Z", "2026-12-14T11:10:00Z"), 0)
        self.assertEqual(subagents_for_window([], "2026-12-14T11:00:00Z", "2026-12-14T11:10:00Z"), 0)

    def test_picks_greatest_overlap(self) -> None:
        sessions = [
            {"started_at": "2026-12-14T10:00:00Z", "ended_at": "2026-12-14T10:06:00Z", "subagents": 5},
            {"started_at": "2026-12-14T10:05:00Z", "ended_at": "2026-12-14T10:20:00Z", "subagents": 2},
        ]
        self.assertEqual(
            subagents_for_window(sessions, "2026-12-14T10:05:00Z", "2026-12-14T10:20:00Z"),
            2,
        )

    def test_open_ended_window_uses_session_interval(self) -> None:
        sessions = [
            {"started_at": "2026-12-14T10:00:00Z", "ended_at": "2026-12-14T10:30:00Z", "subagents": 3}
        ]
        self.assertEqual(subagents_for_window(sessions, "2026-12-14T10:10:00Z", None), 3)

    def test_bad_timestamps_ignored(self) -> None:
        sessions = [{"started_at": "not-a-date", "ended_at": "also-bad", "subagents": 7}]
        self.assertEqual(subagents_for_window(sessions, "2026-12-14T10:10:00Z", None), 0)
        self.assertEqual(subagents_for_window(sessions, "garbage", None), 0)


class TestComputeConcurrency(unittest.TestCase):
    @staticmethod
    def _t(hour: int, minute: int = 0) -> dt.datetime:
        return dt.datetime(2026, 12, 15, hour, minute, tzinfo=dt.timezone.utc)

    def _overlapping(self):
        return [
            (self._t(10), self._t(11), "hive-a"),
            (self._t(10, 30), self._t(11, 30), "hive-a"),
            (self._t(10, 45), self._t(11, 15), "hive-b"),
        ]

    def test_peak_mean_percentiles_and_hives(self) -> None:
        out = compute_concurrency(
            self._overlapping(), now=self._t(12), relays_total=25, working=1, waiting=24
        )
        win = out["windows"]["all"]
        self.assertEqual(win["peak"], 3)
        self.assertEqual(win["peak_at"], "2026-12-15T10:45:00.000Z")
        self.assertEqual(win["mean"], 1.25)
        self.assertEqual(win["p50"], 1)
        self.assertEqual(win["p95"], 3)
        self.assertEqual(win["busy_pct"], 75.0)
        self.assertEqual(win["utilization_pct"], 5.0)
        self.assertEqual(win["spare_at_peak"], 22)
        self.assertEqual(win["peak_hives"], 2)
        self.assertEqual(win["mean_hives"], 1.0)
        self.assertEqual(win["tasks"], 3)
        self.assertFalse(win["truncated"])
        self.assertEqual(out["current"]["open"], 24)

    def test_back_to_back_tasks_do_not_overlap(self) -> None:
        out = compute_concurrency(
            [(self._t(10), self._t(11), "hive-a"), (self._t(11), self._t(12), "hive-b")],
            now=self._t(12),
            relays_total=4,
        )
        win = out["windows"]["all"]
        self.assertEqual(win["peak"], 1)
        self.assertEqual(win["mean"], 1.0)

    def test_series_buckets(self) -> None:
        out = compute_concurrency(self._overlapping(), now=self._t(12), relays_total=25)
        self.assertEqual(out["bucket_seconds"], 900)
        by_t = {b["t"]: b for b in out["series"]}
        self.assertEqual(by_t["2026-12-15T10:00:00.000Z"], {"t": "2026-12-15T10:00:00.000Z", "peak": 1, "avg": 1.0})
        self.assertEqual(by_t["2026-12-15T10:45:00.000Z"]["peak"], 3)
        self.assertEqual(by_t["2026-12-15T11:30:00.000Z"]["peak"], 0)

    def test_windows_truncated_to_coverage(self) -> None:
        out = compute_concurrency(
            [(self._t(10), self._t(11), "hive-a")],
            now=self._t(20),
            relays_total=4,
        )
        self.assertTrue(out["windows"]["24h"]["truncated"])
        self.assertEqual(out["windows"]["24h"]["peak"], 1)
        self.assertEqual(out["windows"]["today"]["tasks"], 1)
        later = compute_concurrency(
            [(self._t(10), self._t(11), "hive-a")],
            now=dt.datetime(2026, 12, 16, 12, tzinfo=dt.timezone.utc),
            relays_total=4,
        )
        self.assertEqual(later["windows"]["today"]["tasks"], 0)
        self.assertEqual(later["windows"]["today"]["peak"], 0)

    def test_saturation_against_fleet_size(self) -> None:
        out = compute_concurrency(self._overlapping(), now=self._t(12), relays_total=2)
        self.assertEqual(out["windows"]["all"]["saturated_pct"], 37.5)
        self.assertEqual(out["windows"]["all"]["spare_at_peak"], -1)

    def test_empty_and_degenerate_intervals(self) -> None:
        out = compute_concurrency([], now=self._t(12), relays_total=4)
        self.assertEqual(out["series"], [])
        self.assertIsNone(out["coverage_start"])
        self.assertEqual(out["windows"]["all"]["peak"], 0)
        self.assertEqual(out["windows"]["all"]["spare_at_peak"], 4)
        degenerate = compute_concurrency(
            [(self._t(11), self._t(11), "hive-a"), (self._t(10), self._t(13), "hive-a")],
            now=self._t(12),
            relays_total=4,
        )
        self.assertEqual(degenerate["windows"]["all"]["tasks"], 1)
        self.assertEqual(degenerate["windows"]["all"]["peak"], 1)


class TestComputeQuality(unittest.TestCase):
    @staticmethod
    def _t(hour: int, minute: int = 0) -> dt.datetime:
        return dt.datetime(2026, 12, 15, hour, minute, tzinfo=dt.timezone.utc)

    def _inputs(self, with_comment: bool = True):
        local = [
            {"task_id": "t1", "relay": "r1", "outcome": "success", "kind": "issue", "repo": "o/a", "number": 1,
             "started_at": self._t(9), "ended_at": self._t(10), "duration_sec": 3600, "matched_pr": False, "events": []},
            {"task_id": "t2", "relay": "r1", "outcome": "success", "kind": "issue", "repo": "o/b", "number": 2,
             "started_at": self._t(10), "ended_at": self._t(10) + dt.timedelta(seconds=90), "duration_sec": 90,
             "matched_pr": False, "events": ["stash_leftover"]},
            {"task_id": "t3", "relay": "r2", "outcome": "success", "kind": "issue", "repo": "o/c", "number": 3,
             "started_at": self._t(10), "ended_at": self._t(11), "duration_sec": 3600, "matched_pr": True, "events": []},
        ]
        hub = [
            {"task_id": "t1", "ts": "2026-12-15T10:00:00Z", "repo": "o/a", "number": 1, "outcome": "completed",
             "completion_signal": "chrome_idle", "verdict": "idle", "scenario": "idle_complete", "duration_s": 3600,
             "_hub_host": "school.example"},
            {"task_id": "t2", "ts": "2026-12-15T10:01:30Z", "repo": "o/b", "number": 2, "outcome": "completed",
             "completion_signal": "verdict", "verdict": "no_work_needed", "scenario": "verdict_complete",
             "duration_s": 90, "_hub_host": "school.example"},
            {"task_id": "t9", "ts": "2026-12-15T11:00:00Z", "repo": "o/z", "number": 9, "outcome": "abandoned",
             "abandon_cause": "disconnect", "scenario": "abandoned_disconnect", "duration_s": 600,
             "_hub_host": "reef.example"},
        ]
        comments = (
            [{"repo": "o/a", "number": 1, "created_at": self._t(10) + dt.timedelta(minutes=5)}] if with_comment else []
        )
        return local, hub, comments

    def test_classification_and_rates(self) -> None:
        local, hub, comments = self._inputs(with_comment=True)
        out = compute_quality(local, hub, comments, now=self._t(12), hubs_ok=2, hubs_total=2)
        win = out["windows"]["24h"]
        self.assertEqual(win["runs"], 4)
        self.assertEqual(win["hub_matched"], 3)
        self.assertEqual(win["concluded"], 3)
        self.assertEqual(win["concluded_rate"], 75.0)
        self.assertEqual(win["idle_complete"], 1)
        self.assertEqual(win["inconclusive"], 0)
        self.assertEqual(win["verified_pr"], 1)
        self.assertEqual(win["verified_comment"], 1)
        self.assertEqual(win["abandoned"], 1)
        self.assertEqual(win["fast_exit"], 1)
        self.assertEqual(win["stash_exit"], 1)
        self.assertEqual(win["median_duration_sec"], 2100.0)
        self.assertEqual(out["matched_local"], 2)
        self.assertEqual(out["hubs"][0]["name"], "school.example")
        self.assertEqual(out["hubs"][0]["inconclusive"], 1)
        self.assertEqual(out["relays"][0]["name"], "r1")
        self.assertEqual(out["relays"][0]["fast_exit"], 1)
        busy = out["relays"][0]["busy_24h"]
        self.assertEqual(len(busy), 24)
        self.assertEqual(busy[21], 1.0)
        self.assertGreater(sum(busy), 0.99)

    def test_idle_without_artifact_is_inconclusive(self) -> None:
        local, hub, comments = self._inputs(with_comment=False)
        out = compute_quality(local, hub, comments, now=self._t(12))
        win = out["windows"]["24h"]
        self.assertEqual(win["inconclusive"], 1)
        self.assertEqual(win["inconclusive_rate"], 25.0)
        self.assertEqual(win["concluded"], 2)
        self.assertEqual(win["verified_comment"], 0)

    def test_empty_inputs(self) -> None:
        out = compute_quality([], [], [], now=self._t(12))
        self.assertEqual(out["windows"]["all"]["runs"], 0)
        self.assertEqual(out["windows"]["all"]["concluded_rate"], 0.0)
        self.assertIsNone(out["coverage_start"])
        self.assertEqual(out["hubs"], [])
        self.assertEqual(out["relays"], [])


class TestFetchHubRuns(unittest.TestCase):
    def _ok_response(self, body: bytes):
        from unittest.mock import MagicMock

        ctx = MagicMock()
        ctx.__enter__.return_value.read.return_value = body
        return ctx

    def test_fetch_filters_author_and_throttles(self) -> None:
        import json as json_mod

        payload = {
            "runs": [
                {"task_id": "t1", "username": "repires", "repo": "o/a", "number": 1, "outcome": "completed",
                 "completion_signal": "chrome_idle", "verdict": "idle", "scenario": "idle_complete",
                 "ts": "2026-12-15T10:00:00Z", "duration_s": 3600, "pane_tail": "secret-ish tail"},
                {"task_id": "t2", "username": "someone-else", "repo": "o/b", "number": 2, "outcome": "failed",
                 "ts": "2026-12-15T10:00:00Z"},
            ]
        }
        collector = Collector(Config(github_author="repires"))
        with patch(
            "app.collector.urllib.request.urlopen",
            return_value=self._ok_response(json_mod.dumps(payload).encode()),
        ) as urlopen:
            runs = collector._fetch_hub_runs(["https://school.example"])
            self.assertEqual(len(runs), 1)
            self.assertEqual(runs[0]["task_id"], "t1")
            self.assertEqual(runs[0]["_hub_host"], "school.example")
            self.assertNotIn("pane_tail", runs[0])
            self.assertNotIn("username", runs[0])
            self.assertEqual(collector._hub_runs_ok, 1)
            self.assertEqual(collector._hub_runs_total, 1)
            req_url = urlopen.call_args[0][0].full_url
            self.assertIn("username=repires", req_url)
            again = collector._fetch_hub_runs(["https://school.example"])
            self.assertEqual(again, runs)
            self.assertEqual(urlopen.call_count, 1)

    def test_fetch_records_capped_hub(self) -> None:
        import json as json_mod

        rows = [{"task_id": f"t{i}", "username": "repires", "repo": "o/a", "number": i,
                 "ts": f"2026-12-15T{10 + i % 5:02d}:00:00Z"} for i in range(500)]
        rows[-1]["ts"] = "2026-12-13T00:48:38Z"
        collector = Collector(Config(github_author="repires"))
        with patch("app.collector.urllib.request.urlopen",
                   return_value=self._ok_response(json_mod.dumps({"runs": rows, "limit": 500, "returned": 500}).encode())):
            collector._fetch_hub_runs(["https://school.example"])
        self.assertEqual(collector._hub_runs_capped, {"school.example": "2026-12-13T00:48:38Z"})

    def test_fetch_skipped_without_author(self) -> None:
        collector = Collector(Config())
        with patch("app.collector.urllib.request.urlopen") as urlopen:
            self.assertEqual(collector._fetch_hub_runs(["https://school.example"]), [])
            urlopen.assert_not_called()

    def test_fetch_partial_failure_counts_ok(self) -> None:
        import json as json_mod
        import urllib.error

        def fake_urlopen(req, timeout=None):
            if "bad.example" in req.full_url:
                raise urllib.error.URLError("down")
            return self._ok_response(json_mod.dumps({"runs": []}).encode())

        collector = Collector(Config(github_author="repires"))
        with patch("app.collector.urllib.request.urlopen", side_effect=fake_urlopen):
            runs = collector._fetch_hub_runs(["https://bad.example", "https://good.example"])
        self.assertEqual(runs, [])
        self.assertEqual(collector._hub_runs_ok, 1)
        self.assertEqual(collector._hub_runs_total, 2)


class TestCulprits(unittest.TestCase):
    @staticmethod
    def _t(hour: int = 12) -> dt.datetime:
        return dt.datetime(2026, 12, 15, hour, tzinfo=dt.timezone.utc)

    def _hub_run(self, tid: str, **kw):
        base = {
            "task_id": tid, "ts": "2026-12-15T10:00:00Z", "repo": "o/a", "number": 1,
            "outcome": "completed", "duration_s": 600, "_hub_host": "h.example",
        }
        base.update(kw)
        return base

    def test_reason_taxonomy_and_dominant_hint(self) -> None:
        hub = []
        for i in range(6):
            hub.append(self._hub_run(f"f{i}", outcome="failed", failure_kind="environment",
                                     reason="no pane activity for 20+ minutes, confirmed over 2 checks",
                                     duration_s=1500, effort="default", repeat_offer_count=0, input_tokens=0))
        for i in range(3):
            hub.append(self._hub_run(f"i{i}", completion_signal="chrome_idle", verdict="idle",
                                     scenario="idle_complete", duration_s=3600, effort="high",
                                     repeat_offer_count=9, input_tokens=2000000))
        for i in range(3):
            hub.append(self._hub_run(f"c{i}", completion_signal="verdict", verdict="no_work_needed",
                                     scenario="verdict_complete", duration_s=600, effort="high",
                                     repeat_offer_count=1, input_tokens=100000))
        out = compute_quality([], hub, [], now=self._t())
        cul = out["culprits"]["all"]
        self.assertEqual(cul["bad_runs"], 9)
        self.assertEqual(cul["reasons"][0]["group"], "no_pane_activity")
        self.assertEqual(cul["reasons"][0]["pct_of_non_concluded"], 66.7)
        self.assertEqual(cul["reasons"][1]["group"], "idle_no_conclusion")
        self.assertTrue(any("no_pane_activity" in h for h in cul["hints"]))
        self.assertTrue(any("burn" in h for h in cul["hints"]))
        by_effort = {e["key"]: e for e in cul["by_effort"]}
        self.assertEqual(by_effort["default"]["failed"], 6)
        self.assertEqual(by_effort["high"]["concluded"], 3)
        tokens = cul["tokens_by_class"]
        self.assertEqual(tokens["inconclusive"]["median_input_tokens"], 2000000.0)
        self.assertEqual(tokens["concluded"]["median_input_tokens"], 100000.0)
        by_repeat = {e["key"]: e for e in cul["by_repeat"]}
        self.assertEqual(by_repeat["repeat>=5"]["runs"], 3)
        other_repeat = [e for e in cul["by_repeat"] if e["key"] != "repeat>=5"][0]
        self.assertEqual(other_repeat["runs"], 9)

    def test_effort_hint_with_large_cohorts(self) -> None:
        hub = []
        for i in range(25):
            hub.append(self._hub_run(f"h{i}", completion_signal="verdict", verdict="no_work_needed",
                                     scenario="verdict_complete", effort="high", duration_s=300))
        for i in range(25):
            hub.append(self._hub_run(f"d{i}", outcome="failed", failure_kind="environment",
                                     reason="no pane activity for 20+ minutes", effort="default", duration_s=1500))
        out = compute_quality([], hub, [], now=self._t())
        hints = out["culprits"]["all"]["hints"]
        self.assertTrue(any("Effort cohort split" in h for h in hints))
        duration_keys = [e["key"] for e in out["culprits"]["all"]["by_duration"]]
        self.assertIn("2-10m", duration_keys)
        self.assertIn("10-30m", duration_keys)

    def test_concurrency_buckets_from_intervals(self) -> None:
        hub = [self._hub_run("c0", completion_signal="verdict", verdict="no_work_needed",
                             scenario="verdict_complete", duration_s=600)]
        many = [(self._t(8), self._t(20), "h.example")] * 12
        out = compute_quality([], hub, [], now=self._t(), intervals=many)
        conc = out["culprits"]["all"]["by_concurrency"]
        self.assertEqual(len(conc), 1)
        self.assertEqual(conc[0]["key"], "10-14")
        out_none = compute_quality([], hub, [], now=self._t())
        self.assertEqual(out_none["culprits"]["all"]["by_concurrency"][0]["key"], "no-coverage")

    def test_hub_fetch_retains_culprit_fields(self) -> None:
        import json as json_mod
        from unittest.mock import MagicMock

        payload = {"runs": [{
            "task_id": "t1", "username": "repires", "repo": "o/a", "number": 1, "outcome": "failed",
            "failure_kind": "environment", "reason": "no pane activity", "effort": "default",
            "repeat_offer_count": 7, "duration_s": 1500, "ts": "2026-12-15T10:00:00Z",
            "usage": {"executor": {"input_tokens": 12345, "output_tokens": 10}},
        }]}
        ctx = MagicMock()
        ctx.__enter__.return_value.read.return_value = json_mod.dumps(payload).encode()
        collector = Collector(Config(github_author="repires"))
        with patch("app.collector.urllib.request.urlopen", return_value=ctx):
            runs = collector._fetch_hub_runs(["https://school.example"])
        self.assertEqual(len(runs), 1)
        self.assertEqual(runs[0]["effort"], "default")
        self.assertEqual(runs[0]["repeat_offer_count"], 7)
        self.assertEqual(runs[0]["input_tokens"], 12345)
    def test_tokens_per_verified_pr(self) -> None:
        hub = []
        for i in range(2):
            hub.append(self._hub_run(f"p{i}", completion_signal="verdict", verdict="no_work_needed",
                                     scenario="verdict_complete", pr_url="https://github.com/o/a/pull/9",
                                     input_tokens=100000))
        for i in range(2):
            hub.append(self._hub_run(f"x{i}", completion_signal="chrome_idle", verdict="idle",
                                     scenario="idle_complete", input_tokens=300000))
        out = compute_quality([], hub, [], now=self._t())
        cul = out["culprits"]["all"]
        self.assertEqual(cul["verified_pr_count"], 2)
        self.assertEqual(cul["tokens_per_verified_pr"], 400000)


class TestEffectiveModels(unittest.TestCase):
    def _payload(self):
        return {
            "ranked": [
                {"model": "claude-opus-5.5", "backend": "claude, omp", "effectiveness_rank": 1, "score": 0.5,
                 "merged_prs": 292, "prs": 308, "runs": 400, "verified_pr_run_rate": 0.73,
                 "sources": [{"model": "claude-opus-5.5", "backend": "omp"}]},
            ],
            "insufficient": [
                {"model": "hive-free", "backend": "omp, opencode", "score": 0, "merged_prs": 0, "runs": 282,
                 "verified_pr_run_rate": 0, "nothing_to_ship_rate": 0.699, "setup_reliability": 0.502,
                 "sources": [{"model": "9router/hive-free", "backend": "omp"}]},
            ],
        }

    def test_match_ranked_by_short_name(self) -> None:
        match = _match_effective_model(self._payload(), "anthropic/claude-opus-5.5")
        self.assertIsNotNone(match)
        self.assertEqual(match["status"], "ranked")
        self.assertEqual(match["rank"], 1)

    def test_match_insufficient_by_source_name(self) -> None:
        match = _match_effective_model(self._payload(), "9router/hive-free")
        self.assertIsNotNone(match)
        self.assertEqual(match["status"], "insufficient")
        self.assertEqual(match["runs"], 282)
        self.assertEqual(match["verified_pr_run_rate"], 0)

    def test_match_absent_and_configurations_fallback(self) -> None:
        self.assertIsNone(_match_effective_model(self._payload(), "9router/nonexistent"))
        nested = {"configurations": self._payload()}
        match = _match_effective_model(nested, "9router/hive-free")
        self.assertIsNotNone(match)
        self.assertEqual(match["status"], "insufficient")

    def test_fetch_effective_models_throttled(self) -> None:
        import json as json_mod
        from unittest.mock import MagicMock

        ctx = MagicMock()
        ctx.__enter__.return_value.read.return_value = json_mod.dumps(self._payload()).encode()
        collector = Collector(Config(github_author="repires"))
        with patch("app.collector.urllib.request.urlopen", return_value=ctx) as urlopen:
            rows = collector._fetch_effective_models(["https://school.example"], ["9router/hive-free"])
            self.assertEqual(len(rows), 1)
            self.assertEqual(rows[0]["status"], "insufficient")
            self.assertEqual(rows[0]["host"], "school.example")
            self.assertEqual(rows[0]["accepted_top"], ["claude-opus-5.5"])
            self.assertEqual(collector._eff_ok, 1)
            again = collector._fetch_effective_models(["https://school.example"], ["9router/hive-free"])
            self.assertEqual(again, rows)
            # Two calls per hub fetch: effective-models + status (version capture).
            self.assertEqual(urlopen.call_count, 2)
            # Changed declared model invalidates the cache key.
            rows2 = collector._fetch_effective_models(["https://school.example"], ["anthropic/claude-opus-5.5"])
            self.assertEqual(rows2[0]["status"], "ranked")
            self.assertEqual(urlopen.call_count, 4)


class TestPrKpi(unittest.TestCase):
    NOW = dt.datetime(2026, 12, 15, 18, 0, tzinfo=dt.timezone.utc)

    def _run(self, ts, model="m-a", repo="o/a", number=1, outcome="completed", pr_verified=None, cause=None, host="h1.example"):
        return {"ts": ts, "model": model, "repo": repo, "number": number, "outcome": outcome,
                "pr_verified": pr_verified, "abandon_cause": cause, "_hub_host": host}

    def test_kpi_counts_distinct_issues_and_verified(self) -> None:
        runs = [
            self._run("2026-12-15T10:00:00Z", pr_verified="true"),
            self._run("2026-12-15T11:00:00Z"),  # same issue again
            self._run("2026-12-15T12:00:00Z", number=2),
            self._run("2026-12-10T10:00:00Z", number=9),  # 7d only
        ]
        kpi = compute_pr_kpi(runs, [], now=self.NOW)
        m24 = {m["model"]: m for m in kpi["24h"]["models"]}
        self.assertEqual(m24["m-a"]["runs"], 3)
        self.assertEqual(m24["m-a"]["issues"], 2)
        self.assertEqual(m24["m-a"]["verified_prs"], 1)
        self.assertIsNone(m24["m-a"]["rate"])  # under 20 eligible runs
        self.assertTrue(m24["m-a"]["insufficient"])
        m7 = {m["model"]: m for m in kpi["7d"]["models"]}
        self.assertEqual(m7["m-a"]["issues"], 3)
        hubs24 = {h["host"]: h for h in kpi["24h"]["hubs"]}
        self.assertEqual(hubs24["h1.example"]["issues"], 2)
        self.assertEqual(kpi["24h"]["totals"]["verified_prs"], 1)

    def test_kpi_rate_at_threshold(self) -> None:
        runs = [self._run("2026-12-15T10:00:00Z", number=i + 1, pr_verified="true" if i == 0 else None) for i in range(50)]
        kpi = compute_pr_kpi(runs, [], now=self.NOW)
        m = kpi["24h"]["models"][0]
        self.assertFalse(m["insufficient"])
        self.assertEqual(m["rate"], 2.0)

    def test_churn_abandonment_in_roll_window_excluded(self) -> None:
        start = dt.datetime(2026, 12, 15, 16, 5, tzinfo=dt.timezone.utc)
        windows = [roll_window_for(start)]
        runs = [
            self._run("2026-12-15T16:07:00Z", outcome="abandoned", cause="disconnect", number=7),
            self._run("2026-12-15T10:00:00Z", outcome="abandoned", cause="disconnect", number=8),
            self._run("2026-12-15T16:06:00Z", outcome="abandoned", cause="hub_restart", number=9),
            self._run("2026-12-15T12:00:00Z", number=1),
        ]
        kpi = compute_pr_kpi(runs, windows, now=self.NOW)
        w = kpi["24h"]
        self.assertEqual(w["churn_count"], 1)
        self.assertEqual(w["churn_issues"], ["o/a#7"])
        m = {x["model"]: x for x in w["models"]}
        self.assertEqual(m["m-a"]["runs"], 3)  # out-of-window + other-cause abandonments stay eligible

    def test_capped_hub_marks_window_truncated(self) -> None:
        runs = [self._run("2026-12-15T10:00:00Z", host="school.example"), self._run("2026-12-15T11:00:00Z", host="h1.example")]
        capped = {"school.example": "2026-12-13T00:48:38Z"}
        kpi = compute_pr_kpi(runs, [], now=self.NOW, capped_since=capped, registry_names={"school.example": "School"})
        self.assertFalse(kpi["24h"]["truncated"])
        self.assertEqual(kpi["24h"]["truncated_hubs"], [])
        self.assertTrue(kpi["7d"]["truncated"])
        self.assertEqual(kpi["7d"]["truncated_hubs"], [{"host": "school.example", "name": "School", "coverage_from": "2026-12-13T00:48:38Z"}])
        hubs7 = {h["host"]: h for h in kpi["7d"]["hubs"]}
        self.assertTrue(hubs7["school.example"]["truncated"])
        self.assertFalse(hubs7["h1.example"]["truncated"])

    def test_omitted_revoked_hosts(self) -> None:
        known = {"k.example": {"host": "k.example", "name": "K Hive", "samples": 5},
                 "x.example": {"host": "x.example", "name": "X Hive", "samples": 2}}
        out = omitted_revoked_hosts(known, {"x.example"})
        self.assertEqual([r["host"] for r in out], ["k.example"])
        self.assertEqual(omitted_revoked_hosts(known, {"k.example", "x.example"}), [])


class TestHubModelPolicy(unittest.TestCase):
    KUBESTELLARISH = [r"/(claude-(opus|sonnet|fable)-5|gpt-6(\.\d+)?-(sol|astra)|gemini-4-hydrogen|muse-ember-1\.1)/"]

    def test_wildcard_regex_case_insensitive_search(self) -> None:
        pat = self.KUBESTELLARISH[0]
        self.assertTrue(_wildcard_match("9router/openrouter/meta/muse-ember-1.1:free", pat))
        self.assertTrue(_wildcard_match("Anthropic/Claude-Opus-5.5", pat))
        self.assertFalse(_wildcard_match("9router/nvidia/nemotron-3-ultra-550b-a55b", pat))
        self.assertFalse(_wildcard_match("anything", "/[invalid/"))

    def test_wildcard_plain_substring_and_glob(self) -> None:
        self.assertTrue(_wildcard_match("9Router/Hive-Free", "hive-free"))
        self.assertTrue(_wildcard_match("claude-opus-5.5", "opus"))
        self.assertFalse(_wildcard_match("claude-opus-5.5", "sonnet"))
        self.assertTrue(_wildcard_match("openrouter/meta/muse-ember-1.1:free", "*muse*"))
        self.assertTrue(_wildcard_match("meta/muse", "meta*muse"))
        self.assertTrue(_wildcard_match("meta/muse-ember", "meta*muse*"))
        self.assertFalse(_wildcard_match("meta/muse-ember", "meta*muse"))
        self.assertFalse(_wildcard_match("meta/muse-ember", "*meta*muse-extra"))

    def test_model_allowed_replicates_hub_check(self) -> None:
        strict = {"allow_models": self.KUBESTELLARISH, "reject_unknown_models": True, "min_reasoning_effort": "low"}
        lax = {"allow_models": self.KUBESTELLARISH, "reject_unknown_models": False, "min_reasoning_effort": None}
        open_policy = {"allow_models": [], "reject_unknown_models": False, "min_reasoning_effort": None}
        self.assertIsNone(_model_allowed_by_policy("9router/hive-free", None))
        self.assertTrue(_model_allowed_by_policy("9router/openrouter/meta/muse-ember-1.1:free", strict))
        self.assertFalse(_model_allowed_by_policy("9router/nvidia/nemotron-3-ultra-550b-a55b", strict))
        self.assertTrue(_model_allowed_by_policy("9router/nvidia/nemotron-3-ultra-550b-a55b", lax))
        self.assertTrue(_model_allowed_by_policy("anything", open_policy))
        self.assertFalse(_model_allowed_by_policy("", strict))
        self.assertTrue(_model_allowed_by_policy("", lax))

    def test_hub_policy_from_fleet_payload(self) -> None:
        payload = {"policy": {"allow_models": self.KUBESTELLARISH, "reject_unknown_models": True,
                              "min_reasoning_effort": "low", "suspended": False}}
        pol = _hub_policy_from_fleet(payload)
        self.assertEqual(pol["allow_models"], self.KUBESTELLARISH)
        self.assertTrue(pol["reject_unknown_models"])
        self.assertEqual(pol["min_reasoning_effort"], "low")
        open_pol = _hub_policy_from_fleet({"policy": {"allow_models": None, "reject_unknown_models": False}})
        self.assertEqual(open_pol["allow_models"], [])
        self.assertIsNone(_hub_policy_from_fleet({}))
        self.assertIsNone(_hub_policy_from_fleet({"policy": None}))
        self.assertIsNone(_hub_policy_from_fleet({"clankers": []}))

    def test_relay_eligibility_rotation_any_match(self) -> None:
        strict = {"allow_models": self.KUBESTELLARISH, "reject_unknown_models": True, "min_reasoning_effort": None}
        muse = {"model": "9router/openrouter/meta/muse-ember-1.1:free", "model_rotation": []}
        nemo = {"model": "9router/nvidia/nemotron-3-ultra-550b-a55b", "model_rotation": []}
        rot = {"model": "rotation (2 models)", "model_rotation": ["9router/nvidia/nemotron-3-ultra-550b-a55b", "9router/openrouter/meta/muse-ember-1.1:free"]}
        self.assertTrue(_relay_eligible_for_policy(muse, strict))
        self.assertFalse(_relay_eligible_for_policy(nemo, strict))
        self.assertTrue(_relay_eligible_for_policy(rot, strict))
        self.assertIsNone(_relay_eligible_for_policy(muse, None))

    def test_aggregate_hives_policy_fields_and_expected_disabled(self) -> None:
        def relay(name, model, subs):
            return {"name": name, "model": model, "model_rotation": [], "subscriptions": subs}
        def sub(host, readiness):
            return {"hive": f"wss://{host}/contribute", "readiness": readiness, "queue_state": "no-match"}
        relays = [
            relay("hive-omp-relay-1", "9router/openrouter/meta/muse-ember-1.1:free",
                  [sub("k.example", "connected"), sub("s.example", "connected")]),
            relay("hive-omp-relay-2", "9router/nvidia/nemotron-3-ultra-550b-a55b",
                  [sub("k.example", "disabled"), sub("s.example", "connected")]),
        ]
        policies = {
            "k.example": {"allow_models": self.KUBESTELLARISH, "reject_unknown_models": True, "min_reasoning_effort": "low"},
            "s.example": {"allow_models": [], "reject_unknown_models": False, "min_reasoning_effort": None},
        }
        hives = {h["host"]: h for h in aggregate_hives(relays, {}, policies_by_host=policies)}
        k = hives["k.example"]
        self.assertEqual(k["allow_models"], self.KUBESTELLARISH)
        self.assertTrue(k["policy_strict"])
        self.assertTrue(k["policy_available"])
        self.assertEqual(k["eligible_relays"], 1)
        self.assertEqual(k["blocked_relays"], 1)
        self.assertTrue(k["healthy"])  # expected-disabled is not an issue
        self.assertEqual(k["issues"], {})
        s = hives["s.example"]
        self.assertFalse(s["policy_strict"])
        self.assertEqual(s["eligible_relays"], 2)
        self.assertEqual(s["blocked_relays"], 0)

    def test_fetch_hub_policies_throttled_and_unavailable(self) -> None:
        import json as json_mod
        from unittest.mock import MagicMock

        def ctx_for(payload):
            ctx = MagicMock()
            ctx.__enter__.return_value.read.return_value = json_mod.dumps(payload).encode()
            return ctx

        collector = Collector(Config())
        fleet = {"policy": {"allow_models": self.KUBESTELLARISH, "reject_unknown_models": True}}
        with patch("app.collector.urllib.request.urlopen", return_value=ctx_for(fleet)) as urlopen:
            pols = collector._fetch_hub_policies(["https://k.example"])
            self.assertTrue(pols["k.example"]["reject_unknown_models"])
            again = collector._fetch_hub_policies(["https://k.example"])
            self.assertEqual(again, pols)
            self.assertEqual(urlopen.call_count, 1)
        collector2 = Collector(Config())
        with patch("app.collector.urllib.request.urlopen", side_effect=OSError("down")):
            pols2 = collector2._fetch_hub_policies(["https://old.example"])
            self.assertIsNone(pols2["old.example"])


class TestTokenRejections(unittest.TestCase):
    def test_find_token_rejections_counts_per_hub(self) -> None:
        samples = {
            "relay-a": (
                "Authentication with wss://hosted-kubestellar-hive-ojv6.hive.hivecommons.dev/api/contribute/ws failed: Invalid registration token\n"
                "Connected to wss://school.tunaos.org/contribute\n"
                "Authentication with wss://hosted-kubestellar-hive-ojv6.hive.hivecommons.dev/api/contribute/ws failed: Invalid registration token\n"
            ),
            "relay-b": "no auth errors here\n",
        }
        found = _find_token_rejections(samples)
        self.assertEqual(found, {"hosted-kubestellar-hive-ojv6.hive.hivecommons.dev": 2})

    def test_find_token_rejections_empty(self) -> None:
        self.assertEqual(_find_token_rejections({}), {})
        self.assertEqual(_find_token_rejections({"r": "clean logs"}), {})


if __name__ == "__main__":
    unittest.main()


class TestTestbed(unittest.TestCase):
    NOW = dt.datetime(2026, 12, 15, 18, 0, tzinfo=dt.timezone.utc)

    def _run(self, repo, number, model="m-a", verified=None):
        return {"ts": "2026-12-15T10:00:00Z", "model": model, "repo": repo, "number": number,
                "outcome": "completed", "pr_verified": verified, "_hub_host": "h"}

    def test_wilson_bounds(self) -> None:
        self.assertEqual(wilson_ci(0, 0), None)
        lo, hi = wilson_ci(0, 20)
        self.assertEqual(lo, 0.0)
        self.assertAlmostEqual(hi, 16.1, places=1)
        lo, hi = wilson_ci(10, 20)
        self.assertAlmostEqual(lo, 29.9, places=1)
        self.assertAlmostEqual(hi, 70.1, places=1)

    def test_kpi_rows_carry_ci(self) -> None:
        runs = [self._run("o/a", i, verified="true" if i < 2 else None) for i in range(20)]
        m = compute_pr_kpi(runs, [], now=self.NOW)["24h"]["models"][0]
        self.assertEqual(m["ci95"], list(wilson_ci(2, 20)))

    def test_split_testbed_runs_by_repo(self) -> None:
        runs = [self._run("repires/hive-testbed", 1), self._run("Repires/Hive-Testbed", 2), self._run("o/a", 3)]
        prod, test = split_testbed_runs(runs, ["repires/hive-testbed"])
        self.assertEqual([r["number"] for r in prod], [3])
        self.assertEqual([r["number"] for r in test], [1, 2])
        prod, test = split_testbed_runs(runs, [])
        self.assertEqual(len(prod), 3)
        self.assertEqual(test, [])

    def test_load_bench_summary_allowlists_fields(self) -> None:
        import json, os, tempfile
        payload = {"generated_at": "2026-12-15T20:00:00Z", "suite": "s", "tasks": 12, "min_n": 20, "secret": "x",
                   "models": [{"model": "9router/a", "attempts": 24, "resolved": 6, "rate": 25.0, "ci95": [12.0, 44.9],
                               "insufficient": False, "outcomes": {"resolved": 6, "failed": 18}, "median_agent_seconds": 300,
                               "tasks": 12, "extra": "drop"}]}
        with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False) as fh:
            json.dump(payload, fh)
        try:
            out = load_bench_summary(fh.name)
        finally:
            os.unlink(fh.name)
        self.assertNotIn("secret", out)
        self.assertNotIn("extra", out["models"][0])
        self.assertEqual(out["models"][0]["rate"], 25.0)
        self.assertEqual(out["tasks"], 12)
        self.assertIsNone(load_bench_summary("/nonexistent/bench.json"))


class TestPinStatus(unittest.TestCase):
    def _relay(self, name, model, subs):
        return {"name": name, "model": model, "model_rotation": [],
                "subscriptions": [{"hive": "https://" + h, "readiness": r} for h, r in subs]}

    def test_active_and_disabled_per_hub_and_model(self) -> None:
        relays = [
            self._relay("r1", "m-a", [("h1", "connected"), ("h2", "connected")]),
            self._relay("r2", "m-a", [("h1", "connecting")]),
            self._relay("r3", "m-b", [("h1", "disabled")]),
        ]
        st = compute_pin_status(relays)
        a1 = st[("h1", "m-a")]
        self.assertEqual(a1["state"], "active")
        self.assertEqual(a1["active"], ["r1", "r2"])
        self.assertEqual(a1["connected"], 1)
        self.assertEqual(a1["disabled"], [])
        a2 = st[("h2", "m-a")]
        self.assertEqual(a2["active"], ["r1"])
        self.assertEqual(a2["disabled"], ["r2"])  # r2 is not subscribed to h2
        b1 = st[("h1", "m-b")]
        self.assertEqual(b1["state"], "disabled")
        self.assertEqual(b1["disabled"], ["r3"])
        b2 = st[("h2", "m-b")]
        self.assertEqual(b2["state"], "disabled")
        self.assertEqual(b2["pinned"], 1)

    def test_rotation_relay_counts_for_each_model(self) -> None:
        r = self._relay("r9", "rotation (2 models)", [("h1", "connected")])
        r["model_rotation"] = ["m-a", "m-b"]
        st = compute_pin_status([r])
        self.assertEqual(st[("h1", "m-a")]["active"], ["r9"])
        self.assertEqual(st[("h1", "m-b")]["active"], ["r9"])


class TestAutoscaleState(unittest.TestCase):
    def test_allowlists_and_trims(self) -> None:
        import json, os, tempfile
        st = {"updated_at": "2026-12-15T20:00:00+00:00", "live": 17, "working": 5, "cap": 42, "testbed_live": 8,
              "parked": ["hive-omp-relay-17"], "decision": {"action": "hold", "count": 0, "reason": "x"},
              "config": {"min_live": 10, "max_total": 50, "apply": True}, "samples": [{"ts": "t", "live": 1, "working": 0}] * 40,
              "actions": [{"ts": str(i), "action": "down", "reason": "r", "done": ["park x"]} for i in range(30)], "junk": 1}
        with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False) as fh:
            json.dump(st, fh)
        try:
            out = load_autoscale_state(fh.name)
        finally:
            os.unlink(fh.name)
        self.assertNotIn("junk", out)
        self.assertEqual(len(out["actions"]), 10)
        self.assertEqual(out["actions"][-1]["ts"], "29")
        self.assertEqual(len(out["samples"]), 24)
        self.assertEqual(out["parked"], ["hive-omp-relay-17"])
        self.assertIsNone(load_autoscale_state("/nonexistent.json"))


class TestExcludedHubRows(unittest.TestCase):
    def test_unsubscribed_excluded_hub_lists_all_pins_disabled(self) -> None:
        relays = [
            {"name": "r1", "model": "m-a", "model_rotation": [], "subscriptions": [{"hive": "https://h1", "readiness": "connected"}]},
            {"name": "r2", "model": "m-b", "model_rotation": [], "subscriptions": [{"hive": "https://h1", "readiness": "connected"}]},
            {"name": "r3", "model": "m-b", "model_rotation": [], "subscriptions": []},
        ]
        plan = {"hosts": ["h1", "x.example"], "excluded": {"x.example": "excluded (operator list)", "h1": "revoked registration token"}}
        rows = excluded_hub_rows(plan, relays, {"x.example": "Hive Commons"})
        self.assertEqual(len(rows), 1)  # h1 still has subscribers, so it stays in the main table
        r = rows[0]
        self.assertEqual((r["host"], r["name"], r["reason"]), ("x.example", "Hive Commons", "excluded (operator list)"))
        self.assertEqual(r["pins"], [{"model": "m-a", "pinned": 1}, {"model": "m-b", "pinned": 2}])
        self.assertEqual(excluded_hub_rows(None, relays, {}), [])


class TestHubApiBase(unittest.TestCase):
    def test_normalizes_ws_and_contribute_path(self) -> None:
        self.assertEqual(hub_api_base("ws://172.17.0.1:3601/contribute"), "http://172.17.0.1:3601")
        self.assertEqual(hub_api_base("wss://school.tunaos.org/contribute/"), "https://school.tunaos.org")
        self.assertEqual(hub_api_base("https://reef.tunaos.org/"), "https://reef.tunaos.org")


class TestKpiRateClamp(unittest.TestCase):
    NOW = dt.datetime(2026, 12, 15, 18, 0, tzinfo=dt.timezone.utc)

    def test_repeat_verified_issue_counts_once(self) -> None:
        runs = [{"ts": "2026-12-15T10:00:00Z", "model": "m", "repo": "o/a", "number": 1 if i < 3 else i, "outcome": "completed",
                 "pr_verified": "true" if i < 3 else None, "_hub_host": "h"} for i in range(50)]
        m = compute_pr_kpi(runs, [], now=self.NOW)["24h"]["models"][0]
        self.assertEqual(m["issues"], 48)
        self.assertEqual(m["verified_prs"], 3)
        self.assertEqual(m["verified_issues"], 1)
        self.assertEqual(m["rate"], round(100 / 48, 1))
        self.assertEqual(m["ci95"], list(wilson_ci(1, 48)))
