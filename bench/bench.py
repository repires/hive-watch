#!/usr/bin/env python3
"""Offline model benchmark on real hivecommons/hive issues (no GitHub writes).

Each run is a fresh hive-contributor container: clone the bare mirror at the
fix PR's base commit, let omp (pinned model via our 9Router) fix the issue,
then apply the fix PR's own tests and run them. Deterministic grading:
resolved = hidden tests pass.

  bench.py validate                 # fail-to-pass check for every candidate task
  bench.py run --models a,b --repeat 1 [--tasks id,id] [--parallel 2]
  bench.py report                   # per-model table with Wilson 95% intervals

Paths: DATA (default the scratch run dir) holds hive.git, tasks-*.jsonl and
results/. HOST_DATA is the same directory as the Docker host sees it.
"""
from __future__ import annotations

import argparse
import concurrent.futures as cf
import datetime as dt
import json
import math
import os
import pathlib
import subprocess
import sys
import tempfile

HERE = pathlib.Path(__file__).resolve().parent
DATA = pathlib.Path(os.environ.get("BENCH_DATA", "/documents/dev/scratch/2026-12-15-hive-model-bench"))
HOST_DATA = os.environ.get("BENCH_HOST_DATA", "/mnt/user" + str(DATA))
HOST_HERE = os.environ.get("BENCH_HOST_HERE", "/mnt/user" + str(HERE))
MODELS_YML_HOST = os.environ.get("BENCH_MODELS_YML", "/mnt/user/documents/dev/scripts/hive/models.yml")
IMAGE = os.environ.get("BENCH_IMAGE", "ghcr.io/hivecommons/hive-contributor:edge")
CPUS = os.environ.get("BENCH_CPUS", "4")
MEM = os.environ.get("BENCH_MEM", "6g")


def to_host(p: pathlib.Path) -> str:
    return HOST_DATA + str(p)[len(str(DATA)):]


def load_tasks(name: str) -> list[dict]:
    return [json.loads(l) for l in open(DATA / name) if l.strip()]


def slug(s: str) -> str:
    return "".join(c if c.isalnum() or c in "-." else "_" for c in s)[:80]


def docker_run(task: dict, mode: str, model: str | None, out: pathlib.Path) -> dict:
    out.mkdir(parents=True, exist_ok=True)
    os.chmod(out, 0o777)
    tf = out / "task.json"
    tf.write_text(json.dumps(task))
    cmd = [
        "docker", "run", "--rm", "--name", f"hivebench-{slug(task['id'])}-{slug(model or mode)}-{os.getpid()}"[:120],
        "--cpus", CPUS, "--memory", MEM, "--user", "0", "--entrypoint", "bash",
        "-e", "GOFLAGS=-buildvcs=false", "-e", "GOMODCACHE=/gomod", "-e", "GOCACHE=/gocache", "-e", "HOME=/root",
        "-v", f"{HOST_DATA}/hive.git:/bench/hive.git:ro",
        "-v", f"{to_host(tf)}:/bench/task.json:ro",
        "-v", f"{to_host(out)}:/out",
        "-v", f"{HOST_HERE}/run_task.sh:/bench/run_task.sh:ro",
        "-v", "hivebench-gomod:/gomod", "-v", "hivebench-gocache:/gocache",
        "-v", f"{MODELS_YML_HOST}:/root/.omp/agent/models.yml:ro",
        "-v", f"{os.path.dirname(MODELS_YML_HOST)}/config.yml:/root/.omp/agent/config.yml:ro",
        IMAGE, "/bench/run_task.sh", mode,
    ] + ([model] if model else [])
    try:
        subprocess.run(cmd, capture_output=True, text=True, timeout=4200)
    except subprocess.TimeoutExpired:
        pass
    try:
        res = json.loads((out / "result.json").read_text())
    except Exception:
        res = {"status": "infra_error", "detail": "no result.json"}
    res.update({"task": task["id"], "model": model, "mode": mode, "out": str(out)})
    with open(DATA / "results.jsonl", "a") as fh:
        fh.write(json.dumps(res) + "\n")
    print(json.dumps({k: res.get(k) for k in ("task", "model", "status", "detail", "agent_seconds")}), flush=True)
    return res


