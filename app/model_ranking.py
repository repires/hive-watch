"""Cross-hub model ranking: effectiveness and cost-effectiveness.

Inputs are public, read-only data:

* every hub's ``/api/contribute/effective-models`` payload (ranked and
  insufficient rows; the hub has already folded raw model ids into one
  canonical name and counted every contributor's runs and PRs, not ours only);
* list prices per token from a public price list (OpenRouter's
  ``/api/v1/models``), matched to the canonical model name.

Method (kept deliberately simple, in the spirit of
akitaonrails.com's LLM benchmarks v4/v5: quality, cost and speed are separate
columns and never blended into one score; small differences are noise):

* ``yield``      = verified-PR runs / runs (Danathar's "verified PRs per issue").
* ``merge_rate`` = merged PRs / (merged + closed unmerged): maintainers' verdict.
* ``success``    = yield x merge_rate, the expected merged PR per attempted run.
  Its 95% interval multiplies the two Wilson bounds (conservative).
* Rank by the lower bound of ``success`` so a lucky small sample cannot top
  the table; rows whose intervals overlap the row above are marked as a tie.
* Cost per run = tokens per run x blended list price (input share measured
  from our own runs, default 0.9; no cache discount, so it is an upper bound
  like the "No-Cache $" column of benchmark v5). Cost per merged PR = cost per
  run x runs / merged PRs. ``pareto`` marks models no other model beats on both
  success and cost per merged PR.
"""

from __future__ import annotations

import math
import re
from typing import Any, Iterable

MIN_RUNS = 50  # maintainer bar (2026-12-16): 50 runs before a model is known
MIN_DECIDED_PRS = 10
# hivecommons/benchmarks METHODOLOGY.md section 4: rates need n >= 10, cost
# per merged PR needs 30 merged PRs with a cost estimate.
MIN_N_RATE = 10
MIN_N_COST = 30
DEFAULT_INPUT_SHARE = 0.9
TIER_CUTOFFS = (("A", 0.45), ("B", 0.30), ("C", 0.15))  # on success point estimate; below = D

_SUM_FIELDS = (
    "prs",
    "merged_prs",
    "closed_unmerged",
    "runs",
    "verified_pr_runs",
    "first_pass_merged",
    "nothing_to_ship_runs",
    "environment_failed_runs",
    "setup_failed_runs",
    "task_failed_runs",
    "failed_runs",
    "usage_known_runs",
    "reverted_14d",
    "revert_eligible_14d",
    "distinct_contributors",
    "maintainer_edited_prs",
    "maintainer_edit_samples",
    "first_push_ci_passed",
    "first_push_ci_samples",
)

# Hub buckets that are not a model: runs whose model the hub could not
# attribute, and router combo aliases (one name for a pool of models).
PSEUDO_MODELS = frozenset({"", "hive", "unknown", "none", "null", "model-source-unknown", "router-alias-unresolved"})


def is_pseudo_model(key: str, aliases: Iterable[str] = ()) -> bool:
    k = str(key or "").lower()
    if k in PSEUDO_MODELS or k.startswith("router-alias") or k.startswith("hive-") and k.endswith(("free", "combo")):
        return True
    return k in {str(a).lower() for a in aliases}


_VARIANT_SUFFIX = re.compile(r":(free|batch|tee|beta|extended|nitro|floor|thinking)$")


def wilson(k: float, n: float, z: float = 1.96) -> tuple[float, float] | None:
    if not n or n <= 0:
        return None
    p = min(max(k / n, 0.0), 1.0)
    denom = 1 + z * z / n
    centre = (p + z * z / (2 * n)) / denom
    half = z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n)) / denom
    return (max(0.0, centre - half), min(1.0, centre + half))


