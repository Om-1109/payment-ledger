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

const STEP_ORDER = ["customer", "authorize", "capture", "refund", "ledger"];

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

  const resp = await fetch(path, {
    method,
    headers,
    body: body !== undefined ? JSON.stringify(body) : undefined,
    cache: "no-store",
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

  return { ok: resp.ok, status: resp.status, headers: resp.headers, json, requestText, responseText };
}

// A refusal in one plain sentence, from the API's {"error": {code, message}}.
function refusal(result) {
  const error = result.json && result.json.error;
  if (error) return `Refused (HTTP ${result.status}, ${error.code}): ${error.message}`;
  return `Something went wrong (HTTP ${result.status}).`;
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
    state.authorizeKey = crypto.randomUUID();
    state.authorizeBody = { customer_id: state.customerId, amount_paise: AUTHORIZE_PAISE };
    const r = await call("POST", "/v1/payments", {
      body: state.authorizeBody,
      idempotencyKey: state.authorizeKey,
    });
    if (!r.ok) return { r, said: refusal(r) };
    state.paymentId = r.json.id;
    return {
      r,
      said: `Payment authorized for ${rupees(r.json.amount_paise)}. No money has moved yet, so the ledger is still empty.`,
    };
  },

  async capture() {
    const r = await call("POST", `/v1/payments/${state.paymentId}/capture`, {
      idempotencyKey: crypto.randomUUID(),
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
      idempotencyKey: crypto.randomUUID(),
    });
    if (!r.ok) return { r, said: refusal(r) };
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

// ------------------------------------------------------------------ the page

function stepNode(name) {
  return document.querySelector(`.step[data-step="${name}"]`);
}

function render(name, { r, said, extra }) {
  const result = stepNode(name).querySelector(".result");
  result.replaceChildren();
  result.append(el("p", { class: `said ${r.ok ? "ok" : "bad"}` }, said));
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

async function runStep(name) {
  const button = stepNode(name).querySelector(".go");
  button.disabled = true;
  setStatus("Sending…");
  let outcome;
  try {
    outcome = await STEPS[name]();
  } catch {
    setStatus("Couldn't reach the server. Check your connection and press the button again.");
    button.disabled = false;
    return;
  }
  render(name, outcome);
  if (outcome.r.ok) {
    const next = STEP_ORDER[STEP_ORDER.indexOf(name) + 1] ?? null;
    unlock(next);
    setStatus(next ? "Done. Next step below." : "Done: that's the whole flow.");
    document.getElementById("restart").hidden = false;
  } else {
    setStatus("The server refused that request. See the step for why.");
    button.disabled = false;
  }
}

function restart() {
  state = {};
  for (const name of STEP_ORDER) stepNode(name).querySelector(".result").replaceChildren();
  document.getElementById("restart").hidden = true;
  unlock(STEP_ORDER[0]);
  setStatus("Ready. Start with step 1.");
}

document.addEventListener("DOMContentLoaded", () => {
  if (!KEY) {
    setStatus("The demo is not configured on this server (DEMO_API_KEY is unset).");
    for (const node of document.querySelectorAll(".step")) {
      node.classList.add("locked");
      node.querySelector(".go").disabled = true;
    }
    return;
  }
  for (const name of STEP_ORDER) {
    stepNode(name).querySelector(".go").addEventListener("click", () => runStep(name));
  }
  document.getElementById("restart").addEventListener("click", restart);
  restart();
});
