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
        rows = mr.rank_models(mr.aggregate(self.payloads()), mr.build_price_index(PRICES), input_share=0.9, min_runs=20)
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
        # Fewer than 30 merged PRs with a cost: not on the frontier (benchmarks rule).
        self.assertFalse(flash["cost_sufficient"] or flash["pareto"])  # ~6 merged PRs with a cost
        self.assertTrue(top["cost_sufficient"] and top["pareto"])  # 38: alone on the frontier
        relaxed = {r["model"]: r for r in mr.rank_models(mr.aggregate(self.payloads()), mr.build_price_index(PRICES),
                                                         input_share=0.9, min_cost_n=0, min_runs=20)}
        self.assertTrue(relaxed["flash-2"]["pareto"] and relaxed["claude-x-1"]["pareto"])  # cheaper vs better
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
        rows = mr.rank_models(mr.aggregate(p), mr.build_price_index(PRICES), min_runs=20)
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

    def test_known_needs_fifty_runs(self):
        self.assertEqual(mr.MIN_RUNS, 50)
        p = {"h": {"ranked": [row("m-49", 49, 40, 30, 2, known=49), row("m-50", 50, 40, 30, 2, known=50)]}}
        by = {r["model"]: r for r in mr.rank_models(mr.aggregate(p), {})}
        self.assertEqual((by["m-49"]["confidence"], by["m-50"]["confidence"]), ("low", "high"))

    def test_ci_green_counts_only_passing_verified_prs(self):
        runs = []
        for i in range(50):
            runs.append({"ts": "2026-12-15T10:00:00Z", "model": "m", "repo": "r/t", "number": i, "outcome": "completed",
                         "pr_verified": "true" if i < 3 else None, "pr_url": f"https://github.com/r/t/pull/{100 + i}" if i < 3 else None,
                         "_hub_host": "h"})
        gate = {"https://github.com/r/t/pull/100": "success", "https://github.com/r/t/pull/101": "failure"}
        k = compute_pr_kpi(runs, [], now=self.NOW, gate_status=gate)["24h"]
        m = k["models"][0]
        self.assertEqual(m["verified_issues"], 3)
        self.assertEqual(m["ci_green_issues"], 1)
        self.assertEqual(m["ci_green_rate"], 2.0)
        self.assertEqual(m["gate"], {"success": 1, "failure": 1, "unknown": 1})
        self.assertEqual(k["totals"]["ci_green_issues"], 1)

    def test_no_gate_keys_without_gate_status(self):
        runs = [{"ts": "2026-12-15T10:00:00Z", "model": "m", "repo": "r/t", "number": 1, "outcome": "completed", "_hub_host": "h"}]
        m = compute_pr_kpi(runs, [], now=self.NOW)["24h"]["models"][0]
        self.assertNotIn("ci_green_issues", m)


