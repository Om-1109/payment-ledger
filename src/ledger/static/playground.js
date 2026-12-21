// The playground's only script: a guided walk through the payments API.
//
// It is an ordinary API client (like curl): the same /v1 endpoints, the
// demo merchant's key from the page's <meta> tag, a fresh Idempotency-Key
// per write. Server text is only ever put in the page with textContent,
// never innerHTML.
//
// Money: the API speaks integer paise. Rupees are only for display, and are
// formatted with integer arithmetic (no floats anywhere near money).
"use strict";

const KEY = document.querySelector('meta[name="demo-api-key"]').content;

const AUTHORIZE_PAISE = 50000; // Rs 500
const REFUND_PAISE = 20000; // Rs 200
const OVER_REFUND_PAISE = 60000; // Rs 600: more than was ever captured

const STEP_ORDER = ["customer", "authorize", "capture", "refund", "ledger"];
const TRIALS = ["replay", "overRefund", "captureAgain", "recheck"];

// Timing. The free server sleeps when idle and takes up to a minute to wake.
const SLOW_MS = 3000; // after this, say the server is probably waking up
const TIMEOUT_MS = 90000; // give up on one request after this
const WAKE_DEADLINE_MS = 120000; // stop retrying /health on page load after this
const WAKING = "Waking up the free server: this can take up to a minute…";

// What this visitor has created so far. Nothing is stored between visits.
let state = {};

// ------------------------------------------------------------------ helpers

function rupees(paise) {
  const sign = paise < 0 ? "-" : "";
  const abs = Math.abs(paise);
  const whole = Math.trunc(abs / 100).toLocaleString("en-IN");
  const fraction = String(abs % 100).padStart(2, "0");
  return `${sign}Rs ${whole}.${fraction}`;
}

function el(tag, attrs = {}, text) {
  const node = document.createElement(tag);
  for (const [name, value] of Object.entries(attrs)) node.setAttribute(name, value);
  if (text !== undefined) node.textContent = text;
  return node;
}

function maskedKey() {
  return KEY.length > 10 ? `${KEY.slice(0, 7)}…` : "…";
}

function setStatus(text) {
  document.getElementById("status").textContent = text;
}

const sleep = (ms) => new Promise((resolve) => setTimeout(resolve, ms));

// fetch with the two timers every request here needs: a "waking up" message
// once it is slow, and an abort once it is hopeless (which the caller sees as
// a network error).
async function timedFetch(path, options) {
  const abort = new AbortController();
  const slow = setTimeout(() => setStatus(WAKING), SLOW_MS);
  const dead = setTimeout(() => abort.abort(), TIMEOUT_MS);
  try {
    return await fetch(path, { ...options, signal: abort.signal, cache: "no-store" });
  } finally {
    clearTimeout(slow);
    clearTimeout(dead);
  }
}

// One Idempotency-Key per step, kept until "Start over". If a request times
// out here after the server committed it, pressing the button again resends
// the same key, so the server replays its answer instead of doing it twice.
// A fresh key per click would be exactly the double charge this API prevents.
function keyFor(name) {
  state.keys ??= {};
  state.keys[name] ??= crypto.randomUUID();
  return state.keys[name];
}

// ------------------------------------------------------------------ the API

