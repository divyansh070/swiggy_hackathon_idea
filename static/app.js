// Meal Credit web app. Plain JS, no build step. Talks to the FastAPI backend on the same origin.
// Student IDs are only used as keys: the UI always shows names.
"use strict";

const state = { students: [], selected: new Set(), lastPlanRequest: null, plan: null, timer: null };

// ---------- helpers ----------

// Build DOM safely: strings become text nodes, never HTML (names are user input).
function h(tag, attrs = {}, ...children) {
  const el = document.createElement(tag);
  for (const [k, v] of Object.entries(attrs)) {
    if (v === false || v == null) continue;
    if (k.startsWith("on")) el.addEventListener(k.slice(2), v);
    else if (k === "class") el.className = v;
    else el.setAttribute(k, v === true ? "" : v);
  }
  for (const c of children.flat()) if (c != null && c !== false) el.append(c instanceof Node ? c : String(c));
  return el;
}

const $ = (sel) => document.querySelector(sel);
const rupees = (n) => "₹" + (Number.isInteger(n) ? n : Number(n).toFixed(2));

class ApiError extends Error {
  constructor(status, detail) {
    super(typeof detail === "object" && detail ? detail.message : String(detail || "Request failed"));
    this.status = status;
    this.code = typeof detail === "object" && detail ? detail.code : null;
    this.detail = detail;
  }
}

async function api(path, body) {
  let res;
  try {
    res = await fetch(path, body === undefined ? {} : {
      method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body),
    });
  } catch {
    throw new ApiError(0, { code: "network", message: "Can't reach the server." });
  }
  const data = await res.json().catch(() => ({}));
  if (!res.ok) throw new ApiError(res.status, data.detail);
  return data;
}

// Friendly text per error code (the API sends a stable code with every error).
const FRIENDLY = {
  cart_not_empty: "Your Swiggy cart already has items. Empty it in the Swiggy app, then try again.",
  no_fit: "Nothing fits that budget. Try a bigger budget, fewer friends, or another dish.",
  plan_expired: "This price is more than 15 minutes old, so it may have changed.",
  shortfall: "Someone can't cover their share right now. Top them up in Wallet, then confirm again.",
  no_balance: "These friends have ₹0. Top up in Wallet, or set a budget.",
  duplicate_name: "There's already a friend with that name.",
  network: "Can't reach the server. Check your connection and try again.",
};
const friendly = (e) => FRIENDLY[e.code] || e.message || "Something went wrong. Please try again.";

let toastTimer;
function toast(msg) {
  const t = $("#toast");
  t.textContent = msg;
  t.hidden = false;
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => (t.hidden = true), 3200);
}

// ---------- navigation ----------

function show(screen) {
  for (const s of document.querySelectorAll(".screen")) s.hidden = s.id !== screen;
  for (const b of document.querySelectorAll(".tabs button")) {
    if (b.dataset.tab === screen) b.setAttribute("aria-current", "page");
    else b.removeAttribute("aria-current");
  }
  if (screen === "insights") loadInsights();
  window.scrollTo(0, 0);
}

for (const b of document.querySelectorAll(".tabs button")) b.addEventListener("click", () => show(b.dataset.tab));

// ---------- wallet ----------

async function loadStudents() {
  state.students = await api("/balances");
  for (const id of [...state.selected]) if (!state.students.some((s) => s.id === id)) state.selected.delete(id);
  renderWallet();
  renderChips();
}

function renderWallet() {
  const list = $("#students");
  list.replaceChildren();
  if (!state.students.length) {
    list.append(h("li", { class: "card hint" }, "No friends yet. Add someone below."));
    return;
  }
  for (const s of state.students) {
    list.append(h("li", { class: "card student" },
      h("div", { class: "top-line" }, h("h3", {}, s.name), h("span", { class: "balance" }, rupees(s.balance))),
      h("div", { class: "chips", role: "group", "aria-label": `Top up ${s.name}` },
        [100, 200, 500].map((amt) => h("button", {
          type: "button", class: "chip amount", "aria-label": `Top up ${s.name} by ₹${amt}`,
          onclick: (ev) => topUp(s, amt, ev.currentTarget),
        }, `+₹${amt}`)))));
  }
}