class TestEffort(unittest.TestCase):
    def test_normalize(self):
        self.assertEqual(mr.normalize_effort("Med"), "medium")
        self.assertEqual(mr.normalize_effort("x-high"), "xhigh")
        self.assertEqual(mr.normalize_effort(None), "unknown")
        self.assertEqual(mr.normalize_effort("auto"), "default")
        self.assertEqual(mr.normalize_effort("turbo"), "other")

    def test_split_suffix(self):
        self.assertEqual(mr.split_effort("gemini-4-neon-medium", "unknown"), ("gemini-4-neon", "medium"))
        self.assertEqual(mr.split_effort("gemini-4-hydrogen-high", "high"), ("gemini-4-hydrogen", "high"))
        self.assertEqual(mr.split_effort("qwen-max", None), ("qwen-max", "unknown"))
        self.assertEqual(mr.split_effort("anthropic/claude-opus-5-5", "low"), ("claude-opus-5-5", "low"))

    def payloads(self):
        return {
            "h1": {"group_by": "model_effort_config", "ranked": [
                {**row("claude-x-1", 30, 20, 15, 3), "effort": "high", "configuration": "a"},
                {**row("claude-x-1", 10, 5, 4, 1), "effort": "high", "configuration": "b"},
                {**row("claude-x-1", 25, 5, 2, 4), "effort": "low"},
            ]},
            "h2": {"ranked": [{**row("gemini-n-medium", 12, 3, 2, 1), "effort": "unknown"}]},
        }

    def test_aggregate_folds_configs(self):
        agg = mr.aggregate(self.payloads(), by_effort=True)
        self.assertEqual(set(agg), {"claude-x-1@high", "claude-x-1@low", "gemini-n@medium"})
        hi = agg["claude-x-1@high"]
        self.assertEqual((hi["runs"], hi["merged_prs"], hi["model"], hi["effort"]), (40, 19, "claude-x-1", "high"))
        self.assertEqual(len(hi["hubs"]), 1)
        self.assertEqual(hi["hubs"][0]["runs"], 40)

    def test_combined_rows_rank_model_plus_effort(self):
        rows = mr.rank_models(mr.aggregate(self.payloads(), by_effort=True), mr.build_price_index(PRICES))
        self.assertEqual(rows[0]["key"], "claude-x-1@high")
        self.assertEqual(rows[0]["model"], "claude-x-1")
        self.assertEqual(rows[0]["label"], "claude-x-1 · high")
        self.assertEqual(rows[0]["provider"], "anthropic")  # price looked up on the base model
        self.assertLess(rows[0]["rank"], next(r["rank"] for r in rows if r["key"] == "claude-x-1@low"))

    def test_hub_without_split_counts_as_not_reported(self):
        # Model-level payload (no group_by echo, no effort field) in the combined source.
        src = {"old": {"ranked": [row("claude-x-1", 30, 15, 10, 5)]},
               "new": {"group_by": "model_effort_config", "ranked": [{**row("claude-x-1", 20, 10, 8, 0), "effort": "low"}]}}
        rows = {r["key"]: r for r in mr.rank_models(mr.aggregate(src, by_effort=True), merge_fallback={"claude-x-1": (18, 5)})}
        un = rows["claude-x-1@unknown"]
        self.assertEqual(un["label"], "claude-x-1 · not reported")
        self.assertEqual(un["merge_rate_source"], "row")  # that hub reported closed PRs
        self.assertEqual(un["merge_rate"], round(10 / 15 * 100, 1))
        self.assertEqual(rows["claude-x-1@low"]["merge_rate_source"], "model")

    def test_split_without_closed_counts_uses_model_merge_rate(self):
        split = {"h": {"group_by": "model_effort_config", "ranked": [
            {**row("m", 40, 20, 18, 0), "prs": 22, "effort": "high"},
            {**row("m", 40, 10, 9, 0), "prs": 11, "effort": "low"},
        ]}}
        rows = {r["key"]: r for r in mr.rank_models(mr.aggregate(split, by_effort=True), merge_fallback={"m": (30, 10)})}
        hi = rows["m@high"]
        self.assertEqual(hi["merge_rate_source"], "model")
        self.assertEqual(hi["merge_rate"], 75.0)
        self.assertEqual(hi["success_rate"], 37.5)
        self.assertIsNone(hi["merge_score"])
        self.assertGreater(hi["success_rate"], rows["m@low"]["success_rate"])
        none = mr.rank_models(mr.aggregate(split, by_effort=True))
        self.assertEqual(none[0]["merge_rate_source"], "unknown")
        self.assertIsNone(none[0]["merge_rate"])

    def test_cost_per_merged_ignores_agent_prs_and_prefers_hub_cost(self):
        prices = mr.build_price_index(PRICES)
        # 4 runs, 2 verified, but 300 merged PRs (a hive's own agents, no runs).
        agg = mr.aggregate({"h": {"ranked": [row("claude-x-1", 4, 2, 300, 0, tokens=40000, known=4)]}})
        m = mr.rank_models(agg, prices, input_share=0.5)[0]
        cpr = 10000 / 1e6 * (0.5 * 4 + 0.5 * 20)
        self.assertAlmostEqual(m["cost_per_run_usd"], cpr, places=5)
        self.assertAlmostEqual(m["cost_per_merged_usd"], round(cpr / 0.5, 5), places=5)  # success = 0.5 * 1.0
        self.assertEqual(m["cost_source"], "list price")
        hub = mr.aggregate({"h": {"ranked": [row("claude-x-1", 4, 2, 2, 0, tokens=40000, known=4,
                                                 cost_per_merged_pr_usd={"total": 0.07})]}})
        m = mr.rank_models(hub, prices, input_share=0.5)[0]
        self.assertEqual((m["cost_per_merged_usd"], m["cost_source"]), (0.07, "hub"))
        self.assertIsNotNone(m["list_cost_per_merged_usd"])

    def test_own_usage_by_effort(self):
        runs = [{"model": "nvidia/nemo-3", "effort": "high", "input_tokens": 90, "output_tokens": 10}]
        self.assertEqual(mr.own_usage_by_model(runs, by_effort=True), {"nemo-3@high": (100.0, 1)})


class TestSpeedFrontier(unittest.TestCase):
    def test_frontier_needs_both_knobs(self):
        sp = lambda t, n=20: {"timed_runs": n, "minutes_per_verified_pr": t}  # noqa: E731
        rows = [{"confidence": "high", "success_rate": 70, "speed": sp(30)},   # most accurate
                {"confidence": "high", "success_rate": 50, "speed": sp(10)},   # fastest
                {"confidence": "high", "success_rate": 40, "speed": sp(40)},   # dominated
                {"confidence": "low", "success_rate": 90, "speed": sp(5)},     # low confidence
                {"confidence": "high", "success_rate": 95, "speed": sp(1, n=3)}]  # too few timed runs
        rows.append({"confidence": "high", "success_rate": 0, "speed": {"timed_runs": 99, "minutes_per_verified_pr": None}})  # fails fast
        mr.speed_frontier(rows)
        self.assertEqual([r["speed_pareto"] for r in rows], [True, True, False, False, False, False])


class TestForgeAgnostic(unittest.TestCase):
    def test_hive_username_independent_of_github(self):
        import os
        from unittest import mock
        from app.config import Config
        with mock.patch.dict(os.environ, {"HIVE_USERNAME": "someone", "GITHUB_AUTHOR": ""}, clear=False):
            c = Config.from_env()
        self.assertEqual(c.hive_username, "someone")
        self.assertEqual(c.github_author, "")
        with mock.patch.dict(os.environ, {"GITHUB_AUTHOR": "gh-user"}, clear=False):
            os.environ.pop("HIVE_USERNAME", None)
            self.assertEqual(Config.from_env().hive_username, "gh-user")

    def test_ranking_module_has_no_forge_calls(self):
        import inspect
        src = inspect.getsource(mr).lower()
        for needle in ("github", "gitlab", "forgejo", "api.github"):
            self.assertNotIn(needle, src)


if __name__ == "__main__":
    unittest.main()
