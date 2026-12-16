"""Parallel telemetry collector for Hive contributor relays, 9Router, hives, and PRs."""

from __future__ import annotations

import bisect
import datetime as dt
import gzip
import json
import os
import re
import sqlite3
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from collections import Counter, OrderedDict
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

from .config import Config
from . import benchmarks as bench
from . import model_ranking as mrank
from . import run_history as rhist

# A hub that fails a refresh keeps its last good answer this long (marked stale).
HUB_CACHE_MAX_HOURS = 72


def _age_hours(ts: Any) -> float:
    try:
        t = dt.datetime.fromisoformat(str(ts).replace("Z", "+00:00"))
        return (dt.datetime.now(dt.timezone.utc) - t).total_seconds() / 3600
    except Exception:
        return float("inf")

TESTBED_GATE_CONTEXT = "testbed/quality-gate"

HIVE_FOOTER_RE = re.compile(r"(?:--|—)\s*hive:\s*backend=(?:opencode|omp)(?:\s|$)")

# Executed ONCE per running Docker relay container.
CONTAINER_PROBE = r"""
import datetime, json, os, re, shutil, sqlite3, subprocess, sys
from pathlib import Path

out = {"ok": False}
p = Path("/home/dev/.config/hive/relay-status.json")
try:
    status = json.loads(p.read_text())
    pid = status["pid"]
    proc = Path("/proc") / str(pid)
    cmd = (proc / "cmdline").read_bytes().split(b"\0")
    if not any(a.endswith(b"/contributor-relay.js") for a in cmd):
        out["reason"] = "stopped"
    else:
        env = {}
        for entry in (proc / "environ").read_bytes().split(b"\0"):
            k, _, v = entry.partition(b"=")
            if k in (b"AGENT_BACKEND", b"AGENT_MODEL", b"AGENT_MODEL_ROTATION", b"HIVE_SESSION"):
                env[k.decode()] = v.decode(errors="replace")
        backend = env.get("AGENT_BACKEND") or ""
        subagents = 0
        sessions = []
        try:
            if backend.lower().startswith("omp"):
                base = Path.home() / ".omp" / "agent" / "sessions"
                if base.exists():
                    slugs = [d for d in base.iterdir() if d.is_dir()]
                    hives = [d for d in slugs if "hive-agent-cwd" in d.name]
                    parents = []
                    for d in hives or slugs:
                        parents.extend(d.glob("*.jsonl"))
                    if parents:
                        latest = max(parents, key=lambda x: x.stat().st_mtime)
                        for parent in parents:
                            try:
                                kids = [
                                    c for c in parent.with_suffix("").glob("*.jsonl")
                                    if c.name != "changes.jsonl"
                                ]
                            except Exception:
                                continue
                            if not kids:
                                continue
                            running = 0
                            for child in kids:
                                try:
                                    with child.open("rb") as fh:
                                        fh.seek(0, os.SEEK_END)
                                        fh.seek(max(0, fh.tell() - 65536))
                                        tail = fh.read().decode(errors="replace")
                                except Exception:
                                    continue
                                if '"session_exit"' not in tail:
                                    running += 1
                            if parent == latest:
                                subagents = running
                            started = None
                            try:
                                with parent.open("rb") as fh:
                                    head = fh.read(16384).decode(errors="replace")
                                for line in head.splitlines()[:4]:
                                    if '"session"' in line[:40]:
                                        started = json.loads(line).get("timestamp")
                                        break
                            except Exception:
                                pass
                            if not started:
                                m = re.match(r"(\d{4}-\d{2}-\d{2})T(\d{2})-(\d{2})-(\d{2})-(\d{3})Z", parent.name)
                                if m:
                                    started = f"{m.group(1)}T{m.group(2)}:{m.group(3)}:{m.group(4)}.{m.group(5)}Z"
                            sessions.append({
                                "started_at": started,
                                "ended_at": datetime.datetime.fromtimestamp(parent.stat().st_mtime, datetime.timezone.utc).isoformat().replace("+00:00", "Z"),
                                "subagents": len(kids),
                                "subagents_running": running,
                            })
        except Exception:
            subagents = 0
            sessions = []
        out.update({
            "ok": True,
            "status": status,
            "env": env,
            "subagents": subagents,
            "sessions": sessions,
        })
except (FileNotFoundError, ProcessLookupError):
    out["reason"] = "stopped"
except Exception:
    out["reason"] = "unavailable"

act_path = Path("/home/dev/.config/hive/relay-activity.jsonl")
activity = []
events = []
if act_path.exists():
    try:
        with act_path.open("rb") as fh:
            fh.seek(0, os.SEEK_END)
            size = fh.tell()
            tail_bytes = 1000000
            offset = max(0, size - tail_bytes)
            fh.seek(offset)
            if offset > 0:
                fh.seek(offset - 1)
                at_line_start = fh.read(1) == b"\n"
                fh.seek(offset)
                if not at_line_start:
                    fh.readline()  # discard partial first line
            lines = fh.read().decode(errors="replace").splitlines()
        for line in lines:
            try:
                d = json.loads(line)
                if d.get("outcome"):
                    activity.append(d)
                elif d.get("event") in ("pr_opened", "stash_leftover", "blocked_on_human", "revoked"):
                    events.append(
                        {
                            "event": d.get("event"),
                            "task_id": d.get("task_id"),
                            "task_gen": d.get("task_gen"),
                            "repo": d.get("repo"),
                            "number": d.get("number"),
                            "ts": d.get("ts"),
                        }
                    )
            except ValueError:
                pass
    except OSError:
        pass
out["activity"] = activity
out["events"] = events

try:
    r = subprocess.run(["tmux", "has-session", "-t", "=contributor"], capture_output=True, timeout=2)
    out["has_tmux"] = (r.returncode == 0)
except Exception:
    out["has_tmux"] = False

sys.stdout.write(json.dumps(out))
"""


def natural_key(name: str) -> list[int | str]:
    return [int(p) if p.isdigit() else p.lower() for p in re.split(r"(\d+)", name)]


def parse_iso_utc(raw: str | None) -> dt.datetime | None:
    if not raw:
        return None
    try:
        t = dt.datetime.fromisoformat(str(raw).replace("Z", "+00:00"))
        return t if t.tzinfo else t.replace(tzinfo=dt.timezone.utc)
    except ValueError:
        return None


def parse_9router_logs(log_text: str, configured_models: list[str] | None = None) -> dict[str, Any]:
    """Parse 9Router container logs into per-model success/failover/error metrics."""
    ok_counts: Counter[str] = Counter()
    fail_counts: Counter[str] = Counter()
    final_fail_counts: Counter[str] = Counter()
    http_errors: Counter[tuple[str, str]] = Counter()
    headroom_errors = 0
    headroom_calls = 0
    headroom_tokens_saved = 0
    rtk_hits = 0
    caveman_hits = 0
    ponytail_hits = 0
    latencies: list[int] = []

    for line in log_text.splitlines():
        if "[HEADROOM]" in line and "skipped" in line:
            headroom_errors += 1
        m_hr = re.search(r"\[HEADROOM\].*delta=(\d+)", line)
        if m_hr:
            headroom_calls += 1
            headroom_tokens_saved += int(m_hr.group(1))
        m_rtk = re.search(r"RTK:(\d+)", line)
        if m_rtk:
            rtk_hits += int(m_rtk.group(1))
        if "CAVEMAN:" in line:
            caveman_hits += 1
        if "PONYTAIL:" in line:
            ponytail_hits += 1
        m_ok = re.search(r"\[COMBO\] Model (\S+) succeeded", line)
        if m_ok:
            ok_counts[m_ok.group(1)] += 1
        m_fail = re.search(r"\[COMBO\] Model (\S+) failed, trying next", line)
        if m_fail:
            fail_counts[m_fail.group(1)] += 1
        m_err = re.search(r"ERROR (\d+) · (\S+)", line)
        if m_err:
            http_errors[(m_err.group(2), m_err.group(1))] += 1
        m_final = re.search(r"\[CHAT\] \[(\S+)\] \[(\d+)\]", line)
        if m_final:
            final_fail_counts[m_final.group(1)] += 1
        m_done = re.search(r"DONE (\d+)ms", line)
        if m_done:
            latencies.append(int(m_done.group(1)))

    # When the active combo model list is known, restrict telemetry to active combo models
    # so removed/deprecated models from older log lines do not pollute the dashboard.
    failed_by_model: Counter[str] = Counter()
    codes_by_model: dict[str, dict[str, int]] = {}
    for (model, code), cnt in http_errors.items():
        failed_by_model[model] += cnt
        codes_by_model.setdefault(model, {})[code] = cnt

    active_set = set(configured_models) if configured_models else None
    if active_set is not None:
        all_models = list(OrderedDict.fromkeys(configured_models))
    else:
        all_models = list(
            OrderedDict.fromkeys(
                list(ok_counts.keys())
                + list(fail_counts.keys())
                + list(failed_by_model.keys())
                + list(final_fail_counts.keys())
            )
        )
    model_rows = []
    for model in all_models:
        ok = ok_counts.get(model, 0)
        fail = fail_counts.get(model, 0)
        total = ok + fail
        rate = round((ok / total) * 100, 1) if total else None
        provider = model.split("/", 1)[0] if "/" in model else "unknown"
        model_rows.append(
            {
                "id": model,
                "provider": provider,
                "in_combo": True if active_set is None else (model in active_set),
                "succeeded": ok,
                "failed": fail,
                "total": total,
                "success_rate": rate,
                "failed_attempts": failed_by_model.get(model, 0),
                "final_failures": final_fail_counts.get(model, 0),
                "error_codes": dict(
                    sorted(codes_by_model.get(model, {}).items(), key=lambda kv: -kv[1])
                ),
            }
        )
    model_rows.sort(key=lambda r: (-r["succeeded"], -r["failed"], r["id"]))

    total_ok = sum(r["succeeded"] for r in model_rows)
    total_fail = sum(r["failed"] for r in model_rows)
    total_attempts = total_ok + total_fail
    avg_latency_ms = round(sum(latencies) / len(latencies)) if latencies else None

    top_errors = [
        {"model": m, "status": code, "count": cnt}
        for (m, code), cnt in http_errors.most_common(10)
    ]

    return {
        "succeeded": total_ok,
        "failed_over": total_fail,
        "failed_attempts": sum(r["failed_attempts"] for r in model_rows),
        "final_failures": sum(r["final_failures"] for r in model_rows),
        "success_rate": round((total_ok / total_attempts) * 100, 1) if total_attempts else None,
        "avg_latency_ms": avg_latency_ms,
        "headroom_errors": headroom_errors,
        "headroom_calls": headroom_calls,
        "headroom_tokens_saved": headroom_tokens_saved,
        "rtk_hits": rtk_hits,
        "caveman_hits": caveman_hits,
        "ponytail_hits": ponytail_hits,
        "models": model_rows,
        "top_errors": top_errors,
    }


def normalize_relay(raw: dict[str, Any]) -> dict[str, Any]:
    """Normalize a raw container probe result into a clean UI-ready relay object."""
    session = raw["session"]
    if not raw.get("ok"):
        reason = raw.get("reason", "unavailable")
        return {
            "name": session,
            "runtime": raw.get("runtime", "Docker"),
            "backend": "Docker",
            "provider": "",
            "model": "",
            "state": "error",
            "state_label": "relay stopped" if reason == "stopped" else reason,
            "hives_ready": 0,
            "hives_total": 0,
            "task": None,
            "subagents": 0,
            "has_tmux": bool(raw.get("has_tmux")),
            "subscriptions": [],
            "started_at": None,
            "idle_reason": None,
        }

    status = raw["status"]
    env = raw.get("env") or {}
    backend = env.get("AGENT_BACKEND") or "OMP"
    if backend.lower() == "omp":
        backend = "OMP"
    elif backend.lower() == "opencode":
        backend = "OpenCode"
    model_rotation = [
        entry.strip()
        for entry in str(env.get("AGENT_MODEL_ROTATION") or "").split(",")
        if entry.strip()
    ]
    model = env.get("AGENT_MODEL") or ""
    if not model and model_rotation:
        model = f"rotation ({len(model_rotation)} models)"
        provider = "9Router"
    else:
        provider = model.partition("/")[0]
        if provider.lower() == "9router":
            provider = "9Router"

    subs = status.get("subscriptions") or []
    ready = sum(1 for s in subs if s.get("readiness") == "connected")
    total = len(subs)
    task = status.get("current_task")
    task_info = None

    if task:
        repo = (task.get("repository") or "").removeprefix("github/").removeprefix("github.com/")
        issue = task.get("issue")
        state = "working"
        state_label = f"assigned {repo}#{issue}"
        task_info = {
            "repo": repo,
            "issue": issue,
            "started_at": task.get("started_at"),
            "resolved_model": task.get("resolved_model") or None,
            "url": f"https://github.com/{repo}/issues/{issue}" if repo and issue else None,
            "subagents": 0,
        }
    elif status.get("cli_reason"):
        state = "error"
        state_label = str(status["cli_reason"])
    elif status.get("idle_reason"):
        state = "idle"
        state_label = f"idle: {status['idle_reason']}"
    elif subs and ready == 0:
        state = "error"
        state_label = "disconnected"
    else:
        queue = status.get("queue_state")
        state = "waiting"
        state_label = f"waiting ({queue})" if queue and queue != "working" else "waiting"

    return {
        "name": session,
        "runtime": raw.get("runtime", "Docker"),
        "backend": backend,
        "provider": provider,
        "model": model,
        "state": state,
        "state_label": state_label,
        "hives_ready": ready,
        "hives_total": total,
        "task": task_info,
        "subagents": int(raw.get("subagents") or 0),
        "has_tmux": bool(raw.get("has_tmux")),
        "subscriptions": subs,
        "model_rotation": model_rotation,
        "started_at": status.get("started_at"),
        "idle_reason": status.get("idle_reason"),
    }


def aggregate_hives(relays: list[dict[str, Any]], registry_names: dict[str, str], policies_by_host: dict[str, Any] | None = None) -> list[dict[str, Any]]:
    """Aggregate hive readiness and queue state across all live relays.

    When policies_by_host is given, relays whose pinned model the hub's
    strict allowlist blocks are counted separately: their expected
    ``disabled`` readiness is neither an issue nor a health failure.
    """
    hives: OrderedDict[str, dict[str, Any]] = OrderedDict()
    for relay in relays:
        for s in relay.get("subscriptions") or []:
            url = s.get("hive") or ""
            if not url:
                continue
            host = url.split("//", 1)[-1].split("/", 1)[0]
            policy = (policies_by_host or {}).get(host)
            blocked = _relay_eligible_for_policy(relay, policy) is False
            entry = hives.setdefault(
                url, {"ready": Counter(), "queue": Counter(), "items": [], "blocked_ready": Counter(), "blocked": 0}
            )
            readiness = str(s.get("readiness", "?"))
            entry["ready"][readiness] += 1
            if blocked:
                entry["blocked"] += 1
                entry["blocked_ready"][readiness] += 1
            entry["queue"][str(s.get("queue_state") or "no queue result")] += 1
            if s.get("actionable_items") is not None:
                entry["items"].append(s["actionable_items"])

    result = []
    for rank, (url, entry) in enumerate(hives.items(), start=1):
        host = url.split("//", 1)[-1].split("/", 1)[0]
        total = sum(entry["ready"].values())
        connected = entry["ready"].get("connected", 0)
        blocked = entry.get("blocked", 0)
        blocked_ready = entry.get("blocked_ready") or Counter()
        issues = {
            k: v - blocked_ready.get(k, 0)
            for k, v in sorted(entry["ready"].items())
            if k != "connected" and v - blocked_ready.get(k, 0) > 0
        }
        policy = (policies_by_host or {}).get(host)
        eligible_total = total - blocked
        queues = [
            {"state": k, "count": v}
            for k, v in sorted(entry["queue"].items(), key=lambda kv: (kv[0] != "working", -kv[1], kv[0]))
        ]
        result.append(
            {
                "rank": rank,
                "name": registry_names.get(host) or host,
                "host": host,
                "connected": connected,
                "total": total,
                "healthy": eligible_total > 0 and connected - blocked_ready.get("connected", 0) == eligible_total,
                "issues": issues,
                "allow_models": list(policy.get("allow_models") or []) if policy else [],
                "reject_unknown_models": bool(policy and policy.get("reject_unknown_models")),
                "policy_strict": _policy_strict(policy),
                "policy_available": policy is not None,
                "min_reasoning_effort": policy.get("min_reasoning_effort") if policy else None,
                "eligible_relays": eligible_total,
                "blocked_relays": blocked,
                "blocked_connected": blocked_ready.get("connected", 0),
                "queues": queues,
                "actionable_items": max(entry["items"]) if entry["items"] else None,
            }
        )
    return result


def _apply_last_known_hive_stats(
    hives: list[dict[str, Any]], previous_hives: list[dict[str, Any]] | None
) -> list[dict[str, Any]]:
    """Keep last-known connected/queue stats through a total discovery flap.

    When every relay reports a hive as discovery-unavailable (connected
    drops to 0 — e.g. the hub restarts for an upgrade and ingress returns
    503 for a few minutes), preserve the previous connected count, queues,
    and actionable_items instead of zeroing them, while keeping the new
    issues and healthy=False so the outage stays visible. Clears itself:
    as soon as any relay reconnects the fresh counts are used as-is, and
    a hive no relay subscribes to disappears from the aggregate entirely.
    """
    if not previous_hives:
        return hives
    previous_by_host = {h.get("host"): h for h in previous_hives}
    for hive in hives:
        if hive.get("connected", 0) > 0 or hive.get("total", 0) == 0:
            continue
        previous = previous_by_host.get(hive.get("host"))
        if not previous or not previous.get("connected"):
            continue
        hive["connected"] = previous["connected"]
        hive["queues"] = list(previous.get("queues") or hive["queues"])
        if previous.get("actionable_items") is not None:
            hive["actionable_items"] = previous["actionable_items"]
        hive["healthy"] = False
    return hives


