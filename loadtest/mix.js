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
// Env: VUS (default 10), DURATION (30s), THINK_MS (0), KEYS_FILE, BASE_URL.
// Accepted statuses: the success status or 429 (the rate limit is real).
// Anything else fails a check: no VU touches another VU's payment, so even a
// 409 means something is wrong. The `checks` threshold makes k6 exit non-zero.

import { check, sleep } from 'k6';
import exec from 'k6/execution';
import {
  get, latencyThresholds, merchantForVu, merchants, post, runId, summaryThresholds,
} from './lib.js';

const CAPTURE_SHARE = 0.70;
const VOID_SHARE = 0.15;
const REFUND_SHARE = 0.30;
const REPLAY_SHARE = 0.05;
const THINK_MS = Number(__ENV.THINK_MS || 0);

export const options = {
  scenarios: {
    mix: {
      executor: 'constant-vus',
      vus: Number(__ENV.VUS || 10),
      duration: __ENV.DURATION || '30s',
    },
  },
  thresholds: {
    checks: ['rate==1'],
    ...summaryThresholds,
    ...latencyThresholds(['authorize', 'capture', 'refund', 'void', 'get', 'replay']),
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
  console.log(`mix: ${mix} (+ replays of ${REPLAY_SHARE * 100}% of writes); `
    + `${merchants.length} merchants`);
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
  const m = merchantForVu();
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
  if (THINK_MS > 0) sleep(THINK_MS / 1000);
}