// One request. Returns everything the page shows: the status, the parsed
// body, and the request/response as text for the "raw" panel.
async function call(method, path, { body, idempotencyKey } = {}) {
  const headers = { Authorization: `Bearer ${KEY}` };
  if (body !== undefined) headers["Content-Type"] = "application/json";
  if (idempotencyKey) headers["Idempotency-Key"] = idempotencyKey;

  const shownHeaders = { ...headers, Authorization: `Bearer ${maskedKey()}` };
  const requestText = [
    `${method} ${path}`,
    ...Object.entries(shownHeaders).map(([k, v]) => `${k}: ${v}`),
    ...(body !== undefined ? ["", JSON.stringify(body, null, 2)] : []),
  ].join("\n");

  const resp = await timedFetch(path, {
    method,
    headers,
    body: body !== undefined ? JSON.stringify(body) : undefined,
  });
  const text = await resp.text();
  let json = null;
  try {
    json = JSON.parse(text);
  } catch {
    // not JSON (a proxy's error page, say): shown raw below
  }
  const shownResponseHeaders = ["content-type", "idempotent-replayed", "retry-after"]
    .filter((h) => resp.headers.has(h))
    .map((h) => `${h}: ${resp.headers.get(h)}`);
  const responseText = [
    `HTTP ${resp.status}`,
    ...shownResponseHeaders,
    "",
    json !== null ? JSON.stringify(json, null, 2) : text,
  ].join("\n");

  return { ok: resp.ok, status: resp.status, headers: resp.headers, json, text, requestText, responseText };
}

// A refusal in one plain sentence, from the API's {"error": {code, message}}.
function refusal(result) {
  const error = result.json && result.json.error;
  if (error) return `Refused (HTTP ${result.status}, ${error.code}): ${error.message}`;
  if (result.status >= 500) return `The server had a problem (HTTP ${result.status}). Wait a moment and press the button again.`;
  return `Something went wrong (HTTP ${result.status}).`;
}

// 429: the demo's shared rate limit is empty. Retry-After is whole seconds.
function retryAfterSeconds(r) {
  const n = Number.parseInt(r.headers.get("Retry-After") ?? "", 10);
  return Number.isFinite(n) && n > 0 ? n : 10;
}

// A 429 or a 5xx is not an answer to the question asked, so the button can
// be pressed again (with the same Idempotency-Key, see keyFor).
function transient(r) {
  return r.status === 429 || r.status >= 500;
}

// ------------------------------------------------------------------ the steps

// Each step: send its request(s), then return one plain sentence.
const STEPS = {
  async customer() {
    const r = await call("POST", "/v1/accounts", { body: {} });
    if (!r.ok) return { r, said: refusal(r) };
    state.customerId = r.json.id;
    return { r, said: "A new customer account exists. Its balance is Rs 0.00: nothing has moved yet." };
  },

  async authorize() {
    state.authorizeKey = keyFor("authorize");
    state.authorizeBody = { customer_id: state.customerId, amount_paise: AUTHORIZE_PAISE };
    const r = await call("POST", "/v1/payments", {
      body: state.authorizeBody,
      idempotencyKey: state.authorizeKey,
    });
    if (!r.ok) return { r, said: refusal(r) };
    state.paymentId = r.json.id;
    state.authorizeText = r.text; // to show that a replay is byte-identical
    return {
      r,
      said: `Payment authorized for ${rupees(r.json.amount_paise)}. No money has moved yet, so the ledger is still empty.`,
    };
  },

  async capture() {
    const r = await call("POST", `/v1/payments/${state.paymentId}/capture`, {
      idempotencyKey: keyFor("capture"),
    });
    if (!r.ok) return { r, said: refusal(r) };
    return {
      r,
      said: `Captured: ${rupees(r.json.amount_paise)} moved from the customer to the merchant, written as two ledger entries that cancel out.`,
    };
  },

  async refund() {
    const r = await call("POST", `/v1/payments/${state.paymentId}/refund`, {
      body: { amount_paise: REFUND_PAISE },
      idempotencyKey: keyFor("refund"),
    });
    if (!r.ok) return { r, said: refusal(r) };
    state.payment = r.json;
    const kept = r.json.amount_paise - r.json.refunded_paise;
    return {
      r,
      said: `Refunded ${rupees(r.json.refunded_paise)} to the customer. The merchant keeps ${rupees(kept)}. The original entries are not edited: the refund adds two new ones.`,
    };
  },

  async ledger() {
    const r = await call("GET", `/v1/payments/${state.paymentId}`);
    if (!r.ok) return { r, said: refusal(r) };
    const n = r.json.entries.length;
    state.entryCount = n;
    return {
      r,
      said: `This payment has ${n} ledger entries. Every movement has two sides, so they add up to zero.`,
      extra: ledgerView(r.json),
    };
  },
};

