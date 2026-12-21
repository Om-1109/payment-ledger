// Smoke run against the live deploy (Week 4 step 5e), with NO merchant key:
// it only touches what an anonymous caller can reach, so it can't write
// anything and needs no secret.
//
// setup(), once each:
//   GET  /health                      200 {"status":"ok","database":"ok"}
//   GET  /metrics (no token)          401 (METRICS_TOKEN is enforced)
//   POST /v1/payments, no key         401 unauthenticated + WWW-Authenticate
//   POST /v1/payments, malformed key  401 (rejected by shape, no DB lookup)
// then two small open-model scenarios for DURATION:
//   health       HEALTH_RATE/s  GET /health: one Postgres round trip (Neon)
//   auth_lookup  AUTH_RATE/s    POST /v1/payments with a fresh, well-formed
//                random key: the API looks it up in Neon, finds nothing,
//                answers 401. The rate limit and the write path are never
//                reached (they come after authentication).
//
// Deliberately gentle (defaults: 2 + 1 req/s for 60 s, ~185 requests): this
// is a free instance with 0.1 CPU, and Render can suspend a free service for
// unusual traffic. It checks the deploy works and measures latency from the
// client's location; it is not a capacity test (that is the local benchmark).
//
// Env: BASE_URL (required), DURATION (60s), HEALTH_RATE (2), AUTH_RATE (1).
// Run (see docs/benchmarks.md, "Live smoke run"):
//   BENCH_OUT=$PWD/docs/benchmarks/raw/live docker compose run --rm \
//     --user "$(id -u):$(id -g)" -e BASE_URL=https://<service>.onrender.com \
//     k6 run --summary-export=/out/smoke.json live-smoke.js

import { check, fail } from 'k6';
import crypto from 'k6/crypto';
import encoding from 'k6/encoding';
import http from 'k6/http';

const BASE_URL = __ENV.BASE_URL || fail('set BASE_URL to the live service URL');
const DURATION = __ENV.DURATION || '60s';
const HEALTH_RATE = Number(__ENV.HEALTH_RATE || 2);
const AUTH_RATE = Number(__ENV.AUTH_RATE || 1);

// 200 and 401 are the expected answers here; anything else counts in
// http_req_failed (whose threshold is 0).
http.setResponseCallback(http.expectedStatuses(200, 401));

function arrival(rate, exec) {
  return {
    executor: 'constant-arrival-rate', exec, rate, timeUnit: '1s',
    duration: DURATION, preAllocatedVUs: 5, maxVUs: 20,
  };
}

export const options = {
  scenarios: {
    health: arrival(HEALTH_RATE, 'health'),
    auth_lookup: arrival(AUTH_RATE, 'authLookup'),
  },
  thresholds: {
    checks: ['rate==1'],
    http_req_failed: ['rate==0'],
    dropped_iterations: ['count==0'],
    // Listed so k6 prints per-endpoint latency; p(99)>=0 never fails.
    'http_req_duration{name:health}': ['p(99)>=0'],
    'http_req_duration{name:auth_lookup}': ['p(99)>=0'],
    'http_req_waiting{name:health}': ['p(99)>=0'],
    'http_req_connecting{name:health}': ['p(99)>=0'],
  },
  summaryTrendStats: ['min', 'med', 'p(90)', 'p(95)', 'p(99)', 'max', 'count'],
};

const PAYMENT = JSON.stringify({
  customer_id: '00000000-0000-4000-8000-000000000000', amount_paise: 100,
});

// Same shape as a real key ("sk_" + 43 url-safe chars), so it passes the
// cheap shape check and is looked up in the database. 2^256 values: no match.
function randomKey() {
  return `sk_${encoding.b64encode(crypto.randomBytes(32), 'rawurl')}`;
}

function payment(authorization, name) {
  const headers = { 'Content-Type': 'application/json', 'Idempotency-Key': `smoke-${Date.now()}` };
  if (authorization) headers.Authorization = authorization;
  return http.post(`${BASE_URL}/v1/payments`, PAYMENT, { headers, tags: { name } });
}

function isUnauthenticated(res) {
  return res.status === 401 && res.json('error.code') === 'unauthenticated';
}

export function setup() {
  const started = Date.now();
  const h = http.get(`${BASE_URL}/health`, { tags: { name: 'setup' } });
  // The first request may wake a sleeping free instance (~1 min): say so.
  console.log(`first request: ${h.status} in ${Date.now() - started} ms`);
  check(h, {
    'health 200, database ok': (r) => r.status === 200
      && r.json('status') === 'ok' && r.json('database') === 'ok',
  });
  check(http.get(`${BASE_URL}/metrics`, { tags: { name: 'setup' } }), {
    'metrics without token: 401': (r) => r.status === 401,
  });
  check(payment(null, 'setup'), {
    'payment without key: 401 unauthenticated': isUnauthenticated,
    'payment without key: WWW-Authenticate': (r) => r.headers['Www-Authenticate'] !== undefined,
  });
  check(payment('Bearer sk_not-a-key', 'setup'), {
    'malformed key: 401 unauthenticated': isUnauthenticated,
  });
}

export function health() {
  check(http.get(`${BASE_URL}/health`, { tags: { name: 'health' } }), {
    'health 200': (r) => r.status === 200 && r.json('database') === 'ok',
  });
}

export function authLookup() {
  check(payment(`Bearer ${randomKey()}`, 'auth_lookup'), {
    'unknown key: 401 unauthenticated': isUnauthenticated,
  });
}
