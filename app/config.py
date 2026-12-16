"""Configuration loader for Hive Watch (100% environment-driven, no hardcoded secrets)."""

from __future__ import annotations

import os
from dataclasses import dataclass, field


def _env_bool(name: str, default: bool = False) -> bool:
    val = os.environ.get(name)
    if val is None:
        return default
    return val.strip().lower() in ("1", "true", "yes", "on")


def _env_int(name: str, default: int, minimum: int = 1) -> int:
    try:
        return max(minimum, int(os.environ.get(name, str(default))))
    except ValueError:
        return default


def _env_list(name: str) -> list[str]:
    raw = os.environ.get(name, "").strip()
    if not raw:
        return []
    return [item.strip().lower() for item in raw.split(",") if item.strip()]


@dataclass(frozen=True)
class Config:
    host: str = "0.0.0.0"
    port: int = 8785
    dashboard_title: str = "Hive Watch"
    poll_interval_seconds: int = 15
    pr_poll_interval_seconds: int = 60

    hive_image_prefix: str = "ghcr.io/hivecommons/hive-contributor"
    hive_managed_prefix: str = "hive-omp-relay"
    max_workers: int = 16

    ninerouter_url: str = "http://172.17.0.1:20128"
    ninerouter_combo: str = "hive-free"
    ninerouter_container: str = "9router"
    ninerouter_db_path: str = "/9router-db/data.sqlite"
    ninerouter_log_since: str = "1h"

    hive_registry_url: str = "https://hive.hivecommons.dev/api/registry"
    github_author: str = ""
    # Contributor name on the hubs (/api/contribute/runs?username=). The hub
    # account is not a GitHub login on every forge; defaults to GITHUB_AUTHOR.
    hive_username: str = ""
    github_token: str = ""
    github_pr_limit: int = 100

    require_cf_access: bool = False
    require_cf_access_on_tunnel: bool = True
    cf_access_allowed_emails: list[str] = field(default_factory=list)
    dashboard_basic_auth: str = ""
    dashboard_api_token: str = ""
    push_url: str = ""
    push_token: str = ""
    model_ranking_enabled: bool = True
    model_ranking_interval: int = 900
    model_ranking_timeout: int = 30
    model_ranking_max_rows: int = 120
    price_list_url: str = "https://openrouter.ai/api/v1/models"
    benchmarks_url: str = "https://hivecommons.dev/benchmarks/data/index.json"
    run_history_path: str = "/data/hub-run-history.json"
    testbed_repos: list[str] = field(default_factory=lambda: ["repires/hive-testbed"])
    bench_summary_path: str = "/bench/bench-summary.json"
    autoscale_state_path: str = "/autoscale/state.json"
    hub_plan_path: str = "/autoscale/hub-plan.json"
    relay_exclude_name_prefixes: list[str] = field(default_factory=lambda: ["hivebench-"])

    @classmethod
    def from_env(cls) -> "Config":
        return cls(
            host=os.environ.get("HOST", "0.0.0.0"),
            port=_env_int("PORT", 8785),
            dashboard_title=os.environ.get("DASHBOARD_TITLE", "Hive Watch"),
            poll_interval_seconds=_env_int("POLL_INTERVAL_SECONDS", 15, minimum=5),
            pr_poll_interval_seconds=_env_int("PR_POLL_INTERVAL_SECONDS", 60, minimum=15),
            hive_image_prefix=os.environ.get(
                "HIVE_IMAGE_PREFIX", "ghcr.io/hivecommons/hive-contributor"
            ),
            hive_managed_prefix=os.environ.get("HIVE_MANAGED_PREFIX", "hive-omp-relay"),
            max_workers=_env_int("MAX_WORKERS", 16, minimum=1),
            ninerouter_url=os.environ.get("NINEROUTER_URL", "http://172.17.0.1:20128").rstrip("/"),
            ninerouter_combo=os.environ.get("NINEROUTER_COMBO", "hive-free"),
            ninerouter_container=os.environ.get("NINEROUTER_CONTAINER", "9router"),
            ninerouter_db_path=os.environ.get("NINEROUTER_DB_PATH", "/9router-db/data.sqlite"),
            ninerouter_log_since=os.environ.get("NINEROUTER_LOG_SINCE", "1h"),
            hive_registry_url=os.environ.get(
                "HIVE_REGISTRY_URL", "https://hive.hivecommons.dev/api/registry"
            ),
            github_author=os.environ.get("GITHUB_AUTHOR", "").strip(),
            hive_username=(os.environ.get("HIVE_USERNAME") or os.environ.get("GITHUB_AUTHOR") or "").strip(),
            github_token=os.environ.get("GITHUB_TOKEN", "").strip(),
            github_pr_limit=_env_int("GITHUB_PR_LIMIT", 100, minimum=1),
            require_cf_access=_env_bool("REQUIRE_CF_ACCESS", False),
            require_cf_access_on_tunnel=_env_bool("REQUIRE_CF_ACCESS_ON_TUNNEL", True),
            cf_access_allowed_emails=_env_list("CF_ACCESS_ALLOWED_EMAILS"),
            dashboard_basic_auth=os.environ.get("DASHBOARD_BASIC_AUTH", "").strip(),
            dashboard_api_token=os.environ.get("DASHBOARD_API_TOKEN", "").strip(),
            push_url=os.environ.get("PUSH_URL", "").strip(),
            push_token=os.environ.get("PUSH_TOKEN", "").strip(),
            model_ranking_enabled=_env_bool("MODEL_RANKING", True),
            model_ranking_interval=_env_int("MODEL_RANKING_INTERVAL", 900, minimum=120),
            model_ranking_timeout=_env_int("MODEL_RANKING_TIMEOUT", 30, minimum=3),
            model_ranking_max_rows=_env_int("MODEL_RANKING_MAX_ROWS", 120, minimum=10),
            price_list_url=os.environ.get("PRICE_LIST_URL", "https://openrouter.ai/api/v1/models").strip(),
            benchmarks_url=os.environ.get("BENCHMARKS_URL", "https://hivecommons.dev/benchmarks/data/index.json").strip(),
            run_history_path=os.environ.get("RUN_HISTORY_PATH", "/data/hub-run-history.json").strip(),
            testbed_repos=_env_list("TESTBED_REPOS") if os.environ.get("TESTBED_REPOS") is not None else ["repires/hive-testbed"],
            bench_summary_path=os.environ.get("BENCH_SUMMARY_PATH", "/bench/bench-summary.json").strip(),
            autoscale_state_path=os.environ.get("AUTOSCALE_STATE_PATH", "/autoscale/state.json").strip(),
            hub_plan_path=os.environ.get("HUB_PLAN_PATH", "/autoscale/hub-plan.json").strip(),
            relay_exclude_name_prefixes=_env_list("RELAY_EXCLUDE_NAME_PREFIXES") if os.environ.get("RELAY_EXCLUDE_NAME_PREFIXES") is not None else ["hivebench-"],
        )