// ------------------------------------------------------------------ the ledger

const KIND_LABELS = { capture: "Capture", refund: "Refund" };

function accountLabel(entry, payment) {
  if (entry.account_id === payment.customer_id) return "Customer";
  if (entry.account_id === payment.merchant_id) return "Merchant";
  return "Other account";
}

function signed(paise) {
  return paise > 0 ? `+${rupees(paise)}` : rupees(paise);
}

// The table, the total row, and the customer's balance. All three are
// computed here from the entries the API returned, the same SUM the server
// uses. The total row says 0 because the database refuses to commit a
// payment whose entries don't sum to 0 (migration 0002), not because this
// page writes 0.
function ledgerView(payment) {
  const wrap = el("div", { class: "ledger" });
  const table = el("table");
  const caption = el("caption", {}, "Ledger entries for this payment, oldest first");
  const head = el("thead");
  const headRow = el("tr");
  headRow.append(
    el("th", { scope: "col" }, "Account"),
    el("th", { scope: "col" }, "What"),
    el("th", { scope: "col", class: "num" }, "Amount"),
  );
  head.append(headRow);

  const body = el("tbody");
  let total = 0;
  for (const entry of payment.entries) {
    total += entry.amount_paise;
    const row = el("tr");
    row.append(
      el("td", {}, accountLabel(entry, payment)),
      el("td", {}, KIND_LABELS[entry.kind] ?? entry.kind),
      el("td", { class: `num ${entry.amount_paise < 0 ? "out" : "in"}` }, signed(entry.amount_paise)),
    );
    body.append(row);
  }

  const foot = el("tfoot");
  const totalRow = el("tr");
  totalRow.append(
    el("th", { scope: "row", colspan: "2" }, "Total (always zero)"),
    el("td", { class: "num" }, rupees(total)),
  );
  foot.append(totalRow);
  table.append(caption, head, body, foot);
  wrap.append(table);

  // Exact for this demo: the customer was created in step 1, so this
  // payment's entries are the only ones it has. The API's balance endpoint
  // only answers for the merchant's own account (a customer isn't owned by
  // any merchant, so one key mustn't read another's customers).
  const balance = payment.entries
    .filter((e) => e.account_id === payment.customer_id)
    .reduce((sum, e) => sum + e.amount_paise, 0);
  const paid = payment.amount_paise;
  const back = payment.refunded_paise;
  wrap.append(
    el(
      "p",
      { class: "balance" },
      `Customer's balance: ${rupees(balance)}. They paid ${rupees(paid)} and got ${rupees(back)} back; minus means money left their account.`,
    ),
    el(
      "p",
      { class: "note" },
      "Worked out from the entries above: this customer is brand new, so these are all of its entries. Nothing in the database stores a balance: it is always the sum of the entries.",
    ),
  );
  return wrap;
}

// ------------------------------------------------------------------ try to break it

// Each trial says what was expected; a result that isn't is reported as
// "Unexpected", never dressed up as a success.
function errorCode(r) {
  return r.json && r.json.error ? r.json.error.code : null;
}

function unexpected(r) {
  if (transient(r)) return { r, good: false, said: refusal(r) };
  return { r, good: false, said: `Unexpected result (HTTP ${r.status}). ${refusal(r)}` };
}

