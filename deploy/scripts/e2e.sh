#!/usr/bin/env bash
# make e2e: from zero to a verified run on a fresh kind cluster, then remove everything.
#
#   kind create cluster (E2E_CLUSTER, default e2e; context kind-e2e)
#   -> make up-dev -> make migrate -> make register-schemas -> make sim-up
#   -> E2E_DAYS-day run (default 7; accelerated, speed max) -> wait until fully ingested
#   -> rows = objects per ROP x 1440 x days (from the config) -> make verify-run (incl. labels)
#   -> make data-api-up: /v1/datatypes, /v1/kpi, /v1/pm return the run's data and /v1/faults
#      follows DATA_API_EVALUATION (on: labels; redeployed off: 404 evaluation-disabled)
#   -> closed loop: a paced 1-day run (speed 60), one cell_sleep and one cell_wake on an n78
#      cell without a fault (deploy/scripts/closed-loop-smoke.py in the sim pod), then both
#      control_results applied and VS.EsSleepTime = 60 on exactly the ROPs in between
#   -> CHAOS=1 only (before each release, not every e2e):
#      a 1-day run whose Kafka broker is frozen (SIGSTOP) for 70 s and then killed (SIGKILL; the
#      container restarts): wait-ingested re-attaches any consumer left without partitions,
#      then the exact row count and verify-run must pass, and the repairs are listed;
#      a run whose simulator process is killed (SIGKILL, as an OOM kill) must end interrupted:
#      sim_runs status interrupted, verify-run fails on it, drop-run accepts it
#   -> make down -> kind delete cluster
#
# One command, exit 1 on any failure, per-step and total times at the end. While it runs it
# samples RAM (kind node containers, and the VM's used memory) every 10 s and disk (/var of each
# node: images, PVs, logs) every 60 s, and prints the peaks (docs/e2e.md: measured resources).
#
# The dev cluster is never touched silently: if it is running, e2e refuses unless STOP_DEV=1,
# which stops dev's node containers for the run and starts them again at the end (data kept).
# Env: E2E_CLUSTER (e2e), E2E_DAYS (7), STOP_DEV (0), CHAOS (0), DEV_CLUSTER (dev), KEEP (0: on failure,
#      1 keeps the e2e cluster for debugging), E2E_MIN_FREE_GIB (10), E2E_RUN_TIMEOUT (7200 s),
#      E2E_FAIL_AT (test the cleanup: fail the step whose name starts with this, e.g. "make migrate")
set -euo pipefail
cd "$(dirname "$0")/../.."

CLUSTER="${E2E_CLUSTER:-e2e}"
CTX="kind-$CLUSTER"
DEV="${DEV_CLUSTER:-dev}"
DAYS="${E2E_DAYS:-7}"
RUN_ID="e2e-${DAYS}d"
STOP_DEV="${STOP_DEV:-0}"
CHAOS="${CHAOS:-0}"
KEEP="${KEEP:-0}"
MIN_FREE_GIB="${E2E_MIN_FREE_GIB:-10}"
RUN_TIMEOUT="${E2E_RUN_TIMEOUT:-7200}"
FAIL_AT="${E2E_FAIL_AT:-}"
NODE_IMAGE="$(sed -n 's/^KIND_NODE_IMAGE=//p' deploy/versions.env)"
M=(make --no-print-directory EXPECTED_CONTEXT="$CTX" KIND_CLUSTER="$CLUSTER")
WORK="$(mktemp -d)"
T0=$SECONDS
STEP_NAMES=()
STEP_SECS=()
current=""
step_t0=0
created=0
downed=0
dev_stopped=()
sampler_pid=""
orig_ctx="$(kubectl config current-context 2>/dev/null || true)"

fmt() { printf '%dm%02ds' $(($1 / 60)) $(($1 % 60)); }
gib() { awk -v b="$1" 'BEGIN {printf "%.1f GiB", b / 2^30}'; }
log() { printf '\n==> %s\n' "$*"; }

