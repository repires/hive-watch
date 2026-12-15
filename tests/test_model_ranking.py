from __future__ import annotations

import datetime as dt
import unittest

from app import model_ranking as mr
from app.collector import compute_pr_kpi


def row(model, runs, vruns, merged, closed, tokens=0, known=0, **kw):
    return {"model": model, "runs": runs, "verified_pr_runs": vruns, "merged_prs": merged,
            "closed_unmerged": closed, "prs": merged + closed, "token_usage": {"executor": tokens},
            "usage_known_runs": known, **kw}


PRICES = [
    {"id": "anthropic/claude-x-1", "pricing": {"prompt": "0.000004", "completion": "0.00002"}},
    {"id": "deepseek/flash-2-1214", "pricing": {"prompt": "0.0000001", "completion": "0.0000004"}},
    {"id": "nvidia/nemo-3:free", "pricing": {"prompt": "0", "completion": "0"}},
    {"id": "nvidia/nemo-3", "pricing": {"prompt": "0.0000005", "completion": "0.000002"}},
    {"id": "openai/o-1:batch", "pricing": {"prompt": "0.000001", "completion": "0.000002"}},
]


class TestCanonical(unittest.TestCase):
    def test_strips_router_provider_and_variant(self):
        self.assertEqual(mr.canonical_model("9router/openrouter/nvidia/nemotron-3.5-lightning:free"), "nemotron-3.5-lightning")
        self.assertEqual(mr.canonical_model("anthropic/claude-opus-5-5"), "claude-opus-5-5")
        self.assertEqual(mr.canonical_model("Qwen4_35B"), "qwen4-35b")

    def test_pseudo(self):
        self.assertTrue(mr.is_pseudo_model("router-alias-unresolved"))
        self.assertTrue(mr.is_pseudo_model("unknown"))
        self.assertTrue(mr.is_pseudo_model("hive-free"))
        self.assertTrue(mr.is_pseudo_model("my-combo", ["my-combo"]))
        self.assertFalse(mr.is_pseudo_model("claude-opus-5.5"))


class TestPrices(unittest.TestCase):
    def test_index_prefers_base_and_marks_free(self):
        idx = mr.build_price_index(PRICES)
        self.assertAlmostEqual(idx["nemo-3"]["in"], 0.5)
        self.assertTrue(idx["nemo-3"]["free_route"])
        self.assertAlmostEqual(idx["o-1"]["in"], 1.0)  # batch only -> used as fallback

    def test_lookup_unique_prefix(self):
        idx = mr.build_price_index(PRICES)
        self.assertEqual(mr.lookup_price("flash-2", idx)["id"], "deepseek/flash-2-1214")
        self.assertIsNone(mr.lookup_price("missing", idx))


