#!/usr/bin/env bash
# The Week 4 benchmark against the local stack (`make stack`), in two phases.
#
# loadtest/bench.sh ramp        (`make bench-ramp`, ~7 min)
#   seed 100 merchants; warm-up; stepped ramp (mix.js EXECUTOR=ramp) through
#   STEPS it/s; print the per-level table and the capacity by the rule in
#   loadtest/ramp_table.py. Read the table, then:
#
# loadtest/bench.sh run <capacity it/s>   (`make bench CAPACITY=...`, ~10 min)
#   1. warm-up, then the mix at 50 / 90 / 150% of capacity, MIX_DURATION each,
#      on the same 100 merchants (each far below its 10 req/s limit: these
#      runs measure the API, not the limiter)
#   2. limiter run: 5 fresh merchants (summed limit 50 req/s), offered 150%
#      of that for 60 s: 429s are expected, 2xx should hold near 50 req/s
#   3. storm, 20 VUs, the real limit (burst 20)
#   4. API restarted with RATE_LIMIT_BURST=1000: storms of 100 and 500 VUs,
#      then restarted with the normal limit. Each storm uses a merchant no
#      other run touched: an existing bucket refills only at 10 tokens/s.
#
# After every run: check-invariants over the whole DB; after every storm, the
# storm customer must have exactly 1 payment.
#
# Output in docs/benchmarks/raw/ (committed): <phase>-<run>.json (k6
# --summary-export), .txt (k6's printed summary), .invariants.txt, env.txt.
# Exits non-zero if any k6 threshold, invariant or storm count failed, but
# always runs every step first, so one failure doesn't hide the rest.
#
# Knobs (env): BENCH_OUT (docs/benchmarks/raw; another folder for a smoke
# run), WARMUP_DURATION (30s), WARMUP_RATE (10 it/s), STEPS / RAMP_S / HOLD_S
# (see mix.js), MIX_DURATION (2m), LIMIT_DURATION (60s).
# Every phase seeds new merchants: the dev DB only grows (append-only ledger).

set -euo pipefail
cd "$(dirname "$0")/.."

PHASE=${1:-}
# Absolute, because compose mounts it at /out in the k6 container, and Docker
# reads a bare relative path ("docs/...", no "./") as a named volume, not a folder.
RAW=$(realpath -m "${BENCH_OUT:-docs/benchmarks/raw}")
export BENCH_OUT=$RAW
WARMUP_DURATION=${WARMUP_DURATION:-30s}
WARMUP_RATE=${WARMUP_RATE:-10}
STEPS=${STEPS:-10 15 20 25 30 35 40 50 60}
RAMP_S=${RAMP_S:-5}
HOLD_S=${HOLD_S:-30}
MIX_DURATION=${MIX_DURATION:-2m}
LIMIT_DURATION=${LIMIT_DURATION:-60s}
REQ_PER_IT=3.16  # mix.js: 3.06 requests per iteration + ~5% replays of writes
BIG_BURST=1000
failed=()

usage() {
  echo "usage: $0 ramp | run <capacity it/s>" >&2
  exit 2
}

k6() {  # k6 <run name> <script> [-e NAME=value ...]
  local name=$1 script=$2
  shift 2
  echo "=== $name"
  docker compose run --rm --user "$(id -u):$(id -g)" "$@" k6 \
    run --quiet --summary-trend-stats "avg,min,med,max,p(90),p(95),p(99)" \
    --summary-export "/out/$name.json" "$script" 2>&1 | tee "$RAW/$name.txt" \
    || failed+=("$name: k6 thresholds")
}

invariants() {  # invariants <run name>
  docker compose exec -T api python -m ledger.cli check-invariants \
    | tee "$RAW/$1.invariants.txt" || failed+=("$1: check-invariants")
}

storm_payments() {  # storm_payments <run name>: the storm customer has exactly 1 payment
  local customer count
  customer=$(grep -oE 'customer [0-9a-f-]{36}' "$RAW/$1.txt" | head -1 | cut -d' ' -f2)
  count=$(docker compose exec -T db sh -c \
    "psql -U \"\$POSTGRES_USER\" -d \"\$POSTGRES_DB\" -tAc \"select count(*) from payments where customer_id = '$customer'\"")
  echo "storm customer $customer has $count payment(s)" | tee -a "$RAW/$1.invariants.txt"
  [[ $count == 1 ]] || failed+=("$1: $count payments for the storm customer, expected 1")
}

api_with_burst() {  # restart only the API with this RATE_LIMIT_BURST
  echo "=== API (re)started with RATE_LIMIT_BURST=$1"
  RATE_LIMIT_BURST=$1 docker compose --profile app up -d --wait --no-deps api
}

seed() {  # seed <merchants> <customers each> <keys file>
  uv run python -m loadtest.seed --merchants "$1" --customers "$2" --out "loadtest/$3"
}

