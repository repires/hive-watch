from __future__ import annotations

import unittest

from app import benchmarks as b


def cell(model, role="author", n=20, merged=15, harness="claude", **kw):
    base = {"role": role, "model": model, "canonical": model, "harness": harness, "hive_id": kw.pop("hive", "h1"),
            "synthetic": False, "n": n, "opened": n, "merged": merged, "ci_n": n, "ci_green": n // 2,
            "cost_n": n, "cost_usd": n * 0.5, "cost_merged": merged, "cost_merged_usd": merged * 0.4,
            "revert_n": merged, "reverted": 1, "interventions": 2, "retries": 4,
            "wall": [0, n, 0], "cost_basis_n": {"tokens_x_pricing": n // 2, "fleet_model_median": n - n // 2}}
    base.update(kw)
    return base


class TestBenchmarks(unittest.TestCase):
    def test_join_key_drops_version_v(self):
        self.assertEqual(b.join_key("deepseek-v4.1-flash"), b.join_key("deepseek-4.1-flash"))
        self.assertEqual(b.join_key("anthropic/claude-opus-5-5"), "claude-opus-5-5")
        self.assertEqual(b.join_key("claude-opus-5.5"), "claude-opus-5.5")

    def test_hist_median(self):
        self.assertEqual(b.hist_median([0, 4, 0], [1, 4]), 2.5)
        self.assertEqual(b.hist_median([0, 0, 3], [1, 4]), 6)  # open-ended last bucket = 2x last bound
        self.assertIsNone(b.hist_median([0, 0, 0], [1, 4]))

    def test_summarize_rules(self):
        idx = {"count": 100, "hive_count": 2, "wall_buckets_h": [1, 4], "cells": [
            cell("m-a", n=40, merged=36), cell("m-a", n=10, merged=4, harness="copilot", hive="h2"),
            cell("m-b", n=8, merged=8),
            cell("unknown", n=50, merged=50),
            cell("m-a", role="reviewer", n=30, merged=0),
            cell("m-c", synthetic=True),
        ]}
        s = b.summarize(idx)
        a = {m["key"]: m for m in s["roles"]["author"]["models"]}
        self.assertEqual(set(a), {"m-a", "m-b"})  # pseudo + synthetic dropped
        ma = a["m-a"]
        self.assertEqual((ma["records"], ma["merged"], ma["hives"]), (50, 40, 2))
        self.assertEqual(ma["merge_rate"]["rate"], 80.0)
        self.assertTrue(ma["merge_rate"]["sufficient"])
        self.assertTrue(ma["cost_sufficient"])  # 40 merged with cost >= 30
        self.assertAlmostEqual(ma["cost_per_merged_usd"], 0.4)
        self.assertEqual(ma["median_hours_to_merge"], 2.5)
        self.assertFalse(a["m-b"]["merge_rate"]["sufficient"])  # n < 10
        self.assertFalse(a["m-b"]["cost_sufficient"])
        self.assertEqual(s["roles"]["author"]["models"][0]["key"], "m-a")  # sufficient rows first
        self.assertEqual(s["roles"]["reviewer"]["records"], 30)
        harn = {h["key"]: h for h in s["roles"]["author"]["harnesses"]}
        self.assertEqual(harn["copilot"]["records"], 10)
        self.assertEqual(b.by_join_key(s)["m-a"]["records"], 50)


if __name__ == "__main__":
    unittest.main()
