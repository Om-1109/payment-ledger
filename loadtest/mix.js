// Mixed workload: each iteration is one payment's life, so captures and
// refunds always act on real payments of the VU's own merchant.
//
//   authorize (always)  ->  capture  CAPTURE_SHARE  -> partial refund  REFUND_SHARE of captures
//                       ->  void     VOID_SHARE
//                       ->  (left authorized: the rest)
//   then GET the payment once.
//   REPLAY_SHARE of writes are sent twice with the same Idempotency-Key: the
//   replay must be byte-identical (Idempotent-Replayed: true).
//
// Requests per iteration (no 429s): 1 + 0.70 + 0.70*0.30 + 0.15 + 1 = 3.06,
// i.e. authorize 32.7%, capture 22.9%, refund 6.9%, void 4.9%, GET 32.7%,
// plus replays (~5% of the 2.06 writes). setup() prints this from the
// constants below, so the comment and the code can't drift silently.
//
// How load is offered (EXECUTOR):
//   closed  (default) VUS loop as fast as the API answers (+ THINK_MS). The
//           load depends on latency: a slow API is offered less. With
//           THINK_MS=0 and few merchants it mostly measures 429s.
//   arrival RATE iterations/s start whatever the latency (k6
//           constant-arrival-rate, an "open" model: how real users arrive).
//           Iteration i uses merchant i mod N, so all N merchants share the
//           load evenly and RATE maps straight onto the rate limit: with 100
//           merchants at 10 req/s each, 100% = 1000 req/s / 3.16 req per
//           iteration (3.06 + replays) = ~316 iterations/s. If the API can't
//           keep up, k6 counts `dropped_iterations` instead of waiting.
//   ramp    Like arrival, but in steps to find the API's capacity: for each
//           rate in STEPS, RAMP_S seconds to get there, then HOLD_S seconds
//           at it. Every metric of an iteration is tagged `level` = the rate
//           held when it started (or `ramp` during a change), so the summary
//           has latency and outcomes per level. `ramp_table.py` turns the
//           exported summary into a table. DURATION is ignored.
//
// Env: EXECUTOR, VUS (10), DURATION (30s), THINK_MS (0), RATE (100),
// MAX_VUS (500, arrival + ramp), STEPS ("10 15 20 25 30 35 40 50 60"),
// RAMP_S (5), HOLD_S (30), KEYS_FILE, BASE_URL.
// Accepted statuses: the success status or 429 (the rate limit is real).
// Anything else fails a check: no VU touches another VU's payment, so even a
// 409 means something is wrong. The `checks` threshold makes k6 exit non-zero.

import { check, sleep } from 'k6';
import exec from 'k6/execution';
import { Counter } from 'k6/metrics';
import {
  get, latencyThresholds, merchantForVu, merchants, post, runId, summaryThresholds,
} from './lib.js';

const CAPTURE_SHARE = 0.70;
const VOID_SHARE = 0.15;
const REFUND_SHARE = 0.30;
const REPLAY_SHARE = 0.05;
const THINK_MS = Number(__ENV.THINK_MS || 0);

const EXECUTOR = __ENV.EXECUTOR || 'closed';
const DURATION = __ENV.DURATION || '30s';
const MAX_VUS = Number(__ENV.MAX_VUS || 500);
const STEPS = (__ENV.STEPS || '10 15 20 25 30 35 40 50 60').trim().split(/\s+/).map(Number);
const RAMP_S = Number(__ENV.RAMP_S || 5);
const HOLD_S = Number(__ENV.HOLD_S || 30);

// Completed iterations (tagged by level in ramp mode): what the API kept up with.
const iterations = new Counter('mix_iterations');

function scenario() {
  if (EXECUTOR === 'closed') {
    return { executor: 'constant-vus', vus: Number(__ENV.VUS || 10), duration: DURATION };
  }
  const vus = { preAllocatedVUs: Math.min(100, MAX_VUS), maxVUs: MAX_VUS };
  if (EXECUTOR === 'arrival') {
    return {
      executor: 'constant-arrival-rate',
      rate: Number(__ENV.RATE || 100),
      timeUnit: '1s',
      duration: DURATION,
      ...vus,
    };
  }
  if (EXECUTOR === 'ramp') {
    if (STEPS.some((r) => !(r > 0))) throw new Error(`STEPS must be positive numbers: ${__ENV.STEPS}`);
    return {
      executor: 'ramping-arrival-rate',
      startRate: STEPS[0],
      timeUnit: '1s',
      stages: STEPS.flatMap((r) => [
        { target: r, duration: `${RAMP_S}s` },
        { target: r, duration: `${HOLD_S}s` },
      ]),
      ...vus,
    };
  }
  throw new Error(`EXECUTOR must be closed, arrival or ramp, not ${EXECUTOR}`);
}

