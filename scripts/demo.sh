#!/usr/bin/env bash
# The whole demo in a terminal: customer -> authorize Rs 500 -> capture ->
# refund Rs 200 -> the ledger, then three attempts to break it.
#
#   BASE_URL=https://ledger-api-rbvq.onrender.com DEMO_KEY=sk_... scripts/demo.sh
#
# Needs bash and curl. Uses jq if it is installed (DEMO_JQ=0 forces the
# sed/awk fallback, which the tests use). Sends 9 rate-limited requests (the
# public demo allows 10 at once, then one every 10 s) and waits out any 429
# using Retry-After. Exit status: 0 only if every step and every "break it"
# check gave the expected answer.
set -euo pipefail

: "${BASE_URL:?set BASE_URL, e.g. https://ledger-api-rbvq.onrender.com}"
: "${DEMO_KEY:?set DEMO_KEY to a merchant API key (the README has the public demo key)}"
BASE_URL=${BASE_URL%/}

AUTHORIZE_PAISE=50000 # Rs 500
REFUND_PAISE=20000    # Rs 200
OVER_REFUND_PAISE=60000

if [[ ${DEMO_JQ:-1} != 0 ]] && command -v jq >/dev/null 2>&1; then HAVE_JQ=1; else HAVE_JQ=0; fi

TMP=$(mktemp -d)
trap 'rm -rf "$TMP"' EXIT

# ------------------------------------------------------------------ output

# Colours only on a terminal: logs and pipes get plain text.
if [[ -t 1 ]]; then BOLD=$'\033[1m' RED=$'\033[31m' GREEN=$'\033[32m' OFF=$'\033[0m'; else BOLD="" RED="" GREEN="" OFF=""; fi

step() { printf '\n%s== %s%s\n' "$BOLD" "$*" "$OFF"; }
say() { printf '   %s\n' "$*"; }
# STATUS is empty when the last request got no HTTP answer at all (api()
# resets it before each attempt), so a stale body is never shown as if it
# were this request's.
fail() {
  printf '\n%sFAILED: %s%s\n' "$RED" "$*" "$OFF" >&2
  if [[ -n ${STATUS:-} ]]; then
    printf '   last response (HTTP %s): %s\n' "$STATUS" "${BODY:-}" >&2
  else
    printf '   no response was received for this request\n' >&2
  fi
  exit 1
}

# Paise -> "Rs 1,234.56" with integer arithmetic only (money is never a float).
rupees() {
  local p=$1 sign=""
  if ((p < 0)); then sign="-" p=$((-p)); fi
  printf '%sRs %d.%02d' "$sign" $((p / 100)) $((p % 100))
}

new_key() {
  if command -v uuidgen >/dev/null 2>&1; then
    uuidgen | tr 'A-Z' 'a-z'
  elif [[ -r /proc/sys/kernel/random/uuid ]]; then
    cat /proc/sys/kernel/random/uuid
  else
    od -An -N16 -tx1 /dev/urandom | tr -d ' \n' |
      sed -E 's/^(.{8})(.{4}).(.{3})(.{4})(.{12})$/\1-\2-4\3-\4-\5/'
  fi
}

# ------------------------------------------------------------------ JSON

# A top-level string or number field of a flat JSON object.
field() { # field NAME JSON
  if ((HAVE_JQ)); then
    jq -r --arg k "$1" '.[$k] // empty' <<<"$2"
  else
    # FastAPI writes compact JSON; "id" never matches inside "customer_id"
    # because of the quote before it.
    sed -nE "s/.*\"$1\" *: *\"?([^\",}]*)\"?.*/\1/p" <<<"$2" | head -n 1
  fi
}

error_code() { # error_code JSON -> the "code" in {"error": {"code": ...}}
  if ((HAVE_JQ)); then jq -r '.error.code // empty' <<<"$1"; else field code "$1"; fi
}