class TestRank(unittest.TestCase):
    def payloads(self):
        return {
            "h1": {"ranked": [row("claude-x-1", 40, 30, 28, 2, tokens=4_000_000, known=40),
                              row("flash-2", 30, 12, 10, 10, tokens=3_000_000, known=30)],
                   "insufficient": [row("tiny", 3, 3, 3, 0)]},
            "h2": {"ranked": [row("claude-x-1", 20, 10, 10, 0, tokens=2_000_000, known=20),
                              row("router-alias-unresolved", 50, 5, 5, 5)]},
        }

    def test_aggregate_sums_across_hubs(self):
        agg = mr.aggregate(self.payloads())
        self.assertEqual(agg["claude-x-1"]["runs"], 60)
        self.assertEqual(agg["claude-x-1"]["merged_prs"], 38)
        self.assertEqual(len(agg["claude-x-1"]["hubs"]), 2)

    def test_rank_order_tiers_cost_pareto(self):
        rows = mr.rank_models(mr.aggregate(self.payloads()), mr.build_price_index(PRICES), input_share=0.9)
        by = {r["model"]: r for r in rows}
        top = rows[0]
        self.assertEqual(top["model"], "claude-x-1")
        self.assertEqual(top["rank"], 1)
        # success = (40/60) * (38/40)
        self.assertAlmostEqual(top["success_rate"], round(40 / 60 * 38 / 40 * 100, 1))
        self.assertEqual(top["tier"], "A")
        # tokens/run 100k; blended price 0.9*4 + 0.1*20 = 5.6 $/Mtok -> $0.56/run
        self.assertAlmostEqual(top["cost_per_run_usd"], 0.56, places=4)
        self.assertAlmostEqual(top["cost_per_merged_usd"], round(0.56 * 60 / 38, 5), places=4)
        flash = by["flash-2"]
        self.assertEqual(flash["confidence"], "high")
        self.assertLess(top["rank"], flash["rank"])
        self.assertTrue(flash["pareto"] and top["pareto"])  # cheaper vs better: both on the frontier
        self.assertEqual(flash["cost_rank"], 1)
        self.assertTrue(by["tiny"]["insufficient"])
        self.assertEqual(by["tiny"]["confidence"], "low")
        self.assertIsNotNone(by["tiny"]["rank"])  # every attributed model with runs is ranked
        self.assertIsNone(by["tiny"]["tier"])  # tiers only for high confidence
        self.assertFalse(by["tiny"]["pareto"])
        self.assertEqual(by["router-alias-unresolved"]["confidence"], "unattributed")
        self.assertIsNone(by["router-alias-unresolved"]["merge_rank"])
        self.assertTrue(by["router-alias-unresolved"]["unattributed"])
        self.assertIsNone(by["router-alias-unresolved"]["rank"])
        self.assertEqual(rows[-1]["model"], "router-alias-unresolved")  # unattributed last

    def test_dominated_model_off_frontier(self):
        p = {"h": {"ranked": [row("claude-x-1", 40, 30, 28, 2, tokens=40_000_000, known=40),
                              row("flash-2", 40, 35, 30, 1, tokens=400_000, known=40)]}}
        rows = mr.rank_models(mr.aggregate(p), mr.build_price_index(PRICES))
        by = {r["model"]: r for r in rows}
        self.assertTrue(by["flash-2"]["pareto"])
        self.assertFalse(by["claude-x-1"]["pareto"])

    def test_many_runs_no_prs_ranks_d(self):
        p = {"h": {"ranked": [row("claude-x-1", 40, 30, 28, 2)], "insufficient": [row("dud", 300, 0, 0, 0), row("few", 30, 4, 3, 1)]}}
        by = {r["model"]: r for r in mr.rank_models(mr.aggregate(p), {})}
        self.assertFalse(by["dud"]["insufficient"])
        self.assertEqual(by["dud"]["tier"], "D")
        self.assertEqual(by["dud"]["success_rate"], 0.0)
        self.assertEqual(by["dud"]["rank"], 3)  # below "few" (low confidence but a better lower bound)
        self.assertTrue(by["few"]["insufficient"])  # 4 decided PRs, interval still wide
        self.assertEqual(by["few"]["confidence"], "low")

    def test_merge_rank_covers_models_without_runs(self):
        p = {"h": {"ranked": [row("claude-x-1", 40, 30, 28, 2), row("hive-agent-model", 0, 0, 50, 2)]}}
        by = {r["model"]: r for r in mr.rank_models(mr.aggregate(p), {})}
        self.assertIsNone(by["hive-agent-model"]["rank"])
        self.assertEqual(by["hive-agent-model"]["merge_rank"], 1)
        self.assertEqual(by["claude-x-1"]["merge_rank"], 2)

    def test_free_suffix_folds_into_base_model(self):
        p = {"a": {"ranked": [row("muse-ember-1.1-free", 10, 1, 1, 0)]}, "b": {"ranked": [row("muse-ember-1.1", 15, 2, 1, 1)]}}
        agg = mr.aggregate(p)
        self.assertEqual(list(agg), ["muse-ember-1.1"])
        self.assertEqual(agg["muse-ember-1.1"]["runs"], 25)
        self.assertTrue(mr.is_pseudo_model(mr.canonical_model("hive-free")))

    def test_own_usage_fills_missing_tokens(self):
        own = mr.own_usage_by_model([
            {"model": "9router/openrouter/nvidia/nemo-3:free", "input_tokens": 900_000, "output_tokens": 100_000},
            {"model": "9router/nvidia/nemo-3", "input_tokens": 1_000_000, "output_tokens": 0},
            {"model": "9router/nvidia/nemo-3", "input_tokens": None, "output_tokens": None},
        ])
        self.assertEqual(own["nemo-3"], (2_000_000.0, 2))
        p = {"h": {"ranked": [row("nemo-3", 30, 6, 4, 2)]}}
        r = mr.rank_models(mr.aggregate(p), mr.build_price_index(PRICES), input_share=0.9, own_usage=own)[0]
        self.assertEqual(r["tokens_source"], "our runs")
        self.assertEqual(r["tokens_per_run"], 1_000_000)
        self.assertTrue(r["free_route"])
        self.assertAlmostEqual(r["cost_per_run_usd"], 1.0 * (0.9 * 0.5 + 0.1 * 2.0), places=4)

    def test_canonical_folds_trailing_dot_and_contributor(self):
        self.assertEqual(mr.canonical_model("gpt-6.2-sol."), "gpt-6.2-sol")
        self.assertEqual(mr.canonical_model("muse-spark-1.3-contributor"), "muse-spark-1.3")

    def test_local_models_have_no_price(self):
        p = {"h": {"ranked": [row("qwen4-35b-gguf-q5", 30, 15, 12, 3, tokens=1_000_000, known=30)]}}
        r = mr.rank_models(mr.aggregate(p), mr.build_price_index(PRICES))[0]
        self.assertEqual(r["price_source"], "local")
        self.assertIsNone(r["cost_per_merged_usd"])

    def test_measured_input_share(self):
        self.assertIsNone(mr.measured_input_share([]))
        self.assertEqual(mr.measured_input_share([{"input_tokens": 90, "output_tokens": 10}, {"input_tokens": 5}]), 0.9)
        self.assertEqual(mr.measured_input_share([{"usage": {"executor": {"input_tokens": 3, "output_tokens": 1}}}]), 0.75)