def canonical_model(name: str) -> str:
    """Fold a raw or canonical model id to a comparable key.

    ``9router/openrouter/nvidia/nemotron-3.5-lightning:free`` and
    ``nvidia/nemotron-3.5-lightning`` both become ``nemotron-3.5-lightning``.
    Underscores and repeated dashes are normalised; version dots stay.
    """
    s = str(name or "").strip().lower()
    s = _VARIANT_SUFFIX.sub("", s)
    s = s.rsplit("/", 1)[-1]
    s = s.replace("_", "-")
    s = re.sub(r"-{2,}", "-", s)
    s = s.strip("-.")
    # Hub labels for one setup, not a different model.
    for suffix in ("-contributor",):
        if s.endswith(suffix) and len(s) > len(suffix):
            s = s[: -len(suffix)]
    # A free route of a model is the same weights (muse-ember-1.1-free).
    if s.endswith("-free") and len(s) > 5:
        s = s[: -len("-free")]
    return s


EFFORT_LEVELS = ("minimal", "low", "medium", "high", "xhigh", "max")
_EFFORT_ALIASES = {
    "min": "minimal", "minimum": "minimal", "none": "minimal",
    "lo": "low", "med": "medium", "mid": "medium", "normal": "medium",
    "hi": "high", "x-high": "xhigh", "extra-high": "xhigh", "extra_high": "xhigh", "very-high": "xhigh",
    "maximum": "max", "ultra": "max",
    "auto": "default", "": "unknown", "null": "unknown", "unspecified": "unknown",
}
# Effort baked into a model id (gemini-4-neon-medium). "max" is left out on
# purpose: qwen-max and friends are model names, not effort levels.
_EFFORT_SUFFIX = re.compile(r"-(minimal|low|medium|high|xhigh)$")


def normalize_effort(effort: Any) -> str:
    """Map a hub/relay effort value to minimal..max, default, unknown or other."""
    e = str(effort if effort is not None else "").strip().lower()
    e = _EFFORT_ALIASES.get(e, e)
    if e in EFFORT_LEVELS or e in ("default", "unknown"):
        return e
    return "other"


def split_effort(model: str, effort: Any = None) -> tuple[str, str]:
    """(canonical base model, effort bucket). A ``-low|-medium|-high|-xhigh``
    suffix on the id is the effort when the reported one says nothing more."""
    base = canonical_model(model)
    eff = normalize_effort(effort)
    m = _EFFORT_SUFFIX.search(base)
    if m and len(base) > len(m.group(0)):
        base = base[: m.start()]
        if eff in ("unknown", "default", "other"):
            eff = m.group(1)
    return base, eff


def is_local_model(name: str) -> bool:
    s = str(name or "").lower()
    return any(tag in s for tag in ("gguf", "-q4", "-q5", "-q6", "-q8", "mlx", "awq", "gptq", "ollama"))