step() { # step <name>: ends the previous step's timer, starts this one
  end_step
  current="$1"
  step_t0=$SECONDS
  log "$current"
  if [ -n "$FAIL_AT" ] && [[ "$current" == "$FAIL_AT"* ]]; then
    echo "E2E_FAIL_AT: failing step '$current' on purpose (cleanup test)" >&2
    return 1
  fi
}
end_step() {
  if [ -n "$current" ]; then
    STEP_NAMES+=("$current")
    STEP_SECS+=($((SECONDS - step_t0)))
    current=""
  fi
}

nodes() { docker ps -q --filter "label=io.x-k8s.kind.cluster=$1"; }

to_bytes() { # docker stats sizes: 512MiB, 1.5GiB, 300kB, ...
  awk '{
    v = $1; u = $1; sub(/[A-Za-z]+$/, "", v); sub(/^[0-9.]+/, "", u)
    m = (u == "B") ? 1 : (u == "kB" || u == "KB") ? 1e3 : (u == "KiB") ? 1024 :
        (u == "MB") ? 1e6 : (u == "MiB") ? 2^20 : (u == "GB") ? 1e9 : (u == "GiB") ? 2^30 : 0
    printf "%.0f\n", v * m
  }'
}

vm_used() { awk '/^MemTotal:/ {t = $2} /^MemAvailable:/ {a = $2} END {printf "%.0f\n", (t - a) * 1024}' /proc/meminfo; }

sampler() { # background: peak RAM every 10 s, peak disk every 60 s, into $WORK
  local i=0 mem disk vm
  echo 0 >"$WORK/peak_mem"
  echo 0 >"$WORK/peak_disk"
  echo 0 >"$WORK/peak_vm"
  while :; do
    # shellcheck disable=SC2046  # one argument per node id
    mem="$(docker stats --no-stream --format '{{.MemUsage}}' $(nodes "$CLUSTER") 2>/dev/null |
      awk '{print $1}' | to_bytes | awk '{s += $1} END {printf "%.0f\n", s}')"
    vm="$(vm_used)"
    [ "${mem:-0}" -gt "$(cat "$WORK/peak_mem")" ] && echo "$mem" >"$WORK/peak_mem"
    [ "$vm" -gt "$(cat "$WORK/peak_vm")" ] && echo "$vm" >"$WORK/peak_vm"
    if [ $((i % 6)) -eq 0 ]; then
      disk=0
      for n in $(nodes "$CLUSTER"); do
        disk=$((disk + $(docker exec "$n" du -sxb /var 2>/dev/null | awk '{print $1}' || echo 0)))
      done
      [ "$disk" -gt "$(cat "$WORK/peak_disk")" ] && echo "$disk" >"$WORK/peak_disk"
    fi
    i=$((i + 1))
    sleep 10
  done
}

ch() { # query the e2e ClickHouse
  # shellcheck disable=SC2016  # $CLICKHOUSE_* must expand inside the pod, not locally
  kubectl --context "$CTX" -n data exec -i clickhouse-0 -- \
    sh -c 'exec clickhouse-client --user "$CLICKHOUSE_USER" --password "$CLICKHOUSE_PASSWORD" "$@"' _ \
    --param_run="$RUN_ID" --format TSV "$@"
}