class TestGateKpi(unittest.TestCase):
    NOW = dt.datetime(2026, 12, 15, 18, 0, tzinfo=dt.timezone.utc)

    def test_ci_green_counts_only_passing_verified_prs(self):
        runs = []
        for i in range(20):
            runs.append({"ts": "2026-12-15T10:00:00Z", "model": "m", "repo": "r/t", "number": i, "outcome": "completed",
                         "pr_verified": "true" if i < 3 else None, "pr_url": f"https://github.com/r/t/pull/{100 + i}" if i < 3 else None,
                         "_hub_host": "h"})
        gate = {"https://github.com/r/t/pull/100": "success", "https://github.com/r/t/pull/101": "failure"}
        k = compute_pr_kpi(runs, [], now=self.NOW, gate_status=gate)["24h"]
        m = k["models"][0]
        self.assertEqual(m["verified_issues"], 3)
        self.assertEqual(m["ci_green_issues"], 1)
        self.assertEqual(m["ci_green_rate"], 5.0)
        self.assertEqual(m["gate"], {"success": 1, "failure": 1, "unknown": 1})
        self.assertEqual(k["totals"]["ci_green_issues"], 1)

    def test_no_gate_keys_without_gate_status(self):
        runs = [{"ts": "2026-12-15T10:00:00Z", "model": "m", "repo": "r/t", "number": 1, "outcome": "completed", "_hub_host": "h"}]
        m = compute_pr_kpi(runs, [], now=self.NOW)["24h"]["models"][0]
        self.assertNotIn("ci_green_issues", m)


if __name__ == "__main__":
    unittest.main()