record_env() {  # record_env <phase> <extra line>
  {
    echo "date:      $(date -u +%FT%TZ)"
    echo "git:       $(git rev-parse --short HEAD)$(git diff --quiet HEAD || echo ' (+ uncommitted changes)')"
    echo "host:      $(nproc) CPUs, $(free -g | awk '/Mem:/ {print $2}') GiB RAM, kernel $(uname -r)"
    echo "docker:    $(docker version --format '{{.Server.Version}}')"
    echo "python:    $(docker compose exec -T api python --version)"
    echo "postgres:  $(docker compose exec -T db postgres --version)"
    echo "redis:     $(docker compose exec -T redis redis-server --version | cut -d' ' -f3)"
    echo "k6:        $(docker compose run --rm k6 version 2>/dev/null)"
    echo "api:       1 uvicorn worker; DB_POOL_SIZE=$(docker compose exec -T api printenv DB_POOL_SIZE || echo '5 (default)')"
    echo "$2"
  } | tee "$RAW/$1-env.txt"
}

finish() {
  if ((${#failed[@]})); then
    printf 'FAILED: %s\n' "${failed[@]}"
    exit 1
  fi
  echo "bench $PHASE: all runs passed"
}

pct() {  # pct <capacity> <percent>: iterations/s, rounded, at least 1
  awk -v c="$1" -v p="$2" 'BEGIN { r = int(c * p / 100 + 0.5); print (r < 1 ? 1 : r) }'
}

mkdir -p "$RAW"

case $PHASE in
  ramp)
    record_env ramp "ramp:      STEPS=\"$STEPS\" it/s, ${RAMP_S}s ramp + ${HOLD_S}s hold each, after a ${WARMUP_DURATION} warm-up at ${WARMUP_RATE} it/s"
    api_with_burst 20
    seed 100 5 keys.json
    k6 ramp-00-warmup mix.js -e EXECUTOR=arrival -e RATE="$WARMUP_RATE" -e DURATION="$WARMUP_DURATION"
    invariants ramp-00-warmup
    k6 ramp-01-steps mix.js -e EXECUTOR=ramp -e STEPS="$STEPS" -e RAMP_S="$RAMP_S" -e HOLD_S="$HOLD_S"
    invariants ramp-01-steps
    if [[ -f $RAW/ramp-01-steps.json ]]; then
      uv run python -m loadtest.ramp_table "$RAW/ramp-01-steps.json" --hold-s "$HOLD_S" \
        | tee "$RAW/ramp-01-steps.table.txt" || failed+=("ramp table")
    else
      failed+=("ramp-01-steps: no k6 summary, so no table (see ramp-01-steps.txt)")
    fi
    finish
    ;;
  run)
    CAPACITY=${2:-}
    [[ $CAPACITY =~ ^[0-9]+([.][0-9]+)?$ ]] || usage
    [[ -f loadtest/keys.json ]] || { echo "loadtest/keys.json missing: run the ramp phase first" >&2; exit 2; }
    LIMIT_RATE=$(awk -v q="$REQ_PER_IT" 'BEGIN { print int(5 * 10 * 1.5 / q + 0.5) }')
    record_env run "run:       capacity $CAPACITY it/s; mix at 50/90/150% = $(pct "$CAPACITY" 50)/$(pct "$CAPACITY" 90)/$(pct "$CAPACITY" 150) it/s for $MIX_DURATION each; limiter $LIMIT_RATE it/s on 5 merchants for $LIMIT_DURATION"
    if awk -v l="$LIMIT_RATE" -v c="$CAPACITY" 'BEGIN { exit !(l > 0.9 * c) }'; then
      echo "warning: the limiter run ($LIMIT_RATE it/s) is above 90% of capacity: it measures overload too" >&2
    fi
    api_with_burst 20
    seed 5 5 limit-keys.json
    seed 3 1 storm-keys.json

    k6 run-00-warmup mix.js -e EXECUTOR=arrival -e RATE="$WARMUP_RATE" -e DURATION="$WARMUP_DURATION"
    invariants run-00-warmup
    for p in 50 90 150; do
      name=$(printf 'run-01-mix-%03dpct' "$p")
      k6 "$name" mix.js -e EXECUTOR=arrival -e RATE="$(pct "$CAPACITY" "$p")" -e DURATION="$MIX_DURATION"
      invariants "$name"
    done

    k6 run-02-limiter mix.js -e KEYS_FILE=./limit-keys.json -e EXECUTOR=arrival \
      -e RATE="$LIMIT_RATE" -e DURATION="$LIMIT_DURATION"
    invariants run-02-limiter

    storm() {  # storm <run name> <VUs> <merchant index> <burst>
      k6 "$1" storm.js -e KEYS_FILE=./storm-keys.json -e VUS="$2" -e MERCHANT="$3" -e BURST="$4"
      invariants "$1"
      storm_payments "$1"
    }
    storm run-03-storm-020-burst20 20 0 20
    api_with_burst "$BIG_BURST"
    storm run-04-storm-100-burst1000 100 1 "$BIG_BURST"
    storm run-05-storm-500-burst1000 500 2 "$BIG_BURST"
    api_with_burst 20
    finish
    ;;
  *) usage ;;
esac
