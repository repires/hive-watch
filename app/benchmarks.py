"""Hive Commons public benchmarks (hivecommons.dev/benchmarks) as a second source.

The benchmarks index is per pull request (one record = one unit of agent work
on one PR, from each hive's signed evidence bundle), not per contributor run,
so its merge rate (merged / PRs opened) answers "once a PR exists, does it
merge" while the hub ranking answers "does a run end in a merged PR". This
module aggregates the index's pre-bucketed ``cells`` the way the benchmarks
page does (95% Wilson intervals, rates need n >= 10, cost per merged PR needs
30 merged PRs with a cost) and keys models so they join the hub ranking.
Effort is not split there: the exporter strips it from the canonical id.
"""

from __future__ import annotations

import re
from typing import Any, Iterable

from .model_ranking import canonical_model, wilson

MIN_N_RATE = 10
MIN_N_COST = 30
ROLES = ("author", "reviewer")
_SUM = ("n", "opened", "merged", "ci_n", "ci_green", "cost_n", "cost_usd", "cost_merged", "cost_merged_usd",
        "revert_n", "reverted", "interventions", "retries")
PSEUDO = frozenset({"", "unknown", "auto"})


def join_key(model: str) -> str:
    """Key both sources agree on: canonical id, version 'v' dropped (deepseek-v4.1 = deepseek-4.1)."""
    s = canonical_model(model)
    return re.sub(r"(^|-)v(\d)", r"\1\2", s)


def hist_median(hist: list[float], buckets: list[float]) -> float | None:
    """Midpoint of the log-scale bucket holding the 50th percentile (as the page does)."""
    total = sum(hist or [])
    if not total or not buckets:
        return None
    acc = 0.0
    for i, v in enumerate(hist):
        acc += v
        if acc * 2 >= total:
            lo = 0.0 if i == 0 else buckets[i - 1]
            hi = buckets[i] if i < len(buckets) else buckets[-1] * 2
            return (lo + hi) / 2
    return None


def _pct(v: float | None) -> float | None:
    return round(v * 100, 1) if v is not None else None


def _rate(k: float, n: float, min_n: int = MIN_N_RATE) -> dict[str, Any]:
    ci = wilson(k, n)
    return {
        "rate": _pct(k / n) if n else None,
        "ci95": [_pct(ci[0]), _pct(ci[1])] if ci else None,
        "n": int(n),
        "sufficient": n >= min_n,
    }