def build_price_index(models: Iterable[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    """Index a price list (OpenRouter ``data`` rows) by canonical model name.

    Prefers the base (paid) variant for list price and remembers whether a
    ``:free`` route exists. Prices are USD per token in the source; stored per
    million tokens.
    """
    index: dict[str, dict[str, Any]] = {}
    for m in models or []:
        mid = str(m.get("id") or "")
        if not mid:
            continue
        key = canonical_model(mid)
        variant = _VARIANT_SUFFIX.search(mid.lower())
        pricing = m.get("pricing") or {}
        try:
            pin = float(pricing.get("prompt") or 0) * 1e6
            pout = float(pricing.get("completion") or 0) * 1e6
            pcache = pricing.get("input_cache_read")
            pcache = float(pcache) * 1e6 if pcache not in (None, "") else None
        except (TypeError, ValueError):
            continue
        entry = index.setdefault(key, {"free_route": False})
        if variant and variant.group(1) == "free":
            entry["free_route"] = True
            continue
        if variant:  # batch / tee / ... are not list price
            entry.setdefault("_variant", {"id": mid, "in": pin, "out": pout, "cache_read": pcache})
            continue
        if pin < 0 or pout < 0:
            continue
        entry.update({"id": mid, "in": pin, "out": pout, "cache_read": pcache})
    for key, entry in index.items():
        if "in" not in entry and "_variant" in entry:
            entry.update(entry["_variant"])
        entry.pop("_variant", None)
    return {k: v for k, v in index.items() if "in" in v or v.get("free_route")}


def lookup_price(model: str, index: dict[str, dict[str, Any]]) -> dict[str, Any] | None:
    key = canonical_model(model)
    if key in index:
        return index[key]
    # Hubs drop date stamps and size suffixes the price list keeps
    # (deepseek-v4.1-flash vs deepseek-v4.1-flash-1214): accept a unique
    # price-list key that starts with ours followed by a dash.
    cands = [k for k in index if k.startswith(key + "-") and "in" in index[k]]
    if len(cands) == 1:
        return index[cands[0]]
    return None


def hub_model_rows(payload: dict[str, Any]) -> list[dict[str, Any]]:
    rows = []
    for bucket in ("ranked", "insufficient"):
        for r in payload.get(bucket) or []:
            if isinstance(r, dict) and r.get("model"):
                rows.append({**r, "_bucket": bucket})
    return rows


def _num(v: Any) -> float:
    try:
        return float(v or 0)
    except (TypeError, ValueError):
        return 0.0


def aggregate(hub_payloads: dict[str, dict[str, Any]], by_effort: bool = False) -> dict[str, dict[str, Any]]:
    """Sum each model's counters across hubs. ``hub_payloads``: host -> payload.

    ``by_effort``: payloads come from ``group_by=model_effort_config`` and
    rows are keyed ``model@effort`` (run configurations of one effort fold
    together)."""
    models: dict[str, dict[str, Any]] = {}
    for host, payload in sorted(hub_payloads.items()):
        hub_rows = hub_model_rows(payload or {})
        # The hub's split view does not count closed-unmerged PRs (it only
        # tallies prs and merged), so a zero there is "not reported".
        closed_reported = any(_num(r.get("closed_unmerged")) > 0 for r in hub_rows)
        for r in hub_rows:
            if by_effort:
                base, effort = split_effort(r["model"], r.get("effort"))
                key = f"{base}@{effort}" if base else ""
            else:
                base, effort = canonical_model(r["model"]), None
                key = base
            if not key:
                continue
            g = models.setdefault(
                key,
                {
                    "model": base,
                    "effort": effort,
                    "closed_reported": True,
                    "closed_missing_hubs": 0,
                    "names": set(),
                    "backends": set(),
                    "hubs": [],
                    "tokens": 0.0,
                    "hub_cost_usd": 0.0,
                    "hub_cost_merged": 0.0,
                    "claim_minutes_weighted": 0.0,
                    "claim_minutes_weight": 0.0,
                    "review_rounds_weighted": 0.0,
                    "review_rounds_weight": 0.0,
                    "merge_minutes_weighted": 0.0,
                    "merge_minutes_weight": 0.0,
                    "harnesses": {},
                    **{f: 0.0 for f in _SUM_FIELDS},
                },
            )
            if by_effort and not closed_reported and (_num(r.get("merged_prs")) or _num(r.get("prs"))):
                g["closed_reported"] = False
                g["closed_missing_hubs"] += 1
            g["names"].add(str(r["model"]))
            for b in r.get("backends") or ([r.get("backend")] if r.get("backend") else []):
                g["backends"].add(str(b))
            for sp in r.get("model_spellings") or []:
                if sp:
                    g["names"].add(str(sp))
            for src in r.get("sources") or []:
                if isinstance(src, dict) and src.get("model"):
                    g["names"].add(str(src["model"]))
            for f in _SUM_FIELDS:
                g[f] += _num(r.get(f))
            usage = r.get("token_usage") or {}
            g["tokens"] += _num(usage.get("executor")) + _num(usage.get("prewalk")) + _num(usage.get("advisor"))
            hub_cost = (r.get("cost_per_merged_pr_usd") or {}).get("total") if isinstance(r.get("cost_per_merged_pr_usd"), dict) else None
            if hub_cost is not None and _num(r.get("merged_prs")) > 0:
                g["hub_cost_usd"] += _num(hub_cost) * _num(r.get("merged_prs"))
                g["hub_cost_merged"] += _num(r.get("merged_prs"))
            rr = r.get("avg_review_rounds")
            if rr is not None and _num(r.get("merged_prs")) > 0:
                g["review_rounds_weighted"] += _num(rr) * _num(r.get("merged_prs"))
                g["review_rounds_weight"] += _num(r.get("merged_prs"))
            ttm = r.get("median_pr_to_merge_minutes")
            if ttm is not None and _num(r.get("pr_to_merge_samples")) > 0:
                g["merge_minutes_weighted"] += _num(ttm) * _num(r.get("pr_to_merge_samples"))
                g["merge_minutes_weight"] += _num(r.get("pr_to_merge_samples"))
            cli = r.get("cli") or (r.get("backends") or [None])[0] or r.get("backend")
            if cli and (_num(r.get("runs")) or _num(r.get("prs"))):
                g["harnesses"][str(cli)] = g["harnesses"].get(str(cli), 0) + int(_num(r.get("runs")) or _num(r.get("prs")))
            mins = r.get("median_claim_to_pr_minutes")
            if mins is not None and _num(r.get("prs")) > 0:
                g["claim_minutes_weighted"] += _num(mins) * _num(r.get("prs"))
                g["claim_minutes_weight"] += _num(r.get("prs"))
            prev = next((h for h in g["hubs"] if h["host"] == host), None)
            if prev is not None:
                prev["runs"] += int(_num(r.get("runs")))
                prev["merged_prs"] += int(_num(r.get("merged_prs")))
                prev["verified"] += int(_num(r.get("verified_pr_runs")))
                prev["closed"] += int(_num(r.get("closed_unmerged")))
                rk = r.get("effectiveness_rank")
                if rk is not None and (prev["rank"] is None or rk < prev["rank"]):
                    prev["rank"], prev["tier"], prev["bucket"] = rk, r.get("tier"), r["_bucket"]
                continue
            g["hubs"].append(
                {
                    "host": host,
                    "rank": r.get("effectiveness_rank"),
                    "tier": r.get("tier"),
                    "bucket": r["_bucket"],
                    "runs": int(_num(r.get("runs"))),
                    "merged_prs": int(_num(r.get("merged_prs"))),
                    "verified": int(_num(r.get("verified_pr_runs"))),
                    "closed": int(_num(r.get("closed_unmerged"))),
                    "closed_reported": closed_reported,
                }
            )
    return models


def _tier(success: float | None) -> str | None:
    if success is None:
        return None
    for name, cut in TIER_CUTOFFS:
        if success >= cut:
            return name
    return "D"


def rank_models(
    agg: dict[str, dict[str, Any]],
    price_index: dict[str, dict[str, Any]] | None = None,
    input_share: float | None = None,
    min_runs: int = MIN_RUNS,
    min_decided: int = MIN_DECIDED_PRS,
    combo_aliases: Iterable[str] = (),
    own_usage: dict[str, tuple[float, int]] | None = None,
    merge_fallback: dict[str, tuple[int, int]] | None = None,
    min_cost_n: int = MIN_N_COST,
) -> list[dict[str, Any]]:
    """Rank ``agg``. ``own_usage`` maps a canonical model to (tokens, runs)
    from our own relays' runs; it fills tokens per run where no hub row
    reported usage (only omp runs report tokens to hubs)."""
    own_usage = own_usage or {}
    price_index = price_index or {}
    combo_aliases = [canonical_model(a) for a in combo_aliases or ()]
    share = input_share if input_share is not None and 0 < input_share < 1 else DEFAULT_INPUT_SHARE
    out: list[dict[str, Any]] = []
    for key, g in agg.items():
        base = g.get("model") or key
        effort = g.get("effort")
        pseudo = is_pseudo_model(base, combo_aliases)
        runs = int(g["runs"])
        merged = int(g["merged_prs"])
        closed = int(g["closed_unmerged"])
        decided = merged + closed
        merge_source = "row"
        mk, mc = merged, closed
        if not g.get("closed_reported", True) and merge_fallback and base in merge_fallback:
            # Effort row without closed counts: use the model's merge rate
            # over all efforts (yield stays this effort's own).
            mk, mc = merge_fallback[base]
            merge_source = "model"
        elif not g.get("closed_reported", True):
            merge_source = "unknown"
        vruns = int(g["verified_pr_runs"])
        y = vruns / runs if runs else None
        if merge_source == "unknown":
            mk = mc = 0
        mr = mk / (mk + mc) if mk + mc else None
        y_ci = wilson(vruns, runs)
        mr_ci = wilson(mk, mk + mc) or ((0.0, 1.0) if y_ci else None)
        if y is not None and mr is not None:
            success = y * mr
        elif y == 0:
            success = 0.0  # never produced a verified PR: no merge rate needed
        else:
            success = None
        s_ci = (y_ci[0] * mr_ci[0], y_ci[1] * mr_ci[1]) if y_ci and mr_ci else None
        # Few decided PRs still rank when the interval is already below tier C
        # (hundreds of runs, almost no PRs): "clearly bad" is a result too.
        clearly_low = s_ci is not None and s_ci[1] < TIER_CUTOFFS[-1][1]
        high = not pseudo and runs >= min_runs and success is not None and (mk + mc >= min_decided or clearly_low)
        if pseudo:
            confidence = "unattributed"
        elif high:
            confidence = "high"
        elif runs or decided:
            confidence = "low"
        else:
            confidence = "none"
        insufficient = not high
        known = int(g["usage_known_runs"])
        tokens_per_run = g["tokens"] / known if known and g["tokens"] else None
        tokens_source = "hubs" if tokens_per_run is not None else None
        if tokens_per_run is None and key in own_usage and own_usage[key][1] > 0 and own_usage[key][0] > 0:
            tokens_per_run = own_usage[key][0] / own_usage[key][1]
            known = own_usage[key][1]
            tokens_source = "our runs"

        local = all(is_local_model(n) for n in g["names"]) if g["names"] else False
        price = None if local else lookup_price(base, price_index)
        if price is None:
            for n in sorted(g["names"]):
                price = None if is_local_model(n) else lookup_price(n, price_index)
                if price:
                    break
        pin = price.get("in") if price else None
        pout = price.get("out") if price else None
        cost_per_run = None
        if tokens_per_run is not None and pin is not None and pout is not None:
            cost_per_run = tokens_per_run / 1e6 * (share * pin + (1 - share) * pout)
        hub_cpm = g["hub_cost_usd"] / g["hub_cost_merged"] if g["hub_cost_merged"] else None
        if local:
            price_source = "local"
        elif price and "in" in price:
            price_source = "openrouter:" + str(price.get("id"))
        elif price and price.get("free_route"):
            price_source = "free-only"
        else:
            price_source = None

        # Cost per merged PR = cost per run / merged PR per run. Dividing run
        # cost by merged PRs instead counts PRs a hive's own agents merged
        # with no contributor run (3 runs, 296 merged -> almost free).
        list_cpm = cost_per_run / success if cost_per_run is not None and success else None
        cost_per_verified = cost_per_run / y if cost_per_run is not None and y else None
        # The hub prices its own token buckets (cache reads included), so its
        # figure wins; the list-price estimate has no cache discount.
        if hub_cpm is not None:
            cost_per_merged, cost_source = hub_cpm, "hub"
            cost_n = g["hub_cost_merged"]
        elif list_cpm is not None:
            cost_per_merged, cost_source = list_cpm, "list price"
            cost_n = known * success  # expected merged PRs among runs with usage
        else:
            cost_per_merged, cost_source, cost_n = None, None, 0
        pct = lambda v: round(v * 100, 1) if v is not None else None  # noqa: E731
        out.append(
            {
                "model": base,
                **({"effort": effort, "key": key, "label": f"{base} · {'not reported' if effort == 'unknown' else effort}"}
                   if effort is not None else {}),
                "aliases": sorted(g["names"])[:8],
                "backends": sorted(g["backends"]),
                "provider": (str(price.get("id")).split("/", 1)[0] if price and price.get("id") else None),
                "hubs": len({h["host"] for h in g["hubs"]}),
                # Every hub's counts: the tab's hub filter recomputes from these.
                "hub_ranks": sorted(g["hubs"], key=lambda h: (h["rank"] is None, h["rank"] or 0)),
                "runs": runs,
                "issues": runs,
                "verified_prs": vruns,
                "verified_issues": vruns,
                "prs": int(g["prs"]),
                "merged_prs": merged,
                "closed_unmerged": closed,
                "first_pass_merged": int(g["first_pass_merged"]),
                "nothing_to_ship_runs": int(g["nothing_to_ship_runs"]),
                "environment_failed_runs": int(g["environment_failed_runs"]),
                "setup_failed_runs": int(g["setup_failed_runs"]),
                "reverted_14d": int(g["reverted_14d"]),
                "contributors": int(g["distinct_contributors"]),
                "yield_rate": pct(y),
                "yield_ci95": [pct(y_ci[0]), pct(y_ci[1])] if y_ci else None,
                "merge_rate": pct(mr),
                **({"merge_rate_source": merge_source} if effort is not None else {}),
                "merge_ci95": [pct(mr_ci[0]), pct(mr_ci[1])] if mr_ci else None,
                "first_pass_rate": pct(g["first_pass_merged"] / merged) if merged else None,
                "success_rate": pct(success),
                "ci95": [pct(s_ci[0]), pct(s_ci[1])] if s_ci else None,
                "score": round(s_ci[0], 4) if s_ci else None,
                "insufficient": insufficient,
                "confidence": confidence,
                "unattributed": pseudo,
                "merge_score": round(mr_ci[0], 4) if mk + mc and mr_ci and merge_source == "row" else None,
                "merge_rank": None,
                "avg_review_rounds": round(g["review_rounds_weighted"] / g["review_rounds_weight"], 2) if g["review_rounds_weight"] else None,
                "revert_rate_14d": pct(g["reverted_14d"] / g["revert_eligible_14d"]) if g["revert_eligible_14d"] else None,
                "revert_eligible_14d": int(g["revert_eligible_14d"]),
                "ci_green_first_push": pct(g["first_push_ci_passed"] / g["first_push_ci_samples"]) if g["first_push_ci_samples"] else None,
                "ci_green_first_push_ci95": (lambda c: [pct(c[0]), pct(c[1])] if c else None)(wilson(g["first_push_ci_passed"], g["first_push_ci_samples"])),
                "ci_green_first_push_n": int(g["first_push_ci_samples"]),
                "ci_green_first_push_sufficient": g["first_push_ci_samples"] >= MIN_N_RATE,
                "revert_sufficient": g["revert_eligible_14d"] >= MIN_N_RATE,
                "median_pr_to_merge_minutes": round(g["merge_minutes_weighted"] / g["merge_minutes_weight"], 1) if g["merge_minutes_weight"] else None,
                "harnesses": [{"harness": k, "n": v} for k, v in sorted(g.get("harnesses", {}).items(), key=lambda kv: -kv[1])][:6],
                "maintainer_edit_rate": pct(g["maintainer_edited_prs"] / g["maintainer_edit_samples"]) if g["maintainer_edit_samples"] else None,
                "tier": None if insufficient else _tier(success),
                "median_claim_to_pr_minutes": round(g["claim_minutes_weighted"] / g["claim_minutes_weight"], 1)
                if g["claim_minutes_weight"]
                else None,
                "usage_known_runs": known,
                "tokens_source": tokens_source,
                "tokens_per_run": round(tokens_per_run) if tokens_per_run is not None else None,
                "tokens_in": round(tokens_per_run * share) if tokens_per_run is not None else None,
                "tokens_out": round(tokens_per_run * (1 - share)) if tokens_per_run is not None else None,
                "price_in_per_mtok": round(pin, 4) if pin is not None else None,
                "price_out_per_mtok": round(pout, 4) if pout is not None else None,
                "free_route": bool(price and price.get("free_route")),
                "price_source": price_source,
                "cost_per_run_usd": round(cost_per_run, 5) if cost_per_run is not None else None,
                "cost_usd": round(cost_per_run * runs, 4) if cost_per_run is not None else None,
                "cost_per_merged_usd": round(cost_per_merged, 5) if cost_per_merged is not None else None,
                "cost_per_verified_usd": round(cost_per_verified, 5) if cost_per_verified is not None else None,
                "hub_cost_per_merged_usd": round(hub_cpm, 5) if hub_cpm is not None else None,
                "list_cost_per_merged_usd": round(list_cpm, 5) if list_cpm is not None else None,
                "cost_source": cost_source,
                "cost_merged_n": int(round(cost_n)),
                "cost_sufficient": cost_per_merged is not None and cost_n >= min_cost_n,
                "cost_coverage": pct(min(1.0, known / runs)) if runs and known else None,
                "merged_per_dollar": round(1 / cost_per_merged, 2) if cost_per_merged else None,
                "rank": None,
                "tie_with_above": False,
                "cost_rank": None,
                "pareto": False,
            }
        )

    # Every attributed model with runs gets a rank; the Wilson lower bound
    # already sinks thin samples, and `confidence` says how far to trust it.
    ranked = sorted(
        (m for m in out if not m["unattributed"] and m["runs"] > 0 and m["score"] is not None),
        key=lambda m: (-m["score"], -(m["success_rate"] or 0), -m["runs"]),
    )
    prev = None
    for i, m in enumerate(ranked, 1):
        m["rank"] = i
        if prev and prev["ci95"] and m["ci95"] and m["ci95"][1] >= prev["ci95"][0]:
            m["tie_with_above"] = True
        prev = m
    # PR-outcome ranking covers models with merged/closed PRs but no
    # contributor runs too (a hive's own agents).
    by_merge = sorted(
        (m for m in out if not m["unattributed"] and m["merge_score"] is not None),
        key=lambda m: (-m["merge_score"], -(m["merge_rate"] or 0), -m["merged_prs"]),
    )
    for i, m in enumerate(by_merge, 1):
        m["merge_rank"] = i
    costed = sorted((m for m in ranked if m["cost_per_merged_usd"] is not None), key=lambda m: m["cost_per_merged_usd"])
    for i, m in enumerate(costed, 1):
        m["cost_rank"] = i
    confident = [m for m in costed if m["confidence"] == "high" and m["cost_sufficient"]]
    for m in confident:
        m["pareto"] = not any(
            o is not m
            and (o["success_rate"] or 0) >= (m["success_rate"] or 0)
            and o["cost_per_merged_usd"] <= m["cost_per_merged_usd"]
            and ((o["success_rate"] or 0) > (m["success_rate"] or 0) or o["cost_per_merged_usd"] < m["cost_per_merged_usd"])
            for o in confident
        )
    rest = sorted(
        (m for m in out if m not in ranked),
        key=lambda m: (m["unattributed"], m["merge_rank"] is None, m["merge_rank"] or 0, -(m["runs"] or 0), m.get("key") or m["model"]),
    )
    return ranked + rest


MIN_TIMED_RUNS = 10


def speed_frontier(models: list[dict[str, Any]], min_timed: int = MIN_TIMED_RUNS) -> None:
    """Mark ``speed_pareto`` in place: high-confidence rows with >= ``min_timed``
    timed runs that no other such row beats on both accuracy (merged PR per
    run) and speed (agent-minutes per verified PR, failed runs included, so a
    model that fails fast is not fast). The two knobs stay separate."""
    def mins(m: dict[str, Any]) -> Any:
        return (m.get("speed") or {}).get("minutes_per_verified_pr")
    pool = [m for m in models if m.get("confidence") == "high" and m.get("success_rate") is not None
            and (m.get("speed") or {}).get("timed_runs", 0) >= min_timed and mins(m) is not None]
    for m in models:
        m["speed_pareto"] = False
    for m in pool:
        sm, tm = m["success_rate"], mins(m)
        m["speed_pareto"] = not any(
            o is not m and o["success_rate"] >= sm and mins(o) <= tm
            and (o["success_rate"] > sm or mins(o) < tm)
            for o in pool
        )


def own_usage_by_model(runs: Iterable[dict[str, Any]], by_effort: bool = False) -> dict[str, tuple[float, int]]:
    """(tokens, runs) per canonical model (or ``model@effort``) from our own hub run rows."""
    out: dict[str, list[float]] = {}
    for r in runs or []:
        ex = ((r.get("usage") or {}).get("executor")) or r
        tin, tout = ex.get("input_tokens"), ex.get("output_tokens")
        if tin is None and tout is None:
            continue
        total = _num(tin) + _num(tout)
        if total <= 0:
            continue
        if by_effort:
            b, e = split_effort(str(r.get("model") or ""), r.get("effort"))
            k = f"{b}@{e}" if b else ""
        else:
            k = canonical_model(str(r.get("model") or ""))
        acc = out.setdefault(k, [0.0, 0])
        acc[0] += total
        acc[1] += 1
    return {k: (v[0], int(v[1])) for k, v in out.items() if k}


def measured_input_share(runs: Iterable[dict[str, Any]]) -> float | None:
    """Input share of executor tokens over runs that report the split."""
    tin = tout = 0.0
    for r in runs or []:
        ex = ((r.get("usage") or {}).get("executor")) or r  # raw hub row or collector slim row
        if ex.get("input_tokens") is None or ex.get("output_tokens") is None:
            continue
        tin += _num(ex.get("input_tokens"))
        tout += _num(ex.get("output_tokens"))
    total = tin + tout
    return round(tin / total, 4) if total > 0 else None


METHOD = {
    "source": "each hub's public /api/contribute/effective-models (all contributors), summed per canonical model + effort",
    "window": "window=all on every hub: all retained runs and the hub's closed-PR history",
    "yield": "verified-PR runs / runs",
    "merge_rate": "merged / (merged + closed unmerged)",
    "success": "yield x merge_rate = expected merged PR per run; ci95 = product of Wilson bounds",
    "rank": "every attributed model with runs, by the lower bound of success (thin samples sink on their own); tie_with_above when intervals overlap",
    "merge_rank": "every attributed model with decided PRs (including a hive's own agents, which have no contributor runs), by the lower bound of merge rate",
    "tiers": "A >= 45%, B >= 30%, C >= 15%, D below (success point estimate); high-confidence rows only",
    "confidence": f"high = runs >= {MIN_RUNS} and (decided PRs >= {MIN_DECIDED_PRS} or the whole interval is below tier C); low = some data; Pareto uses high only",
    "tokens": "hub-reported usage (only omp runs report tokens); where no hub has any, our own relays' runs of that model (tokens_source)",
    "cost": "tokens per usage-reporting run x blended list price (input share measured from our runs); no cache discount = upper bound",
    "cost_per_merged": "the hub's own cost per merged PR where it reports one (it prices token buckets, cache reads included; cost_source=hub), else cost per run / merged PR per run at list price (cost_source=list price, upper bound)",
    "pareto": "among high-confidence rows whose cost rests on 30+ merged PRs, no other row has both higher-or-equal success and lower-or-equal cost per merged PR",
    "min_samples": "aligned with hivecommons/benchmarks METHODOLOGY.md: CI-green and revert rates need n >= 10, cost per merged PR needs 30 merged PRs with a cost (else insufficient); coverage = runs that reported usage / runs",
    "unattributed": "hub buckets with no resolvable model (unknown, router-alias-unresolved, combo aliases such as hive-free) are listed but never ranked",
    "unit": "one row per model + reasoning effort (each hub's group_by=model_effort_config view; run configurations of one effort fold together; a hub without the split counts as effort not reported). Effort: minimal, low, medium, high, xhigh, max, default (harness default), unknown (not reported); an effort suffix in the model id (gemini-4-neon-medium) is the effort",
    "merge_rate_source": "hub split rows carry no closed-unmerged count, so a combination's merge rate is its model's over all efforts (merge_rate_source=model); its yield (verified PR / run) is its own. model_rollup keeps the per-model rows the fallback comes from (low, medium, high, xhigh, max, minimal; default = harness default; unknown = not reported). An effort suffix on the model id (gemini-4-neon-medium) is the effort. Ranked on their own with the same rules; efforts[] on each model row summarises them",
    "speed": "from the hubs' run feed kept in the collector's run history (duration_s per run, all contributors): median minutes per run, median minutes for runs with a verified PR, verified PRs per agent-hour. speed_pareto = no other high-confidence row (10+ timed runs) is both at least as accurate and at least as fast",
    "decisions": "decision support for operators only: nothing in hive-watch allows, denies or switches models automatically",
    "inspiration": "akitaonrails.com LLM benchmark v4 (tiers, ties within noise) and v5 (cost per competent run, Pareto frontier)",
}