async function topUp(student, amount, btn) {
  btn.disabled = true;
  try {
    await api("/topup", { student_id: student.id, amount });
    toast(`${student.name} +${rupees(amount)} (simulated)`);
    await loadStudents();
  } catch (e) {
    toast(friendly(e));
  } finally {
    btn.disabled = false;
  }
}

$("#add-student").addEventListener("submit", async (ev) => {
  ev.preventDefault();
  const input = $("#new-name");
  const name = input.value.trim();
  if (!name) return;
  try {
    await api("/students", { name });
    input.value = "";
    toast(`Added ${name}`);
    await loadStudents();
  } catch (e) {
    toast(friendly(e));
  }
});

// ---------- group meal ----------

function renderChips() {
  const box = $("#friend-chips");
  box.replaceChildren();
  if (!state.students.length) box.append(h("p", { class: "hint" }, "Add friends in Wallet first."));
  for (const s of state.students) {
    box.append(h("button", {
      type: "button", class: "chip", "aria-pressed": String(state.selected.has(s.id)),
      onclick: () => {
        state.selected.has(s.id) ? state.selected.delete(s.id) : state.selected.add(s.id);
        renderChips();
      },
    }, s.name));
  }
  const pooled = state.students.filter((s) => state.selected.has(s.id)).reduce((t, s) => t + s.balance, 0);
  $("#pooled").textContent = state.selected.size ? `Pooled balance ${rupees(Math.round(pooled * 100) / 100)}` : "";
}

$("#plan-form").addEventListener("submit", (ev) => {
  ev.preventDefault();
  if (!state.selected.size) {
    toast("Pick at least one friend.");
    return;
  }
  const budget = parseFloat($("#budget").value);
  state.lastPlanRequest = {
    members: [...state.selected],
    query: $("#query").value.trim(),
    veg: $("#veg").checked,
    ...(budget > 0 ? { budget } : {}),
  };
  findMeal();
});

async function findMeal() {
  const btn = $("#find");
  const status = $("#plan-status");
  btn.disabled = true;
  stopTimer();
  $("#plan-card").replaceChildren();
  status.replaceChildren(h("div", { class: "loading" }, h("span", { class: "spinner", "aria-hidden": "true" }),
    "Asking Swiggy for the real bill… this takes a few seconds."));
  try {
    state.plan = await api("/plan", state.lastPlanRequest);
    status.replaceChildren();
    renderPlan(state.plan);
  } catch (e) {
    status.replaceChildren(h("div", { class: "alert" }, friendly(e)));
  } finally {
    btn.disabled = false;
  }
}