const TRIAL_RUNS = {
  // A shopper's app times out and retries: same Idempotency-Key, same body.
  async replay() {
    const r = await call("POST", "/v1/payments", {
      body: state.authorizeBody,
      idempotencyKey: state.authorizeKey,
    });
    const replayed = r.headers.get("Idempotent-Replayed") === "true";
    if (r.status !== 201 || !r.json || r.json.id !== state.paymentId || !replayed) return unexpected(r);
    const identical = r.text === state.authorizeText;
    return {
      r,
      good: true,
      said:
        `Same payment as step 2, not a new one: the server recognised the Idempotency-Key and replayed its stored answer${identical ? " byte for byte" : ""}. The customer was charged once. ` +
        "(That is why it still says \"authorized\": it is the original answer, not the payment's status now.)",
    };
  },

  async overRefund() {
    const r = await call("POST", `/v1/payments/${state.paymentId}/refund`, {
      body: { amount_paise: OVER_REFUND_PAISE },
      idempotencyKey: keyFor("overRefund"),
    });
    if (r.status !== 422 || errorCode(r) !== "refund_exceeds_available") return unexpected(r);
    const left = state.payment.amount_paise - state.payment.refunded_paise;
    return {
      r,
      good: true,
      said: `Refused: only ${rupees(left)} of the ${rupees(state.payment.amount_paise)} is left to refund, so a ${rupees(OVER_REFUND_PAISE)} refund can't go through. Nothing was written.`,
    };
  },

  async captureAgain() {
    const r = await call("POST", `/v1/payments/${state.paymentId}/capture`, {
      idempotencyKey: keyFor("captureAgain"),
    });
    if (r.status !== 409 || errorCode(r) !== "invalid_transition") return unexpected(r);
    return {
      r,
      good: true,
      said: "Refused: this payment was already captured. A payment can only be captured once, straight after it is authorized, so the customer can't pay twice.",
    };
  },

  async recheck() {
    const r = await call("GET", `/v1/payments/${state.paymentId}`);
    if (!r.ok) return unexpected(r);
    const n = r.json.entries.length;
    const same = n === state.entryCount;
    return {
      r,
      good: same,
      said: same
        ? `Still ${n} entries, the same as in step 5: none of the attempts above moved any money.`
        : `The ledger changed: ${n} entries now, ${state.entryCount} before.`,
      extra: ledgerView(r.json),
    };
  },
};

// ------------------------------------------------------------------ the page

function stepNode(name) {
  return document.querySelector(`.step[data-step="${name}"]`);
}

// good: whether this is the outcome we wanted. For a step that is a 2xx;
// for a "try to break it" trial it is usually a refusal.
function render(name, { r, said, extra, good = r.ok }) {
  const result = stepNode(name).querySelector(".result");
  result.replaceChildren();
  result.append(el("p", { class: `said ${good ? "ok" : "bad"}` }, said));
  if (extra) result.append(extra);
  const details = el("details");
  details.append(
    el("summary", {}, "Show the raw request and response"),
    el("pre", {}, r.requestText),
    el("pre", {}, r.responseText),
  );
  result.append(details);
}

// Only the next step's button is enabled: the flow can only go forward.
// next = null: every step is done.
function unlock(next) {
  const position = next === null ? STEP_ORDER.length : STEP_ORDER.indexOf(next);
  STEP_ORDER.forEach((name, i) => {
    const node = stepNode(name);
    node.querySelector(".go").disabled = i !== position;
    node.classList.toggle("locked", i > position);
    node.classList.toggle("done", i < position);
  });
}

// The button's label while the shared rate limit is empty: a countdown,
// then the original label and the button back on.
// After "Start over" (a new state object) it only puts the label back.
async function countdown(button, seconds) {
  const run = state;
  const label = button.textContent;
  for (let left = seconds; left > 0; left -= 1) {
    button.textContent = `Busy, retry in ${left} s`;
    await sleep(1000);
  }
  button.textContent = label;
  if (state === run) button.disabled = false;
}