def cmd_validate(a) -> None:
    tasks = load_tasks("tasks-candidates.jsonl")
    stamp = dt.datetime.utcnow().strftime("%Y%m%dT%H%M%S")
    with cf.ThreadPoolExecutor(a.parallel) as ex:
        results = list(ex.map(lambda t: docker_run(t, "validate", None, DATA / "results" / "validate" / stamp / slug(t["id"])), tasks))
    valid = {r["task"] for r in results if r["status"] == "valid"}
    with open(DATA / "tasks.jsonl", "w") as fh:
        for t in tasks:
            if t["id"] in valid:
                fh.write(json.dumps(t) + "\n")
    print(f"{len(valid)}/{len(tasks)} tasks valid -> tasks.jsonl", file=sys.stderr)


def cmd_run(a) -> None:
    tasks = load_tasks("tasks.jsonl")
    if a.tasks:
        keep = set(a.tasks.split(","))
        tasks = [t for t in tasks if t["id"] in keep]
    models = [m.strip() for m in a.models.split(",") if m.strip()]
    stamp = dt.datetime.utcnow().strftime("%Y%m%dT%H%M%S")
    jobs = [(t, m, r) for r in range(a.repeat) for t in tasks for m in models]
    with cf.ThreadPoolExecutor(a.parallel) as ex:
        list(ex.map(lambda j: docker_run(j[0], "agent", j[1], DATA / "results" / "agent" / stamp / slug(j[1]) / f"{slug(j[0]['id'])}-r{j[2]}"), jobs))


def wilson(k: int, n: int, z: float = 1.96) -> tuple[float, float]:
    if n == 0:
        return (0.0, 0.0)
    p = k / n
    d = 1 + z * z / n
    c = (p + z * z / (2 * n)) / d
    h = z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n)) / d
    return (max(0.0, c - h), min(1.0, c + h))


INFRA_STATUSES = ("infra_error", "rate_limited")


def summarize(rows: list[dict], min_n: int = 20) -> list[dict]:
    by: dict[str, list[dict]] = {}
    excluded: dict[str, dict[str, int]] = {}
    for r in rows:
        if r.get("mode") != "agent":
            continue
        if r.get("status") in INFRA_STATUSES or (r.get("status") == "no_diff" and r.get("rate_limited")):
            ex = excluded.setdefault(r["model"], {})
            ex[r["status"]] = ex.get(r["status"], 0) + 1
            by.setdefault(r["model"], [])
            continue
        by.setdefault(r["model"], []).append(r)
    out = []
    for m, rs in sorted(by.items()):
        n = len(rs)
        k = sum(1 for r in rs if r["status"] == "resolved")
        lo, hi = wilson(k, n)
        counts: dict[str, int] = {}
        for r in rs:
            counts[r["status"]] = counts.get(r["status"], 0) + 1
        secs = sorted(r.get("agent_seconds") or 0 for r in rs)
        out.append({"model": m, "attempts": n, "resolved": k, "rate": None if n < min_n else round(100 * k / n, 1),
                    "ci95": [round(100 * lo, 1), round(100 * hi, 1)] if n else None, "insufficient": n < min_n,
                    "outcomes": counts, "median_agent_seconds": secs[len(secs) // 2] if secs else None,
                    "tasks": len({r["task"] for r in rs}), "excluded_infra": excluded.get(m, {})})
    return out


def cmd_report(a) -> None:
    rows = [json.loads(l) for l in open(DATA / "results.jsonl") if l.strip()] if (DATA / "results.jsonl").exists() else []
    summary = summarize(rows)
    payload = {"generated_at": dt.datetime.utcnow().strftime("%Y-%m-%dT%H:%M:%SZ"), "suite": "hivecommons/hive v6 fail-to-pass",
               "tasks": sum(1 for _ in open(DATA / "tasks.jsonl")) if (DATA / "tasks.jsonl").exists() else 0,
               "min_n": 20, "models": summary}
    (DATA / "bench-summary.json").write_text(json.dumps(payload, indent=1))
    for s in summary:
        rate = "insufficient" if s["insufficient"] else f"{s['rate']}%"
        print(f"{s['model'][:55]:55} n={s['attempts']:3} resolved={s['resolved']:3} {rate:>12} ci95={s['ci95']} {s['outcomes']} excluded_infra={s.get('excluded_infra') or {}}")


def main() -> None:
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="cmd", required=True)
    v = sub.add_parser("validate"); v.add_argument("--parallel", type=int, default=2)
    r = sub.add_parser("run"); r.add_argument("--models", required=True); r.add_argument("--repeat", type=int, default=1)
    r.add_argument("--tasks"); r.add_argument("--parallel", type=int, default=2)
    sub.add_parser("report")
    a = ap.parse_args()
    {"validate": cmd_validate, "run": cmd_run, "report": cmd_report}[a.cmd](a)


if __name__ == "__main__":
    main()
