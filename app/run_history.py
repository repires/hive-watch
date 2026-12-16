"""Hub run history for the per-repo ranking filter.

Hubs' effective-models view has no repo filter, so the per-repo split comes
from each hub's public ``/api/contribute/runs`` (every contributor, newest
500 runs, no merge outcome). That window is only days on a busy hub, so the
collector keeps every run it has seen (deduplicated by hub + task + time) in
a small JSON file and the history grows past the feed's window. Repos are
plain strings from the hub, so nothing here assumes a forge.
"""

from __future__ import annotations

import datetime as dt
import hashlib
import json
import os
import threading
from typing import Any, Iterable

from .model_ranking import canonical_model, split_effort

MAX_AGE_DAYS = 365
MAX_ENTRIES = 250_000


def _verified(v: Any) -> bool:
    return str(v).lower() == "true"


class RunHistory:
    def __init__(self, path: str = "") -> None:
        self.path = path
        self._lock = threading.Lock()
        self._rows: dict[str, list[Any]] = {}
        self._dirty = False
        if path and os.path.exists(path):
            try:
                with open(path) as f:
                    data = json.load(f)
                # v1 rows had no duration (6 fields), v2 no contributor (7); pad with unknown.
                self._rows = {k: (v + [None] * (8 - len(v))) for k, v in (data.get("rows") or {}).items()
                              if isinstance(v, list) and len(v) in (6, 7, 8)}
            except Exception:
                self._rows = {}

    def update(self, host: str, runs: Iterable[dict[str, Any]]) -> int:
        """Merge a hub's runs; returns how many were new."""
        new = 0
        with self._lock:
            for r in runs or []:
                ts, repo = str(r.get("ts") or ""), str(r.get("repo") or "")
                if not ts or not repo:
                    continue
                key = f"{host}|{r.get('task_id') or ''}|{r.get('number') or ''}|{ts}"
                dur = r.get("duration_s")
                try:
                    dur = round(float(dur), 1) if dur is not None and float(dur) > 0 else None
                except (TypeError, ValueError):
                    dur = None
                row = [host, repo, str(r.get("model") or ""), str(r.get("effort") or ""), _verified(r.get("pr_verified")), ts, dur,
                       user_hash(r.get("username"))]
                if key not in self._rows:
                    new += 1
                if self._rows.get(key) != row:
                    self._rows[key] = row
                    self._dirty = True
        return new

    def prune(self, now: dt.datetime | None = None) -> None:
        now = now or dt.datetime.now(dt.timezone.utc)
        cutoff = (now - dt.timedelta(days=MAX_AGE_DAYS)).isoformat().replace("+00:00", "Z")
        with self._lock:
            keep = {k: v for k, v in self._rows.items() if v[5] >= cutoff}
            if len(keep) > MAX_ENTRIES:
                keep = dict(sorted(keep.items(), key=lambda kv: kv[1][5])[-MAX_ENTRIES:])
            if len(keep) != len(self._rows):
                self._dirty = True
            self._rows = keep

    def save(self) -> None:
        if not self.path or not self._dirty:
            return
        with self._lock:
            payload = {"version": 3, "rows": self._rows}
            self._dirty = False
        tmp = self.path + ".tmp"
        with open(tmp, "w") as f:
            json.dump(payload, f, separators=(",", ":"))
        os.replace(tmp, self.path)

    def rows(self) -> list[list[Any]]:
        with self._lock:
            return list(self._rows.values())

    def __len__(self) -> int:
        return len(self._rows)


def alias_map(agg: dict[str, dict[str, Any]]) -> dict[str, str]:
    """canonical raw spelling -> the hub row's base model (claude-opus-5-5 -> claude-opus-5.5)."""
    out: dict[str, str] = {}
    for g in agg.values():
        base = g.get("model") or ""
        for n in g.get("names") or ():
            for k in {canonical_model(n), split_effort(n)[0]}:
                if k:
                    out.setdefault(k, base)
        if base:
            out.setdefault(base, base)
    return out


def user_hash(name: Any) -> str | None:
    """Short one-way hash of a hub username: counts distinct contributors without storing names."""
    n = str(name or "").strip().lower()
    return hashlib.sha256(n.encode()).hexdigest()[:12] if n else None


