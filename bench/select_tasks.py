#!/usr/bin/env python3
"""Pick benchmark tasks from merged hivecommons/hive PRs (read-only GitHub GETs).

A task is (issue text, base commit, hidden test patch, gold patch). It is kept
only when the PR:
  * closes exactly one issue,
  * changes at least one Go *_test.go file and one non-test .go file,
  * touches only Go files under src/ (plus optional docs/changelog, dropped),
  * is small (<= 6 files, <= 400 changed lines).

Fail-to-pass validation (base+tests fails, base+gold passes) happens later in
run_task.sh --validate, inside the runner image, because it needs Go.

Usage: select_tasks.py <bare-repo> <out.jsonl> [--limit N] [--since YYYY-MM-DD]
Nothing is written to GitHub.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys


def gh(*args: str) -> str:
    env = dict(os.environ)
    return subprocess.run(["gh", *args], check=True, capture_output=True, text=True, env=env).stdout


def git(repo: str, *args: str) -> str:
    return subprocess.run(["git", "-C", repo, *args], check=True, capture_output=True, text=True).stdout


LINK_RE = re.compile(r"https?://github\.com/[^\s)>\]]+")
MENTION_RE = re.compile(r"(?<![\w`])@([A-Za-z0-9][A-Za-z0-9-]{0,38})")
REF_RE = re.compile(r"(?<![\w&/])#(\d+)")


def scrub(text: str) -> str:
    """Remove links, @mentions and #refs so the prompt cannot leak upstream pings."""
    text = LINK_RE.sub("<link>", text or "")
    text = MENTION_RE.sub(r"\1", text)
    text = REF_RE.sub(r"issue-\1", text)
    return text.strip()


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("bare_repo")
    ap.add_argument("out")
    ap.add_argument("--limit", type=int, default=30)
    ap.add_argument("--since", default="2026-12-01")
    ap.add_argument("--base", default="v6")
    a = ap.parse_args()

    prs = json.loads(gh("pr", "list", "-R", "hivecommons/hive", "--state", "merged", "--base", a.base,
                        "--limit", "150", "--search", f"merged:>={a.since}",
                        "--json", "number,title,mergedAt,additions,deletions,changedFiles,closingIssuesReferences,mergeCommit"))
    kept = []
    for p in sorted(prs, key=lambda p: p["mergedAt"]):
        if len(kept) >= a.limit:
            break
        refs = p.get("closingIssuesReferences") or []
        if len(refs) != 1 or p["changedFiles"] > 6 or p["additions"] + p["deletions"] > 400:
            continue
        sha = (p.get("mergeCommit") or {}).get("oid")
        if not sha:
            continue
        try:
            parents = git(a.bare_repo, "rev-list", "--parents", "-n1", sha).split()
        except subprocess.CalledProcessError:
            continue
        if len(parents) != 2:  # squash/rebase merges only: one parent = clean base
            continue
        base = parents[1]
        files = git(a.bare_repo, "diff", "--name-only", base, sha).split()
        go = [f for f in files if f.endswith(".go")]
        tests = [f for f in go if f.endswith("_test.go")]
        src = [f for f in go if not f.endswith("_test.go")]
        other = [f for f in files if not f.endswith(".go")]
        if not tests or not src or not all(f.startswith("src/") for f in go):
            continue
        if any(not (f.startswith(("docs/", "src/docs/", "changelog.d/")) or f.endswith(".md")) for f in other):
            continue
        test_patch = git(a.bare_repo, "diff", base, sha, "--", *tests)
        gold_patch = git(a.bare_repo, "diff", base, sha, "--", *src)
        pkgs = sorted({"./" + os.path.relpath(os.path.dirname(f), "src") for f in tests})
        issue = json.loads(gh("issue", "view", str(refs[0]["number"]), "-R", "hivecommons/hive", "--json", "title,body"))
        kept.append({
            "id": f"hive-{p['number']}",
            "repo": "hivecommons/hive",
            "pr": p["number"],
            "issue": refs[0]["number"],
            "base": base,
            "merged_at": p["mergedAt"],
            "title": scrub(issue["title"]),
            "body": scrub(issue["body"])[:12000],
            "test_files": tests,
            "src_files": src,
            "test_pkgs": pkgs,
            "test_patch": test_patch,
            "gold_patch": gold_patch,
        })
        print(f"kept {p['number']} -> issue {refs[0]['number']} pkgs={pkgs}", file=sys.stderr)
    with open(a.out, "w") as fh:
        for t in kept:
            fh.write(json.dumps(t) + "\n")
    print(f"{len(kept)} candidate tasks -> {a.out}", file=sys.stderr)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