def resolve_task_github_status(task: dict[str, Any], prs: list[dict[str, Any]]) -> dict[str, Any]:
    """Determine GitHub artifact type & state for a completed relay task.

    Covers: pr_open, pr_draft, pr_merged, pr_closed, pr_updated, comment,
    review, failure, cancelled.
    """
    outcome = (task.get("outcome") or "").lower()
    kind = (task.get("kind") or "issue").lower()
    t_repo = (task.get("repo") or "").lower()
    t_repo_name = t_repo.split("/", 1)[-1] if "/" in t_repo else t_repo
    t_num = task.get("number")
    t_end = parse_iso_utc(task.get("ended_at"))

    matched_pr = None
    best_score = -1
    for pr in prs:
        p_repo = (pr.get("repo") or "").lower()
        p_repo_name = p_repo.split("/", 1)[-1] if "/" in p_repo else p_repo
        if p_repo != t_repo and p_repo_name != t_repo_name:
            continue
        score = 0
        # Direct issue reference in PR body/title (e.g. "Fixes #163")
        refs = pr.get("referenced_issues") or []
        if t_num is not None and int(t_num) in refs:
            score += 10
        p_created = parse_iso_utc(pr.get("created_at"))
        if t_end and p_created:
            delta = (p_created - t_end).total_seconds()
            if -300 <= delta <= 900:
                score += 6
            elif abs(delta) <= 3600:
                score += 2
        if score > best_score and score >= 6:
            best_score = score
            matched_pr = pr

    if matched_pr is not None:
        p_state = (matched_pr.get("state") or "open").lower()
        if matched_pr.get("draft") or p_state == "draft":
            gh_code, gh_label = "pr_draft", "PR Draft"
        elif p_state == "merged":
            gh_code, gh_label = "pr_merged", "PR Merged"
        elif p_state == "closed":
            gh_code, gh_label = "pr_closed", "PR Closed"
        else:
            gh_code, gh_label = "pr_open", "PR Open"
        return {
            "gh_status": gh_code,
            "gh_label": gh_label,
            "pr_ref": matched_pr.get("ref"),
            "pr_url": matched_pr.get("url"),
        }

    if outcome == "cancelled":
        return {"gh_status": "cancelled", "gh_label": "Cancelled", "pr_ref": None, "pr_url": None}
    if outcome == "failure":
        return {"gh_status": "failure", "gh_label": f"Failed ({kind})", "pr_ref": None, "pr_url": None}
    if kind == "fix-pr":
        return {"gh_status": "pr_updated", "gh_label": "PR Updated", "pr_ref": None, "pr_url": None}
    if kind in ("review", "pr-review"):
        return {"gh_status": "review", "gh_label": "PR Review", "pr_ref": None, "pr_url": None}
    if kind in ("comment", "issue-comment", "triage"):
        return {"gh_status": "comment", "gh_label": "Comment", "pr_ref": None, "pr_url": None}
    return {"gh_status": "comment", "gh_label": "Issue Comment", "pr_ref": None, "pr_url": None}


def build_usage_index(
    usage_rows: list[tuple[float, str, str, int]],
    key_to_relay: dict[str, str],
) -> dict[str, Any]:
    """Precompute bisect timestamps and relay->keys once per refresh.

    usage_rows must be sorted by timestamp ascending (collector loads them so).
    """
    keys_by_relay: dict[str, set[str]] = {}
    for key, name in key_to_relay.items():
        keys_by_relay.setdefault(name, set()).add(key)
    return {
        "timestamps": [r[0] for r in usage_rows],
        "keys_by_relay": keys_by_relay,
    }


def _slim_models(models: list[dict[str, Any]] | None) -> list[dict[str, Any]]:
    """Snapshot model entries: id+calls only (tokens stay internal)."""
    return [{"id": m["id"], "calls": m["calls"]} for m in (models or [])]


def subagents_for_window(
    sessions: list[dict[str, Any]] | None,
    started_at: str | None,
    ended_at: str | None = None,
) -> int:
    """Total subagents spawned in the OMP parent session covering a task.

    Sessions come from the container probe ({started_at, ended_at,
    subagents}) for parent sessions that spawned at least one subagent.
    A parent session is not keyed by task and can start minutes before
    the task's started_at (idle in-session wait for assignment), so the
    session whose interval shares the longest stretch with the task
    window wins. ended_at=None means the window is still open (the
    relay's current task). Returns 0 if nothing matches.
    """
    start = parse_iso_utc(started_at)
    if start is None or not sessions:
        return 0
    end = parse_iso_utc(ended_at) if ended_at else None
    best_key = (0.0, 0.0)
    best_total = 0
    for s in sessions:
        s_start = parse_iso_utc(s.get("started_at"))
        if s_start is None:
            continue
        s_end = parse_iso_utc(s.get("ended_at")) or s_start
        win_end = end or s_end
        secs = (min(s_end, win_end) - max(s_start, start)).total_seconds()
        if secs > 0:
            gap = abs((s_start - start).total_seconds())
            key = (secs, -gap)
            if key > best_key:
                best_key = key
                best_total = int(s.get("subagents") or 0)
    return best_total


def attribute_task_models(
    usage_rows: list[tuple[float, str, str, int]],
    key_to_relay: dict[str, str],
    relay_name: str,
    started_at: str | None,
    ended_at: str | None = None,
    fallback_model: str = "",
    index: dict[str, Any] | None = None,
    resolved_model: str = "",
) -> dict[str, Any]:
    """Resolve actual upstream 9Router model(s) used during a relay task window.

    usage_rows must be sorted by unix timestamp ascending:
      (ts_unix, full_model_id, api_key, total_tokens)
    Precedence: hub/relay-reported resolved_model ('resolved') > dedicated
    per-relay key ('exact') > shared-pool window ('window'). In window mode the
    primary is the declared alias (fallback_model, e.g. the combo name), never
    the pool's top model — ranked pool models stay in `models` as pool context.
    """
    start_dt = parse_iso_utc(started_at)
    if start_dt is None or not usage_rows:
        return {
            "primary_model": resolved_model or fallback_model or None,
            "models": [{"id": resolved_model, "calls": 0, "tokens": 0}] if resolved_model else [],
            "attribution": "resolved" if resolved_model else ("alias" if fallback_model else "none"),
            "llm_calls": 0,
            "llm_tokens": 0,
            "call_scope": "none",
        }

    end_dt = parse_iso_utc(ended_at) or dt.datetime.now(dt.timezone.utc)
    t_start = start_dt.timestamp()
    t_end = max(t_start, end_dt.timestamp())

    if index is not None:
        timestamps = index["timestamps"]
        relay_keys = index["keys_by_relay"].get(relay_name, set())
    else:
        timestamps = [r[0] for r in usage_rows]
        relay_keys = {k for k, name in key_to_relay.items() if name == relay_name}
    lo = bisect.bisect_left(timestamps, t_start)
    hi = bisect.bisect_right(timestamps, t_end)
    mode = "exact" if relay_keys else "window"

    calls_by_model: Counter[str] = Counter()
    tokens_by_model: Counter[str] = Counter()
    for i in range(lo, hi):
        _, full_model, api_key, toks = usage_rows[i]
        if relay_keys and api_key not in relay_keys:
            continue
        calls_by_model[full_model] += 1
        tokens_by_model[full_model] += toks

    if not calls_by_model:
        return {
            "primary_model": resolved_model or fallback_model or None,
            "models": [{"id": resolved_model, "calls": 0, "tokens": 0}] if resolved_model else [],
            "attribution": "resolved" if resolved_model else ("alias" if fallback_model else "none"),
            "llm_calls": 0,
            "llm_tokens": 0,
            "call_scope": "none",
        }

    ranked = [
        {"id": m, "calls": c, "tokens": tokens_by_model[m]}
        for m, c in calls_by_model.most_common(4)
    ]
    if resolved_model:
        models_out = ranked
        if resolved_model not in {m["id"] for m in ranked}:
            models_out = [
                {"id": resolved_model, "calls": calls_by_model.get(resolved_model, 0), "tokens": tokens_by_model.get(resolved_model, 0)},
                *ranked,
            ]
        return {
            "primary_model": resolved_model,
            "models": models_out,
            "attribution": "resolved",
            "llm_calls": sum(calls_by_model.values()),
            "llm_tokens": sum(tokens_by_model.values()),
            "call_scope": mode,
        }

    return {
        "primary_model": fallback_model if (mode == "window" and fallback_model) else ranked[0]["id"],
        "models": ranked,
        "attribution": mode,
        "llm_calls": sum(calls_by_model.values()),
        "llm_tokens": sum(tokens_by_model.values()),
        "call_scope": mode,
    }