finish() {
  local rc=$?
  set +e # cleanup must run to the end: no step of it may abort the rest
  end_step
  if [ -n "$sampler_pid" ]; then
    kill "$sampler_pid" 2>/dev/null
    wait "$sampler_pid" 2>/dev/null # status 143 (killed): expected, not a failure
  fi
  if [ "$created" = 1 ]; then
    if [ "$rc" != 0 ] && [ "$KEEP" = 1 ]; then
      log "KEEP=1: leaving cluster $CLUSTER for debugging (context $CTX); remove it with:"
      echo "  make down EXPECTED_CONTEXT=$CTX && kind delete cluster --name $CLUSTER"
    else
      if [ "$downed" = 0 ]; then
        log "cleanup: make down (after failure)"
        "${M[@]}" down || echo "make down failed; deleting the cluster anyway"
      fi
      log "cleanup: kind delete cluster --name $CLUSTER"
      kind delete cluster --name "$CLUSTER" || rc=1
    fi
  fi
  if [ ${#dev_stopped[@]} -gt 0 ]; then
    log "STOP_DEV=1: starting the dev cluster's nodes again"
    docker start "${dev_stopped[@]}" >/dev/null || rc=1
    # Right after a restart the API server answers before it authorizes (Forbidden): retry.
    for _ in $(seq 60); do kubectl --context "kind-$DEV" get nodes >/dev/null 2>&1 && break; sleep 5; done
    kubectl --context "kind-$DEV" wait --for=condition=Ready nodes --all --timeout=300s || rc=1
    echo "waiting for the dev cluster's pods to be ready again"
    kubectl --context "kind-$DEV" wait --for=condition=Ready pods --all -A \
      --field-selector=status.phase!=Succeeded --timeout=600s >/dev/null || rc=1
  fi
  if [ -n "$orig_ctx" ] && kubectl config get-contexts "$orig_ctx" >/dev/null 2>&1; then
    kubectl config use-context "$orig_ctx" >/dev/null
  fi
  printf '\n==> e2e summary\n'
  for i in "${!STEP_NAMES[@]}"; do
    printf '  %-44s %s\n' "${STEP_NAMES[$i]}" "$(fmt "${STEP_SECS[$i]}")"
  done
  if [ -f "$WORK/peak_mem" ]; then
    echo "  peak RAM, kind node containers:         $(gib "$(cat "$WORK/peak_mem")")"
    echo "  peak RAM, VM used (baseline $(gib "$(cat "$WORK/base_vm")")):  $(gib "$(cat "$WORK/peak_vm")")"
    echo "  peak disk, node /var (images, PVs, logs): $(gib "$(cat "$WORK/peak_disk")")"
  fi
  [ -f "$WORK/final" ] && cat "$WORK/final"
  printf '  total time %s: %s\n' "$(fmt $((SECONDS - T0)))" "$([ "$rc" = 0 ] && echo PASS || echo FAIL)"
  rm -rf "$WORK"
  exit "$rc"
}
trap finish EXIT
# Every way out runs finish (EXIT): a failed step (set -e), Ctrl-C (INT, 130) or TERM (143).
trap 'exit 130' INT
trap 'exit 143' TERM

# ---------------------------------------------------------------- preconditions
step "preconditions"
for tool in kind kubectl helm docker uv; do
  command -v "$tool" >/dev/null || { echo "missing tool: $tool" >&2; exit 1; }
done
[ -n "$NODE_IMAGE" ] || { echo "KIND_NODE_IMAGE missing in deploy/versions.env" >&2; exit 1; }
[[ "$DAYS" =~ ^[1-9][0-9]*$ ]] || { echo "E2E_DAYS must be a positive integer" >&2; exit 1; }
if kind get clusters 2>/dev/null | grep -qx "$CLUSTER"; then
  echo "kind cluster '$CLUSTER' already exists: e2e starts from zero. Remove it first:" >&2
  echo "  make down EXPECTED_CONTEXT=$CTX && kind delete cluster --name $CLUSTER" >&2
  exit 1
fi
mapfile -t dev_nodes < <(nodes "$DEV")
if [ ${#dev_nodes[@]} -gt 0 ]; then
  dev_mem="$(docker stats --no-stream --format '{{.MemUsage}}' "${dev_nodes[@]}" |
    awk '{print $1}' | to_bytes | awk '{s += $1} END {printf "%.0f\n", s}')"
  if [ "$STOP_DEV" != 1 ]; then
    echo "refused: the dev cluster '$DEV' is running (${#dev_nodes[@]} nodes, $(gib "$dev_mem"))." >&2
    echo "e2e needs that memory. Re-run with STOP_DEV=1 to stop dev's node containers for the" >&2
    echo "run; they are started again at the end and their data is kept." >&2
    exit 1
  fi
  echo "STOP_DEV=1: stopping the dev cluster '$DEV' (${#dev_nodes[@]} nodes, $(gib "$dev_mem")) for the run"
  dev_stopped=("${dev_nodes[@]}")
  docker stop "${dev_nodes[@]}" >/dev/null
fi
free_b="$(awk '/^MemAvailable:/ {print $2 * 1024}' /proc/meminfo)"
if [ "$free_b" -lt $((MIN_FREE_GIB * 2 ** 30)) ]; then
  echo "refused: $(gib "$free_b") free, e2e needs at least ${MIN_FREE_GIB} GiB (E2E_MIN_FREE_GIB)" >&2
  exit 1
fi
echo "free memory $(gib "$free_b"); cluster $CLUSTER, run $RUN_ID ($DAYS days)"
vm_used >"$WORK/base_vm"
expected="$(uv run --locked python -c "
from pathlib import Path
from sim.tools.golden import expected_pm_rows
print(expected_pm_rows(Path('config/scenario-1.v2.json'), $DAYS))")"
echo "expected pm_1m rows: $expected"

# ---------------------------------------------------------------- cluster and platform
step "kind create cluster $CLUSTER"
created=1
kind create cluster --name "$CLUSTER" --image "$NODE_IMAGE" --config deploy/kind/e2e.yaml --wait 5m
sampler &
sampler_pid=$!

step "make up-dev"
"${M[@]}" up-dev
step "make migrate"
"${M[@]}" migrate
step "make register-schemas"
"${M[@]}" register-schemas
step "make sim-up (build, kind load, deploy)"
"${M[@]}" sim-up

# ---------------------------------------------------------------- run and checks
step "run $RUN_ID: $DAYS days, accelerated, speed max"
"${M[@]}" sim-ctl ARGS="start --run-id $RUN_ID --mode accelerated --speed max --days $DAYS"
"${M[@]}" sim-ctl ARGS="wait --timeout $RUN_TIMEOUT" | tee "$WORK/status.json"
state="$(sed -n 's/^ *"state": "\([a-z]*\)".*/\1/p' "$WORK/status.json")"
[ "$state" = completed ] || { echo "run ended in state '$state', expected completed" >&2; exit 1; }

step "wait until fully ingested (lag 0)"
deploy/scripts/wait-ingested.sh "$CTX" data "$RUN_ID" 900

step "row count"
rows="$(ch <<'SQL'
SELECT count() FROM default.pm_1m FINAL WHERE run_id = {run:String}
SQL
)"
echo "pm_1m FINAL rows: $rows, expected $expected"
[ "$rows" = "$expected" ] || { echo "row count mismatch" >&2; exit 1; }

step "make verify-run"
"${M[@]}" verify-run RUN_ID="$RUN_ID"

step "disk use of the run"
ch <<'SQL' | awk -F'\t' '{printf "  %-12s %s compressed, %s rows\n", $1, $2, $3}' | tee "$WORK/final"
SELECT table, formatReadableSize(sum(bytes_on_disk)), sum(rows)
FROM system.parts WHERE active AND database = 'default' AND table IN ('pm_1m', 'ran_events', 'sim_runs')
GROUP BY table ORDER BY table
SQL
kafka_b="$(kubectl --context "$CTX" -n data exec ran-kafka-dual-role-0 -c kafka -- \
  du -sb /var/lib/kafka | awk '{print $1}')"
echo "  kafka log dir $(gib "$kafka_b")" | tee -a "$WORK/final"

# ---------------------------------------------------------------- data API and closed loop
step "make data-api-up"
"${M[@]}" data-api-up
t_from="$(ch <<'SQL'
SELECT formatDateTime(min(begin_time), '%Y-%m-%dT%H:%i:%SZ') FROM default.pm_1m WHERE run_id = {run:String}
SQL
)"
t_to="$(date -u -d "$t_from + $DAYS days" +%Y-%m-%dT%H:%M:%SZ)" # the whole run (first pages)

step "data API checks (evaluation on)"
kubectl --context "$CTX" -n data exec -i deploy/data-api -- \
  python - "$RUN_ID" "$t_from" "$t_to" true <deploy/scripts/data-api-check.py

step "data API checks (evaluation off)"
"${M[@]}" data-api-up DATA_API_EVALUATION=false
kubectl --context "$CTX" -n data exec -i deploy/data-api -- \
  python - "$RUN_ID" "$t_from" "$t_to" false <deploy/scripts/data-api-check.py

LOOP_ID="e2e-loop"
step "closed loop: run $LOOP_ID (paced, speed 60), one sleep and one wake"
"${M[@]}" sim-ctl ARGS="start --run-id $LOOP_ID --mode accelerated --speed 60 --days 1"
kubectl --context "$CTX" -n sim exec -i deploy/sim -- \
  python - "$LOOP_ID" <deploy/scripts/closed-loop-smoke.py | tee "$WORK/loop.json"
"${M[@]}" sim-ctl ARGS="stop"
deploy/scripts/wait-ingested.sh "$CTX" data "$LOOP_ID" 300
dn="$(sed -n 's/.*"du_ldn": "\([^"]*\)".*/\1/p' "$WORK/loop.json")"
[ -n "$dn" ] || { echo "closed-loop smoke printed no cell" >&2; exit 1; }
loop="$(RUN_ID="$LOOP_ID" ch --param_dn="$dn" <<'SQL'
WITH
  (SELECT groupArray(status) FROM default.rapp_actions FINAL WHERE run_id = {run:String}
   AND record_type = 'control_result' AND target_dn = {dn:String}) AS res,
  (SELECT anyIf(effective_rop, action_type = 'cell_sleep' AND status = 'applied')
   FROM default.rapp_actions FINAL WHERE run_id = {run:String}
   AND record_type = 'control_result' AND target_dn = {dn:String}) AS s,
  (SELECT anyIf(effective_rop, action_type = 'cell_wake' AND status = 'applied')
   FROM default.rapp_actions FINAL WHERE run_id = {run:String}
   AND record_type = 'control_result' AND target_dn = {dn:String}) AS w
SELECT length(res), arrayCount(x -> x = 'applied', res), s, w,
  countIf(vendor_ext['VS.EsSleepTime'] = 60), dateDiff('minute', s, w),
  minIf(begin_time, vendor_ext['VS.EsSleepTime'] > 0) = s
    AND maxIf(begin_time, vendor_ext['VS.EsSleepTime'] > 0) = w - INTERVAL 1 MINUTE
FROM default.pm_1m FINAL WHERE run_id = {run:String} AND meas_obj_ldn = {dn:String}
SQL
)"
IFS=$'\t' read -r n_res n_applied s_rop w_rop asleep expect edges <<<"$loop"
echo "control_results $n_res, applied $n_applied; asleep $s_rop .. $w_rop: $asleep ROPs (expected $expect), edges ok: $edges"
if ! { [ "$n_res" = 2 ] && [ "$n_applied" = 2 ] && [ "$asleep" = "$expect" ] &&
  [ "$asleep" -gt 0 ] && [ "$edges" = 1 ]; }; then
  echo "closed loop check failed" >&2
  exit 1
fi

# ---------------------------------------------------------------- CHAOS=1
pod_node() { kubectl --context "$CTX" -n "$1" get pod "$2" -o jsonpath='{.spec.nodeName}'; }
if [ "$CHAOS" = 1 ]; then
  CHAOS_ID="e2e-chaos"
  step "chaos: run $CHAOS_ID (1 day), broker frozen 70 s then killed"
  "${M[@]}" sim-ctl ARGS="start --run-id $CHAOS_ID --mode accelerated --speed max --days 1"
  sleep 20
  broker_node="$(pod_node data ran-kafka-dual-role-0)"
  restarts0="$(kubectl --context "$CTX" -n data get pod ran-kafka-dual-role-0 \
    -o jsonpath='{.status.containerStatuses[0].restartCount}')"
  echo "$(date -u +%T) SIGSTOP the broker (node $broker_node)"
  docker exec "$broker_node" pkill -STOP -f '[k]afka.Kafka'
  sleep 70
  echo "$(date -u +%T) SIGKILL the broker"
  docker exec "$broker_node" pkill -KILL -f '[k]afka.Kafka'
  for _ in $(seq 60); do
    r="$(kubectl --context "$CTX" -n data get pod ran-kafka-dual-role-0 \
      -o jsonpath='{.status.containerStatuses[0].restartCount}' 2>/dev/null || echo "$restarts0")"
    [ "$r" != "$restarts0" ] && break
    sleep 5
  done
  kubectl --context "$CTX" -n data wait --for=condition=Ready pod/ran-kafka-dual-role-0 --timeout=300s
  "${M[@]}" sim-ctl ARGS="wait --timeout $RUN_TIMEOUT" | tee "$WORK/chaos.json"
  state="$(sed -n 's/^ *"state": "\([a-z]*\)".*/\1/p' "$WORK/chaos.json")"
  [ "$state" = completed ] || { echo "chaos run ended in state '$state', expected completed" >&2; exit 1; }

  step "chaos: wait until ingested (re-attaches stuck consumers)"
  deploy/scripts/wait-ingested.sh "$CTX" data "$CHAOS_ID" 900
  expected1="$(uv run --locked python -c "
from pathlib import Path
from sim.tools.golden import expected_pm_rows
print(expected_pm_rows(Path('config/scenario-1.v2.json'), 1))")"
  rows="$(RUN_ID="$CHAOS_ID" ch <<'SQL'
SELECT count() FROM default.pm_1m FINAL WHERE run_id = {run:String}
SQL
)"
  echo "pm_1m FINAL rows: $rows, expected $expected1"
  [ "$rows" = "$expected1" ] || { echo "row count mismatch after the broker restart" >&2; exit 1; }

  step "chaos: make verify-run $CHAOS_ID"
  "${M[@]}" verify-run RUN_ID="$CHAOS_ID" | tee "$WORK/chaos-verify.txt"
  repairs="$(RUN_ID="$CHAOS_ID" ch <<'SQL'
SELECT count() FROM default.ingest_repairs WHERE run_id = {run:String}
SQL
)"
  echo "  chaos: broker frozen 70 s + killed; rows exact, verify-run PASS, $repairs consumer re-attach(es)" |
    tee -a "$WORK/final"

  INT_ID="e2e-interrupted"
  step "chaos: run $INT_ID, simulator process killed mid-run"
  "${M[@]}" sim-ctl ARGS="start --run-id $INT_ID --mode accelerated --speed max --days 1"
  sleep 15
  sim_pod="$(kubectl --context "$CTX" -n sim get pods -l app.kubernetes.io/name=sim \
    -o jsonpath='{.items[0].metadata.name}')"
  echo "$(date -u +%T) SIGKILL the simulator process (pod $sim_pod)"
  docker exec "$(pod_node sim "$sim_pod")" pkill -KILL -f '[u]vicorn sim.api.app'
  sleep 5
  kubectl --context "$CTX" -n sim wait --for=condition=Ready "pod/$sim_pod" --timeout=300s
  found=0
  for _ in $(seq 24); do # the new process marks it on startup, before it serves the status
    if "${M[@]}" sim-ctl ARGS="status" 2>/dev/null | grep -A3 '"interrupted_runs"' >"$WORK/int.txt" &&
      grep -q "\"$INT_ID\"" "$WORK/int.txt"; then
      found=1
      break
    fi
    sleep 5
  done
  cat "$WORK/int.txt"
  [ "$found" = 1 ] || { echo "the restarted simulator did not report $INT_ID as interrupted" >&2; exit 1; }
  deploy/scripts/wait-ingested.sh "$CTX" data "$INT_ID" 300
  status="$(RUN_ID="$INT_ID" ch <<'SQL'
SELECT any(status) FROM default.sim_runs FINAL WHERE run_id = {run:String}
SQL
)"
  echo "sim_runs status of $INT_ID: $status"
  [ "$status" = interrupted ] || { echo "expected status interrupted" >&2; exit 1; }
  if "${M[@]}" verify-run RUN_ID="$INT_ID" >"$WORK/int-verify.txt" 2>&1; then
    cat "$WORK/int-verify.txt"
    echo "verify-run passed an interrupted run" >&2
    exit 1
  fi
  grep "sim_runs status" "$WORK/int-verify.txt"
  "${M[@]}" drop-run RUN_ID="$INT_ID"
  echo "  chaos: simulator killed mid-run -> interrupted, verify-run FAIL (expected), drop-run ok" |
    tee -a "$WORK/final"
fi

# ---------------------------------------------------------------- teardown
step "make down"
"${M[@]}" down
downed=1
