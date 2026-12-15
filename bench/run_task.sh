#!/usr/bin/env bash
# Runs inside ghcr.io/hivecommons/hive-contributor:edge (has omp, go, git).
# Mounts: /bench/hive.git (ro bare mirror), /bench/task.json (ro), /out (rw),
#         GOMODCACHE/GOCACHE named volumes, ~/.omp/agent/models.yml (ro).
# Modes:
#   validate          base+tests must FAIL, base+gold+tests must PASS
#   agent <model>     omp fixes the issue; then the hidden tests decide
# Writes /out/result.json and /out/{agent.diff,omp.log,test.log}. No network
# writes: no git push, no gh calls.
set -uo pipefail
MODE="${1:?mode}"
MODEL="${2:-}"
AGENT_TIMEOUT="${AGENT_TIMEOUT:-1800}"
TEST_TIMEOUT="${TEST_TIMEOUT:-900}"
T=/bench/task.json
jqr() { python3 -c "import json,sys;print(json.load(open('$T'))[sys.argv[1]])" "$1"; }
jqlist() { python3 -c "import json,sys;print(' '.join(json.load(open('$T'))[sys.argv[1]]))" "$1"; }

BASE="$(jqr base)"
PKGS="$(jqlist test_pkgs)"
python3 -c "import json;open('/tmp/test.patch','w').write(json.load(open('$T'))['test_patch'])"
python3 -c "import json;open('/tmp/gold.patch','w').write(json.load(open('$T'))['gold_patch'])"
# Only the tests the fix PR added or changed, so slow unrelated package tests do not dominate.
RUN_RE="$(grep -E '^\+func (Test[A-Za-z0-9_]+)\(' /tmp/test.patch | sed -E 's/^\+func (Test[A-Za-z0-9_]+)\(.*/\1/' | sort -u | paste -sd'|' -)"
[ -n "$RUN_RE" ] && RUN_ARG=(-run "^(${RUN_RE})\$") || RUN_ARG=()

result() { # status detail
  python3 - "$@" <<'PY'
import json,sys,os,time
status,detail=sys.argv[1],sys.argv[2] if len(sys.argv)>2 else ""
r={"status":status,"detail":detail,"mode":os.environ.get("MODE"),"model":os.environ.get("MODEL") or None,
   "agent_seconds":int(os.environ.get("AGENT_SECS","0") or 0),"diff_lines":int(os.environ.get("DIFF_LINES","0") or 0),
   "run_regex":os.environ.get("RUN_RE",""),"finished_at":time.strftime("%Y-%m-%dT%H:%M:%SZ",time.gmtime())}
json.dump(r,open("/out/result.json","w"),indent=1)
print(json.dumps(r))
PY
  exit 0
}
export MODE MODEL RUN_RE

git config --global --add safe.directory '*'
git clone -q --no-checkout /bench/hive.git /work 2>/out/clone.log || result infra_error "clone failed"
cd /work && git -c advice.detachedHead=false checkout -q "$BASE" || result infra_error "checkout failed"
git config user.email bench@localhost; git config user.name bench

run_tests() { # label
  ( cd /work/src && timeout "$TEST_TIMEOUT" go test -count=1 "${RUN_ARG[@]}" $PKGS ) >"/out/test-$1.log" 2>&1
}

if [ "$MODE" = validate ]; then
  git apply --whitespace=nowarn /tmp/test.patch || result invalid "test patch does not apply to base"
  run_tests base && result invalid "hidden tests already pass on base (not fail-to-pass)"
  git apply --whitespace=nowarn /tmp/gold.patch || result invalid "gold patch does not apply"
  run_tests gold || result invalid "hidden tests fail with the gold fix (flaky or env-dependent)"
  result valid "fail-to-pass confirmed"
fi

[ "$MODE" = agent ] || result infra_error "unknown mode $MODE"
[ -n "$MODEL" ] || result infra_error "no model"
TITLE="$(jqr title)"; BODY="$(jqr body)"
cat >/tmp/prompt.md <<EOF
You are working in a checkout of the hivecommons/hive repository at /work (Go module in /work/src).
Fix the GitHub issue below with a small, focused code change.

Rules for this run:
- Change code only; leave your edits in the working tree. Do not commit, push, or open pull requests, and do not call gh.
- You may run \`gofmt\` and \`go test\` for a single package if you need to; do not run the whole test suite.
- When you are done, stop and summarise the change in one paragraph.

Issue title: ${TITLE}

Issue body:
${BODY}
EOF
START=$(date +%s)
timeout "$AGENT_TIMEOUT" omp -p --model "$MODEL" --thinking high --no-session --no-title --cwd /work \
  "$(cat /tmp/prompt.md)" >/out/omp.log 2>&1
RC=$?
export AGENT_SECS=$(( $(date +%s) - START ))
# Grade only source edits: drop any test-file edits the agent made, then add the hidden tests.
git diff -- . ':(exclude)*_test.go' >/out/agent.diff
export DIFF_LINES=$(grep -cE '^[+-][^+-]' /out/agent.diff || true)
# Provider quota/rate-limit exits are infrastructure, not the model: excluded from scoring.
# rc!=0 (incl. a timeout spent retrying with no diff) after rate-limit errors = infrastructure.
# A timeout that produced a diff is still graded.
if [ "$RC" != 0 ] && { [ "$RC" != 124 ] || [ "$DIFF_LINES" = 0 ]; } && grep -qE '\[429\]|Too Many Requests|Rate limit exceeded|free-models-per-day' /out/omp.log; then
  result rate_limited "provider rate limit or quota ended the run (rc=$RC)"
fi
if [ "$RC" != 0 ] && [ "$RC" != 124 ] && grep -qE '\[404\]: 404 page not found|model.*not found' /out/omp.log; then
  result infra_error "model id not served by the gateway (rc=$RC)"
fi
[ "$RC" = 124 ] && [ "$DIFF_LINES" = 0 ] && result timeout "agent hit ${AGENT_TIMEOUT}s with no diff"
[ "$DIFF_LINES" = 0 ] && result no_diff "agent exited rc=$RC without changing source"
git checkout -q -- $(git diff --name-only -- '*_test.go') 2>/dev/null
git ls-files --others --exclude-standard -- '*_test.go' | xargs -r rm -f
git apply --whitespace=nowarn /tmp/test.patch || result test_conflict "hidden tests do not apply on top of the agent change"
if run_tests agent; then result resolved "hidden tests pass"; else
  grep -qE '(build failed|cannot|undefined:|syntax error)' /out/test-agent.log && result build_fail "agent change does not compile with the hidden tests"
  result failed "hidden tests fail"
fi