// Send one step or trial. Returns the outcome, or null if there was no
// answer or a 429/5xx (the button is then on again, or counting down).
async function send(name, run) {
  const button = stepNode(name).querySelector(".go");
  button.disabled = true;
  setStatus("Sending…");
  let outcome;
  try {
    outcome = await run();
  } catch {
    setStatus("Couldn't reach the server (no answer). Check your connection and press the button again: it is safe to retry.");
    button.disabled = false;
    return null;
  }
  const { r } = outcome;
  if (r.status === 429) {
    const seconds = retryAfterSeconds(r);
    render(name, {
      r,
      good: false,
      said: `Busy: the demo is shared by every visitor and its limit is used up right now. Nothing was done. Retry in ${seconds} s.`,
    });
    setStatus(`The shared demo is busy. Retry in ${seconds} s.`);
    countdown(button, seconds);
    return null;
  }
  render(name, outcome);
  if (transient(r)) {
    setStatus("The server had a problem. Press the button again: it is safe to retry.");
    button.disabled = false;
    return null;
  }
  return outcome;
}

async function runStep(name) {
  const outcome = await send(name, STEPS[name]);
  if (outcome === null) return;
  if (outcome.r.ok) {
    const next = STEP_ORDER[STEP_ORDER.indexOf(name) + 1] ?? null;
    unlock(next);
    setStatus(next ? "Done. Next step below." : "Done: that's the whole flow. Now try to break it, below.");
    if (!next) document.getElementById("break").hidden = false;
    document.getElementById("restart").hidden = false;
  } else {
    setStatus("The server refused that request. See the step for why.");
    stepNode(name).querySelector(".go").disabled = false;
  }
}

// One request per trial: after a real answer the button stays off, so a
// full run fits the demo's rate limit. No answer, a 429 or a 5xx: it can be
// pressed again.
async function runTrial(name) {
  const outcome = await send(name, TRIAL_RUNS[name]);
  if (outcome === null) return;
  stepNode(name).classList.add("done");
  setStatus(outcome.good ? "Done. The result is explained below the button." : "That didn't go as expected: see below the button.");
}

function restart() {
  state = {};
  for (const name of STEP_ORDER) stepNode(name).querySelector(".result").replaceChildren();
  document.getElementById("restart").hidden = true;
  document.getElementById("break").hidden = true;
  for (const name of TRIALS) {
    const node = stepNode(name);
    node.querySelector(".result").replaceChildren();
    node.querySelector(".go").disabled = false;
    node.classList.remove("done");
  }
  unlock(STEP_ORDER[0]);
  setStatus("Ready. Start with step 1.");
}

function lockAll() {
  for (const node of document.querySelectorAll(".step")) {
    node.classList.add("locked");
    node.querySelector(".go").disabled = true;
  }
}

// /health is outside /v1: not rate limited, so waking the server costs the
// visitor none of the demo's 10 requests. 503 = the app is up but its
// database isn't yet (the free database sleeps too): keep trying.
async function wake() {
  const deadline = Date.now() + WAKE_DEADLINE_MS;
  setStatus("Connecting to the server…");
  while (Date.now() < deadline) {
    try {
      const resp = await timedFetch("/health", {});
      if (resp.ok) return true;
      setStatus(WAKING);
    } catch {
      setStatus(WAKING);
    }
    await sleep(5000);
  }
  return false;
}

document.addEventListener("DOMContentLoaded", async () => {
  lockAll();
  if (!KEY) {
    setStatus("The demo is not configured on this server (DEMO_API_KEY is unset).");
    return;
  }
  for (const name of STEP_ORDER) {
    stepNode(name).querySelector(".go").addEventListener("click", () => runStep(name));
  }
  for (const name of TRIALS) {
    stepNode(name).querySelector(".go").addEventListener("click", () => runTrial(name));
  }
  document.getElementById("restart").addEventListener("click", restart);
  if (await wake()) {
    restart();
  } else {
    setStatus("The demo server isn't answering right now. Please reload the page in a few minutes.");
  }
});