def _median(xs: list[float]) -> float | None:
    if not xs:
        return None
    xs = sorted(xs)
    n = len(xs)
    return xs[n // 2] if n % 2 else (xs[n // 2 - 1] + xs[n // 2]) / 2


def repo_counts(rows: Iterable[list[Any]], aliases: dict[str, str], hosts: list[str]) -> tuple[dict[str, list[list[Any]]], dict[str, Any]]:
    """Per combination key: [[repo, host_index, runs, verified_runs, timed_runs, hours, verified_timed], ...]
    plus repo totals and per-key speed (``summary["speed"]``)."""
    host_ix = {h: i for i, h in enumerate(hosts)}
    acc: dict[tuple[str, str, int], list[float]] = {}
    repos: dict[str, dict[str, Any]] = {}
    durs: dict[str, list[float]] = {}
    durs_ver: dict[str, list[float]] = {}
    users: dict[str, dict[str, int]] = {}
    unknown_user: dict[str, int] = {}
    oldest = None
    for row in rows:
        host, repo, model, effort, verified, ts = row[:6]
        dur = row[6] if len(row) > 6 else None
        user = row[7] if len(row) > 7 else None
        if host not in host_ix:
            continue
        b, e = split_effort(model, effort)
        base = aliases.get(b) or aliases.get(canonical_model(model)) or b
        if not base:
            continue
        key = f"{base}@{e}"
        a = acc.setdefault((key, repo, host_ix[host]), [0, 0, 0, 0.0, 0])
        if user:
            for k in (key, f"{base}@*"):  # per combination, and per model over all efforts
                u = users.setdefault(k, {})
                u[user] = u.get(user, 0) + 1
        else:
            unknown_user[key] = unknown_user.get(key, 0) + 1
        a[0] += 1
        a[1] += 1 if verified else 0
        if dur:
            a[2] += 1
            a[3] += dur / 3600
            a[4] += 1 if verified else 0
            durs.setdefault(key, []).append(dur / 60)
            if verified:
                durs_ver.setdefault(key, []).append(dur / 60)
        t = repos.setdefault(repo, {"repo": repo, "runs": 0, "verified": 0, "hubs": set()})
        t["runs"] += 1
        t["verified"] += 1 if verified else 0
        t["hubs"].add(host_ix[host])
        oldest = ts if oldest is None or ts < oldest else oldest
    by_key: dict[str, list[list[Any]]] = {}
    for (key, repo, hi), (n, v, tn, hrs, vt) in acc.items():
        # [repo, hub index, runs, verified, timed runs, agent hours, verified among timed]
        by_key.setdefault(key, []).append([repo, hi, int(n), int(v), int(tn), round(hrs, 3), int(vt)])
    speed = {}
    for key, ds in durs.items():
        timed = [x for x in by_key.get(key, []) if x[4]]
        hours = sum(x[5] for x in timed)
        ver_timed = sum(x[6] for x in timed)
        speed[key] = {
            "timed_runs": len(ds),
            "median_minutes_per_run": round(_median(ds), 1),
            "median_minutes_to_verified_pr": round(_median(durs_ver[key]), 1) if durs_ver.get(key) else None,
            "agent_hours": round(hours, 2),
            "verified_prs_per_agent_hour": round(ver_timed / hours, 3) if hours > 0 else None,
            # Speed knob: every timed agent-minute (failed runs included) per verified PR.
            "minutes_per_verified_pr": round(60 * hours / ver_timed, 1) if ver_timed else None,
        }
    summary = {
        "repos": sorted(({"repo": r["repo"], "runs": r["runs"], "verified": r["verified"], "hubs": sorted(r["hubs"])} for r in repos.values()),
                        key=lambda r: -r["runs"]),
        "since": oldest,
        "speed": speed,
        # Per key: distinct contributors and the most runs any one contributor made
        # (a maintainer's bar for a new model: one user, 50 runs).
        "contributors": {k: {"contributors": len(u), "top_contributor_runs": max(u.values()), "history_runs": sum(u.values()),
                             "runs_without_user": unknown_user.get(k, 0)} for k, u in users.items()},
        "runs": sum(r["runs"] for r in repos.values()),
    }
    return by_key, summary
