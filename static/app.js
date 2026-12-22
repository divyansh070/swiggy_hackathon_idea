// HostelPool web app. Plain JS, no build step. Talks to the FastAPI backend on the same origin.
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

async function api(path, body, method = "POST") {
  let res;
  try {
    res = await fetch(path, body === undefined ? {} : {
      method, headers: { "Content-Type": "application/json" }, body: JSON.stringify(body),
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
  no_restaurant_fits: "No open restaurant has a dish within everyone's cap. Raise a cap or try another dish.",
  plan_expired: "This price is more than 15 minutes old, so it may have changed.",
  shortfall: "Someone can't cover their share right now. Top them up in Pocket, then confirm again.",
  no_balance: "These friends have ₹0. Top up their Pockets, or set a budget.",
  unknown_gate: "That gate isn't set up yet.",
  price_changed: "Swiggy's price or stock changed. Find the meal again to see the new price.",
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
  const [pockets, cfg] = await Promise.all([api("/pockets"), state.cfg ? state.cfg : api("/config")]);
  state.cfg = cfg;
  state.students = pockets;
  for (const id of [...state.selected]) if (!state.students.some((s) => s.id === id)) state.selected.delete(id);
  renderWallet();
  renderChips();
}

const meals = (n) => `≈ ${n} ${n === 1 ? "meal" : "meals"}`;

function renderWallet() {
  const total = Math.round(state.students.reduce((t, s) => t + s.balance, 0) * 100) / 100;
  const typical = state.cfg.typical_meal_cost;
  $("#wallet-total").replaceChildren(
    h("div", { class: "num" }, rupees(total)),
    h("div", { class: "lbl" }, `In ${state.students.length} ${state.students.length === 1 ? "Pocket" : "Pockets"} · ` +
      `a typical meal is ${rupees(typical)} (median real Swiggy bill per person)`));
  const list = $("#students");
  list.replaceChildren();
  if (!state.students.length) {
    list.append(h("li", { class: "card hint" }, "No hostelmates yet. Add someone below."));
    return;
  }
  for (const s of state.students) {
    const presets = state.cfg.pocket_presets;
    list.append(h("li", { class: "card student" },
      h("div", { class: "top-line" }, h("h3", {}, s.name), h("span", { class: "balance" }, rupees(s.balance))),
      h("div", { class: "meta" }, h("span", { class: "meals" }, `${rupees(s.balance)} left ${meals(s.meals_left)}`),
        ` · weekly ${s.weekly_amount ? rupees(s.weekly_amount) : "not set"}`, s.gate ? ` · ${s.gate}` : ""),
      h("div", { class: "chips", role: "group", "aria-label": `Weekly Pocket for ${s.name}` },
        presets.map((amt) => h("button", {
          type: "button", class: "chip", "aria-pressed": String(s.weekly_amount === amt),
          onclick: () => setWeekly(s, amt),
        }, `₹${amt}/wk`)),
        h("button", { type: "button", class: "chip", onclick: () => {
          const v = parseFloat(prompt(`Weekly Pocket for ${s.name} (₹)`, s.weekly_amount || ""));
          if (v >= 0) setWeekly(s, v);
        } }, "Custom")),
      h("div", { class: "row" },
        h("button", { type: "button", class: "btn", onclick: () => openUpi(s, s.weekly_amount || presets[0]) },
          "Top up"),
        !s.gate && state.cfg.gates.length > 0 && h("button", { type: "button", class: "btn ghost",
          onclick: () => setGate(s, state.cfg.gates[0]) }, `Set gate: ${state.cfg.gates[0]}`))));
  }
}

async function setWeekly(student, amount) {
  try {
    await api(`/pockets/${student.id}`, { weekly_amount: amount }, "PUT");
    await loadStudents();
  } catch (e) {
    toast(friendly(e));
  }
}

async function setGate(student, gate) {
  try {
    await api(`/pockets/${student.id}`, { gate }, "PUT");
    await loadStudents();
  } catch (e) {
    toast(friendly(e));
  }
}

function openUpi(student, amount) {
  const dlg = $("#upi");
  $("#upi-who").textContent = `To ${student.name}'s Pocket`;
  $("#upi-amount").value = amount;
  dlg.onclose = async () => {
    if (dlg.returnValue !== "pay") return;
    const amt = parseFloat($("#upi-amount").value);
    try {
      await api("/topup", { student_id: student.id, amount: amt, method: "upi" });
      toast(`${student.name} +${rupees(amt)} (UPI · simulated)`);
      await loadStudents();
    } catch (e) {
      toast(friendly(e));
    }
  };
  dlg.returnValue = "";
  dlg.showModal();
}

$("#add-student").addEventListener("submit", async (ev) => {
  ev.preventDefault();
  const input = $("#new-name");
  const name = input.value.trim();
  if (!name) return;
  try {
    await api("/students", { name, gate: state.cfg.gates[0] });
    input.value = "";
    toast(`Added ${name}`);
    await loadStudents();
  } catch (e) {
    toast(friendly(e));
  }
});

// ---------- pool captain ----------

state.order = [];  // selection order: first picked = anchor
state.caps = {};

function renderChips() {
  const box = $("#friend-chips");
  box.replaceChildren();
  if (!state.students.length) box.append(h("p", { class: "hint" }, "Add hostelmates in Pocket first."));
  state.order = state.order.filter((id) => state.selected.has(id));
  for (const s of state.students) {
    box.append(h("button", {
      type: "button", class: "chip", "aria-pressed": String(state.selected.has(s.id)),
      onclick: () => {
        if (state.selected.has(s.id)) state.selected.delete(s.id);
        else { state.selected.add(s.id); state.order.push(s.id); }
        renderChips();
      },
    }, s.name));
  }
  const caps = $("#caps");
  caps.replaceChildren(...state.order.map((id, i) => {
    const s = state.students.find((x) => x.id === id);
    return h("label", { for: `cap-${id}` }, `${s.name}${i === 0 ? " (anchor)" : ""} · cap ₹`,
      h("input", { id: `cap-${id}`, type: "number", inputmode: "numeric", min: "1", max: "2000", step: "1",
        placeholder: "from ask", value: state.caps[id] ?? "",
        oninput: (ev) => { state.caps[id] = ev.target.value; } }));
  }));
}

$("#plan-form").addEventListener("submit", (ev) => {
  ev.preventDefault();
  if (!state.order.length) {
    toast("Pick at least one hostelmate.");
    return;
  }
  state.lastPlanRequest = {
    members: state.order.map((id) => {
      const cap = parseFloat(state.caps[id]);
      return cap > 0 ? { id, cap } : { id };
    }),
    text: $("#query").value.trim(),
    same_dish: $("#same-dish").checked,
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
    "Captain is building the cart on Swiggy for the real bill…"));
  try {
    state.plan = await api("/captain", state.lastPlanRequest);
    status.replaceChildren();
    renderPlan(state.plan);
  } catch (e) {
    status.replaceChildren(h("div", { class: "alert" }, friendly(e)));
  } finally {
    btn.disabled = false;
  }
}

const live = () => h("span", { class: "tag live" }, "Live from Swiggy");
const proposed = () => h("span", { class: "tag proposed" }, "Proposed");
const sim = (t = "Simulated") => h("span", { class: "tag sim" }, t);
const CHECK_NAMES = { items: "items", item_total: "item total", to_pay: "to pay", split: "split", flushed: "cart emptied" };

function billTable(b, before) {
  return h("table", { class: "bill" }, h("tbody", {},
    h("tr", {}, h("td", {}, "Food"), h("td", {}, rupees(b.item_total))),
    h("tr", {}, h("td", {}, "Taxes & charges"), h("td", {}, rupees(b.taxes_and_charges))),
    h("tr", {}, h("td", {}, "Delivery (Swiggy, real)"), h("td", {}, b.delivery_charge ? rupees(b.delivery_charge) : "Free")),
    b.discount > 0 && h("tr", {}, h("td", {}, "Coupon"), h("td", {}, "−" + rupees(b.discount))),
    before && before.to_pay !== b.to_pay && h("tr", { class: "sub" }, h("td", {}, "Before coupon"), h("td", {}, rupees(before.to_pay))),
    h("tr", { class: "total" }, h("td", {}, "To pay"), h("td", {}, rupees(b.to_pay)))));
}

function renderPlan(p) {
  const short = p.members.some((m) => m.short > 0);
  const card = h("article", { class: "card", "aria-labelledby": "plan-title" },
    h("h3", { id: "plan-title" }, p.restaurant.name, p.rating ? ` · ★ ${p.rating}` : ""),
    p.join_pool && h("p", { class: "save" }, `An open pool already exists here (code ${p.join_pool.code}). Join it instead!`),
    h("p", { class: "hint" }, "Real bill ", live()),
    billTable(p.bill, p.bill_before_coupon),
    h("p", { class: p.coupon ? "save" : "hint" }, p.coupon_line, p.coupon ? " " : "", p.coupon && live()),
    h("h3", {}, "Who pays what"),
    h("ul", { class: "people" }, p.members.map((m) => h("li", { class: m.short > 0 ? "short" : "" },
      h("span", {}, h("strong", {}, m.name), " pays ", rupees(m.share),
        h("span", { class: "dish" }, `${m.dish} · ${rupees(m.price)}${m.cap ? ` (cap ₹${m.cap})` : ""}`)),
      h("span", { class: "after" }, m.short > 0 ? `short by ${rupees(m.short)}`
        : `${rupees(m.balance_after)} left · saves ${rupees(m.saving_vs_solo)}`)))),
    h("p", { class: "hint" }, "Share = own dish + equal part of taxes/delivery − coupon (pro rata). ",
      "“Saves” compares with ordering the same dish alone (fee model C estimate)."),
    h("div", { class: "checks", "aria-label": "Accuracy checks on this live cart" },
      Object.entries(CHECK_NAMES).map(([k, label]) => h("span", {}, `${p.accuracy[k] ? "✅" : "❌"} ${label}`))),
    p.alternatives.length > 0 && h("details", {}, h("summary", {}, "Other restaurants that fit"),
      h("ul", { class: "alts" }, p.alternatives.map((a) => h("li", {},
        `${a.restaurant.name}: ≈${rupees(a.est_to_pay)} (estimate) · ${a.dishes.join(", ")}`)))),
    short && h("p", { class: "alert" }, "Someone's Pocket is short. Top them up, or lower their cap."),
    h("p", { class: "timer", id: "plan-timer" }),
    h("div", { id: "plan-actions" },
      h("button", { type: "button", class: "btn wide", id: "confirm", disabled: short, onclick: confirmPlan },
        "Confirm (simulated)")));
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
  $("#receipt-body").replaceChildren(h("article", { class: "card" },
    h("h3", {}, o.restaurant.name),
    h("p", { class: "hint" }, `${o.items.map((i) => `${i.name} × ${i.quantity}`).join(", ")} · ${new Date(o.ts).toLocaleString()}`),
    h("table", { class: "bill" }, h("tbody", {},
      h("tr", {}, h("td", {}, "Food"), h("td", {}, rupees(o.bill.item_total))),
      h("tr", {}, h("td", {}, "Taxes & charges"), h("td", {}, rupees(o.bill.taxes_and_charges))),
      h("tr", {}, h("td", {}, "Delivery"), h("td", {}, o.bill.delivery_charge ? rupees(o.bill.delivery_charge) : "Free")),
      o.bill.discount > 0 && h("tr", {}, h("td", {}, "Coupon"), h("td", {}, "−" + rupees(o.bill.discount))),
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

function barChart(series) {
  // series: [{name, cls, values: {partySize: rupees}}] -> grouped bars in plain SVG.
  const sizes = [...new Set(series.flatMap((se) => Object.keys(se.values)))].map(Number).sort((a, b) => a - b);
  const W = 320, H = 190, pad = { l: 6, r: 6, t: 22, b: 30 };
  const max = Math.max(1, ...series.flatMap((se) => Object.values(se.values)));
  const group = (W - pad.l - pad.r) / sizes.length;
  const bw = (group * 0.7) / series.length;
  const svg = document.createElementNS("http://www.w3.org/2000/svg", "svg");
  svg.setAttribute("viewBox", `0 0 ${W} ${H}`);
  svg.setAttribute("class", "bars");
  svg.setAttribute("role", "img");
  svg.setAttribute("aria-label", "Fees per person by party size. " + series.map((se) =>
    `${se.name}: ` + sizes.filter((n) => n in se.values).map((n) => `${partyLabel(n)} ${rupees(se.values[n])}`).join(", ")
  ).join(". "));
  const add = (tag, attrs, text) => {
    const el = document.createElementNS(svg.namespaceURI, tag);
    for (const [k, v] of Object.entries(attrs)) el.setAttribute(k, v);
    if (text != null) el.textContent = text;
    svg.append(el);
  };
  add("line", { class: "axis", x1: pad.l, x2: W - pad.r, y1: H - pad.b, y2: H - pad.b });
  sizes.forEach((n, gi) => {
    const gx = pad.l + gi * group + group * 0.15;
    series.forEach((se, si) => {
      if (!(n in se.values)) return;
      const v = se.values[n];
      const bh = ((H - pad.t - pad.b) * v) / max;
      const x = gx + si * bw;
      add("rect", { class: `bar ${se.cls}`, x, y: H - pad.b - bh, width: bw - 2, height: bh, rx: 4 });
      add("text", { x: x + bw / 2 - 1, y: H - pad.b - bh - 6, "text-anchor": "middle" }, "₹" + Math.round(v));
    });
    add("text", { x: pad.l + gi * group + group / 2, y: H - pad.b + 18, "text-anchor": "middle" }, partyLabel(n));
  });
  return svg;
}

const partyLabel = (n) => (n === 1 ? "Solo" : `${n} people`);
const perSize = (obj) => Object.fromEntries(Object.entries(obj).map(([n, v]) => [n, v.avg_fees_per_person]));

async function loadInsights() {
  const body = $("#insights-body");
  body.replaceChildren(h("div", { class: "loading" }, h("span", { class: "spinner", "aria-hidden": "true" }), "Loading…"));
  try {
    const m = await api("/metrics");
    const series = [
      { name: "From real Swiggy bills", cls: "", values: perSize(m.real_bills.by_party_size) },
      { name: "HostelPool orders", cls: "alt", values: perSize(m.avg_fees_per_person_by_party_size) },
    ].filter((se) => Object.keys(se.values).length);
    const times = m.real_bills.headline_times;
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
      h("div", { class: "card" },
        h("p", { class: "headline" }, times ? `Eat together, pay up to ${times}× less in fees` : "Fees per person by party size"),
        series.length ? barChart(series) : h("p", { class: "hint" }, "No bills yet."),
        series.length > 0 && h("p", { class: "legend" },
          series.map((se) => h("span", { class: se.cls }, se.name))),
        h("p", { class: "hint" }, "Fees per person = everything on the bill beyond the food (GST, platform fee, " +
          "packaging, delivery), split evenly. Real bills were read from Swiggy; no orders were placed.")),
    );
  } catch (e) {
    body.replaceChildren(h("div", { class: "alert" }, friendly(e)));
  }
}

// ---------- start ----------

loadStudents().catch((e) => toast(friendly(e)));