# The entries of GET /v1/payments/{id} as lines: account_id kind amount_paise
entries() {
  if ((HAVE_JQ)); then
    jq -r '.entries[] | "\(.account_id) \(.kind) \(.amount_paise)"' <<<"$1"
  else
    # Entries are flat objects: one {...} each inside "entries":[...].
    sed -E 's/.*"entries" *: *\[//; s/\].*//' <<<"$1" | grep -oE '\{[^{}]*\}' |
      while IFS= read -r e; do
        printf '%s %s %s\n' "$(field account_id "$e")" "$(field kind "$e")" "$(field amount_paise "$e")"
      done
  fi
}

# ------------------------------------------------------------------ HTTP

# api METHOD PATH [JSON_BODY] [IDEMPOTENCY_KEY]
# Sets STATUS, BODY and REPLAYED for the answer.
#
# Two things are retried, both with the SAME request and the SAME
# Idempotency-Key, so a retry can never do the work twice:
# - 429: wait Retry-After (a 429 never claims the key: refused before the handler);
# - no HTTP answer (connection dropped, TLS cut, timeout; e.g. during a
#   deploy): back off 1, 2, 4, 8 s. The server may have done the work and
#   lost only the answer; the same key then gets that answer replayed.
NET_BACKOFF=(1 2 4 8)
api() {
  local method=$1 path=$2 data=${3:-} key=${4:-} limited=0 dropped=0 rc wait
  local args=(-sS --max-time 90 -X "$method" -H "Authorization: Bearer $DEMO_KEY"
    -D "$TMP/headers" -o "$TMP/body" -w '%{http_code}')
  [[ -n $data ]] && args+=(-H 'Content-Type: application/json' --data-raw "$data")
  [[ -n $key ]] && args+=(-H "Idempotency-Key: $key")
  while :; do
    STATUS="" BODY="" REPLAYED=""
    rm -f "$TMP/headers" "$TMP/body"
    rc=0
    curl "${args[@]}" "$BASE_URL$path" >"$TMP/status" 2>"$TMP/curl-error" || rc=$?
    if ((rc != 0)); then
      if ((dropped >= ${#NET_BACKOFF[@]})); then
        fail "no answer from $method $path after $((dropped + 1)) tries ($(tr -d '\n' <"$TMP/curl-error"))"
      fi
      wait=${NET_BACKOFF[dropped]}
      dropped=$((dropped + 1))
      say "no answer ($(tr -d '\n' <"$TMP/curl-error")); retrying in ${wait}s (same request, same key)"
      sleep "$wait"
      continue
    fi
    STATUS=$(cat "$TMP/status")
    BODY=$(cat "$TMP/body")
    REPLAYED=$(tr -d '\r' <"$TMP/headers" | awk -F': *' 'tolower($1)=="idempotent-replayed"{print $2}')
    if [[ $STATUS != 429 ]]; then return 0; fi
    limited=$((limited + 1))
    ((limited <= 10)) || fail "still rate limited after $limited tries"
    wait=$(tr -d '\r' <"$TMP/headers" | awk -F': *' 'tolower($1)=="retry-after"{print $2}')
    [[ $wait =~ ^[0-9]+$ ]] || wait=10
    say "busy: the demo's shared rate limit is used up; retrying in ${wait}s (same request, same key)"
    sleep "$wait"
  done
}

expect() { # expect STATUS [ERROR_CODE]
  [[ $STATUS == "$1" ]] || fail "expected HTTP $1, got $STATUS"
  if [[ -n ${2:-} ]]; then
    local code
    code=$(error_code "$BODY")
    [[ $code == "$2" ]] || fail "expected error $2, got ${code:-none}"
  fi
}

# ------------------------------------------------------------------ the demo

step "Waking the server (free tier: up to a minute after it has been idle)"
for i in $(seq 1 24); do
  if curl -sSf --max-time 90 -o /dev/null "$BASE_URL/health" 2>/dev/null; then break; fi
  ((i < 24)) || fail "$BASE_URL/health didn't answer 200"
  say "not up yet; trying again in 5s"
  sleep 5
done
say "up. JSON parsing with: $( ((HAVE_JQ)) && echo jq || echo sed/awk)"

step "1. Create a customer"
api POST /v1/accounts '{}'
expect 201
CUSTOMER=$(field id "$BODY")
say "customer $CUSTOMER: a new account, balance Rs 0.00"

step "2. Authorize $(rupees $AUTHORIZE_PAISE)"
AUTH_KEY=$(new_key)
AUTH_BODY="{\"customer_id\":\"$CUSTOMER\",\"amount_paise\":$AUTHORIZE_PAISE}"
api POST /v1/payments "$AUTH_BODY" "$AUTH_KEY"
expect 201
PAYMENT=$(field id "$BODY")
FIRST_ANSWER=$BODY
say "payment $PAYMENT is $(field status "$BODY"): approved, but no money has moved yet"

step "3. Capture"
api POST "/v1/payments/$PAYMENT/capture" '' "$(new_key)"
expect 200
say "$(field status "$BODY"): $(rupees $AUTHORIZE_PAISE) moved from the customer to the merchant"

step "4. Refund $(rupees $REFUND_PAISE)"
api POST "/v1/payments/$PAYMENT/refund" "{\"amount_paise\":$REFUND_PAISE}" "$(new_key)"
expect 200
REFUNDED=$(field refunded_paise "$BODY")
say "$(field status "$BODY"): $(rupees "$REFUNDED") back to the customer, the merchant keeps $(rupees $((AUTHORIZE_PAISE - REFUNDED)))"

show_ledger() {
  api GET "/v1/payments/$PAYMENT"
  expect 200
  local merchant total=0 balance=0 count=0 who
  merchant=$(field merchant_id "$BODY")
  printf '   %-10s %-8s %14s\n' ACCOUNT KIND AMOUNT
  while read -r account kind amount; do
    [[ -n $account ]] || continue
    if [[ $account == "$CUSTOMER" ]]; then
      who=customer balance=$((balance + amount))
    elif [[ $account == "$merchant" ]]; then who=merchant; else who=other; fi
    ((amount > 0)) && sign=+ || sign=""
    printf '   %-10s %-8s %14s\n' "$who" "$kind" "$sign$(rupees "$amount")"
    total=$((total + amount)) count=$((count + 1))
  done < <(entries "$BODY")
  printf '   %-19s %14s\n' "TOTAL (always 0)" "$(rupees $total)"
  ((total == 0)) || fail "the ledger doesn't sum to zero"
  say "customer's balance: $(rupees $balance) (minus = money left the account)"
  LEDGER_ROWS=$count
}

step "5. The ledger for this payment"
show_ledger
((LEDGER_ROWS == 4)) || fail "expected 4 ledger entries, got $LEDGER_ROWS"

step "Try to break it: send step 2 again with the same Idempotency-Key"
api POST /v1/payments "$AUTH_BODY" "$AUTH_KEY"
expect 201
[[ $(field id "$BODY") == "$PAYMENT" && $REPLAYED == true ]] || fail "expected a replay of payment $PAYMENT"
[[ $BODY == "$FIRST_ANSWER" ]] || fail "the replay isn't byte-identical"
say "same payment, replayed byte for byte (Idempotent-Replayed: true): charged once"

step "Try to break it: refund $(rupees $OVER_REFUND_PAISE) on a $(rupees $AUTHORIZE_PAISE) payment"
api POST "/v1/payments/$PAYMENT/refund" "{\"amount_paise\":$OVER_REFUND_PAISE}" "$(new_key)"
expect 422 refund_exceeds_available
say "refused (422 refund_exceeds_available): only $(rupees $((AUTHORIZE_PAISE - REFUNDED))) is left to refund"

step "Try to break it: capture again"
api POST "/v1/payments/$PAYMENT/capture" '' "$(new_key)"
expect 409 invalid_transition
say "refused (409 invalid_transition): a payment can only be captured once"

step "The ledger again"
show_ledger
((LEDGER_ROWS == 4)) || fail "the ledger changed: $LEDGER_ROWS entries"
say "still 4 entries: none of the attempts moved any money"

printf '\n%sAll checks passed.%s\n' "$GREEN" "$OFF"
