"""Unit tests for relay normalization, hive aggregation, PR grouping, and 9Router log parsing."""

from __future__ import annotations

import datetime as dt
import unittest

from app.collector import (
    aggregate_hives,
    attribute_pr_models,
    attribute_task_models,
    classify_prs,
    compute_work_done,
    natural_key,
    normalize_relay,
    parse_9router_logs,
    resolve_task_github_status,
)


class TestCollector(unittest.TestCase):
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
                },
            }
        )
        self.assertEqual(working["state"], "working")
        self.assertEqual(working["backend"], "OMP")
        self.assertEqual(working["provider"], "9Router")
        self.assertEqual(working["task"]["url"], "https://github.com/org/repo/issues/42")
        self.assertEqual(working["subagents"], 2)

        stopped = normalize_relay({"session": "hive-omp-relay-99", "ok": False, "reason": "exited"})
        self.assertEqual(stopped["state"], "error")
        self.assertEqual(stopped["state_label"], "exited")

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

    def test_classify_prs(self) -> None:
        groups = classify_prs(
            [
                {"ref": "a/b#1", "state": "open", "labels": ["stage/085-needs-decision"]},
                {"ref": "a/b#2", "state": "open", "labels": ["enhancement"]},
                {"ref": "a/b#5", "state": "draft", "draft": True, "labels": []},
                {"ref": "a/b#3", "state": "merged", "labels": []},
                {"ref": "a/b#4", "state": "closed", "labels": []},
            ]
        )
        self.assertEqual(len(groups["open_needs_attention"]), 1)
        self.assertEqual(len(groups["open_draft"]), 1)
        self.assertEqual(len(groups["open_active"]), 1)
        self.assertEqual(len(groups["merged"]), 1)
        self.assertEqual(len(groups["closed"]), 1)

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


if __name__ == "__main__":
    unittest.main()