function renderPlan(p) {
  const item = p.items[0];
  const fb = p.fee_breakdown;
  const short = !p.check_budget.fits;
  const feeLines = [
    ["GST (5%)", fb.gst], ["Platform fee", fb.platform_fee], ["Packaging", fb.packaging],
    ["Small-cart fee", fb.small_cart_fee], ["Other", fb.other],
  ].filter(([, v]) => v !== 0);

  const card = h("article", { class: "card", "aria-labelledby": "plan-title" },
    h("h3", { id: "plan-title" }, p.restaurant.name),
    h("p", { class: "hint" }, `${item.name} × ${item.quantity}`),
    h("table", { class: "bill" }, h("tbody", {},
      h("tr", {}, h("td", {}, "Food"), h("td", {}, rupees(p.bill.item_total))),
      h("tr", {}, h("td", {}, "GST + platform + packaging"), h("td", {}, rupees(p.bill.taxes_and_charges))),
      feeLines.map(([k, v]) => h("tr", { class: "sub" }, h("td", {}, k), h("td", {}, rupees(v)))),
      h("tr", {}, h("td", {}, "Delivery"), h("td", {}, p.bill.delivery_charge ? rupees(p.bill.delivery_charge) : "Free")),
      h("tr", { class: "total" }, h("td", {}, "To pay"), h("td", {}, rupees(p.bill.to_pay))))),
    h("p", { class: "hint" }, "Totals are Swiggy's real bill. The GST / platform / packaging split is our estimate."),
    p.saving_per_person > 0 &&
      h("p", { class: "save" }, `You save ${rupees(p.saving_per_person)} each vs ordering alone`),
    h("h3", {}, "Split"),
    h("ul", { class: "people" }, p.members.map((m) => h("li", { class: m.shortfall > 0 ? "short" : "" },
      h("span", {}, h("strong", {}, m.name), " pays ", rupees(m.share)),
      h("span", { class: "after" }, m.shortfall > 0
        ? `short by ${rupees(m.shortfall)}`
        : `${rupees(m.balance_after)} left`)))),
    short && h("p", { class: "alert" },
      `Short by ${rupees(p.check_budget.total_shortfall)} in total. Top up in Wallet, or pick a cheaper meal.`),
    h("p", { class: "timer", id: "plan-timer" }),
    h("button", { type: "button", class: "btn wide", id: "confirm", disabled: short, onclick: confirmPlan },
      "Confirm (simulated)"));
  $("#plan-card").replaceChildren(card);
  startTimer(p.expires_at);
}

function startTimer(expiresAt) {
  const end = new Date(expiresAt).getTime();
  const tick = () => {
    const left = Math.max(0, Math.round((end - Date.now()) / 1000));
    const el = $("#plan-timer");
    if (!el) return stopTimer();
    if (left === 0) {
      stopTimer();
      showExpired();
      return;
    }
    el.textContent = `Price held for ${Math.floor(left / 60)}:${String(left % 60).padStart(2, "0")}`;
  };
  tick();
  state.timer = setInterval(tick, 1000);
}

function stopTimer() {
  clearInterval(state.timer);
  state.timer = null;
}

function showExpired() {
  const btn = $("#confirm");
  if (btn) btn.disabled = true;
  const timer = $("#plan-timer");
  const box = h("div", { class: "alert" }, FRIENDLY.plan_expired,
    h("button", { type: "button", class: "btn ghost wide", onclick: findMeal }, "Refresh price"));
  timer ? timer.replaceWith(box) : $("#plan-status").replaceChildren(box);
}

async function confirmPlan(ev) {
  const btn = ev.currentTarget;
  btn.disabled = true;
  try {
    const order = await api(`/confirm/${state.plan.plan_id}`, {});
    stopTimer();
    await loadStudents();
    renderReceipt(order);
    show("receipt");
  } catch (e) {
    if (e.code === "plan_expired") {
      stopTimer();
      showExpired();
    } else {
      $("#plan-status").replaceChildren(h("div", { class: "alert" }, friendly(e)));
      btn.disabled = false;
    }
  }
}

// ---------- receipt ----------

function renderReceipt(o) {
  const name = (id) => (state.students.find((s) => s.id === id) || {}).name || "Friend";
  const balance = (id) => (state.students.find((s) => s.id === id) || {}).balance;
  const item = o.items[0];
  $("#receipt-body").replaceChildren(h("article", { class: "card" },
    h("h3", {}, o.restaurant.name),
    h("p", { class: "hint" }, `${item.name} × ${item.quantity} · ${new Date(o.ts).toLocaleString()}`),
    h("table", { class: "bill" }, h("tbody", {},
      h("tr", {}, h("td", {}, "Food"), h("td", {}, rupees(o.bill.item_total))),
      h("tr", {}, h("td", {}, "GST + platform + packaging"), h("td", {}, rupees(o.bill.taxes_and_charges))),
      h("tr", {}, h("td", {}, "Delivery"), h("td", {}, o.bill.delivery_charge ? rupees(o.bill.delivery_charge) : "Free")),
      h("tr", { class: "total" }, h("td", {}, "Total"), h("td", {}, rupees(o.bill.to_pay))))),
    h("ul", { class: "people" }, Object.entries(o.splits).map(([id, amt]) => h("li", {},
      h("span", {}, h("strong", {}, name(Number(id))), " paid ", rupees(amt)),
      h("span", { class: "after" }, `${rupees(balance(Number(id)))} left`)))),
    h("p", { class: "hint" }, "Budget envelopes were debited. Nothing was ordered or paid on Swiggy.")));
}

