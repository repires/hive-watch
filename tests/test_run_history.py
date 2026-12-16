from __future__ import annotations

import datetime as dt
import json
import os
import tempfile
import unittest

from app import model_ranking as mr
from app import run_history as rh


def run(task, ts, repo="o/r", model="anthropic/claude-opus-5-5", effort="medium", verified=True):
    return {"task_id": task, "ts": ts, "repo": repo, "model": model, "effort": effort, "pr_verified": "true" if verified else None}


class TestRunHistory(unittest.TestCase):
    def test_dedupe_persist_prune(self):
        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, "h.json")
            h = rh.RunHistory(p)
            self.assertEqual(h.update("hub", [run("a", "2026-12-15T00:00:00Z"), run("b", "2026-12-14T00:00:00Z")]), 2)
            self.assertEqual(h.update("hub", [run("a", "2026-12-15T00:00:00Z")]), 0)  # same run seen again
            self.assertEqual(h.update("hub", [run("old", "2025-01-01T00:00:00Z")]), 1)
            h.prune(now=dt.datetime(2026, 12, 16, tzinfo=dt.timezone.utc))
            h.save()
            again = rh.RunHistory(p)
            self.assertEqual(len(again), 2)  # older than a year dropped, rest survives a restart

    def test_repo_counts_map_raw_spellings_to_hub_rows(self):
        agg = mr.aggregate({"hub": {"group_by": "model_effort_config", "ranked": [
            {"model": "claude-opus-5.5", "effort": "medium", "runs": 3, "model_spellings": ["anthropic/claude-opus-5-5"]},
            {"model": "gemini-4-neon-medium", "effort": "unknown", "runs": 1},
        ]}}, by_effort=True)
        rows = [
            ["hub", "o/a", "anthropic/claude-opus-5-5", "medium", True, "2026-12-15T00:00:00Z"],
            ["hub", "o/a", "anthropic/claude-opus-5-5", "medium", False, "2026-12-15T01:00:00Z"],
            ["hub", "o/b", "anthropic/claude-opus-5-5", "medium", True, "2026-12-15T02:00:00Z"],
            ["hub", "o/b", "gemini-4-neon-medium", "", True, "2026-12-15T03:00:00Z"],
            ["other", "o/c", "x", "", True, "2026-12-15T03:00:00Z"],  # hub not in the ranking
        ]
        by_key, summary = rh.repo_counts(rows, rh.alias_map(agg), ["hub"])
        self.assertEqual(sorted(x[:4] for x in by_key["claude-opus-5.5@medium"]), [["o/a", 0, 2, 1], ["o/b", 0, 1, 1]])
        self.assertEqual(by_key["gemini-4-neon@medium"][0][:4], ["o/b", 0, 1, 1])
        self.assertEqual([r["repo"] for r in summary["repos"]], ["o/a", "o/b"])
        self.assertEqual(summary["runs"], 4)
        self.assertEqual(summary["since"], "2026-12-15T00:00:00Z")


class TestSpeed(unittest.TestCase):
    def test_speed_from_durations_and_v1_rows(self):
        rows = [
            ["hub", "o/a", "m", "high", True, "2026-12-15T00:00:00Z", 600],
            ["hub", "o/a", "m", "high", False, "2026-12-15T01:00:00Z", 1800],
            ["hub", "o/a", "m", "high", True, "2026-12-15T02:00:00Z", 1200],
            ["hub", "o/a", "m", "high", True, "2026-12-15T03:00:00Z"],  # v1 row, no duration
        ]
        by_key, summary = rh.repo_counts(rows, {"m": "m"}, ["hub"])
        sp = summary["speed"]["m@high"]
        self.assertEqual(sp["timed_runs"], 3)
        self.assertEqual(sp["median_minutes_per_run"], 20.0)
        self.assertEqual(sp["median_minutes_to_verified_pr"], 15.0)
        self.assertEqual(sp["agent_hours"], 1.0)
        self.assertEqual(sp["verified_prs_per_agent_hour"], 2.0)  # 2 verified among timed runs / 1 h
        self.assertEqual(sp["minutes_per_verified_pr"], 30.0)
        self.assertEqual(by_key["m@high"][0], ["o/a", 0, 4, 3, 3, 1.0, 2])

    def test_update_keeps_duration(self):
        h = rh.RunHistory("")
        h.update("hub", [{**run("a", "2026-12-15T00:00:00Z"), "duration_s": 90}])
        self.assertEqual(h.rows()[0][6], 90.0)


if __name__ == "__main__":
    unittest.main()


class TestContributors(unittest.TestCase):
    def test_contributors_hashed_and_counted(self):
        h = rh.RunHistory("")
        runs = [{"ts": f"2026-12-15T10:0{i}:00Z", "repo": "o/r", "task_id": str(i), "model": "m", "effort": "high",
                 "pr_verified": "true", "username": "alice" if i < 3 else "Bob"} for i in range(5)]
        runs.append({"ts": "2026-12-15T11:00:00Z", "repo": "o/r", "task_id": "x", "model": "m", "effort": "high"})
        h.update("hub", runs)
        self.assertNotIn("alice", json.dumps(h.rows()))  # names are never stored
        _, summary = rh.repo_counts(h.rows(), {"m": "m"}, ["hub"])
        self.assertEqual(summary["contributors"]["m@high"], {"contributors": 2, "top_contributor_runs": 3, "history_runs": 5, "runs_without_user": 1})

    def test_old_rows_padded(self):
        import os, tempfile
        d = tempfile.mkdtemp()
        p = os.path.join(d, "h.json")
        with open(p, "w") as f:
            json.dump({"version": 2, "rows": {"k": ["hub", "o/r", "m", "", True, "2026-12-15T10:00:00Z", 60.0]}}, f)
        self.assertEqual(len(rh.RunHistory(p).rows()[0]), 8)


class TestContributorsModelScope(unittest.TestCase):
    def test_model_wide_bucket(self):
        h = rh.RunHistory("")
        h.update("hub", [{"ts": f"2026-12-15T10:0{i}:00Z", "repo": "o/r", "task_id": str(i), "model": "m",
                          "effort": "high" if i % 2 else "low", "username": f"u{i % 2}"} for i in range(4)])
        _, s = rh.repo_counts(h.rows(), {"m": "m"}, ["hub"])
        self.assertEqual(s["contributors"]["m@*"]["contributors"], 2)
        self.assertEqual(s["contributors"]["m@high"]["contributors"], 1)