def _group(cells: Iterable[dict[str, Any]], key_fn, buckets: list[float]) -> list[dict[str, Any]]:
    groups: dict[str, dict[str, Any]] = {}
    for c in cells:
        key = key_fn(c)
        if not key:
            continue
        g = groups.setdefault(key, {"key": key, "wall": [0.0] * (len(buckets) + 1), "ids": {}, "harnesses": {},
                                    "hives": set(), "basis": {}, **{f: 0.0 for f in _SUM}})
        for f in _SUM:
            g[f] += float(c.get(f) or 0)
        for i, v in enumerate(c.get("wall") or []):
            if i < len(g["wall"]):
                g["wall"][i] += float(v or 0)
        raw = str(c.get("model") or "")
        if raw:
            g["ids"][raw] = g["ids"].get(raw, 0) + int(c.get("n") or 0)
        h = str(c.get("harness") or "other")
        g["harnesses"][h] = g["harnesses"].get(h, 0) + int(c.get("n") or 0)
        if c.get("hive_id"):
            g["hives"].add(c["hive_id"])
        for b, v in (c.get("cost_basis_n") or {}).items():
            g["basis"][b] = g["basis"].get(b, 0) + int(v or 0)
    out = []
    for g in groups.values():
        n = g["n"]
        cpm = g["cost_merged_usd"] / g["cost_merged"] if g["cost_merged"] else None
        attributed = g["basis"].get("reported", 0) + g["basis"].get("tokens_x_pricing", 0)
        out.append({
            "key": g["key"],
            "records": int(n),
            "opened": int(g["opened"]),
            "merged": int(g["merged"]),
            "merge_rate": _rate(g["merged"], g["opened"]),
            "ci_green_first_try": _rate(g["ci_green"], g["ci_n"]),
            "revert_rate_14d": _rate(g["reverted"], g["revert_n"]),
            "cost_per_merged_usd": round(cpm, 4) if cpm is not None else None,
            "cost_merged_n": int(g["cost_merged"]),
            "cost_sufficient": cpm is not None and g["cost_merged"] >= MIN_N_COST,
            "cost_coverage": _pct(g["cost_n"] / n) if n else None,
            "cost_attributed_share": _pct(attributed / n) if n else None,
            "median_hours_to_merge": hist_median(g["wall"], buckets),
            "interventions_per_record": round(g["interventions"] / n, 3) if n else None,
            "retries_per_record": round(g["retries"] / n, 3) if n else None,
            "hives": len(g["hives"]),
            "harnesses": sorted(({"harness": k, "records": v} for k, v in g["harnesses"].items()), key=lambda x: -x["records"]),
            "raw_ids": [k for k, _ in sorted(g["ids"].items(), key=lambda kv: -kv[1])[:6]],
        })
    return sorted(out, key=lambda r: (-(r["merge_rate"]["ci95"] or [0])[0] if r["merge_rate"]["sufficient"] else 1, -r["records"]))


def summarize(index: dict[str, Any], max_rows: int = 80) -> dict[str, Any]:
    """Per-model and per-harness leaderboards (agent-authored and review work)."""
    buckets = [float(b) for b in index.get("wall_buckets_h") or []]
    cells = [c for c in index.get("cells") or [] if not c.get("synthetic")]
    out: dict[str, Any] = {
        "generated_at": index.get("generated_at"),
        "source_commit": index.get("source_commit"),
        "records": int(index.get("count") or 0),
        "hives": int(index.get("hive_count") or 0),
        "price_table_as_of": (index.get("cost") or {}).get("price_table_as_of"),
        "min_n_rate": MIN_N_RATE,
        "min_n_cost": MIN_N_COST,
        "roles": {},
    }
    for role in ROLES:
        rc = [c for c in cells if c.get("role") == role]
        models = _group(rc, lambda c: None if join_key(c.get("canonical") or c.get("model") or "") in PSEUDO
                        else join_key(c.get("canonical") or c.get("model") or ""), buckets)
        out["roles"][role] = {
            "records": int(sum(float(c.get("n") or 0) for c in rc)),
            "models": models[:max_rows],
            "harnesses": _group(rc, lambda c: str(c.get("harness") or "other"), buckets),
        }
    return out


def by_join_key(summary: dict[str, Any] | None, role: str = "author") -> dict[str, dict[str, Any]]:
    if not summary:
        return {}
    return {m["key"]: m for m in ((summary.get("roles") or {}).get(role) or {}).get("models") or []}


METHOD = {
    "source": "hivecommons.dev/benchmarks data/index.json: per-PR records from each hive's signed evidence bundle (CC-BY-4.0)",
    "unit": "one PR record (agent-authored, or an agent review of someone's PR); synthetic records excluded",
    "merge_rate": "merged / records with a PR opened, 95% Wilson; n >= 10 to count",
    "ci_green_first_try": "CI green on the first push / records with CI captured",
    "cost_per_merged": "sum of cost estimates over merged PRs / merged PRs with a cost; needs 30 such PRs; coverage = records with a cost",
    "effort": "not split: the exporter strips the effort suffix, so a benchmark row covers every effort of the model",
    "join": "canonical id with a version 'v' dropped (deepseek-v4.1-flash = deepseek-4.1-flash)",
    "confounders": "models are not assigned at random (harder tasks go to bigger models); treat differences as observational",
}