$("#receipt-done").addEventListener("click", () => {
  state.plan = null;
  $("#plan-card").replaceChildren();
  show("wallet");
});

// ---------- insights ----------

function barChart(rows) {
  // rows: [{label, value}] -> plain SVG bar chart, values labelled on the bars
  const W = 320, H = 180, pad = { l: 8, r: 8, t: 22, b: 34 };
  const max = Math.max(...rows.map((r) => r.value), 1);
  const bw = (W - pad.l - pad.r) / rows.length;
  const svg = document.createElementNS("http://www.w3.org/2000/svg", "svg");
  svg.setAttribute("viewBox", `0 0 ${W} ${H}`);
  svg.setAttribute("class", "bars");
  svg.setAttribute("role", "img");
  svg.setAttribute("aria-label", "Fees per person by party size: " +
    rows.map((r) => `${r.label}, ${rupees(r.value)}`).join("; "));
  const add = (tag, attrs, text) => {
    const el = document.createElementNS(svg.namespaceURI, tag);
    for (const [k, v] of Object.entries(attrs)) el.setAttribute(k, v);
    if (text != null) el.textContent = text;
    svg.append(el);
  };
  add("line", { class: "axis", x1: pad.l, x2: W - pad.r, y1: H - pad.b, y2: H - pad.b });
  rows.forEach((r, i) => {
    const bh = ((H - pad.t - pad.b) * r.value) / max;
    const x = pad.l + i * bw + bw * 0.2;
    const y = H - pad.b - bh;
    add("rect", { class: "bar", x, y, width: bw * 0.6, height: bh, rx: 4 });
    add("text", { x: x + bw * 0.3, y: y - 6, "text-anchor": "middle" }, rupees(r.value));
    add("text", { x: x + bw * 0.3, y: H - pad.b + 18, "text-anchor": "middle" }, r.label);
  });
  return svg;
}

async function loadInsights() {
  const body = $("#insights-body");
  body.replaceChildren(h("div", { class: "loading" }, h("span", { class: "spinner", "aria-hidden": "true" }), "Loading…"));
  try {
    const m = await api("/metrics");
    const sizes = Object.entries(m.avg_fees_per_person_by_party_size)
      .map(([n, v]) => ({ label: n === "1" ? "Solo" : `${n} people`, value: v.avg_fees_per_person }));
    const pct = (x) => (x == null ? "—" : `${Math.round(x * 100)}%`);
    body.replaceChildren(
      h("div", { class: "stats" },
        h("div", { class: "card stat hero" },
          h("div", { class: "num" }, rupees(m.fees_saved_by_pooling.total)),
          h("div", { class: "lbl" }, "Fees saved by ordering together")),
        h("div", { class: "card stat" }, h("div", { class: "num" }, pct(m.redemption_rate)),
          h("div", { class: "lbl" }, "Redemption rate (spent ÷ topped up)")),
        h("div", { class: "card stat" }, h("div", { class: "num" }, rupees(m.unused_balance)),
          h("div", { class: "lbl" }, "Unused balance"))),
      h("div", { class: "card" }, h("h3", {}, "Fees per person by party size"),
        sizes.length ? barChart(sizes) : h("p", { class: "hint" }, "No confirmed meals yet."),
        h("p", { class: "hint" }, "Fees = everything on the bill beyond the food.")),
    );
  } catch (e) {
    body.replaceChildren(h("div", { class: "alert" }, friendly(e)));
  }
}

// ---------- start ----------

loadStudents().catch((e) => toast(friendly(e)));
