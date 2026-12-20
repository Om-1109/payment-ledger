// Idempotency storm: VUS requests with ONE Idempotency-Key, released at the
// same instant. Exactly one may create the payment; every other one must get
// the same payment back (a replay) or 409 idempotency_key_in_progress, or
// 429 if it was rate limited before reaching the handler.
//
// How "exactly one payment" is checked from the client side:
//   1. `storm_created` counts 201s with Idempotent-Replayed: false: threshold == 1.
//   2. After the storm, every VU resends the request. That replay returns the
//      stored payment; a VU whose first 201 had a different id saw a second
//      payment being created.
// Step 4 checks the database too (`check-invariants`, and payments for the
// customer printed by setup() must number exactly 1).
//
// k6 has no threading.Barrier: setup() picks a start time a little in the
// future and every VU sleeps until then. VUS defaults to 20 = the rate-limit
// burst, so every request reaches the idempotency code.
//
// Bigger storms need a bigger burst, or most requests get 429 before the
// idempotency code runs (correct, but not a test of idempotency). The bench
// restarts the API with RATE_LIMIT_BURST=1000 for them and passes the same
// BURST here, so the replays only wait for the refill they really need.
//
// Env: VUS (default 20), MERCHANT (index into keys.json, default 0),
// BURST / REFILL_PER_S (must match the API's RATE_LIMIT_*; default 20 / 10).

import { check } from 'k6';
import { Counter } from 'k6/metrics';
import {
  latencyThresholds, merchants, post, runId, sleepUntil, summaryThresholds,
} from './lib.js';

const VUS = Number(__ENV.VUS || 20);
const BURST = Number(__ENV.BURST || 20);
const REFILL_PER_S = Number(__ENV.REFILL_PER_S || 10);
const IDEMPOTENCY_WAIT_MS = 2000; // the API's IDEMPOTENCY_WAIT_MS default
const created = new Counter('storm_created');

export const options = {
  scenarios: {
    storm: { executor: 'per-vu-iterations', vus: VUS, iterations: 1, maxDuration: '120s' },
  },
  thresholds: {
    checks: ['rate==1'],
    storm_created: ['count==1'],
    ...summaryThresholds,
    ...latencyThresholds(['storm', 'storm_replay']),
  },
};

function merchant() {
  return merchants[Number(__ENV.MERCHANT || 0) % merchants.length];
}

export function setup() {
  const m = merchant();
  // A fresh customer, so "payments for this customer" is exactly this storm.
  const acc = post('/v1/accounts', m.api_key, null, {}, 'setup');
  if (acc.status !== 201) throw new Error(`creating the customer failed: ${acc.status} ${acc.body}`);
  const customer = acc.json('id');
  const startAt = Date.now() + 3000; // time for every VU to be ready and waiting
  // Replays after the slowest waiter has given up (IDEMPOTENCY_WAIT_MS) and
  // after the bucket holds VUS tokens again: storm + replays need 2*VUS (+1
  // for the setup call above); BURST of them are there from the start.
  const refillMs = (Math.max(0, 2 * VUS + 1 - BURST) / REFILL_PER_S) * 1000;
  const replayAt = startAt + Math.max(IDEMPOTENCY_WAIT_MS, refillMs) + 2000;
  // The bench script greps this line for the customer id (DB check).
  console.log(`storm: ${VUS} VUs, burst ${BURST}, merchant ${m.merchant_id}, customer ${customer}`);
  return {
    customer, startAt, replayAt, key: `storm-${runId()}`,
    body: { customer_id: customer, amount_paise: 12345 },
  };
}

export default function (data) {
  const m = merchant();
  sleepUntil(data.startAt);
  const first = post('/v1/payments', m.api_key, data.key, data.body, 'storm');
  const replayed = first.headers['Idempotent-Replayed'] === 'true';
  if (first.status === 201 && !replayed) created.add(1);
  check(first, {
    'storm: 201, 409 in progress or 429': (r) => r.status === 201 || r.status === 429
      || (r.status === 409 && r.json('error.code') === 'idempotency_key_in_progress'),
  });

  sleepUntil(data.replayAt);
  const again = post('/v1/payments', m.api_key, data.key, data.body, 'storm_replay');
  check(again, {
    'replay: 201 Idempotent-Replayed': (r) => r.status === 201
      && r.headers['Idempotent-Replayed'] === 'true',
  });
  if (first.status === 201) {
    check(first, { 'same payment as the replay': (r) => r.json('id') === again.json('id') });
  }
}