def attribute_pr_models(
    pr: dict[str, Any],
    runs: list[dict[str, Any]],
    usage_rows: list[tuple[float, str, str, int]],
    key_to_relay: dict[str, str],
    index: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Attribute upstream 9Router model(s) to a Hive PR.

    1. Prefer matching a completed relay task run for the same repo/fork whose
       ended_at is within [-15m, +5m] of the PR's created_at.
    2. Otherwise fall back to correlating 9Router usageHistory in
       [pr.created_at - 15m, pr.created_at].
    """
    pr_created = parse_iso_utc(pr.get("created_at"))
    pr_repo = (pr.get("repo") or "").lower()
    pr_repo_name = pr_repo.split("/", 1)[-1] if "/" in pr_repo else pr_repo

    if pr_created is not None:
        best_run = None
        best_delta = 1e9
        for r in runs:
            r_end = parse_iso_utc(r.get("ended_at"))
            if r_end is None or not r.get("primary_model"):
                continue
            r_repo = (r.get("repo") or "").lower()
            r_repo_name = r_repo.split("/", 1)[-1] if "/" in r_repo else r_repo
            if r_repo != pr_repo and r_repo_name != pr_repo_name:
                continue
            delta = (pr_created - r_end).total_seconds()
            if -300 <= delta <= 900 and abs(delta) < best_delta:
                best_delta = abs(delta)
                best_run = r
        if best_run is not None:
            return {
                "primary_model": best_run.get("primary_model"),
                "models": best_run.get("models") or [],
                "attribution": best_run.get("model_attribution") or "task",
                "call_scope": best_run.get("model_scope") or "",
                "relay": best_run.get("relay"),
            }

        win_start = (pr_created - dt.timedelta(minutes=15)).isoformat().replace("+00:00", "Z")
        attr = attribute_task_models(
            usage_rows,
            key_to_relay,
            "",
            win_start,
            pr.get("created_at"),
            fallback_model="",
            index=index,
        )
        return {
            "primary_model": attr["primary_model"],
            "models": attr["models"],
            "attribution": attr["attribution"],
            "call_scope": attr.get("call_scope", ""),
            "relay": None,
        }

    return {"primary_model": None, "models": [], "attribution": "none", "call_scope": "none", "relay": None}


def compute_work_done(
    runs: list[dict[str, Any]],
    prs: list[dict[str, Any]],
    llm_windows: dict[str, dict[str, int]] | None = None,
    now: dt.datetime | None = None,
) -> dict[str, dict[str, Any]]:
    """Compute work-done rollups for today, 24h, 7d, 30d, 60d, and all-time windows."""
    now = now or dt.datetime.now(dt.timezone.utc)
    cutoffs: dict[str, dt.datetime | None] = {
        "today": now.replace(hour=0, minute=0, second=0, microsecond=0),
        "24h": now - dt.timedelta(hours=24),
        "7d": now - dt.timedelta(days=7),
        "30d": now - dt.timedelta(days=30),
        "60d": now - dt.timedelta(days=60),
        "all": None,
    }
    llm_windows = llm_windows or {}
    out: dict[str, dict[str, Any]] = {}

    for key, cutoff in cutoffs.items():
        t_ok = t_fail = 0
        for r in runs:
            ts = parse_iso_utc(r.get("ended_at"))
            if cutoff is not None and (ts is None or ts < cutoff):
                continue
            outcome = (r.get("outcome") or "").lower()
            if outcome == "success":
                t_ok += 1
            elif outcome == "failure":
                t_fail += 1
        t_total = t_ok + t_fail

        p_open = p_merged = p_closed = 0
        for p in prs:
            ts = parse_iso_utc(p.get("created_at"))
            if cutoff is not None and (ts is None or ts < cutoff):
                continue
            st = (p.get("state") or "").lower()
            if st == "open":
                p_open += 1
            elif st == "merged":
                p_merged += 1
            else:
                p_closed += 1
        p_total = p_open + p_merged + p_closed

        llm = llm_windows.get(key) or {}
        out[key] = {
            "tasks_ok": t_ok,
            "tasks_fail": t_fail,
            "tasks_total": t_total,
            "task_rate": round((t_ok / t_total) * 100, 1) if t_total else None,
            "prs_total": p_total,
            "prs_open": p_open,
            "prs_merged": p_merged,
            "prs_closed": p_closed,
            "llm_requests": int(llm.get("requests", 0)),
            "llm_tokens": int(llm.get("tokens", 0)),
        }
    return out


def compute_concurrency(
    intervals: list[tuple[dt.datetime, dt.datetime, str]],
    *,
    now: dt.datetime,
    relays_total: int = 0,
    working: int = 0,
    waiting: int = 0,
    idle: int = 0,
    error: int = 0,
) -> dict[str, Any]:
    """Exact concurrent-working-relays history from task intervals.

    Intervals are (started_at, ended_at, hive_label) triples from completed
    relay activity plus currently-running tasks (ended at now). A sweep
    line over interval start/end events gives time-weighted mean/percentiles
    and the true peak overlap: the fleet size that would have covered every
    moment in the window. Windows reaching before the retained activity are
    flagged truncated so a short history is never read as a quiet week.
    """
    clean: list[tuple[dt.datetime, dt.datetime, str]] = []
    for start, end, hub in intervals:
        if start is None or end is None:
            continue
        if end > now:
            end = now
        if end > start:
            clean.append((start, end, hub or ""))

    cutoffs: dict[str, dt.datetime | None] = {
        "today": now.replace(hour=0, minute=0, second=0, microsecond=0),
        "24h": now - dt.timedelta(hours=24),
        "7d": now - dt.timedelta(days=7),
        "30d": now - dt.timedelta(days=30),
        "60d": now - dt.timedelta(days=60),
        "all": None,
    }
    current = {
        "working": working,
        "waiting": waiting,
        "idle": idle,
        "error": error,
        "relays_total": relays_total,
        "open": relays_total - working - error,
    }

    def empty_window(cutoff: dt.datetime | None) -> dict[str, Any]:
        return {
            "window_start": _iso_ms(cutoff) if cutoff else None,
            "truncated": False,
            "peak": 0,
            "peak_at": None,
            "p50": 0,
            "p95": 0,
            "mean": 0.0,
            "busy_pct": 0.0,
            "saturated_pct": 0.0,
            "utilization_pct": 0.0 if relays_total else None,
            "spare_at_peak": relays_total,
            "peak_hives": 0,
            "mean_hives": 0.0,
            "tasks": 0,
        }

    if not clean:
        return {
            "coverage_start": None,
            "coverage_end": _iso_ms(now),
            "bucket_seconds": 900,
            "series": [],
            "windows": {key: empty_window(cutoff) for key, cutoff in cutoffs.items()},
            "current": current,
        }

    coverage_start = min(start for start, _, _ in clean)

    # Sweep line: segment = span with constant concurrency. Ends sort before
    # starts at the same instant so back-to-back tasks never overlap.
    events: list[tuple[dt.datetime, int, int, str]] = []
    for start, end, hub in clean:
        events.append((end, 0, -1, hub))
        events.append((start, 1, 1, hub))
    events.sort(key=lambda ev: (ev[0], ev[1]))

    segments: list[tuple[dt.datetime, dt.datetime, int, int]] = []
    conc = 0
    hub_counts: Counter[str] = Counter()
    prev: dt.datetime | None = None
    idx = 0
    while idx < len(events):
        t = events[idx][0]
        if prev is not None and t > prev:
            segments.append((prev, t, conc, sum(1 for v in hub_counts.values() if v > 0)))
        while idx < len(events) and events[idx][0] == t:
            _, _, delta, hub = events[idx]
            conc += delta
            if hub:
                hub_counts[hub] += delta
            idx += 1
        prev = t
    if prev is not None and prev < now:
        segments.append((prev, now, conc, sum(1 for v in hub_counts.values() if v > 0)))

    def window_metrics(cutoff: dt.datetime | None) -> dict[str, Any]:
        wstart = coverage_start if cutoff is None else max(cutoff, coverage_start)
        total = max(0.0, (now - wstart).total_seconds())
        dist: dict[int, float] = {}
        weighted = hub_weighted = busy = saturated = 0.0
        peak = 0
        peak_hives = 0
        peak_at: dt.datetime | None = None
        for seg_start, seg_end, seg_conc, seg_hives in segments:
            cs = max(seg_start, wstart)
            ce = min(seg_end, now)
            if ce <= cs:
                continue
            dur = (ce - cs).total_seconds()
            dist[seg_conc] = dist.get(seg_conc, 0.0) + dur
            weighted += seg_conc * dur
            hub_weighted += seg_hives * dur
            if seg_conc > 0:
                busy += dur
            if relays_total and seg_conc >= relays_total:
                saturated += dur
            if seg_conc > peak:
                peak = seg_conc
                peak_at = cs
            peak_hives = max(peak_hives, seg_hives)

        def pct(p: float) -> int:
            if total <= 0:
                return 0
            acc = 0.0
            for value in sorted(dist):
                acc += dist[value]
                if acc >= (p / 100.0) * total:
                    return value
            return peak

        mean = weighted / total if total else 0.0
        return {
            "window_start": _iso_ms(wstart),
            "truncated": cutoff is not None and coverage_start > cutoff,
            "peak": peak,
            "peak_at": _iso_ms(peak_at) if peak_at else None,
            "p50": pct(50),
            "p95": pct(95),
            "mean": round(mean, 2),
            "busy_pct": round(busy / total * 100, 1) if total else 0.0,
            "saturated_pct": round(saturated / total * 100, 1) if total else 0.0,
            "utilization_pct": round(mean / relays_total * 100, 1) if relays_total else None,
            "spare_at_peak": relays_total - peak,
            "peak_hives": peak_hives,
            "mean_hives": round(hub_weighted / total, 2) if total else 0.0,
            "tasks": sum(1 for s, e, _ in clean if s < now and e > wstart),
        }

    span = (now - coverage_start).total_seconds()
    bucket_seconds = 604800
    for width in (900, 3600, 21600, 86400, 604800):
        if span / width <= 160:
            bucket_seconds = width
            break

    series: list[dict[str, Any]] = []
    bucket_epoch = int(coverage_start.timestamp()) // bucket_seconds * bucket_seconds
    while bucket_epoch < now.timestamp():
        bucket_start = dt.datetime.fromtimestamp(bucket_epoch, tz=dt.timezone.utc)
        bucket_end = bucket_start + dt.timedelta(seconds=bucket_seconds)
        bucket_peak = 0
        bucket_weighted = 0.0
        bucket_dur = 0.0
        for seg_start, seg_end, seg_conc, _seg_hives in segments:
            if seg_end <= bucket_start:
                continue
            if seg_start >= bucket_end:
                break
            cs = max(seg_start, bucket_start)
            ce = min(seg_end, bucket_end)
            if ce <= cs:
                continue
            dur = (ce - cs).total_seconds()
            bucket_weighted += seg_conc * dur
            bucket_dur += dur
            bucket_peak = max(bucket_peak, seg_conc)
        if bucket_dur > 0:
            series.append(
                {
                    "t": _iso_ms(bucket_start),
                    "peak": bucket_peak,
                    "avg": round(bucket_weighted / bucket_dur, 1),
                }
            )
        bucket_epoch += bucket_seconds

    return {
        "coverage_start": _iso_ms(coverage_start),
        "coverage_end": _iso_ms(now),
        "bucket_seconds": bucket_seconds,
        "series": series,
        "windows": {key: window_metrics(cutoff) for key, cutoff in cutoffs.items()},
        "current": current,
    }


def _iso_ms(value: dt.datetime) -> str:
    return value.strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"


_CACHED_TOKENS_SQL = (
    "COALESCE(json_extract(tokens, '$.cached_tokens'), "
    "json_extract(tokens, '$.cache_read_input_tokens'), 0)"
)

def query_llm_windows(con: sqlite3.Connection, now: dt.datetime) -> dict[str, dict[str, Any]]:
    """All usage windows in one conditional-sum pass over usageHistory."""
    cutoffs: list[tuple[str, str | None]] = [
        ("today", _iso_ms(now.replace(hour=0, minute=0, second=0, microsecond=0))),
        ("24h", _iso_ms(now - dt.timedelta(hours=24))),
        ("7d", _iso_ms(now - dt.timedelta(days=7))),
        ("30d", _iso_ms(now - dt.timedelta(days=30))),
        ("60d", _iso_ms(now - dt.timedelta(days=60))),
        ("all", None),
    ]
    metrics = [
        ("requests", "1"),
        ("input_tokens", "COALESCE(promptTokens, 0)"),
        ("cached_tokens", _CACHED_TOKENS_SQL),
        ("output_tokens", "COALESCE(completionTokens, 0)"),
        ("est_cost", "COALESCE(cost, 0.0)"),
    ]
    cols: list[str] = []
    params: list[str] = []
    for key, cutoff in cutoffs:
        for _name, expr in metrics:
            if cutoff is None:
                cols.append(f"SUM({expr})")
            else:
                cols.append(f"SUM(CASE WHEN timestamp >= ? THEN {expr} ELSE 0 END)")
                params.append(cutoff)
    row = con.execute(f"SELECT {', '.join(cols)} FROM usageHistory", params).fetchone()
    out: dict[str, dict[str, Any]] = {}
    idx = 0
    for key, _cutoff in cutoffs:
        vals: dict[str, Any] = {}
        for name, _expr in metrics:
            vals[name] = row[idx] if row else 0
            idx += 1
        vals["requests"] = int(vals["requests"] or 0)
        vals["input_tokens"] = int(vals["input_tokens"] or 0)
        vals["cached_tokens"] = int(vals["cached_tokens"] or 0)
        vals["output_tokens"] = int(vals["output_tokens"] or 0)
        vals["tokens"] = vals["input_tokens"] + vals["output_tokens"]
        vals["est_cost"] = round(float(vals["est_cost"] or 0.0), 2)
        out[key] = vals
    return out


def query_model_usage(
    con: sqlite3.Connection, configured_models: list[str], now: dt.datetime
) -> list[dict[str, Any]]:
    """Per-model usage by window (today/24h/7d/30d/60d/all) from usageHistory.

    usageHistory only logs successful calls (status='ok'), so this reports
    volume/cost — never a success rate.
    """
    windows: list[tuple[str, str | None]] = [
        ("today", _iso_ms(now.replace(hour=0, minute=0, second=0, microsecond=0))),
        ("24h", _iso_ms(now - dt.timedelta(hours=24))),
        ("7d", _iso_ms(now - dt.timedelta(days=7))),
        ("30d", _iso_ms(now - dt.timedelta(days=30))),
        ("60d", _iso_ms(now - dt.timedelta(days=60))),
        ("all", None),
    ]
    tokens_expr = "COALESCE(promptTokens, 0) + COALESCE(completionTokens, 0)"
    c1h = _iso_ms(now - dt.timedelta(hours=1))
    cols_sql: list[str] = []
    params: list[str] = [c1h]
    for _key, cutoff in windows:
        for expr in ("1", tokens_expr, "COALESCE(cost, 0.0)"):
            if cutoff is None:
                cols_sql.append(f"SUM({expr})")
            else:
                cols_sql.append(f"SUM(CASE WHEN timestamp >= ? THEN {expr} ELSE 0 END)")
                params.append(cutoff)
    found: dict[str, dict[str, Any]] = {}
    for rowver in con.execute(
        f"SELECT provider, model, SUM(CASE WHEN timestamp >= ? THEN 1 ELSE 0 END), {', '.join(cols_sql)}, MAX(timestamp) FROM usageHistory GROUP BY provider, model",
        params,
    ):
        prov, model = rowver[0], rowver[1]
        if not model:
            continue
        req1h = int(rowver[2] or 0)
        vals = rowver[3:-1]
        last_seen = rowver[-1]
        requests: dict[str, int] = {}
        tokens: dict[str, int] = {}
        cost: dict[str, float] = {}
        idx = 0
        for key, _cutoff in windows:
            requests[key] = int(vals[idx] or 0)
            tokens[key] = int(vals[idx + 1] or 0)
            cost[key] = round(float(vals[idx + 2] or 0.0), 2)
            idx += 3
        full_id = f"{prov}/{model}" if prov else str(model)
        row = {
            "id": full_id,
            "provider": str(prov) if prov else (full_id.split("/", 1)[0] if "/" in full_id else "unknown"),
            "requests": requests,
            "tokens": tokens,
            "cost": cost,
            "requests_1h": req1h,
            "last_seen": last_seen,
        }
        existing = found.get(full_id)
        if existing is None:
            found[full_id] = row
        else:
            for key, _cutoff in windows:
                existing["requests"][key] += requests[key]
                existing["tokens"][key] += tokens[key]
                existing["cost"][key] = round(existing["cost"][key] + cost[key], 2)
            existing["requests_1h"] += req1h
            if (last_seen or "") > (existing["last_seen"] or ""):
                existing["last_seen"] = last_seen

    def _zero_row(mid: str) -> dict[str, Any]:
        return {
            "id": mid,
            "provider": mid.split("/", 1)[0] if "/" in mid else "unknown",
            "requests": {k: 0 for k, _c in windows},
            "tokens": {k: 0 for k, _c in windows},
            "cost": {k: 0.0 for k, _c in windows},
            "requests_1h": 0,
            "last_seen": None,
        }

    if configured_models:
        order = {mid: i for i, mid in enumerate(configured_models)}
        rows = [found.get(mid) or _zero_row(mid) for mid in configured_models]
        rows.sort(key=lambda r: (-r["requests"]["24h"], order.get(r["id"], 0)))
        return rows
    return sorted(found.values(), key=lambda r: (-r["requests"]["24h"], r["id"]))


def merge_model_failures(
    model_usage: list[dict[str, Any]], telemetry_models: list[dict[str, Any]] | None
) -> list[dict[str, Any]]:
    """Attach log-window failures to DB per-model usage rows (same 1h window).

    Successes come from usageHistory (requests_1h, successful calls only);
    failed attempts and final failures come from parsed 9Router logs over
    the configured log window (default 1h, matching requests_1h).
    Attempt success rate = ok / (ok + failed_attempts).
    """
    by_id = {m.get("id"): m for m in telemetry_models or []}
    for row in model_usage or []:
        tel = by_id.get(row.get("id")) or {}
        ok = int(row.get("requests_1h") or 0)
        failed = int(tel.get("failed_attempts") or 0)
        denom = ok + failed
        row["failed_attempts_1h"] = failed
        row["final_failures_1h"] = int(tel.get("final_failures") or 0)
        row["attempts_1h"] = denom
        row["success_rate_1h"] = round(ok / denom * 100, 1) if denom else None
        row["error_codes_1h"] = tel.get("error_codes") or {}
    return model_usage or []


def query_usage_timeseries(con: sqlite3.Connection, now: dt.datetime) -> dict[str, list[dict[str, Any]]]:
    """Zero-filled hourly (48h) and daily (60d) usage buckets for charts/deltas."""
    tokens_expr = "COALESCE(promptTokens, 0) + COALESCE(completionTokens, 0)"

    def _zero(t: str) -> dict[str, Any]:
        return {"t": t, "requests": 0, "tokens": 0, "est_cost": 0.0}

    hour_start = now.replace(minute=0, second=0, microsecond=0)
    hourly_labels = [_iso_ms(hour_start - dt.timedelta(hours=h)) for h in range(47, -1, -1)]
    hourly_found: dict[str, dict[str, Any]] = {}
    for t, reqs, tokens, cost in con.execute(
        f"""
        SELECT strftime('%Y-%m-%dT%H:00:00.000Z', timestamp) AS bucket, COUNT(*),
               SUM({tokens_expr}), SUM(COALESCE(cost, 0.0))
        FROM usageHistory WHERE timestamp >= ? GROUP BY bucket
        """,
        (hourly_labels[0],),
    ):
        hourly_found[str(t)] = {"t": str(t), "requests": int(reqs or 0), "tokens": int(tokens or 0), "est_cost": round(float(cost or 0.0), 2)}
    hourly = [hourly_found.get(label) or _zero(label) for label in hourly_labels]

    day_start = now.replace(hour=0, minute=0, second=0, microsecond=0)
    daily_labels = [(day_start - dt.timedelta(days=d)).strftime("%Y-%m-%d") for d in range(59, -1, -1)]
    daily_found: dict[str, dict[str, Any]] = {}
    for t, reqs, tokens, cost in con.execute(
        f"""
        SELECT date(timestamp) AS bucket, COUNT(*),
               SUM({tokens_expr}), SUM(COALESCE(cost, 0.0))
        FROM usageHistory WHERE timestamp >= ? GROUP BY bucket
        """,
        (_iso_ms(day_start - dt.timedelta(days=59)),),
    ):
        daily_found[str(t)] = {"t": str(t), "requests": int(reqs or 0), "tokens": int(tokens or 0), "est_cost": round(float(cost or 0.0), 2)}
    daily = [daily_found.get(label) or _zero(label) for label in daily_labels]
    return {"hourly": hourly, "daily": daily}


def _github_error_detail(exc: BaseException) -> str:
    """Short, secret-free description of a GitHub API failure for the snapshot/logs."""
    if isinstance(exc, urllib.error.HTTPError):
        return f"HTTPError {exc.code}"
    if isinstance(exc, urllib.error.URLError):
        reason = " ".join(str(exc.reason).split())[:160]
        return f"URLError: {reason}" if reason else "URLError"
    detail = " ".join(str(exc).split())[:160]
    return f"{type(exc).__name__}: {detail}" if detail else type(exc).__name__


def _is_transient_github_error(exc: BaseException) -> bool:
    """Transport failures and 429/5xx can clear on a quick retry; other 4xx cannot."""
    if isinstance(exc, urllib.error.HTTPError):
        return exc.code == 429 or exc.code >= 500
    return isinstance(exc, (urllib.error.URLError, TimeoutError, ConnectionError))


def _hub_class(hub: dict[str, Any]) -> str:
    outcome = hub.get("outcome")
    if outcome == "abandoned":
        return "abandoned"
    if outcome == "failed":
        return "failed"
    if outcome == "completed":
        signal = hub.get("completion_signal")
        scenario = hub.get("scenario")
        verdict = hub.get("verdict")
        if signal == "chrome_idle" or scenario == "idle_complete" or verdict == "idle":
            return "inconclusive_idle"
        if signal == "verdict" or scenario == "verdict_complete":
            return "concluded_verdict"
        if scenario == "headless_complete":
            return "concluded_headless"
        return "completed_unknown"
    return "unknown"


def _median(values: list[float]) -> float | None:
    if not values:
        return None
    ordered = sorted(values)
    mid = len(ordered) // 2
    if len(ordered) % 2:
        return round(float(ordered[mid]), 1)
    return round((ordered[mid - 1] + ordered[mid]) / 2, 1)


# /api/contribute/runs hard cap (hive taskRunsMaxLimit); the endpoint has no paging.
HUB_RUNS_LIMIT = 500


def roll_window_for(started_at: dt.datetime) -> tuple[dt.datetime, dt.datetime]:
    """Window around a relay container start where disconnect abandonments are churn."""
    return (started_at - dt.timedelta(minutes=10), started_at + dt.timedelta(minutes=10))


def omitted_revoked_hosts(known: dict[str, Any], subscribed_hosts: set) -> list[dict[str, Any]]:
    """Revoked hubs no relay subscribes to anymore (dropped by the sync script)."""
    return [known[h] for h in sorted(known) if h not in subscribed_hosts]


def wilson_ci(k: int, n: int, z: float = 1.96) -> tuple[float, float] | None:
    """Wilson 95% score interval for k successes in n trials, in percent."""
    if n <= 0:
        return None
    k = max(0, min(k, n))
    p = k / n
    denom = 1 + z * z / n
    centre = (p + z * z / (2 * n)) / denom
    half = z * ((p * (1 - p) / n + z * z / (4 * n * n)) ** 0.5) / denom
    return (round(max(0.0, centre - half) * 100, 1), round(min(1.0, centre + half) * 100, 1))


def split_testbed_runs(hub_runs: list[dict[str, Any]], testbed_repos: list[str]) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Split hub runs into production and test-bed runs by issue repository."""
    repos = {r.strip().lower() for r in testbed_repos if r and r.strip()}
    prod: list[dict[str, Any]] = []
    test: list[dict[str, Any]] = []
    for r in hub_runs:
        (test if str(r.get("repo") or "").lower() in repos else prod).append(r)
    return prod, test


BENCH_MODEL_FIELDS = ("model", "attempts", "resolved", "rate", "ci95", "insufficient", "outcomes", "median_agent_seconds", "tasks", "excluded_infra")


def load_bench_summary(path: str) -> dict[str, Any] | None:
    """Offline fail-to-pass benchmark summary (bench/bench.py report), allowlisted fields only."""
    try:
        with open(path, encoding="utf-8") as fh:
            raw = json.load(fh)
    except (OSError, ValueError):
        return None
    if not isinstance(raw, dict):
        return None
    models = [{k: m.get(k) for k in BENCH_MODEL_FIELDS} for m in raw.get("models") or [] if isinstance(m, dict)]
    return {"generated_at": raw.get("generated_at"), "suite": raw.get("suite"), "tasks": raw.get("tasks"), "min_n": raw.get("min_n"), "models": models}


def compute_pin_status(relays: list[dict[str, Any]]) -> dict[tuple[str, str], dict[str, Any]]:
    """Per (hub host, pinned model): which relays are active there and which are disabled.

    Active = relay pinned to the model holds a subscription to the hub whose
    readiness is not ``disabled``. Disabled = pinned relay without that
    subscription (sync script dropped the hub) or with readiness disabled.
    Every hub any relay subscribes to gets a row for every pinned model.
    """
    def host_of(url: str) -> str:
        return url.split("//", 1)[-1].split("/", 1)[0]

    by_model: dict[str, list[dict[str, Any]]] = {}
    hosts: set[str] = set()
    for r in relays:
        for m in _relay_declared_models(r):
            by_model.setdefault(m, []).append(r)
        for sub in r.get("subscriptions") or []:
            if sub.get("hive"):
                hosts.add(host_of(str(sub["hive"])))
    out: dict[tuple[str, str], dict[str, Any]] = {}
    for host in sorted(hosts):
        for model, pinned in sorted(by_model.items()):
            active: list[str] = []
            disabled: list[str] = []
            connected = 0
            for r in pinned:
                sub = next((x for x in r.get("subscriptions") or [] if x.get("hive") and host_of(str(x["hive"])) == host), None)
                readiness = str((sub or {}).get("readiness") or "")
                if sub is None or readiness == "disabled":
                    disabled.append(str(r.get("name")))
                else:
                    active.append(str(r.get("name")))
                    connected += readiness == "connected"
            out[(host, model)] = {
                "state": "active" if active else "disabled",
                "pinned": len(pinned),
                "active": sorted(active, key=natural_key),
                "disabled": sorted(disabled, key=natural_key),
                "connected": connected,
            }
    return out


AUTOSCALE_FIELDS = ("updated_at", "live", "working", "cap", "testbed_live", "parked", "decision", "config")


def load_autoscale_state(path: str) -> dict[str, Any] | None:
    """Relay autoscaler state (scripts/hive/relay_autoscale.py), allowlisted and trimmed."""
    try:
        with open(path, encoding="utf-8") as fh:
            raw = json.load(fh)
    except (OSError, ValueError):
        return None
    if not isinstance(raw, dict):
        return None
    out = {k: raw.get(k) for k in AUTOSCALE_FIELDS}
    out["samples"] = [s for s in (raw.get("samples") or []) if isinstance(s, dict)][-24:]
    out["actions"] = [a for a in (raw.get("actions") or []) if isinstance(a, dict)][-10:]
    return out


def load_hub_plan(path: str) -> dict[str, Any] | None:
    """Hub plan written by scripts/hive/sync_hub_model_policy.py (no secrets)."""
    try:
        with open(path, encoding="utf-8") as fh:
            raw = json.load(fh)
    except (OSError, ValueError):
        return None
    if not isinstance(raw, dict):
        return None
    return {
        "generated_at": raw.get("generated_at"),
        "hosts": [str(h) for h in raw.get("hosts") or []],
        "excluded": {str(k): str(v) for k, v in (raw.get("excluded") or {}).items()},
    }


def excluded_hub_rows(plan: dict[str, Any] | None, relays: list[dict[str, Any]], registry_names: dict[str, str]) -> list[dict[str, Any]]:
    """Excluded hubs no relay subscribes to: every pinned model is disabled there."""
    if not plan:
        return []
    subscribed = {
        str(s.get("hive") or "").split("//", 1)[-1].split("/", 1)[0]
        for r in relays for s in (r.get("subscriptions") or []) if s.get("hive")
    }
    pinned: dict[str, int] = {}
    for r in relays:
        for m in _relay_declared_models(r):
            pinned[m] = pinned.get(m, 0) + 1
    out = []
    for host, reason in sorted((plan.get("excluded") or {}).items()):
        if host in subscribed:
            continue
        out.append({"host": host, "name": registry_names.get(host) or host, "reason": reason,
                    "pins": [{"model": m, "pinned": n} for m, n in sorted(pinned.items())]})
    return out


def hub_api_base(url: str) -> str:
    """HTTP(S) API base for a hub subscription URL (ws/wss and /contribute normalized)."""
    u = str(url or "").strip().rstrip("/")
    if u.startswith("wss://"):
        u = "https://" + u[6:]
    elif u.startswith("ws://"):
        u = "http://" + u[5:]
    if u.endswith("/contribute"):
        u = u[: -len("/contribute")]
    return u


def compute_pr_kpi(
    hub_runs: list[dict[str, Any]],
    roll_windows: list,
    *,
    now: dt.datetime,
    registry_names: dict[str, str] | None = None,
    capped_since: dict[str, str] | None = None,
    gate_status: dict[str, str] | None = None,
) -> dict[str, Any]:
    """Verified PRs per distinct issue attempted, per model and per hub (hub records only).

    ``gate_status`` (testbed only) maps a PR URL to its testbed quality-gate
    commit status (success/failure/error/pending). When given, rows also carry
    ``ci_green_issues`` / ``ci_green_rate``: issues with a verified PR that
    also passed the gate. A hub "verified" PR only proves the PR exists and is
    ours; the gate is the quality check.

    Restart abandonments (outcome abandoned, disconnect cause, inside a
    roll window around a relay container start) are excluded from every
    rate and reported separately as self-inflicted churn. Models/hubs with
    under 50 eligible runs get insufficient=True and rate=None.

    Hubs cap /api/contribute/runs at 500 rows with no paging. ``capped_since``
    maps a capped hub to its oldest returned run; a window that starts before
    that point is marked truncated (per hub and overall) instead of silently
    undercounting.
    """
    capped_since = capped_since or {}
    def is_verified(r: dict[str, Any]) -> bool:
        return str(r.get("pr_verified")).lower() == "true"

    def gate_of(r: dict[str, Any]) -> str | None:
        if gate_status is None or not is_verified(r):
            return None
        return gate_status.get(str(r.get("pr_url") or "")) or "unknown"

    def is_churn(r: dict[str, Any], ts: dt.datetime) -> bool:
        if str(r.get("outcome") or "") != "abandoned":
            return False
        if r.get("abandon_cause") not in (None, "", "disconnect"):
            return False
        return any((ts - start_ts).total_seconds() >= 0 and (end_ts - ts).total_seconds() >= 0 for start_ts, end_ts in roll_windows)

    def group(rows: list[dict[str, Any]], keyfn) -> list[dict[str, Any]]:
        groups: dict[str, dict[str, Any]] = {}
        for r in rows:
            key = keyfn(r)
            g = groups.setdefault(key, {"issues_set": set(), "verified_set": set(), "green_set": set(), "runs": 0, "verified_prs": 0, "gate": Counter()})
            g["runs"] += 1
            issue = (str(r.get("repo") or ""), r.get("number"))
            g["issues_set"].add(issue)
            if is_verified(r):
                g["verified_prs"] += 1
                g["verified_set"].add(issue)
                gs = gate_of(r)
                if gs:
                    g["gate"][gs] += 1
                    if gs == "success":
                        g["green_set"].add(issue)
        out = []
        for key in sorted(groups, key=lambda k: (-groups[k]["runs"], str(k))):
            g = groups[key]
            issues = len(g["issues_set"])
            insufficient = mrank.MIN_RUNS > g["runs"]
            verified_issues = len(g["verified_set"])  # rate = issues with >=1 verified PR / issues (never over 100%)
            rate = None if insufficient or issues == 0 else round(verified_issues * 100.0 / issues, 1)
            ci = wilson_ci(verified_issues, issues)
            row = {"key": key, "runs": g["runs"], "issues": issues, "verified_prs": g["verified_prs"], "verified_issues": verified_issues, "rate": rate, "insufficient": insufficient, "ci95": list(ci) if ci else None}
            if gate_status is not None:
                green = len(g["green_set"])
                gci = wilson_ci(green, issues)
                row.update({
                    "ci_green_issues": green,
                    "ci_green_rate": None if insufficient or issues == 0 else round(green * 100.0 / issues, 1),
                    "ci_green_ci95": list(gci) if gci else None,
                    "gate": dict(g["gate"]),
                })
            out.append(row)
        return out

    def window(cutoff: dt.datetime) -> dict[str, Any]:
        eligible: list[dict[str, Any]] = []
        churn: list[dict[str, Any]] = []
        for r in hub_runs:
            ts = parse_iso_utc(str(r.get("ts") or "")) if r.get("ts") else None
            if ts is None or cutoff > ts:
                continue
            (churn if is_churn(r, ts) else eligible).append(r)
        def totals_of(rows: list[dict[str, Any]]) -> dict[str, Any]:
            issues = {(str(r.get("repo") or ""), r.get("number")) for r in rows}
            verified = sum(1 for r in rows if is_verified(r))
            verified_issues = len({(str(r.get("repo") or ""), r.get("number")) for r in rows if is_verified(r)})
            out = {"runs": len(rows), "issues": len(issues), "verified_prs": verified, "verified_issues": verified_issues}
            if gate_status is not None:
                out["ci_green_issues"] = len({(str(r.get("repo") or ""), r.get("number")) for r in rows if gate_of(r) == "success"})
                out["gate"] = dict(Counter(g for g in (gate_of(r) for r in rows) if g))
            return out
        models = [{**{k: v for k, v in g.items() if k != "key"}, "model": g["key"]} for g in group(eligible, lambda r: str(r.get("model") or "(none)"))]
        truncated_hubs = []
        for host in sorted(capped_since):
            oldest = parse_iso_utc(str(capped_since[host] or ""))
            if oldest is not None and oldest > cutoff:
                truncated_hubs.append({"host": host, "name": (registry_names or {}).get(host) or host, "coverage_from": capped_since[host]})
        truncated_hosts = {t["host"] for t in truncated_hubs}
        hubs = []
        for g in group(eligible, lambda r: str(r.get("_hub_host") or "")):
            hubs.append({**{k: v for k, v in g.items() if k != "key"}, "host": g["key"], "name": (registry_names or {}).get(g["key"]) or g["key"], "truncated": g["key"] in truncated_hosts})
        churn_issues = sorted({f"{r.get('repo')}#{r.get('number')}" for r in churn if r.get("repo") and r.get("number") is not None})
        return {
            "models": models,
            "hubs": hubs,
            "totals": totals_of(eligible),
            "churn_count": len(churn),
            "churn_issues": churn_issues,
            "truncated": bool(truncated_hubs),
            "truncated_hubs": truncated_hubs,
        }

    return {
        "24h": window(now - dt.timedelta(hours=24)),
        "7d": window(now - dt.timedelta(days=7)),
    }


def compute_quality(
    local_runs: list[dict[str, Any]],
    hub_runs: list[dict[str, Any]],
    comment_events: list[dict[str, Any]],
    *,
    now: dt.datetime,
    registry_names: dict[str, str] | None = None,
    hubs_ok: int = 0,
    hubs_total: int = 0,
    intervals: list | None = None,
) -> dict[str, Any]:
    """Per-run conclusion quality from local activity, hub records, GitHub.

    Hub records are the terminal truth for whether an agent concluded
    (verdict/headless) or exited idle with no conclusion; GitHub-matched
    PRs and comment events are the artifact truth. A run is inconclusive
    only when the hub saw an idle exit AND no verified artifact exists.
    Local-only runs (hub unreachable or outside the hub window) fall back
    to the relay outcome plus artifact checks.
    """
    registry_names = registry_names or {}

    def comment_match(repo: Any, number: Any, lo: Any, hi: Any) -> bool:
        if not repo or number is None or lo is None or hi is None:
            return False
        for ev in comment_events:
            if ev.get("repo") != repo or ev.get("number") != number:
                continue
            created = ev.get("created_at")
            if created is not None and lo <= created and created <= hi:
                return True
        return False

    hub_by_task: dict[str, dict[str, Any]] = {}
    for hub in hub_runs:
        tid = str(hub.get("task_id") or "")
        if tid:
            hub_by_task[tid] = hub

    def classify(local: dict[str, Any] | None, hub: dict[str, Any] | None) -> dict[str, Any]:
        events = (local or {}).get("events") or []
        artifact = None
        if hub and (hub.get("pr_verified") or hub.get("pr_url")):
            artifact = "pr"
        elif local and local.get("matched_pr"):
            artifact = "pr"
        elif local and "pr_opened" in events:
            artifact = "pr"
        end = (local or {}).get("ended_at") if local else None
        if end is None and hub:
            end = parse_iso_utc(hub.get("ts"))
        start = (local or {}).get("started_at") if local else None
        if start is None and end is not None and hub and hub.get("duration_s") is not None:
            start = end - dt.timedelta(seconds=float(hub["duration_s"]))
        repo = (local or {}).get("repo") or (hub or {}).get("repo")
        number = (local or {}).get("number") if local else (hub or {}).get("number")
        if artifact is None and end is not None and start is not None:
            if comment_match(repo, number, start, end + dt.timedelta(seconds=900)):
                artifact = "comment"
        hub_class = _hub_class(hub) if hub else "unmatched"
        if hub:
            local_class = hub_class
        elif local:
            oc = str(local.get("outcome") or "").lower()
            if oc == "failure":
                local_class = "failed"
            elif oc == "cancelled":
                local_class = "cancelled"
            else:
                local_class = "local_success"
        else:
            local_class = "unknown"
        duration = None
        if hub and hub.get("duration_s") is not None:
            duration = float(hub["duration_s"])
        elif local and local.get("duration_sec") is not None:
            duration = float(local["duration_sec"])
        return {
            "ts": end,
            "start": start,
            "repo": repo,
            "kind": (local or {}).get("kind"),
            "effort": (hub or {}).get("effort"),
            "repeat_offer_count": (hub or {}).get("repeat_offer_count"),
            "input_tokens": (hub or {}).get("input_tokens"),
            "reason": (hub or {}).get("reason"),
            "verdict_reason": (hub or {}).get("verdict_reason"),
            "failure_kind": (hub or {}).get("failure_kind"),
            "abandon_cause": (hub or {}).get("abandon_cause"),
            "relay": (local or {}).get("relay"),
            "hub_host": (hub or {}).get("_hub_host"),
            "hub_class": hub_class,
            "local_class": local_class,
            "artifact": artifact,
            "concluded": hub_class in ("concluded_verdict", "concluded_headless") or artifact is not None,
            "inconclusive": hub_class == "inconclusive_idle" and artifact is None,
            "fast_exit": duration is not None and duration < 120,
            "stash_exit": "stash_leftover" in events,
            "duration_s": duration,
            "matched_hub": hub is not None,
        }

    merged: list[dict[str, Any]] = []
    matched_local = 0
    for local in local_runs:
        hub = hub_by_task.get(str(local.get("task_id") or ""))
        if hub:
            matched_local += 1
        merged.append(classify(local, hub))
    local_task_ids = {str(r.get("task_id") or "") for r in local_runs}
    for hub in hub_runs:
        if str(hub.get("task_id") or "") not in local_task_ids:
            merged.append(classify(None, hub))

    coverage_start = None
    for row in merged:
        if row["ts"] is not None and (coverage_start is None or row["ts"] < coverage_start):
            coverage_start = row["ts"]

    cutoffs: dict[str, dt.datetime | None] = {
        "today": now.replace(hour=0, minute=0, second=0, microsecond=0),
        "24h": now - dt.timedelta(hours=24),
        "7d": now - dt.timedelta(days=7),
        "30d": now - dt.timedelta(days=30),
        "60d": now - dt.timedelta(days=60),
        "all": None,
    }

    def window_metrics(cutoff: dt.datetime | None) -> dict[str, Any]:
        rows = [r for r in merged if r["ts"] is not None and (cutoff is None or r["ts"] >= cutoff)]
        runs = len(rows)

        def count(pred) -> int:
            return sum(1 for r in rows if pred(r))

        def rate(n: int) -> float:
            return round(n / runs * 100, 1) if runs else 0.0

        concluded = count(lambda r: r["concluded"])
        inconclusive = count(lambda r: r["inconclusive"])
        artifact_n = count(lambda r: r["artifact"] is not None)
        fast = count(lambda r: r["fast_exit"])
        return {
            "window_start": _iso_ms(cutoff) if cutoff else None,
            "truncated": cutoff is not None and coverage_start is not None and coverage_start > cutoff,
            "runs": runs,
            "hub_matched": count(lambda r: r["matched_hub"]),
            "concluded": concluded,
            "concluded_rate": rate(concluded),
            "inconclusive": inconclusive,
            "inconclusive_rate": rate(inconclusive),
            "idle_complete": count(lambda r: r["hub_class"] == "inconclusive_idle"),
            "verified_pr": count(lambda r: r["artifact"] == "pr"),
            "verified_comment": count(lambda r: r["artifact"] == "comment"),
            "verified_artifact": artifact_n,
            "artifact_rate": rate(artifact_n),
            "failed": count(lambda r: r["local_class"] == "failed"),
            "abandoned": count(lambda r: r["local_class"] == "abandoned"),
            "cancelled": count(lambda r: r["local_class"] == "cancelled"),
            "fast_exit": fast,
            "fast_exit_rate": rate(fast),
            "stash_exit": count(lambda r: r["stash_exit"]),
            "median_duration_sec": _median([r["duration_s"] for r in rows if r["duration_s"] is not None]),
        }

    hub_rows: dict[str, dict[str, Any]] = {}
    for hub in hub_runs:
        host = str(hub.get("_hub_host") or "")
        entry = hub_rows.setdefault(
            host,
            {
                "host": host,
                "name": registry_names.get(host) or host,
                "runs": 0,
                "inconclusive": 0,
                "concluded": 0,
                "failed": 0,
                "abandoned": 0,
            },
        )
        entry["runs"] += 1
        cls = _hub_class(hub)
        if cls == "inconclusive_idle":
            entry["inconclusive"] += 1
        elif cls in ("concluded_verdict", "concluded_headless"):
            entry["concluded"] += 1
        elif cls == "failed":
            entry["failed"] += 1
        elif cls == "abandoned":
            entry["abandoned"] += 1
    hubs = sorted(hub_rows.values(), key=lambda e: (-e["inconclusive"], -e["runs"], e["host"]))

    relay_rows: dict[str, dict[str, Any]] = {}
    for row in merged:
        if not row["relay"]:
            continue
        entry = relay_rows.setdefault(
            row["relay"],
            {"name": row["relay"], "runs": 0, "verified_artifact": 0, "inconclusive": 0, "fast_exit": 0, "durations": [], "rows": []},
        )
        entry["rows"].append(row)
        entry["runs"] += 1
        if row["artifact"] is not None:
            entry["verified_artifact"] += 1
        if row["inconclusive"]:
            entry["inconclusive"] += 1
        if row["fast_exit"]:
            entry["fast_exit"] += 1
        if row["duration_s"] is not None:
            entry["durations"].append(row["duration_s"])
    relays_out = []
    for e in relay_rows.values():
        busy_24h: list[float] = []
        for hour_idx in range(24):
            bucket_start = now - dt.timedelta(hours=24 - hour_idx)
            bucket_end = bucket_start + dt.timedelta(hours=1)
            busy_minutes = 0.0
            for r in e["rows"]:
                seg_start = r.get("start")
                seg_end = r.get("ts")
                if seg_start is None or seg_end is None:
                    continue
                lo = max(seg_start, bucket_start)
                hi = min(seg_end, bucket_end)
                if hi > lo:
                    busy_minutes += (hi - lo).total_seconds() / 60
            busy_24h.append(round(min(busy_minutes, 60) / 60, 2))
        relays_out.append(
            {
                "name": e["name"],
                "runs": e["runs"],
                "verified_artifact": e["verified_artifact"],
                "inconclusive": e["inconclusive"],
                "fast_exit": e["fast_exit"],
                "median_duration_sec": _median(e["durations"]),
                "busy_24h": busy_24h,
            }
        )
    relays_out.sort(key=lambda e: (-e["inconclusive"], -e["runs"], e["name"]))

    interval_pairs: list[tuple[dt.datetime, dt.datetime]] = []
    for iv in intervals or []:
        try:
            interval_pairs.append((iv[0], iv[1]))
        except Exception:
            continue
    conc_coverage_start = min((s for s, _e in interval_pairs), default=None)
    for row in merged:
        st = row.get("start")
        if interval_pairs and st is not None and conc_coverage_start is not None and st >= conc_coverage_start:
            c = sum(1 for s, e in interval_pairs if s <= st and st < e)
            row["conc_bucket"] = "15+" if c >= 15 else "10-14" if c >= 10 else "5-9" if c >= 5 else "0-4"
        else:
            row["conc_bucket"] = None

    def _reason_group(row: dict[str, Any]) -> str:
        if row["hub_class"] == "inconclusive_idle":
            return "idle_no_conclusion"
        if row["hub_class"] == "abandoned":
            return "abandoned_" + str(row.get("abandon_cause") or "unknown")
        if row["local_class"] == "failed":
            reason = str(row.get("reason") or "").lower()
            if "no pane activity" in reason or "no observed progress" in reason or "not visibly working" in reason:
                return "no_pane_activity"
            if "prompt may not have been submitted" in reason or "pane went idle before" in reason:
                return "prompt_not_submitted"
            if "deadline" in reason:
                return "deadline"
            if "exited with error" in reason:
                return "cli_error_exit"
            if row.get("failure_kind") == "environment":
                return "env_failure_other"
            return "failed_other"
        if row["local_class"] == "cancelled":
            return "cancelled"
        return "unverified_success"

    def _row_class(row: dict[str, Any]) -> str:
        if row["concluded"]:
            return "concluded"
        if row["inconclusive"]:
            return "inconclusive"
        if row["local_class"] in ("failed", "abandoned", "cancelled"):
            return row["local_class"]
        return "other"

    def _cohort(rows: list[dict[str, Any]], keyfn) -> list[dict[str, Any]]:
        groups: dict[str, dict[str, Any]] = {}
        for row in rows:
            key = str(keyfn(row))
            entry = groups.setdefault(key, {"key": key, "runs": 0, "concluded": 0, "inconclusive": 0, "failed": 0, "abandoned": 0})
            entry["runs"] += 1
            cls = _row_class(row)
            if cls == "concluded":
                entry["concluded"] += 1
            elif cls == "inconclusive":
                entry["inconclusive"] += 1
            elif cls == "failed":
                entry["failed"] += 1
            elif cls == "abandoned":
                entry["abandoned"] += 1
        out = []
        for entry in groups.values():
            entry["concluded_rate"] = round(entry["concluded"] / entry["runs"] * 100, 1) if entry["runs"] else 0.0
            out.append(entry)
        return out

    def _culprits_for(rows: list[dict[str, Any]]) -> dict[str, Any]:
        bad = [r for r in rows if not r["concluded"]]
        reason_counts = Counter(_reason_group(r) for r in bad)
        reasons = [
            {"group": g, "count": n, "pct_of_non_concluded": round(n / len(bad) * 100, 1) if bad else 0.0}
            for g, n in reason_counts.most_common()
        ]
        text_counts: Counter[str] = Counter()
        for r in bad:
            txt = str(r.get("reason") or r.get("verdict_reason") or "")[:120]
            if txt:
                text_counts[txt] += 1
        top_reasons = [{"text": t, "count": n} for t, n in text_counts.most_common(5)]

        def dur_bucket(r: dict[str, Any]) -> str:
            d = r["duration_s"]
            if d is None:
                return "unknown"
            if d >= 7200:
                return "over120m"
            if d >= 1800:
                return "30-120m"
            if d >= 600:
                return "10-30m"
            if d >= 120:
                return "2-10m"
            return "under2m"

        duration_order = ["under2m", "2-10m", "10-30m", "30-120m", "over120m", "unknown"]
        by_duration_map = {e["key"]: e for e in _cohort(rows, dur_bucket)}
        by_duration = [by_duration_map[k] for k in duration_order if k in by_duration_map]
        by_effort = sorted(_cohort(rows, lambda r: r.get("effort") or "unknown"), key=lambda e: -e["runs"])
        by_repeat = _cohort(rows, lambda r: "repeat>=5" if (r.get("repeat_offer_count") or 0) >= 5 else "repeat<5")
        conc_map = {e["key"]: e for e in _cohort(rows, lambda r: r.get("conc_bucket") or "no-coverage")}
        by_concurrency = [conc_map[k] for k in ["0-4", "5-9", "10-14", "15+", "no-coverage"] if k in conc_map]

        tokens_by_class = {}
        for cls in ("concluded", "inconclusive", "failed", "abandoned"):
            vals = [float(r["input_tokens"]) for r in rows if r.get("input_tokens") is not None and _row_class(r) == cls]
            tokens_by_class[cls] = {"n": len(vals), "median_input_tokens": _median(vals)}

        total_tokens = sum(float(r["input_tokens"]) for r in rows if r.get("input_tokens") is not None)
        verified_pr_n = sum(1 for r in rows if r["artifact"] == "pr")
        tokens_per_verified_pr = round(total_tokens / verified_pr_n) if verified_pr_n else None

        repo_cohort = _cohort(rows, lambda r: r.get("repo") or "unknown")
        top_repos = sorted(repo_cohort, key=lambda e: (-(e["runs"] - e["concluded"]), -e["runs"]))[:8]

        hints: list[str] = []
        if reasons and bad:
            top = reasons[0]
            if top["pct_of_non_concluded"] >= 40:
                label = {
                    "unverified_success": "unverified_success (relay-reported successes with no hub record and no verified artifact)",
                    "idle_no_conclusion": "idle_no_conclusion (exited without a conclusion)",
                }.get(top["group"], top["group"])
                hints.append(
                    "Dominant non-concluded mode: " + label + " accounts for " + str(top["count"])
                    + " runs (" + str(top["pct_of_non_concluded"]) + "% of non-concluded)."
                )
        eff = [e for e in by_effort if e["runs"] >= 20]
        if len(eff) >= 2:
            best = max(eff, key=lambda e: e["concluded_rate"])
            worst = min(eff, key=lambda e: e["concluded_rate"])
            if best["concluded_rate"] - worst["concluded_rate"] >= 15:
                hints.append(
                    "Effort cohort split: effort=" + best["key"] + " concluded " + str(best["concluded_rate"])
                    + "% vs effort=" + worst["key"] + " " + str(worst["concluded_rate"])
                    + "% — likely a relay config/version cohort effect; check what changed between cohorts."
                )
        inc_tok = tokens_by_class["inconclusive"]["median_input_tokens"]
        con_tok = tokens_by_class["concluded"]["median_input_tokens"]
        if inc_tok and con_tok and inc_tok >= 3 * con_tok:
            hints.append(
                "Inconclusive runs burn " + str(round(inc_tok / con_tok, 1))
                + "x the median input tokens of concluded runs before exiting without a conclusion."
            )
        long_rows = [r for r in rows if r["duration_s"] is not None and r["duration_s"] >= 1800]
        if len(long_rows) >= 20:
            long_rate = round(sum(1 for r in long_rows if r["concluded"]) / len(long_rows) * 100, 1)
            if 10 >= long_rate:
                hints.append(
                    "Runs over 30m conclude only " + str(long_rate) + "% of the time — long-run stall/drift pattern."
                )
        lo = conc_map.get("0-4")
        hi = conc_map.get("15+") or conc_map.get("10-14")
        if lo and hi and lo["runs"] >= 15 and hi["runs"] >= 15:
            bad_lo = 100 - lo["concluded_rate"]
            bad_hi = 100 - hi["concluded_rate"]
            if bad_hi - bad_lo >= 15:
                hints.append(
                    "Runs starting at fleet concurrency " + hi["key"] + " are non-concluded " + str(round(bad_hi, 1))
                    + "% vs " + str(round(bad_lo, 1)) + "% at 0-4 — pool-pressure correlation (verify coverage before acting)."
                )
        return {
            "bad_runs": len(bad),
            "reasons": reasons,
            "top_reasons": top_reasons,
            "by_effort": by_effort,
            "by_duration": by_duration,
            "by_repeat": by_repeat,
            "by_concurrency": by_concurrency,
            "tokens_by_class": tokens_by_class,
            "tokens_per_verified_pr": tokens_per_verified_pr,
            "verified_pr_count": verified_pr_n,
            "top_repos": top_repos,
            "hints": hints,
        }

    culprits: dict[str, Any] = {}
    for ckey in ("today", "24h", "7d", "all"):
        ccut = cutoffs[ckey]
        crows = [r for r in merged if r["ts"] is not None and (ccut is None or r["ts"] >= ccut)]
        culprits[ckey] = _culprits_for(crows)

    return {
        "coverage_start": _iso_ms(coverage_start) if coverage_start else None,
        "coverage_end": _iso_ms(now),
        "hub_runs": len(hub_runs),
        "local_runs": len(local_runs),
        "matched_local": matched_local,
        "hubs_ok": hubs_ok,
        "hubs_total": hubs_total,
        "comment_events": len(comment_events),
        "windows": {key: window_metrics(cutoff) for key, cutoff in cutoffs.items()},
        "hubs": hubs,
        "relays": relays_out,
        "culprits": culprits,
    }


def _match_effective_model(payload: dict[str, Any], declared: str) -> dict[str, Any] | None:
    """Find a declared model in a hub effective-models payload.

    Hubs record the rollup under the provider-stripped name (for example
    hive-free) with full declared names in sources (9router/hive-free), so
    match on either. Status is ranked when the entry sits in the ranked
    list (merged-PR sample floor met), otherwise insufficient.
    """
    ranked = [e for e in (payload.get("ranked") or []) if isinstance(e, dict)]
    insufficient = [e for e in (payload.get("insufficient") or []) if isinstance(e, dict)]
    if not ranked and isinstance(payload.get("configurations"), dict):
        cfg = payload["configurations"]
        ranked = [e for e in (cfg.get("ranked") or []) if isinstance(e, dict)]
        insufficient = [e for e in (cfg.get("insufficient") or []) if isinstance(e, dict)]
    ranked_ids = {id(e) for e in ranked}
    short = declared.split("/")[-1]
    for entry in ranked + insufficient:
        names = [str(entry.get("model") or "")]
        for src in entry.get("sources") or []:
            if isinstance(src, dict):
                names.append(str(src.get("model") or ""))
        if declared in names or short in names:
            return {
                "status": "ranked" if id(entry) in ranked_ids else "insufficient",
                "rank": entry.get("effectiveness_rank"),
                "score": entry.get("score"),
                "merged_prs": entry.get("merged_prs"),
                "runs": entry.get("runs"),
                "verified_pr_run_rate": entry.get("verified_pr_run_rate"),
                "nothing_to_ship_rate": entry.get("nothing_to_ship_rate"),
                "setup_reliability": entry.get("setup_reliability"),
            }
    return None


def _wildcard_match(text: str, pattern: str) -> bool:
    """Port of the hub's WildcardMatch (hive pkg/config, crux/config/wildcard.go).

    ``/regex/`` patterns are case-insensitive regex searches; patterns with
    ``*`` are anchored globs (prefix/suffix anchors unless the pattern
    starts/ends with ``*``); plain patterns are case-insensitive substrings.
    """
    text_l = str(text).lower()
    pat = str(pattern).strip()
    if len(pat) >= 2 and pat.startswith("/") and pat.endswith("/"):
        try:
            return re.search(pat[1:-1], text_l, re.IGNORECASE) is not None
        except re.error:
            return False
    pat_l = pat.lower()
    if "*" in pat_l:
        parts = pat_l.split("*")
        idx = 0
        for part in parts:
            if part == "":
                continue
            found = text_l.find(part, idx)
            if found == -1:
                return False
            idx = found + len(part)
        if not pat_l.startswith("*") and not text_l.startswith(parts[0]):
            return False
        if not pat_l.endswith("*") and not text_l.endswith(parts[-1]):
            return False
        return True
    return pat_l in text_l

def _hub_policy_from_fleet(payload: Any) -> dict[str, Any] | None:
    """Extract a hub's contributor admission policy from its fleet payload.

    Hubs that predate the policy field (v5-era snapshots) return None so
    callers mark the policy unavailable instead of assuming open.
    """
    if not isinstance(payload, dict):
        return None
    pol = payload.get("policy")
    if not isinstance(pol, dict):
        return None
    allow = pol.get("allow_models")
    if allow is None:
        allow_list: list[str] = []
    elif isinstance(allow, list):
        allow_list = [str(a) for a in allow]
    else:
        allow_list = [str(allow)]
    min_effort = pol.get("min_reasoning_effort")
    return {
        "allow_models": allow_list,
        "reject_unknown_models": bool(pol.get("reject_unknown_models")),
        "min_reasoning_effort": str(min_effort) if min_effort else None,
    }


def _policy_strict(policy: dict[str, Any] | None) -> bool:
    return bool(policy and policy.get("allow_models") and policy.get("reject_unknown_models"))

def _model_allowed_by_policy(model: str, policy: dict[str, Any] | None) -> bool | None:
    """Replicate the hub's checkModelAllowed; None when the policy is unknown."""
    if policy is None:
        return None
    allow = policy.get("allow_models") or []
    if not allow:
        return True
    if not model:
        return not policy.get("reject_unknown_models")
    if any(_wildcard_match(str(model), p) for p in allow):
        return True
    return not policy.get("reject_unknown_models")


def _relay_declared_models(relay: dict[str, Any]) -> list[str]:
    rotation = [str(m) for m in (relay.get("model_rotation") or []) if str(m or "").strip()]
    if rotation:
        return rotation
    model = str(relay.get("model") or "")
    return [model] if model and not model.startswith("rotation (") else []


def _relay_eligible_for_policy(relay: dict[str, Any], policy: dict[str, Any] | None) -> bool | None:
    """True/False when the relay may contribute under this hub policy.

    Rotation relays declare the per-task model, so any allowed entry makes
    the relay eligible; a pinned relay needs its one model allowed.
    """
    if policy is None:
        return None
    models = _relay_declared_models(relay)
    if not models:
        return None
    results = [_model_allowed_by_policy(m, policy) for m in models]
    if any(r is True for r in results):
        return True
    if all(r is False for r in results):
        return False
    return None


def _find_token_rejections(log_samples: dict[str, str]) -> dict[str, int]:
    """Count per-hub invalid-registration-token lines in relay log samples."""
    counts: dict[str, int] = {}
    for text in log_samples.values():
        for line in str(text).splitlines():
            if "Invalid registration token" not in line:
                continue
            m = re.search(r"wss://([^/\s]+)/", line)
            if m:
                counts[m.group(1)] = counts.get(m.group(1), 0) + 1
    return counts


class Collector:
    """Thread-safe background collector with in-memory snapshot caching."""

    def __init__(self, config: Config) -> None:
        self.config = config
        self._lock = threading.Lock()
        self._snapshot: dict[str, Any] | None = None
        self._registry_names: dict[str, str] = {}
        self._registry_fetched_at: float = 0.0
        self._prs: list[dict[str, Any]] = []
        self._prs_error: str | None = None
        self._prs_next_attempt_at: float = 0.0
        self._gh_comments: list[dict[str, Any]] = []
        self._gh_comments_fetched_at: float = 0.0
        self._hub_runs: list[dict[str, Any]] | None = None
        self._hub_runs_next_attempt_at: float = 0.0
        self._hub_runs_ok: int = 0
        self._hub_runs_total: int = 0
        self._eff_rows: list[dict[str, Any]] | None = None
        self._gate_cache: dict[str, tuple[str, float]] = {}
        self._ranking: dict[str, Any] | None = None
        self._ranking_next_at: float = 0.0
        self._ranking_thread: threading.Thread | None = None
        self._prices: dict[str, dict[str, Any]] = {}
        self._prices_at: float = 0.0
        self._run_history = rhist.RunHistory(self.config.run_history_path)
        # Last good effective-models answers per hub: a hub that fails one refresh keeps
        # its previous data (marked stale) instead of vanishing from the ranking.
        self._hub_last_good: dict[str, dict[str, Any]] = self._load_hub_cache()
        self._eff_next_attempt_at: float = 0.0
        self._eff_ok: int = 0
        self._eff_total: int = 0
        self._pol_by_host: dict[str, Any] | None = None
        self._pol_next_attempt_at: float = 0.0
        self._pol_ok: int = 0
        self._pol_total: int = 0
        self._hub_auth_at: float = 0.0
        self._hub_auth_revoked: list[dict[str, Any]] = []
        self._hub_auth_known: dict[str, Any] = {}
        self._hub_runs_capped: dict[str, str] = {}
        self._relay_starts: dict[str, str] = {}
        self._roll_windows: list[tuple[dt.datetime, dt.datetime]] = []
        self._last_refresh: float = 0.0
        self._stop_event = threading.Event()
        self._thread: threading.Thread | None = None

    def start(self) -> None:
        # Refresh in the poller thread: a synchronous first refresh (~7s)
        # blocks /api/health past the container healthcheck start period.
        def _initial_then_loop() -> None:
            try:
                self.refresh_now(force_prs=True)
            except Exception:
                pass
            self._loop()

        self._thread = threading.Thread(target=_initial_then_loop, name="hive-watch-poller", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop_event.set()
        if self._thread:
            self._thread.join(timeout=3)

    def _loop(self) -> None:
        while not self._stop_event.wait(self.config.poll_interval_seconds):
            try:
                self.refresh_now(force_prs=False)
            except Exception:
                pass

    def get_snapshot(self, force: bool = False) -> dict[str, Any]:
        if force and (time.monotonic() - self._last_refresh) >= 5.0:
            self.refresh_now(force_prs=True)
        with self._lock:
            if self._snapshot is not None:
                return self._snapshot
        return self.refresh_now(force_prs=True)

    def _discover_docker_relays(self) -> list[tuple[str, str]]:
        try:
            res = subprocess.run(
                ["docker", "ps", "-a", "--format", "{{.Image}}\t{{.Names}}\t{{.State}}\t{{.Status}}"],
                capture_output=True,
                text=True,
                timeout=8,
                check=True,
            )
        except Exception:
            return []
        found: dict[str, str] = {}
        prefix = self.config.hive_image_prefix
        managed = self.config.hive_managed_prefix
        for line in res.stdout.splitlines():
            parts = line.split("\t")
            if len(parts) != 4:
                continue
            image, name, state, status = parts
            if state == "exited" and status.startswith("Exited (0)"):
                continue
            image_match = (
                image == prefix
                or image.startswith(prefix + ":")
                or image.startswith(prefix + "@")
            )
            if any(name.startswith(x) for x in self.config.relay_exclude_name_prefixes):
                continue  # e.g. offline benchmark containers on the contributor image
            name_match = bool(managed) and name.startswith(managed)
            # Managed relays may run an image referenced by ID or digest
            # (e.g. a candidate build), which docker ps reports without
            # the repository prefix; the managed name is authoritative.
            if (image_match or name_match) and (state == "running" or name_match):
                found[name] = state
        return sorted(found.items(), key=lambda kv: natural_key(kv[0]))

    def _probe_docker_relay(self, item: tuple[str, str]) -> dict[str, Any]:
        name, state = item
        rec: dict[str, Any] = {
            "session": name,
            "runtime": "Docker",
            "ok": False,
            "reason": state if state != "running" else "unavailable",
            "activity": [],
            "has_tmux": False,
        }
        if state != "running":
            return rec
        try:
            res = subprocess.run(
                ["docker", "exec", "-i", name, "python3", "-"],
                input=CONTAINER_PROBE,
                capture_output=True,
                text=True,
                timeout=8,
            )
            if res.returncode == 0 and res.stdout.strip():
                rec.update(json.loads(res.stdout))
        except Exception:
            pass
        return rec

    def _probe_9router_health(self) -> tuple[bool, str, int | None]:
        """GET {ninerouter_url}/api/health with brief retries.

        9Router shares its process with live inference, so under fleet
        load a health response can take seconds (or reset from a full
        listen backlog) while inference keeps flowing. A single short
        attempt flaps the dashboard to "gateway down" in those windows.
        A truly down gateway refuses instantly on every attempt, so
        retries do not mask real outages.
        """
        attempts = 3
        last_exc: Exception | None = None
        for attempt in range(attempts):
            try:
                t0 = time.monotonic()
                with urllib.request.urlopen(
                    f"{self.config.ninerouter_url}/api/health", timeout=5
                ) as r:
                    body = r.read().decode(errors="replace")
                latency_ms = round((time.monotonic() - t0) * 1000)
                status = "ok"
                try:
                    d = json.loads(body)
                    if d.get("status"):
                        status = str(d["status"])
                except ValueError:
                    pass
                return True, status, latency_ms
            except Exception as exc:
                last_exc = exc
                if attempt != attempts - 1:
                    time.sleep(0.5 * (attempt + 1))
        assert last_exc is not None
        return False, type(last_exc).__name__, None

    def _collect_9router(self) -> dict[str, Any]:
        info: dict[str, Any] = {
            "healthy": False,
            "status": "unreachable",
            "latency_ms": None,
            "combo_name": self.config.ninerouter_combo,
            "combo_strategy": None,
            "headroom_enabled": None,
            "active_providers": None,
            "log_window": self.config.ninerouter_log_since,
            "telemetry": parse_9router_logs(""),
            "model_usage": [],
            "timeseries": {"hourly": [], "daily": []},
        }
        if not self.config.ninerouter_url:
            info["status"] = "disabled"
            return info

        # 1. /api/health probe (brief retries; see _probe_9router_health)
        info["healthy"], info["status"], info["latency_ms"] = self._probe_9router_health()

        # 2. Read-only SQLite metadata (zero secrets read)
        configured_models: list[str] = []
        llm_windows: dict[str, dict[str, int]] = {}
        token_saver: dict[str, Any] = {
            "rtk": {"enabled": False},
            "headroom": {"enabled": False, "healthy": False, "version": None},
            "caveman": {"enabled": False, "level": None},
            "ponytail": {"enabled": False, "level": None},
        }
        headroom_url = ""
        db_path = Path(self.config.ninerouter_db_path)
        if db_path.exists():
            try:
                con = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=2)
                try:
                    row = con.execute(
                        "SELECT models FROM combos WHERE name = ?", (self.config.ninerouter_combo,)
                    ).fetchone()
                    if row and row[0]:
                        configured_models = json.loads(row[0])
                    s_row = con.execute("SELECT data FROM settings LIMIT 1").fetchone()
                    if s_row and s_row[0]:
                        settings = json.loads(s_row[0])
                        info["combo_strategy"] = settings.get("comboStrategy")
                        info["headroom_enabled"] = bool(settings.get("headroomEnabled"))
                        headroom_url = str(settings.get("headroomUrl") or "").rstrip("/")
                        token_saver["rtk"]["enabled"] = bool(settings.get("rtkEnabled", True))
                        token_saver["headroom"]["enabled"] = bool(settings.get("headroomEnabled"))
                        token_saver["caveman"]["enabled"] = bool(settings.get("cavemanEnabled"))
                        token_saver["caveman"]["level"] = settings.get("cavemanLevel") or ("full" if settings.get("cavemanEnabled") else None)
                        token_saver["ponytail"]["enabled"] = bool(settings.get("ponytailEnabled"))
                        token_saver["ponytail"]["level"] = settings.get("ponytailLevel") or ("full" if settings.get("ponytailEnabled") else None)
                    p_row = con.execute(
                        "SELECT COUNT(*) FROM providerConnections WHERE isActive = 1"
                    ).fetchone()
                    if p_row:
                        info["active_providers"] = int(p_row[0])
                    now_utc = dt.datetime.now(dt.timezone.utc)
                    c7 = _iso_ms(now_utc - dt.timedelta(days=7))
                    llm_windows = query_llm_windows(con, now_utc)
                    info["model_usage"] = query_model_usage(con, configured_models, now_utc)
                    info["timeseries"] = query_usage_timeseries(con, now_utc)
                    # Load apiKeys map and recent usageHistory (last 7d) for per-task model attribution
                    key_to_relay: dict[str, str] = {}
                    for k_val, k_name in con.execute("SELECT key, name FROM apiKeys WHERE isActive = 1").fetchall():
                        if k_val and k_name:
                            key_to_relay[str(k_val)] = str(k_name)
                    usage_rows: list[tuple[float, str, str, int]] = []
                    for ts_s, prov, mod, akey, ptok, ctok in con.execute(
                        """
                        SELECT timestamp, provider, model, COALESCE(apiKey, ''),
                               COALESCE(promptTokens, 0), COALESCE(completionTokens, 0)
                        FROM usageHistory
                        WHERE timestamp >= ?
                        ORDER BY timestamp ASC
                        """,
                        (c7,),
                    ).fetchall():
                        parsed_ts = parse_iso_utc(ts_s)
                        if parsed_ts is None or not mod:
                            continue
                        full_mod = f"{prov}/{mod}" if prov else str(mod)
                        usage_rows.append((parsed_ts.timestamp(), full_mod, str(akey), int(ptok) + int(ctok)))
                    info["_key_to_relay"] = key_to_relay
                    info["_usage_rows"] = usage_rows
                finally:
                    con.close()
            except Exception:
                pass
        info["llm_windows"] = llm_windows

        # 3. Log telemetry via `docker logs --since <window>`
        log_text = ""
        if self.config.ninerouter_container:
            try:
                res = subprocess.run(
                    [
                        "docker",
                        "logs",
                        "--since",
                        self.config.ninerouter_log_since,
                        self.config.ninerouter_container,
                    ],
                    capture_output=True,
                    text=True,
                    timeout=6,
                )
                log_text = (res.stdout or "") + "\n" + (res.stderr or "")
            except Exception:
                pass

        # Optional live health probe of Headroom compression service (never expose internal URL)
        if token_saver["headroom"]["enabled"] and headroom_url:
            try:
                with urllib.request.urlopen(f"{headroom_url}/livez", timeout=2) as hr:
                    hd = json.loads(hr.read().decode(errors="replace"))
                    token_saver["headroom"]["healthy"] = (hd.get("status") == "healthy" or bool(hd.get("alive")))
                    token_saver["headroom"]["version"] = hd.get("version")
            except Exception:
                # Fallback: if /livez was briefly busy under heavy compression, check container state
                try:
                    c_res = subprocess.run(
                        ["docker", "inspect", "--format", "{{.State.Status}}", "headroom"],
                        capture_output=True, text=True, timeout=2,
                    )
                    token_saver["headroom"]["healthy"] = (c_res.returncode == 0 and c_res.stdout.strip() == "running")
                except Exception:
                    token_saver["headroom"]["healthy"] = False

        info["telemetry"] = parse_9router_logs(log_text, configured_models)
        info["model_usage"] = merge_model_failures(
            info.get("model_usage") or [], info["telemetry"].get("models")
        )
        token_saver["rtk"]["hits"] = info["telemetry"]["rtk_hits"]
        token_saver["headroom"]["calls"] = info["telemetry"]["headroom_calls"]
        token_saver["headroom"]["tokens_saved"] = info["telemetry"]["headroom_tokens_saved"]
        token_saver["headroom"]["errors"] = info["telemetry"]["headroom_errors"]
        token_saver["caveman"]["hits"] = info["telemetry"]["caveman_hits"]
        token_saver["ponytail"]["hits"] = info["telemetry"]["ponytail_hits"]
        info["token_saver"] = token_saver
        info["combo_model_count"] = len(configured_models)
        info["combo_models"] = list(configured_models)
        return info

    def _fetch_registry(self) -> dict[str, str]:
        now = time.monotonic()
        if self._registry_names and (now - self._registry_fetched_at) < 300:
            return self._registry_names
        if not self.config.hive_registry_url:
            return {}
        try:
            with urllib.request.urlopen(self.config.hive_registry_url, timeout=6) as r:
                names: dict[str, str] = {}
                for h in json.load(r).get("hives", []):
                    host = (h.get("dashboardUrl") or "").split("//", 1)[-1].split("/", 1)[0]
                    hid = h.get("id")
                    label = f"{h.get('projectName') or h.get('id')} ({h.get('org', '')})"
                    if host:
                        names[host] = label
                    if hid:
                        names[hid] = label
                self._registry_names = names
                self._registry_fetched_at = now
        except Exception:
            pass
        return self._registry_names

    def _fetch_prs(self, force: bool = False) -> tuple[list[dict[str, Any]], str | None]:
        if not force and self._prs_next_attempt_at > time.monotonic():
            return self._prs, self._prs_error
        if not self.config.github_author:
            return [], None

        q = f'is:pr author:{self.config.github_author} ("backend=omp" OR "backend=opencode") in:body'
        url = (
            "https://api.github.com/search/issues?"
            + urllib.parse.urlencode(
                {"q": q, "sort": "created", "order": "desc", "per_page": min(100, max(30, self.config.github_pr_limit * 2))}
            )
        )
        headers = {
            "Accept": "application/vnd.github+json",
            "User-Agent": "hive-watch/1.0",
        }
        if self.config.github_token:
            headers["Authorization"] = f"Bearer {self.config.github_token}"

        # Brief retries for transient failures (same pattern as the 9Router
        # health probe): one dropped/timed-out request must not flap the
        # dashboard into "GitHub PR fetch failed" for a full PR poll cycle.
        payload: Any = None
        last_exc: Exception | None = None
        attempts = 3
        for attempt in range(attempts):
            try:
                req = urllib.request.Request(url, headers=headers)
                with urllib.request.urlopen(req, timeout=10) as r:
                    payload = json.load(r)
                last_exc = None
                break
            except Exception as exc:
                last_exc = exc
                if attempt == attempts - 1 or not _is_transient_github_error(exc):
                    break
                time.sleep(0.5 * (attempt + 1))
        if last_exc is not None:
            self._prs_error = f"GitHub API error: {_github_error_detail(last_exc)}"
            self._prs_next_attempt_at = time.monotonic() + min(15, self.config.pr_poll_interval_seconds)
            sys.stderr.write(f"[hive-watch] GitHub PR fetch failed: {self._prs_error}\n")
            sys.stderr.flush()
            return self._prs, self._prs_error

        try:
            items = []
            for it in payload.get("items") or []:
                body = it.get("body") or ""
                if not HIVE_FOOTER_RE.search(body):
                    continue
                repo_url = it.get("repository_url") or ""
                repo = "/".join(repo_url.rstrip("/").split("/")[-2:]) if repo_url else ""
                pr_meta = it.get("pull_request") or {}
                is_draft = bool(it.get("draft"))
                raw_state = (it.get("state") or "open").lower()
                if pr_meta.get("merged_at"):
                    state = "merged"
                elif raw_state == "open" and is_draft:
                    state = "draft"
                else:
                    state = raw_state
                title = it.get("title") or ""
                ref_nums = sorted(
                    {int(m) for m in re.findall(r"#(\d+)", f"{title}\n{body}") if m.isdigit()}
                )[:8]
                items.append(
                    {
                        "repo": repo,
                        "number": it.get("number"),
                        "ref": f"{repo}#{it.get('number')}",
                        "title": title,
                        "state": state,
                        "draft": is_draft,
                        "url": it.get("html_url") or "",
                        "labels": [lbl.get("name", "") for lbl in it.get("labels") or [] if lbl.get("name")],
                        "referenced_issues": ref_nums,
                        "created_at": it.get("created_at"),
                        "updated_at": it.get("updated_at"),
                    }
                )
                if len(items) >= self.config.github_pr_limit:
                    break
            self._prs = items
            self._prs_error = None
            self._prs_next_attempt_at = time.monotonic() + self.config.pr_poll_interval_seconds
        except Exception as exc:
            self._prs_error = f"GitHub API error: {_github_error_detail(exc)}"
            self._prs_next_attempt_at = time.monotonic() + min(15, self.config.pr_poll_interval_seconds)
            sys.stderr.write(f"[hive-watch] GitHub PR fetch failed: {self._prs_error}\n")
            sys.stderr.flush()

        if self._prs_error is not None:
            return self._prs, self._prs_error
        # Events count against the unauthenticated core limit (60/h per IP).
        # The feed is dominated by relay Create/Push events, so comment
        # events usually sit beyond page 1: fetch up to 3 pages (300 events,
        # the API max) every 10 minutes = 18 calls/h unauthenticated.
        if 600 > time.monotonic() - self._gh_comments_fetched_at:
            return self._prs, self._prs_error

        # Also fetch recent public GitHub comment/review events (up to 3 pages)
        try:
            events = []
            for page in (1, 2, 3):
                ev_url = f"https://api.github.com/users/{urllib.parse.quote(self.config.github_author)}/events/public?per_page=100&page={page}"
                ev_req = urllib.request.Request(ev_url, headers=headers)
                with urllib.request.urlopen(ev_req, timeout=10) as r:
                    page_events = json.load(r)
                if not page_events:
                    break
                events.extend(page_events)
                if 100 > len(page_events):
                    break
            comments: list[dict[str, Any]] = []
            seen_urls: set[str] = set()
            for ev in events or []:
                etype = ev.get("type") or ""
                repo = (ev.get("repo") or {}).get("name") or ""
                created = ev.get("created_at")
                payload_ev = ev.get("payload") or {}
                if etype == "IssueCommentEvent":
                    issue = payload_ev.get("issue") or {}
                    comment = payload_ev.get("comment") or {}
                    c_url = comment.get("html_url") or issue.get("html_url") or ""
                    if not c_url or c_url in seen_urls:
                        continue
                    seen_urls.add(c_url)
                    is_pr = bool(issue.get("pull_request"))
                    comments.append(
                        {
                            "kind": "pr_comment" if is_pr else "issue_comment",
                            "repo": repo,
                            "number": issue.get("number"),
                            "title": issue.get("title") or "",
                            "url": c_url,
                            "created_at": created,
                        }
                    )
                elif etype == "PullRequestReviewCommentEvent":
                    pr_ev = payload_ev.get("pull_request") or {}
                    comment = payload_ev.get("comment") or {}
                    c_url = comment.get("html_url") or pr_ev.get("html_url") or ""
                    if not c_url or c_url in seen_urls:
                        continue
                    seen_urls.add(c_url)
                    comments.append(
                        {
                            "kind": "pr_comment",
                            "repo": repo,
                            "number": pr_ev.get("number"),
                            "title": pr_ev.get("title") or "",
                            "url": c_url,
                            "created_at": created,
                        }
                    )
            self._gh_comments = comments
            self._gh_comments_fetched_at = time.monotonic()
        except Exception:
            pass
        return self._prs, self._prs_error

    def _fetch_hub_runs(self, hub_urls: list[str]) -> list[dict[str, Any]]:
        """Fetch our contributor's run records from each subscribed hub.

        Hubs serve public per-run truth at /api/contribute/runs (outcome,
        completion verdict, scenario, failure reason) with pane tails
        stripped for non-owner viewers. Throttled to 2 minutes; per-hub
        failures degrade to partial coverage, never block the snapshot.
        Only allowlisted fields are kept.
        """
        author = self.config.hive_username or self.config.github_author
        if not author or not hub_urls:
            return self._hub_runs or []
        if self._hub_runs is not None and self._hub_runs_next_attempt_at > time.monotonic():
            return self._hub_runs
        query = urllib.parse.urlencode({"username": author, "days": 8, "limit": HUB_RUNS_LIMIT})

        def fetch_one(url: str) -> tuple[list[dict[str, Any]], str | None]:
            host = url.split("//", 1)[-1].split("/", 1)[0]
            req = urllib.request.Request(
                url.rstrip("/") + "/api/contribute/runs?" + query,
                headers={"User-Agent": "hive-watch/1.0", "Accept": "application/json"},
            )
            with urllib.request.urlopen(req, timeout=10) as resp:
                payload = json.load(resp)
            slim: list[dict[str, Any]] = []
            for raw in payload.get("runs") or []:
                if str(raw.get("username") or "").lower() != author.lower():
                    continue
                usage = raw.get("usage") if isinstance(raw.get("usage"), dict) else {}
                executor_usage = usage.get("executor") if isinstance(usage.get("executor"), dict) else {}
                input_tokens = executor_usage.get("input_tokens")
                if input_tokens is None and isinstance(raw.get("token_usage"), dict):
                    input_tokens = raw["token_usage"].get("executor")
                slim.append(
                    {
                        "task_id": str(raw.get("task_id") or ""),
                        "ts": raw.get("ts"),
                        "repo": raw.get("repo"),
                        "number": raw.get("number"),
                        "outcome": raw.get("outcome"),
                        "completion_signal": raw.get("completion_signal"),
                        "verdict": raw.get("verdict"),
                        "verdict_reason": re.sub(r"\x1b\[[0-9;]*m", "", str(raw.get("verdict_reason") or ""))[:240] or None,
                        "failure_kind": raw.get("failure_kind"),
                        "reason": re.sub(r"\x1b\[[0-9;]*m", "", str(raw.get("reason") or ""))[:240] or None,
                        "scenario": raw.get("scenario"),
                        "abandon_cause": raw.get("abandon_cause"),
                        "duration_s": raw.get("duration_s"),
                        "pr_verified": raw.get("pr_verified"),
                        "pr_url": raw.get("pr_url"),
                        "model": raw.get("model"),
                        "backend": raw.get("backend"),
                        "effort": raw.get("effort"),
                        "repeat_offer_count": raw.get("repeat_offer_count"),
                        "input_tokens": input_tokens,
                        "output_tokens": executor_usage.get("output_tokens"),
                        "_hub_host": host,
                    }
                )
            raw_runs = payload.get("runs") or []
            capped_from = None
            if len(raw_runs) >= HUB_RUNS_LIMIT:
                stamps = [str(r.get("ts")) for r in raw_runs if r.get("ts")]
                capped_from = min(stamps) if stamps else None
            return slim, capped_from

        runs: list[dict[str, Any]] = []
        capped: dict[str, str] = {}
        ok = 0
        with ThreadPoolExecutor(max_workers=min(8, len(hub_urls))) as pool:
            futures = {pool.submit(fetch_one, u): u for u in hub_urls}
            for fut in futures:
                try:
                    rows, capped_from = fut.result()
                    runs.extend(rows)
                    if capped_from:
                        capped[futures[fut].split("//", 1)[-1].split("/", 1)[0]] = capped_from
                    ok += 1
                except Exception:
                    continue
        self._hub_runs = runs
        self._hub_runs_capped = capped
        self._hub_runs_ok = ok
        self._hub_runs_total = len(hub_urls)
        backoff = 60 if ok == 0 else 120
        self._hub_runs_next_attempt_at = time.monotonic() + backoff
        if ok != len(hub_urls):
            sys.stderr.write(f"[hive-watch] hub runs fetch: {ok}/{len(hub_urls)} hubs ok\n")
            sys.stderr.flush()
        return runs

    def _check_hub_auth(
        self, relay_names: list[str], unhealthy_hosts: list[str]
    ) -> tuple[list[dict[str, Any]], bool]:
        """Detect per-hub registration-token rejection from relay logs.

        Deterministic evidence only: docker log lines pairing a hub wss URL
        with Invalid registration token. Throttled to 2 minutes and only run
        when some hub is unhealthy; samples up to 3 relays.
        """
        if not unhealthy_hosts:
            return [], False
        now_mono = time.monotonic()
        if self._hub_auth_at and 120 > now_mono - self._hub_auth_at:
            return list(self._hub_auth_revoked), True
        samples: dict[str, str] = {}
        picks: list[str] = []
        if relay_names:
            picks = [relay_names[0]]
            if len(relay_names) > 2:
                picks.append(relay_names[len(relay_names) // 2])
            if len(relay_names) > 1:
                picks.append(relay_names[-1])
        for name in picks:
            try:
                proc = subprocess.run(
                    ["docker", "logs", "--tail", "300", name],
                    capture_output=True,
                    text=True,
                    timeout=10,
                )
                samples[name] = (proc.stdout or "") + (proc.stderr or "")
            except Exception:
                continue
        found = _find_token_rejections(samples)
        revoked = [
            {"host": host, "samples": found[host]}
            for host in unhealthy_hosts
            if host in found
        ]
        self._hub_auth_revoked = revoked
        self._hub_auth_at = now_mono
        return revoked, True

    def _fetch_effective_models(
        self, hub_urls: list[str], declared_models: list[str]
    ) -> list[dict[str, Any]]:
        """Fetch each hub's model-effectiveness ranking for our declared model(s).

        Hubs publish /api/contribute/effective-models (ranked models meeting
        the merged-PR sample floor, plus insufficient/absent entries). The
        maintainer's upcoming model floor will reject unlisted declared
        models at contributor start, so this watch flags our configured
        model per hub before relays break. Throttled like hub runs.
        """
        if not hub_urls or not declared_models:
            return self._eff_rows or []
        cache_key = (tuple(hub_urls), tuple(declared_models))
        if self._eff_rows is not None and self._eff_next_attempt_at > time.monotonic():
            if getattr(self, "_eff_cache_key", None) == cache_key:
                return self._eff_rows

        def fetch_one(url: str) -> list[dict[str, Any]]:
            host = url.split("//", 1)[-1].split("/", 1)[0]
            req = urllib.request.Request(
                url.rstrip("/") + "/api/contribute/effective-models",
                headers={"User-Agent": "hive-watch/1.0", "Accept": "application/json"},
            )
            with urllib.request.urlopen(req, timeout=10) as resp:
                payload = json.load(resp)
            api_version = None
            served_sha = None
            try:
                sreq = urllib.request.Request(
                    url.rstrip("/") + "/api/contribute/status",
                    headers={"User-Agent": "hive-watch/1.0", "Accept": "application/json"},
                )
                with urllib.request.urlopen(sreq, timeout=10) as sresp:
                    sdata = json.load(sresp)
                api_version = sdata.get("api_version")
                served_sha = str(sdata.get("served_sha") or "")[:10] or None
            except Exception:
                pass
            accepted_top = [
                str(e.get("model") or "")
                for e in (payload.get("ranked") or [])[:3]
                if isinstance(e, dict) and e.get("model")
            ]
            rows: list[dict[str, Any]] = []
            for declared in declared_models:
                match = _match_effective_model(payload, declared)
                row = {
                    "host": host,
                    "model": declared,
                    "status": match["status"] if match else "absent",
                    "rank": match.get("rank") if match else None,
                    "score": match.get("score") if match else None,
                    "merged_prs": match.get("merged_prs") if match else None,
                    "runs": match.get("runs") if match else None,
                    "verified_pr_run_rate": match.get("verified_pr_run_rate") if match else None,
                    "nothing_to_ship_rate": match.get("nothing_to_ship_rate") if match else None,
                    "setup_reliability": match.get("setup_reliability") if match else None,
                    "accepted_top": accepted_top,
                    "api_version": api_version,
                    "served_sha": served_sha,
                }
                rows.append(row)
            return rows

        rows_all: list[dict[str, Any]] = []
        ok = 0
        with ThreadPoolExecutor(max_workers=min(8, len(hub_urls))) as pool:
            futures = {pool.submit(fetch_one, u): u for u in hub_urls}
            for fut, hub_url in futures.items():
                try:
                    rows_all.extend(fut.result())
                    ok += 1
                except Exception:
                    host = hub_url.split("//", 1)[-1].split("/", 1)[0]
                    for declared in declared_models:
                        rows_all.append(
                            {
                                "host": host,
                                "model": declared,
                                "status": "unavailable",
                                "rank": None,
                                "score": None,
                                "merged_prs": None,
                                "runs": None,
                                "verified_pr_run_rate": None,
                                "nothing_to_ship_rate": None,
                                "setup_reliability": None,
                                "accepted_top": [],
                                "api_version": None,
                                "served_sha": None,
                            }
                        )
                    continue
        self._eff_rows = rows_all
        self._eff_ok = ok
        self._eff_total = len(hub_urls)
        self._eff_cache_key = cache_key
        backoff = 60 if ok == 0 else 120
        self._eff_next_attempt_at = time.monotonic() + backoff
        if ok != len(hub_urls):
            sys.stderr.write(f"[hive-watch] effective-models fetch: {ok}/{len(hub_urls)} hubs ok\n")
            sys.stderr.flush()
        return rows_all

    def _gh_get_json(self, url: str, timeout: float = 10) -> Any:
        headers = {"Accept": "application/vnd.github+json", "User-Agent": "hive-watch/1.0"}
        if self.config.github_token:
            headers["Authorization"] = f"Bearer {self.config.github_token}"
        with urllib.request.urlopen(urllib.request.Request(url, headers=headers), timeout=timeout) as r:
            return json.load(r)

    def _fetch_gate_status(self, testbed_runs: list[dict[str, Any]]) -> dict[str, str]:
        """Testbed quality-gate commit status per verified testbed PR URL.

        Reads the ``testbed/quality-gate`` status on the PR head (posted by the
        testbed repo's own workflow). Final states are re-checked every 15 min
        (a push re-runs the gate), pending/unknown every 2 min; at most 20
        lookups per collect so a burst never trips GitHub's rate limit.
        """
        now = time.monotonic()
        urls = sorted({str(r.get("pr_url") or "") for r in testbed_runs if str(r.get("pr_verified")).lower() == "true" and r.get("pr_url")})
        budget = 20
        for url in urls:
            state, at = self._gate_cache.get(url, ("", 0.0))
            ttl = 900 if state in ("success", "failure", "error") else 120
            if state and now - at < ttl:
                continue
            if budget <= 0:
                break
            m = re.match(r"https://github\.com/([^/]+/[^/]+)/pull/(\d+)", url)
            if not m:
                self._gate_cache[url] = ("unknown", now)
                continue
            budget -= 1
            try:
                pr = self._gh_get_json(f"https://api.github.com/repos/{m.group(1)}/pulls/{m.group(2)}")
                sha = (pr.get("head") or {}).get("sha")
                st = self._gh_get_json(f"https://api.github.com/repos/{m.group(1)}/commits/{sha}/status") if sha else {}
                found = [x for x in (st.get("statuses") or []) if x.get("context") == TESTBED_GATE_CONTEXT]
                self._gate_cache[url] = ((found[0].get("state") or "unknown") if found else "none", now)
            except Exception:
                if not state:
                    self._gate_cache[url] = ("unknown", now - 60)
        return {u: self._gate_cache[u][0] for u in urls if u in self._gate_cache}

    def _ranking_hosts(self, hub_urls: list[str]) -> list[str]:
        hosts = {u.split("//", 1)[-1].split("/", 1)[0] for u in hub_urls}
        hosts |= {k for k in self._registry_names if "." in k}
        testbed_hosts = {h for h in hosts if h.startswith(("172.", "127.", "localhost", "192.168."))}
        return sorted(hosts - testbed_hosts)

    def _hub_cache_path(self) -> str:
        p = self.config.run_history_path
        return os.path.join(os.path.dirname(p), "hub-last-good.json.gz") if p else ""

    def _load_hub_cache(self) -> dict[str, dict[str, Any]]:
        path = self._hub_cache_path()
        try:
            with gzip.open(path, "rt") as f:
                data = json.load(f)
            return {h: v for h, v in data.items() if isinstance(v, dict) and isinstance(v.get("res"), dict)}
        except Exception:
            return {}

    def _save_hub_cache(self) -> None:
        path = self._hub_cache_path()
        if not path:
            return
        try:
            tmp = path + ".tmp"
            with gzip.open(tmp, "wt") as f:
                json.dump(self._hub_last_good, f, separators=(",", ":"))
            os.replace(tmp, path)
        except Exception:
            pass

    def _refresh_model_ranking(
        self, hosts: list[str], combo_aliases: list[str], input_share: float | None,
        own_usage: dict[str, tuple[float, int]] | None = None,
        own_usage_effort: dict[str, tuple[float, int]] | None = None,
    ) -> None:
        def get(host: str, extra: str = "") -> Any:
            req = urllib.request.Request(
                f"https://{host}/api/contribute/effective-models?window=all{extra}",
                headers={"User-Agent": "hive-watch/1.0", "Accept": "application/json"},
            )
            try:
                with urllib.request.urlopen(req, timeout=self.config.model_ranking_timeout) as r:
                    return json.load(r)
            except Exception as exc:
                return exc

        def get_runs(host: str) -> Any:
            req = urllib.request.Request(
                f"https://{host}/api/contribute/runs?days=365&limit=500",
                headers={"User-Agent": "hive-watch/1.0", "Accept": "application/json"},
            )
            try:
                with urllib.request.urlopen(req, timeout=self.config.model_ranking_timeout) as r:
                    return json.load(r).get("runs") or []
            except Exception:
                return None

        def fetch(host: str) -> tuple[str, Any, Any]:
            res = get(host)
            if isinstance(res, dict):
                runs = get_runs(host)
                if runs is not None:
                    self._run_history.update(host, runs)
            # Effort split: one row per model x effort x run configuration.
            split = get(host, "&group_by=model_effort_config") if isinstance(res, dict) else None
            if isinstance(split, dict) and split.get("group_by") != "model_effort_config":
                split = None  # older hub ignored the parameter
            return host, res, split

        started = dt.datetime.now(dt.timezone.utc)
        payloads: dict[str, dict[str, Any]] = {}
        effort_payloads: dict[str, dict[str, Any]] = {}
        hubs: list[dict[str, Any]] = []
        with ThreadPoolExecutor(max_workers=8) as pool:
            for host, res, split in pool.map(fetch, hosts):
                ok = isinstance(res, dict)
                stale_at, error = None, None
                cached = self._hub_last_good.get(host)
                if ok:
                    self._hub_last_good[host] = {"res": res, "split": split if isinstance(split, dict) else None,
                                                 "at": started.isoformat().replace("+00:00", "Z")}
                elif cached and _age_hours(cached.get("at")) <= HUB_CACHE_MAX_HOURS:
                    error = type(res).__name__
                    res, split, stale_at, ok = cached["res"], cached.get("split"), cached.get("at"), True
                if ok:
                    payloads[host] = res
                if isinstance(split, dict):
                    effort_payloads[host] = split
                rows = mrank.hub_model_rows(res) if ok else []
                hubs.append({
                    "host": host,
                    "name": self._registry_names.get(host) or host,
                    "ok": ok,
                    "error": (error if stale_at else None) if ok else type(res).__name__,
                    "stale": bool(stale_at),
                    "data_as_of": stale_at,
                    "models": len(rows),
                    "runs": int(sum(float(r.get("runs") or 0) for r in rows)),
                    "window": res.get("window") if ok else None,
                    "runs_since": ((res.get("coverage") or {}).get("runs_since")) if ok else None,
                    "effort_split": isinstance(split, dict),
                })
        # Hourly: free routes get retired without notice (muse-ember-1.1:free on
        # 2026-12-16), and a day-old list keeps showing a paid model as free-only.
        if time.monotonic() - self._prices_at > 3600 or not self._prices:
            try:
                with urllib.request.urlopen(
                    urllib.request.Request(self.config.price_list_url, headers={"User-Agent": "hive-watch/1.0"}),
                    timeout=20,
                ) as r:
                    self._prices = mrank.build_price_index(json.load(r).get("data") or [])
                    self._prices_at = time.monotonic()
            except Exception:
                pass
        rollup = mrank.rank_models(
            mrank.aggregate(payloads), self._prices, input_share=input_share, combo_aliases=combo_aliases,
            own_usage=own_usage,
        )
        fallback: dict[str, tuple[int, int]] = {}
        for m in rollup:  # key on the effort-free base too (gemini-4-neon-medium -> gemini-4-neon)
            for k in {m["model"], mrank.split_effort(m["model"])[0]}:
                a, b = fallback.get(k, (0, 0))
                fallback[k] = (a + m["merged_prs"], b + m["closed_unmerged"])
        # The ranking unit is model + effort. A hub that did not answer the
        # split still counts, with its rows as "effort not reported".
        combined_src = {h: effort_payloads.get(h) or p for h, p in payloads.items()}
        combined_agg = mrank.aggregate(combined_src, by_effort=True)
        models = mrank.rank_models(
            combined_agg, self._prices, input_share=input_share,
            combo_aliases=combo_aliases, own_usage=own_usage_effort, merge_fallback=fallback,
        )
        # Per-repo split from the accumulated hub run history.
        filter_hosts = sorted(payloads)
        self._run_history.prune()
        try:
            self._run_history.save()
        except Exception:
            pass
        by_key, repo_summary = rhist.repo_counts(self._run_history.rows(), rhist.alias_map(combined_agg), filter_hosts)
        speed = repo_summary.get("speed") or {}
        contrib = repo_summary.get("contributors") or {}
        for m in models:
            k = m.get("key") or m["model"]
            m["repo_counts"] = sorted(by_key.get(k, []), key=lambda x: -x[2])
            m["speed"] = speed.get(k)
            # Effort labels can differ between the hub split and the run feed: fall back to the model.
            c = contrib.get(k) or contrib.get(f"{m['model']}@*") or {}
            c_scope = "combination" if contrib.get(k) else ("model" if c else None)
            # A maintainer's bar for a new model: 50 runs (ideally one user's) before calling it.
            m["evaluation"] = {
                "target_runs": mrank.MIN_RUNS, "runs": int(m.get("runs") or 0),
                "status": "known" if (m.get("runs") or 0) >= mrank.MIN_RUNS else "evaluating",
                "contributors": c.get("contributors"), "top_contributor_runs": c.get("top_contributor_runs"),
                "history_runs": c.get("history_runs"), "contributors_scope": c_scope,
                "runs_without_user": c.get("runs_without_user"),
            }
        mrank.speed_frontier(models)
        self._save_hub_cache()
        bench_summary = None
        if self.config.benchmarks_url:
            try:
                with urllib.request.urlopen(
                    urllib.request.Request(self.config.benchmarks_url, headers={"User-Agent": "hive-watch/1.0", "Accept": "application/json"}),
                    timeout=self.config.model_ranking_timeout,
                ) as r:
                    bench_summary = bench.summarize(json.load(r))
                bench_summary["ok"] = True
            except Exception as exc:
                bench_summary = {"ok": False, "error": type(exc).__name__}
            bench_summary["url"] = self.config.benchmarks_url
            bench_summary["method"] = bench.METHOD
        authored = bench.by_join_key(bench_summary)
        for m in models + rollup:
            b = authored.get(bench.join_key(m["model"]))
            m["benchmark"] = None if b is None else {
                k: b[k] for k in ("key", "records", "merged", "merge_rate", "ci_green_first_try", "revert_rate_14d",
                                  "cost_per_merged_usd", "cost_sufficient", "cost_coverage", "median_hours_to_merge", "hives")
            }
        ranking = {
            "generated_at": started.isoformat().replace("+00:00", "Z"),
            "method": {**mrank.METHOD, "input_share": input_share or mrank.DEFAULT_INPUT_SHARE,
                       "input_share_source": "measured from our hub runs" if input_share else "default",
                       "price_list": self.config.price_list_url, "prices_known": len(self._prices)},
            "hubs_ok": sum(1 for h in hubs if h["ok"] and not h.get("stale")),
            "hubs_stale": sum(1 for h in hubs if h.get("stale")),
            "hubs_total": len(hubs),
            "hubs": hubs,
            "windows": ["all"],
            "unit": "model+effort",
            "models": models[: self.config.model_ranking_max_rows * 2],
            "effort_hubs": len(effort_payloads),
            # Per-model rows are only the merge-rate fallback: keep them slim.
            "model_rollup": [
                {k: m.get(k) for k in ("model", "runs", "merged_prs", "closed_unmerged", "merge_rate", "merge_ci95",
                                       "success_rate", "ci95", "rank", "confidence")}
                for m in rollup[: self.config.model_ranking_max_rows]
            ],
            "benchmarks": bench_summary,
            "filters": {
                "hubs": [{"host": h, "name": self._registry_names.get(h) or h} for h in filter_hosts],
                "repos": repo_summary["repos"][:300],
                "repo_runs": repo_summary["runs"],
                "repo_since": repo_summary["since"],
                "history_runs": len(self._run_history),
                "history_persisted": bool(self.config.run_history_path),
            },
        }
        with self._lock:
            self._ranking = ranking

    def _model_ranking(self, hub_urls: list[str], hub_runs: list[dict[str, Any]]) -> dict[str, Any] | None:
        """Cross-hub model ranking, refreshed in a background thread (15 min)."""
        if not self.config.model_ranking_enabled:
            return None
        now = time.monotonic()
        busy = self._ranking_thread is not None and self._ranking_thread.is_alive()
        if not busy and now >= self._ranking_next_at:
            self._ranking_next_at = now + self.config.model_ranking_interval
            hosts = self._ranking_hosts(hub_urls)
            share = mrank.measured_input_share(hub_runs)
            aliases = [self.config.ninerouter_combo] if self.config.ninerouter_combo else []
            self._ranking_thread = threading.Thread(
                target=self._refresh_model_ranking, args=(hosts, aliases, share, mrank.own_usage_by_model(hub_runs),
                      mrank.own_usage_by_model(hub_runs, by_effort=True)),
                name="model-ranking", daemon=True
            )
            self._ranking_thread.start()
        with self._lock:
            return self._ranking

    def _fetch_hub_policies(self, hub_urls: list[str]) -> dict[str, Any]:
        """Fetch each hub's contributor admission policy (allowed models et al.).

        GET /api/contribute/fleet carries ``policy.allow_models`` +
        ``reject_unknown_models`` + ``min_reasoning_effort``. Hubs without
        the endpoint or field (older versions) map to None = policy
        unknown; eligibility stays unknown there, never assumed blocked.
        Throttled like effective-models (2 min).
        """
        if not hub_urls:
            return {}
        cache_key = tuple(hub_urls)
        if self._pol_by_host is not None and self._pol_next_attempt_at > time.monotonic():
            if getattr(self, "_pol_cache_key", None) == cache_key:
                return self._pol_by_host

        def fetch_one(url: str):
            host_ = url.split("//", 1)[-1].split("/", 1)[0]
            req = urllib.request.Request(
                url.rstrip("/") + "/api/contribute/fleet",
                headers={"User-Agent": "hive-watch/1.0", "Accept": "application/json"},
            )
            with urllib.request.urlopen(req, timeout=10) as resp:
                payload = json.load(resp)
            return host_, _hub_policy_from_fleet(payload)

        by_host: dict[str, Any] = {}
        ok = 0
        with ThreadPoolExecutor(max_workers=min(8, len(hub_urls))) as pool:
            futures = {pool.submit(fetch_one, u): u for u in hub_urls}
            for fut, hub_url in futures.items():
                host_ = hub_url.split("//", 1)[-1].split("/", 1)[0]
                try:
                    h2, pol = fut.result()
                    by_host[h2] = pol
                    ok += 1
                except Exception:
                    by_host[host_] = None
        self._pol_by_host = by_host
        self._pol_ok = ok
        self._pol_total = len(hub_urls)
        self._pol_cache_key = cache_key
        self._pol_next_attempt_at = time.monotonic() + (60 if ok == 0 else 120)
        return by_host

    def refresh_now(self, force_prs: bool = False) -> dict[str, Any]:
        t0 = time.monotonic()
        docker_items = self._discover_docker_relays()

        with ThreadPoolExecutor(max_workers=self.config.max_workers) as pool:
            fut_reg = pool.submit(self._fetch_registry)
            fut_9r = pool.submit(self._collect_9router)
            fut_prs = pool.submit(self._fetch_prs, force_prs)
            fut_relays = [pool.submit(self._probe_docker_relay, item) for item in docker_items]

            raw_relays = [f.result() for f in fut_relays]
            registry_names = fut_reg.result()
            ninerouter = fut_9r.result()
            prs, prs_error = fut_prs.result()

        relays = [normalize_relay(r) for r in raw_relays]
        for r in relays:
            started_raw = str(r.get("started_at") or "")
            started = parse_iso_utc(started_raw) if started_raw else None
            if started is not None and self._relay_starts.get(str(r.get("name"))) != started_raw:
                self._relay_starts[str(r.get("name"))] = started_raw
                self._roll_windows.append(roll_window_for(started))
        _cutoff = dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=8)
        self._roll_windows = [w for w in self._roll_windows if w[1] >= _cutoff][-500:]
        hub_urls = sorted(
            {
                hub_api_base(str(s.get("hive") or ""))
                for r in relays
                for s in (r.get("subscriptions") or [])
                if s.get("hive")
            }
        )
        hub_runs = self._fetch_hub_runs(hub_urls)
        declared_models = sorted(
            {
                *(str(r.get("model") or "") for r in relays if r.get("model") and not str(r.get("model")).startswith("rotation (")),
                *(m for r in relays for m in (r.get("model_rotation") or [])),
            }
        )
        eff_rows = self._fetch_effective_models(hub_urls, declared_models)
        policies_by_host = self._fetch_hub_policies(hub_urls)
        hives = aggregate_hives(relays, registry_names, policies_by_host=policies_by_host)
        with self._lock:
            previous_hives = (self._snapshot or {}).get("hives")
        hives = _apply_last_known_hive_stats(hives, previous_hives)
        unhealthy_hosts = [str(h.get("host") or "") for h in hives if not h.get("healthy")]
        relay_names = [str(r.get("session") or "") for r in raw_relays if r.get("session")]
        revoked_hubs, hub_auth_checked = self._check_hub_auth(relay_names, unhealthy_hosts)
        for row in revoked_hubs:
            self._hub_auth_known[row["host"]] = {
                "host": row["host"],
                "name": registry_names.get(row["host"]) or row["host"],
                "samples": row["samples"],
            }
        _subscribed_hosts = {u.split("//", 1)[-1].split("/", 1)[0] for u in hub_urls}
        _plan_for_auth = load_hub_plan(self.config.hub_plan_path) if self.config.hub_plan_path else None
        hub_auth = {
            "checked": hub_auth_checked,
            "revoked": [
                {
                    "host": row["host"],
                    "name": registry_names.get(row["host"]) or row["host"],
                    "evidence": "invalid_registration_token",
                    "samples": row["samples"],
                }
                for row in revoked_hubs
            ],
            "omitted": (
                [{"host": x["host"], "name": x["name"], "reason": x["reason"]} for x in excluded_hub_rows(_plan_for_auth, relays, registry_names)]
                if _plan_for_auth
                else omitted_revoked_hosts(self._hub_auth_known, _subscribed_hosts)
            ),  # the sync script's durable plan wins; the in-memory set is the fallback only
        }

        usage_rows = ninerouter.pop("_usage_rows", [])
        key_to_relay = ninerouter.pop("_key_to_relay", {})
        usage_index = build_usage_index(usage_rows, key_to_relay)

        sessions_by_relay = {raw.get("session"): raw.get("sessions") or [] for raw in raw_relays}

        # Attribute upstream model(s) to each active working relay
        active_model_counts: Counter[str] = Counter()
        for r in relays:
            if r["state"] == "working" and r.get("task"):
                attr = attribute_task_models(
                    usage_rows,
                    key_to_relay,
                    r["name"],
                    r["task"].get("started_at"),
                    None,
                    fallback_model=r.get("model") or "",
                    index=usage_index,
                    resolved_model=str(r["task"].get("resolved_model") or ""),
                )
                r["task"]["primary_model"] = attr["primary_model"]
                r["task"]["models"] = _slim_models(attr["models"])
                r["task"]["model_attribution"] = attr["attribution"]
                r["task"]["model_scope"] = attr.get("call_scope", "")
                r["task"]["llm_calls"] = attr["llm_calls"]
                r["task"]["subagents"] = subagents_for_window(
                    sessions_by_relay.get(r["name"]),
                    r["task"].get("started_at"),
                    None,
                )
                if attr["primary_model"] and attr["attribution"] in ("exact", "resolved"):
                    active_model_counts[attr["primary_model"]] += 1

        for r in relays:
            r["hubs_blocked"] = [
                host
                for host, pol in policies_by_host.items()
                if _relay_eligible_for_policy(r, pol) is False
            ]
        # Strip verbose per-relay subscriptions from response payload to keep JSON compact
        relay_summaries = [{k: v for k, v in r.items() if k != "subscriptions"} for r in relays]
        counts = Counter(r["state"] for r in relay_summaries)
        total_subagents = sum(r["subagents"] for r in relay_summaries)

        # Aggregate recent tasks + resolve upstream model(s) per task
        events_by_task: dict[str, list[str]] = {}
        for raw in raw_relays:
            for ev in raw.get("events") or []:
                ev_name = str(ev.get("event") or "")
                if not ev_name:
                    continue
                tid = str(ev.get("task_id") or "")
                if tid:
                    events_by_task.setdefault(tid, []).append(ev_name)
                gen_key = f"{ev.get('task_gen')}:{ev.get('repo')}:{ev.get('number')}"
                events_by_task.setdefault(gen_key, []).append(ev_name)

        runs: list[dict[str, Any]] = []
        concurrency_intervals: list[tuple[dt.datetime, dt.datetime, str]] = []
        model_task_ok: Counter[str] = Counter()
        model_task_fail: Counter[str] = Counter()
        for raw in raw_relays:
            for d in raw.get("activity") or []:
                ended_dt = parse_iso_utc(d.get("ended_at"))
                started_dt = parse_iso_utc(d.get("started_at"))
                duration_sec = (
                    max(0, int((ended_dt - started_dt).total_seconds()))
                    if ended_dt and started_dt
                    else None
                )
                repo = d.get("repo") or ""
                num = d.get("number")
                outcome = str(d.get("outcome") or "")
                attr = attribute_task_models(
                    usage_rows,
                    key_to_relay,
                    raw["session"],
                    d.get("started_at"),
                    d.get("ended_at"),
                    fallback_model=str(d.get("model") or ""),
                    index=usage_index,
                    resolved_model=str(d.get("resolved_model") or ""),
                )
                pm = attr["primary_model"]
                # Window attribution is shared-pool traffic, not this task's:
                # only exact (per-relay key) and resolved (hub-reported) counts
                # tally per-model task stats.
                if pm and attr["attribution"] in ("exact", "resolved"):
                    if outcome == "success":
                        model_task_ok[pm] += 1
                    elif outcome == "failure":
                        model_task_fail[pm] += 1
                hub_raw = str(d.get("hub") or "")
                hub_host = hub_raw.split("//", 1)[-1].split("/", 1)[0] if hub_raw else ""
                if started_dt and ended_dt:
                    concurrency_intervals.append(
                        (started_dt, ended_dt, registry_names.get(hub_host) or hub_host)
                    )
                runs.append(
                    {
                        "relay": raw["session"],
                        "outcome": outcome,
                        "kind": str(d.get("kind") or "issue"),
                        "hub": registry_names.get(hub_host) or hub_host,
                        "repo": repo,
                        "number": num,
                        "ref": f"{repo}#{num}" if repo and num else repo,
                        "url": f"https://github.com/{repo}/issues/{num}" if repo and num else None,
                        "ended_at": d.get("ended_at"),
                        "duration_sec": duration_sec,
                        "_task_id": str(d.get("task_id") or ""),
                        "_gen_key": f"{d.get('task_gen')}:{repo}:{num}",
                        "_started_dt": started_dt,
                        "primary_model": pm,
                        "models": _slim_models(attr["models"]),
                        "model_attribution": attr["attribution"],
                        "model_scope": attr.get("call_scope", ""),
                        "llm_calls": attr["llm_calls"],
                        "subagents": subagents_for_window(
                            raw.get("sessions") or [],
                            d.get("started_at"),
                            d.get("ended_at"),
                        ),
                        "_sort": ended_dt or dt.datetime.min.replace(tzinfo=dt.timezone.utc),
                    }
                )
        runs.sort(key=lambda r: r["_sort"], reverse=True)
        for r in runs:
            r.pop("_sort", None)

        # Attribute upstream model(s) to each PR and tally per-model PR stats
        model_prs_total: Counter[str] = Counter()
        enriched_prs: list[dict[str, Any]] = []
        for pr in prs:
            pr_copy = dict(pr)
            pr_attr = attribute_pr_models(pr_copy, runs, usage_rows, key_to_relay, index=usage_index)
            pr_copy["primary_model"] = pr_attr["primary_model"]
            pr_copy["models"] = _slim_models(pr_attr["models"])
            pr_copy["model_attribution"] = pr_attr["attribution"]
            pr_copy["model_scope"] = pr_attr.get("call_scope", "")
            if pr_attr["relay"]:
                pr_copy["relay"] = pr_attr["relay"]
            if pr_attr["primary_model"] and pr_attr["attribution"] in ("exact", "resolved"):
                model_prs_total[pr_attr["primary_model"]] += 1
            enriched_prs.append(pr_copy)
        prs = enriched_prs

        # Enrich 9Router model telemetry rows with task outcomes, PR counts & active relay counts
        for mrow in (ninerouter.get("telemetry") or {}).get("models") or []:
            mid = mrow["id"]
            t_ok = model_task_ok.get(mid, 0)
            t_fail = model_task_fail.get(mid, 0)
            t_tot = t_ok + t_fail
            mrow["tasks_ok"] = t_ok
            mrow["tasks_fail"] = t_fail
            mrow["task_rate"] = round((t_ok / t_tot) * 100, 1) if t_tot else None
            mrow["prs_total"] = model_prs_total.get(mid, 0)
            mrow["active_relays"] = active_model_counts.get(mid, 0)

        # Attach GitHub artifact status (PR open/draft/merged/closed, comment, etc.) to each task
        for r in runs:
            r.update(resolve_task_github_status(r, prs))

        quality_local: list[dict[str, Any]] = []
        for r in runs:
            tid = str(r.pop("_task_id", "") or "")
            gen_key = str(r.pop("_gen_key", "") or "")
            quality_local.append(
                {
                    "task_id": tid,
                    "relay": r.get("relay"),
                    "outcome": r.get("outcome"),
                    "kind": r.get("kind"),
                    "repo": r.get("repo"),
                    "number": r.get("number"),
                    "started_at": r.pop("_started_dt", None),
                    "ended_at": parse_iso_utc(r.get("ended_at")),
                    "duration_sec": r.get("duration_sec"),
                    "matched_pr": bool(r.get("pr_ref"))
                    or r.get("gh_status") in ("pr_open", "pr_draft", "pr_merged", "pr_closed"),
                    "events": events_by_task.get(tid) or events_by_task.get(gen_key) or [],
                }
            )

        all_recent_tasks = runs[:500]
        work_done = compute_work_done(runs, prs, ninerouter.get("llm_windows"))

        now_dt = dt.datetime.now(dt.timezone.utc)
        for r in relays:
            task = r.get("task") or {}
            running_started = parse_iso_utc(task.get("started_at"))
            if r.get("state") != "working" or not running_started:
                continue
            hub_label = ""
            working_subs = [
                s
                for s in (r.get("subscriptions") or [])
                if str(s.get("queue_state") or "") == "working"
            ]
            if len(working_subs) == 1:
                sub_host = str(working_subs[0].get("hive") or "").split("//", 1)[-1].split("/", 1)[0]
                hub_label = registry_names.get(sub_host) or sub_host
            if hub_label and r.get("task"):
                r["task"]["hub"] = hub_label
            concurrency_intervals.append((running_started, now_dt, hub_label))
        concurrency = compute_concurrency(
            concurrency_intervals,
            now=now_dt,
            relays_total=len(relay_summaries),
            working=counts.get("working", 0),
            waiting=counts.get("waiting", 0),
            idle=counts.get("idle", 0),
            error=counts.get("error", 0),
        )

        comment_events = [
            {
                "repo": c.get("repo"),
                "number": c.get("number"),
                "created_at": parse_iso_utc(c.get("created_at")),
            }
            for c in (self._gh_comments or [])
        ]
        quality = compute_quality(
            quality_local,
            hub_runs,
            comment_events,
            now=now_dt,
            registry_names=registry_names,
            hubs_ok=self._hub_runs_ok,
            hubs_total=self._hub_runs_total,
            intervals=concurrency_intervals,
        )

        prod_hub_runs, testbed_hub_runs = split_testbed_runs(hub_runs, self.config.testbed_repos)
        pr_kpi = compute_pr_kpi(
            prod_hub_runs, self._roll_windows, now=now_dt, registry_names=registry_names, capped_since=self._hub_runs_capped
        )
        testbed = {
            "repos": list(self.config.testbed_repos),
            "kpi": compute_pr_kpi(
                testbed_hub_runs, self._roll_windows, now=now_dt, registry_names=registry_names,
                gate_status=self._fetch_gate_status(testbed_hub_runs),
            ),
            "gate_context": TESTBED_GATE_CONTEXT,
            "offline": load_bench_summary(self.config.bench_summary_path) if self.config.bench_summary_path else None,
        }

        pin_status = compute_pin_status(relays)

        def _floor_row(row: dict[str, Any]) -> dict[str, Any]:
            host = str(row.get("host") or "")
            pol = policies_by_host.get(host)
            pin = pin_status.get((host, str(row.get("model") or "")))
            return {
                **row,
                "pin_state": pin["state"] if pin else None,
                "pin_pinned": pin["pinned"] if pin else 0,
                "pin_active": pin["active"] if pin else [],
                "pin_disabled": pin["disabled"] if pin else [],
                "pin_connected": pin["connected"] if pin else 0,
                "pin_reason": ((hub_plan or {}).get("excluded") or {}).get(host) if pin and pin["state"] == "disabled" else None,
                "hub_excluded_reason": ((hub_plan or {}).get("excluded") or {}).get(host),
                "name": registry_names.get(host) or host,
                "allow_models": list(pol.get("allow_models") or []) if pol else [],
                "reject_unknown_models": bool(pol and pol.get("reject_unknown_models")),
                "policy_strict": _policy_strict(pol),
                "policy_available": pol is not None,
                "min_reasoning_effort": pol.get("min_reasoning_effort") if pol else None,
                "eligible": _model_allowed_by_policy(str(row.get("model") or ""), pol),
            }

        hub_plan = load_hub_plan(self.config.hub_plan_path) if self.config.hub_plan_path else None
        model_floor = {
            "excluded_hubs": excluded_hub_rows(hub_plan, relays, registry_names),
            "plan_generated_at": (hub_plan or {}).get("generated_at"),
            "models": declared_models,
            "hubs_ok": self._eff_ok,
            "hubs_total": self._eff_total,
            "hubs": [_floor_row(row) for row in eff_rows],
        }

        snapshot = {
            "title": self.config.dashboard_title,
            "generated_at": now_dt.isoformat().replace("+00:00", "Z"),
            "collect_ms": round((time.monotonic() - t0) * 1000),
            "poll_interval_seconds": self.config.poll_interval_seconds,
            "summary": {
                "relays_total": len(relay_summaries),
                "working": counts.get("working", 0),
                "waiting": counts.get("waiting", 0),
                "idle": counts.get("idle", 0),
                "error": counts.get("error", 0),
                "subagents": total_subagents,
                "hives_total": len(hives),
                "hives_healthy": sum(1 for h in hives if h["healthy"]),
                "prs_open": sum(1 for p in prs if p["state"] == "open"),
                "prs_total": len(prs),
            },
            "sources": {
                "docker_relays": "ok" if docker_items else "unavailable",
                "hive_registry": "ok" if registry_names else "unavailable",
                "github_prs": "error" if prs_error else ("ok" if self.config.github_author else "skipped"),
                "ninerouter_db": "ok" if ninerouter.get("llm_windows") else "unavailable",
                "ninerouter_gateway": "ok" if ninerouter.get("healthy") else "down",
                "hub_runs": (
                    "skipped"
                    if not (self.config.hive_username or self.config.github_author) or not hub_urls
                    else "ok"
                    if self._hub_runs_total and self._hub_runs_ok == self._hub_runs_total
                    else "partial"
                    if self._hub_runs_ok
                    else "unavailable"
                ),
                "effective_models": (
                    "skipped"
                    if not hub_urls or not declared_models
                    else "ok"
                    if self._eff_total and self._eff_ok == self._eff_total
                    else "partial"
                    if self._eff_ok
                    else "unavailable"
                ),
                "hub_policies": (
                    "skipped"
                    if not hub_urls
                    else "ok"
                    if self._pol_total and self._pol_ok == self._pol_total
                    else "partial"
                    if self._pol_ok
                    else "unavailable"
                ),
                "hub_auth": "degraded" if hub_auth["revoked"] else "ok" if hub_auth_checked else "unknown",
            },
            "work_done": work_done,
            "concurrency": concurrency,
            "quality": quality,
            "model_floor": model_floor,
            "pr_kpi": pr_kpi,
            "testbed": testbed,
            "model_ranking": self._model_ranking(hub_urls, hub_runs),
            "autoscale": load_autoscale_state(self.config.autoscale_state_path) if self.config.autoscale_state_path else None,
            "hub_auth": hub_auth,
            "ninerouter": ninerouter,
            "relays": relay_summaries,
            "hives": hives,
            "tasks": {
                "all": all_recent_tasks,
                "total_count": len(runs),
            },
            "github_comments": self._gh_comments,
            "prs": {
                "items": prs,
                "error": prs_error,
                "author": self.config.github_author,
            },
        }
        with self._lock:
            self._snapshot = snapshot
            self._last_refresh = time.monotonic()
        if self.config.push_url:
            self._push_snapshot(snapshot)
        return snapshot

    def _push_snapshot(self, snapshot: dict[str, Any]) -> None:
        """Push sanitized snapshot outbound to a Cloudflare Worker ingest endpoint."""
        try:
            body = json.dumps(snapshot, separators=(",", ":")).encode("utf-8")
            headers = {
                "Content-Type": "application/json",
                "User-Agent": "hive-watch-pusher/1.0",
            }
            if self.config.push_token:
                headers["Authorization"] = f"Bearer {self.config.push_token}"
            req = urllib.request.Request(self.config.push_url, data=body, headers=headers, method="POST")
            with urllib.request.urlopen(req, timeout=8) as r:
                r.read()
        except Exception as exc:
            import sys
            sys.stdout.write(f"[hive-watch] push to {self.config.push_url} failed: {exc}\n")
            sys.stdout.flush()