// Ramp mode: the level being held now, or 'ramp' while the rate changes.
function currentLevel() {
  const elapsedS = (Date.now() - exec.scenario.startTime) / 1000;
  const block = Math.floor(elapsedS / (RAMP_S + HOLD_S));
  if (block >= STEPS.length) return 'end';
  return elapsedS - block * (RAMP_S + HOLD_S) < RAMP_S ? 'ramp' : String(STEPS[block]);
}

// Listing tagged sub-metrics in thresholds makes k6 export them (never fails).
function levelThresholds() {
  if (EXECUTOR !== 'ramp') return {};
  return Object.fromEntries(STEPS.flatMap((r) => [
    [`http_req_duration{level:${r}}`, ['p(99)>=0']],
    [`mix_iterations{level:${r}}`, ['count>=0']],
    [`ledger_responses{level:${r},outcome:2xx}`, ['count>=0']],
    [`ledger_responses{level:${r},outcome:429}`, ['count>=0']],
    [`ledger_responses{level:${r},outcome:5xx}`, ['count>=0']],
  ]));
}

export const options = {
  scenarios: { mix: scenario() },
  thresholds: {
    checks: ['rate==1'],
    ...summaryThresholds,
    ...latencyThresholds(['authorize', 'capture', 'refund', 'void', 'get', 'replay']),
    ...levelThresholds(),
  },
};

export function setup() {
  const perIteration = {
    authorize: 1,
    capture: CAPTURE_SHARE,
    refund: CAPTURE_SHARE * REFUND_SHARE,
    void: VOID_SHARE,
    get: 1,
  };
  const total = Object.values(perIteration).reduce((a, b) => a + b, 0);
  const mix = Object.entries(perIteration)
    .map(([k, v]) => `${k} ${((100 * v) / total).toFixed(1)}%`).join(', ');
  const load = {
    closed: `${__ENV.VUS || 10} VUs (closed) for ${DURATION}`,
    arrival: `${__ENV.RATE || 100} iterations/s (arrival) for ${DURATION}`,
    ramp: `ramp through ${STEPS.join(', ')} iterations/s (${RAMP_S}s ramp + ${HOLD_S}s hold each)`,
  }[EXECUTOR];
  console.log(`mix: ${mix} (+ replays of ${REPLAY_SHARE * 100}% of writes); `
    + `${merchants.length} merchants; ${load}`);
  return { run: runId() };
}

const ok = (expected) => (r) => r.status === expected || r.status === 429;

// Send a write; sometimes send it again and check the replay is identical.
function write(path, apiKey, key, body, name, expected) {
  const res = post(path, apiKey, key, body, name);
  check(res, { [`${name}: ${expected} or 429`]: ok(expected) });
  if (res.status === expected && Math.random() < REPLAY_SHARE) {
    const again = post(path, apiKey, key, body, 'replay');
    if (again.status !== 429) {
      check(again, {
        'replay: same status': (r) => r.status === expected,
        'replay: byte-identical body': (r) => r.body === res.body,
        'replay: flagged': (r) => r.headers['Idempotent-Replayed'] === 'true',
      });
    }
  }
  return res;
}

export default function (data) {
  // Closed: a VU keeps its merchant. Arrival/ramp: round-robin by iteration,
  // since k6 may only start as many VUs as it needs (few VUs = few merchants).
  const m = EXECUTOR === 'closed'
    ? merchantForVu() : merchants[exec.scenario.iterationInTest % merchants.length];
  // VU tags apply to every metric this VU emits from now on (this iteration).
  if (EXECUTOR === 'ramp') exec.vu.metrics.tags.level = currentLevel();
  const n = exec.vu.iterationInScenario;
  const key = `${data.run}-${exec.vu.idInTest}-${n}`;
  const customer = m.customer_ids[n % m.customer_ids.length];
  const amount = 1000 + Math.floor(Math.random() * 99000); // Rs 10 to Rs 1,000

  const auth = write('/v1/payments', m.api_key, `${key}-auth`,
    { customer_id: customer, amount_paise: amount }, 'authorize', 201);
  if (auth.status === 201) {
    const id = auth.json('id');
    const roll = Math.random();
    if (roll < CAPTURE_SHARE) {
      const cap = write(`/v1/payments/${id}/capture`, m.api_key, `${key}-cap`, {}, 'capture', 200);
      if (cap.status === 200 && Math.random() < REFUND_SHARE) {
        write(`/v1/payments/${id}/refund`, m.api_key, `${key}-ref`,
          { amount_paise: Math.floor(amount / 2) }, 'refund', 200);
      }
    } else if (roll < CAPTURE_SHARE + VOID_SHARE) {
      write(`/v1/payments/${id}/void`, m.api_key, `${key}-void`, {}, 'void', 200);
    }
    const got = get(`/v1/payments/${id}`, m.api_key, 'get');
    check(got, { 'get: 200 or 429': ok(200) });
  }
  iterations.add(1);
  if (THINK_MS > 0) sleep(THINK_MS / 1000);
}
