// Shared pieces for the k6 scripts (mix.js, storm.js).
//
// Every response is counted by outcome so step 4 can report 409s, 429s and
// 5xx separately (k6's own http_req_failed lumps every 4xx together):
//   ledger_responses{outcome: 2xx | 409 | 429 | 4xx | 5xx | network}
//   ledger_409{code: <error.code>}
// Per-endpoint latency is tagged with `name` (authorize, capture, ...).

import { sleep } from 'k6';
import http from 'k6/http';
import { SharedArray } from 'k6/data';
import exec from 'k6/execution';
import { Counter } from 'k6/metrics';

export const BASE_URL = __ENV.BASE_URL || 'http://api:8000';

// Written by `make seed` (loadtest/seed.py). Loaded once, shared by all VUs.
export const merchants = new SharedArray('merchants', () => {
  const list = JSON.parse(open(__ENV.KEYS_FILE || './keys.json'));
  if (list.length === 0) throw new Error('keys.json is empty: run `make seed` first');
  return list;
});

export const responses = new Counter('ledger_responses');
export const conflicts = new Counter('ledger_409');

// Listing a sub-metric in thresholds is what makes k6 print it in the
// end-of-test summary; `count>=0` never fails.
const OUTCOMES = ['2xx', '409', '429', '4xx', '5xx', 'network'];
const CODES_409 = [
  'idempotency_key_in_progress', 'concurrency_conflict', 'invalid_transition', 'conflict',
];
export const summaryThresholds = Object.fromEntries([
  ...OUTCOMES.map((o) => [`ledger_responses{outcome:${o}}`, ['count>=0']]),
  ...CODES_409.map((c) => [`ledger_409{code:${c}}`, ['count>=0']]),
]);
export function latencyThresholds(names) {
  return Object.fromEntries(names.map((n) => [`http_req_duration{name:${n}}`, ['p(99)>=0']]));
}

export function outcome(res) {
  if (res.status === 0) return 'network';
  if (res.status === 409 || res.status === 429) return String(res.status);
  if (res.status >= 500) return '5xx';
  if (res.status >= 400) return '4xx';
  return '2xx';
}

function errorCode(res) {
  try {
    return res.json('error.code') || 'unknown';
  } catch (_) {
    return 'unparseable';
  }
}

export function record(res) {
  const o = outcome(res);
  responses.add(1, { outcome: o });
  if (o === '409') conflicts.add(1, { code: errorCode(res) });
  return res;
}

// VU i (1-based) always uses merchant (i - 1) mod N, so each merchant's
// rate-limit bucket sees a steady share of the load.
export function merchantForVu() {
  return merchants[(exec.vu.idInTest - 1) % merchants.length];
}

function headers(apiKey, idempotencyKey) {
  const h = { Authorization: `Bearer ${apiKey}`, 'Content-Type': 'application/json' };
  if (idempotencyKey) h['Idempotency-Key'] = idempotencyKey;
  return h;
}

export function post(path, apiKey, idempotencyKey, body, name) {
  return record(http.post(`${BASE_URL}${path}`, JSON.stringify(body), {
    headers: headers(apiKey, idempotencyKey), tags: { name },
  }));
}

export function get(path, apiKey, name) {
  return record(http.get(`${BASE_URL}${path}`, { headers: headers(apiKey), tags: { name } }));
}

// A run id makes idempotency keys unique across runs that reuse keys.json:
// reusing a key with a different body would (correctly) get 422.
export function runId() {
  return `${Date.now().toString(36)}${Math.floor(Math.random() * 1e6).toString(36)}`;
}

// Sleep until a wall-clock time shared by all VUs (a start barrier).
export function sleepUntil(epochMs) {
  const waitMs = epochMs - Date.now();
  if (waitMs > 0) sleep(waitMs / 1000);
}
