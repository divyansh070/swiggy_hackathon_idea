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
  pocket_short: "That Pocket can't cover this meal. Top it up first.",
  pockets_short: "Someone's Pocket can't cover their share. Top them up, or pay by UPI/COD (simulated).",
  over_cap: "That dish is over the cap.",
  pool_closed: "This pool isn't taking that action any more.",
  not_at_gate: "The bag isn't at the gate yet.",
  anchor_out_of_stock: "The anchor's dish sold out. Cancel this pool or start a new one.",
  dish_not_found: "That dish isn't available right now.",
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
  if (screen === "pool") renderPool();
  if (screen === "meal") loadNearby();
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
const proposed = (t = "Proposed") => h("span", { class: "tag proposed" }, t);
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

function nearbyCard(np) {
  return h("div", { class: "card nearby" }, h("p", { class: "headline" }, np.text),
    h("p", { class: "hint" }, `${np.restaurant} · pool ${np.code}`),
    h("button", { type: "button", class: "btn wide", onclick: () => openPool(np.code) }, "Join pool"));
}

async function loadNearby() {
  try {
    const pools = await api("/pools", undefined, "GET");
    $("#nearby").replaceChildren(...pools.slice(0, 1).map(nearbyCard));
  } catch { $("#nearby").replaceChildren(); }
}

function renderPlan(p) {
  const short = p.members.some((m) => m.short > 0);
  const card = h("article", { class: "card", "aria-labelledby": "plan-title" },
    h("h3", { id: "plan-title" }, p.restaurant.name, p.rating ? ` · ★ ${p.rating}` : ""),
    p.join_pool && nearbyCard(p.join_pool),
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
    h("div", { id: "plan-actions", class: "actions" },
      h("button", { type: "button", class: "btn", id: "start-pool", onclick: startPool },
        `Start a pool as ${p.members[0].name}`),
      h("button", { type: "button", class: "btn ghost", id: "confirm", disabled: short, onclick: confirmPlan },
        "Order now without a pool (simulated)")));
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

async function startPool(ev) {
  const btn = ev.currentTarget;
  btn.disabled = true;
  try {
    const p = await api("/pools", { plan_id: state.plan.plan_id });
    stopTimer();
    $("#pool-code").value = p.code;
    history.replaceState(null, "", `/p/${p.code}`);
    await openPool(p.code);
  } catch (e) {
    $("#plan-status").replaceChildren(h("div", { class: "alert" }, friendly(e)));
    btn.disabled = false;
  }
}

// ---------- anchor pools ----------

state.pool = null;
state.poll = null;
state.lockTried = null;

function stopPoll() {
  clearInterval(state.poll);
  state.poll = null;
}

async function openPool(code, quiet = false) {
  if (!code) return;
  try {
    state.pool = await api(`/pools/${encodeURIComponent(code.toUpperCase())}`);
    if (!quiet) show("pool");
    renderPool();
    stopPoll();
    if (["OPEN", "EXPIRED_UNDERFILLED", "RESOLVED", "CHECKED_OUT"].includes(state.pool.status)) {
      state.poll = setInterval(refreshPool, 2000);
    }
  } catch (e) {
    $("#pool-status").replaceChildren(h("div", { class: "alert" }, friendly(e)));
  }
}

async function refreshPool() {
  if (!state.pool || $("#pool").hidden) return;
  try {
    const p = await api(`/pools/${state.pool.code}`);
    const changed = JSON.stringify(p) !== JSON.stringify(state.pool);
    state.pool = p;
    if (changed) renderPool();
    if (p.lock_due && state.lockTried !== p.code && p.members.length >= 3) {  // timer ended full: lock now
      state.lockTried = p.code;
      lockPool(false);
    }
    const trackingDone = p.status === "CHECKED_OUT" && p.tracking && p.tracking.status === "AT_GATE";
    if (!["OPEN", "EXPIRED_UNDERFILLED", "RESOLVED", "CHECKED_OUT"].includes(p.status) || trackingDone) stopPoll();
  } catch { /* keep the last view; next tick retries */ }
}

$("#pool-open").addEventListener("submit", (ev) => {
  ev.preventDefault();
  openPool($("#pool-code").value.trim());
});

const mmss = (s) => `${Math.floor(s / 60)}:${String(s % 60).padStart(2, "0")}`;
const STATUS_TEXT = {
  OPEN: "Open", LOCKED: "Locked", CHECKED_OUT: "Checked out (simulated)", EXPIRED_UNDERFILLED: "Timer ended · underfilled",
  RESOLVED: "Resolved", CANCELLED: "Cancelled", KITCHEN_CANCELLED: "Kitchen cancelled",
};

async function poolAction(path, body, okMsg) {
  try {
    state.pool = await api(`/pools/${state.pool.code}/${path}`, body);
    if (okMsg) toast(okMsg);
    renderPool();
    await loadStudents();
    return state.pool;
  } catch (e) {
    $("#pool-status").replaceChildren(h("div", { class: "alert" }, friendly(e)));
    return null;
  }
}

async function lockPool(accept) {
  const status = $("#pool-status");
  status.replaceChildren(h("div", { class: "loading" }, h("span", { class: "spinner", "aria-hidden": "true" }),
    "Re-checking the cart on Swiggy (real bill, live coupons)…"));
  try {
    const r = await api(`/pools/${state.pool.code}/lock`, { student_id: state.pool.anchor_id, accept_changes: accept });
    state.pool = r;
    status.replaceChildren(...(r.removed || []).map((m) =>
      h("div", { class: "alert" }, `${m.name}'s ${m.dish} sold out: removed, ${m.refund}.`)));
    stopPoll();
    renderPool();
    await loadStudents();
  } catch (e) {
    if (e.code === "needs_reconfirm") {
      const d = e.detail;
      status.replaceChildren(h("div", { class: "alert" }, "Swiggy's prices changed since people joined:",
        h("ul", {}, d.changes.map((c) => h("li", {}, `${c.name}: ${c.dish} ${rupees(c.was)} → ${rupees(c.now)}`))),
        h("button", { type: "button", class: "btn wide", onclick: () => lockPool(true) }, "Accept new prices and lock")));
    } else {
      status.replaceChildren(h("div", { class: "alert" }, friendly(e)));
    }
  }
}

async function renderJoin(p, box) {
  const inside = new Set(p.members.map((m) => m.student_id));
  const people = state.students.filter((s) => !inside.has(s.id));
  if (!people.length) return;
  const who = h("select", { id: "join-who", "aria-label": "Who is joining" },
    people.map((s) => h("option", { value: s.id }, `${s.name} · ${rupees(s.balance)}`)));
  const cap = h("input", { id: "join-cap", type: "number", min: "1", max: "2000", placeholder: "Cap ₹ (optional)",
    inputmode: "numeric", "aria-label": "Cap in rupees" });
  const dish = h("select", { id: "join-dish", "aria-label": "Dish" }, h("option", {}, "Loading menu…"));
  const loadMenu = async () => {
    try {
      const c = parseFloat(cap.value);
      const items = await api(`/pools/${p.code}/menu${c > 0 ? `?cap=${c}` : ""}`);
      dish.replaceChildren(...(items.length ? items.map((d) => h("option", { value: d.menu_item_id },
        `${d.isVeg ? "🟢" : "🔴"} ${d.name} · ${rupees(d.price)}`)) : [h("option", { value: "" }, "Nothing within that cap")]));
    } catch (e) {
      dish.replaceChildren(h("option", { value: "" }, friendly(e)));
    }
  };
  cap.addEventListener("change", loadMenu);
  box.append(h("form", { class: "card", onsubmit: async (ev) => {
    ev.preventDefault();
    if (!dish.value) return;
    const c = parseFloat(cap.value);
    await poolAction("join", { student_id: Number(who.value), menu_item_id: dish.value, ...(c > 0 ? { cap: c } : {}) },
      "Joined the pool");
  } }, h("h3", {}, "Add a hostelmate"), who, h("div", { class: "row", style: "margin-top:8px" }, cap), dish,
    h("button", { type: "submit", class: "btn wide" }, "Join pool")));
  loadMenu();
}

function renderPool() {
  const p = state.pool;
  const box = $("#pool-body");
  if (!p) return box.replaceChildren(h("p", { class: "hint" }, "Start a pool from the Captain, or open one by code."));
  const anchor = p.members.find((m) => m.anchor);
  const f = p.fee_ladder;
  const locked = !!p.bill;
  const actions = h("div", { class: "actions" });
  if (p.joins_open && p.demo_mode) actions.append(h("button", { type: "button", class: "btn ghost",
    onclick: () => poolAction("simulate-join", {}, "A hostelmate joined (demo)") }, "Simulate a hostelmate joining"));
  if (p.can_lock) actions.append(h("button", { type: "button", class: "btn", onclick: () => lockPool(false) },
    `Lock pool as ${anchor ? anchor.name : "anchor"}`));
  if (p.status === "EXPIRED_UNDERFILLED") {
    actions.append(h("p", { class: "hint" }, `Fewer than 3 joined. ${anchor ? anchor.name : "Anchor"}, choose:`),
      h("button", { type: "button", class: "btn", onclick: () => poolAction("resolve", { student_id: p.anchor_id, choice: "pay_split_fee" }) },
        "Go ahead, split the fee"),
      h("button", { type: "button", class: "btn ghost", onclick: async () => {
        const r = await poolAction("resolve", { student_id: p.anchor_id, choice: "roll" });
        if (r && r.rolled_to) openPool(r.rolled_to);
      } }, "Roll to the next slot"),
      h("button", { type: "button", class: "btn ghost", onclick: () => poolAction("resolve", { student_id: p.anchor_id, choice: "cancel" }) },
        "Cancel at ₹0"));
  }
  if (p.status === "LOCKED") actions.append(h("button", { type: "button", class: "btn", id: "checkout-btn",
    onclick: () => openCheckout(p) }, "Pay from Pocket"));
  if (["OPEN", "EXPIRED_UNDERFILLED", "LOCKED"].includes(p.status)) actions.append(h("button", { type: "button",
    class: "btn ghost", onclick: () => poolAction("cancel", { student_id: p.anchor_id }, "Pool cancelled") }, "Cancel pool"));

  box.replaceChildren(h("article", { class: "card" },
    h("div", { class: "row between" }, h("span", { class: "status" }, STATUS_TEXT[p.status] || p.status),
      h("span", { class: "hint" }, `Code ${p.code} · ${p.slot.replace("_", " ")}`)),
    h("h3", {}, p.restaurant.name),
    h("p", { class: "meta" }, `Pickup: ${p.gate || "gate not set"}`),
    p.stock_check.at_open && h("p", { class: "hint" }, "Stock checked with Swiggy before the pool opened ", live(),
      p.stock_check.sold_out_at_open.length ? ` — sold out, not invited: ${p.stock_check.sold_out_at_open.join(", ")}.` : ""),
    p.status === "OPEN" && h("div", {}, h("div", { class: "countdown", id: "pool-timer" }, mmss(p.seconds_left)),
      h("div", { class: "hint" }, p.joins_open ? "left to join" : "timer ended")),
    h("h3", {}, locked ? `Pool locked: ${p.members.length}` : `${p.members.length} in`),
    h("ul", { class: "people" }, p.members.map((m) => h("li", {},
      h("span", {}, h("strong", {}, m.name), m.anchor ? " (anchor)" : "", h("span", { class: "dish" }, `${m.dish} · ${rupees(m.price)}`)),
      h("span", { class: "after" }, locked ? `pays ${rupees(m.share)}` : `≈ ${rupees(m.est_share)}`)))),
    locked ? [h("p", { class: "hint" }, "Real bill ", live()), billTable(p.bill),
      h("p", { class: p.coupon ? "save" : "hint" }, p.coupon ? `${p.coupon.code}: −${rupees(p.coupon.discount)} ` : "No live coupon applies", p.coupon && live())]
      : h("p", { class: "hint" }, `Estimated total ≈ ${rupees(p.estimate.to_pay)} (fee model). The real bill is read from Swiggy at lock.`),
    h("h3", {}, "Delivery fee ", proposed()),
    h("div", { class: "ladder", role: "list", "aria-label": "Proposed falling delivery fee" },
      f.ladder.map((st) => h("span", { role: "listitem", class: st.current ? "on" : "" },
        `${st.size}${st.plus ? "+" : ""} · ${st.text}`))),
    h("p", { class: "save", id: "fee-now" }, f.text),
    h("p", { class: "hint" }, "Per order. Alone you pay Swiggy's standard delivery. Swiggy's real delivery charge on this cart: ",
      p.swiggy_delivery_charge.amount == null ? "read at lock" : (p.swiggy_delivery_charge.amount ? rupees(p.swiggy_delivery_charge.amount) : "Free"),
      " ", p.swiggy_delivery_charge.amount != null && live()),
    h("p", { class: "hint" }, proposed(), ` Anchor starter credit ₹${p.starter.amount} when ${p.starter.min_joiners}+ join`,
      p.starter.credited ? ` — credited ${rupees(p.starter.credited)} to ${anchor ? anchor.name : "anchor"}'s Pocket.` : ` (${p.starter.joiners} so far).`),
    p.joins_open && h("div", { class: "row" },
      h("a", { class: "btn wa", href: p.share.whatsapp, target: "_blank", rel: "noopener" }, "Share on WhatsApp"),
      h("button", { type: "button", class: "btn ghost", onclick: async () => {
        try { await navigator.clipboard.writeText(p.share.url); toast("Link copied"); } catch { toast(p.share.url); }
      } }, "Copy link")),
    p.rolled_to && h("p", { class: "save" }, `Rolled into pool ${p.rolled_to}. `,
      h("button", { type: "button", class: "btn ghost", onclick: () => openPool(p.rolled_to) }, "Open it")),
    actions), p.order ? renderOrder(p) : "");
  if (p.joins_open) renderJoin(p, box);
}

// countdown ticks locally between polls
setInterval(() => {
  const el = $("#pool-timer");
  if (el && state.pool && state.pool.seconds_left > 0) {
    state.pool.seconds_left -= 1;
    el.textContent = mmss(state.pool.seconds_left);
  }
}, 1000);

function openCheckout(p) {
  const dlg = $("#checkout");
  const bal = (id) => (state.students.find((s) => s.id === id) || {}).balance;
  $("#checkout-people").replaceChildren(...p.members.map((m) => h("li", { class: bal(m.student_id) < m.share ? "short" : "" },
    h("span", {}, h("strong", {}, m.name), " ", rupees(m.share)),
    h("span", { class: "after" }, `Pocket ${rupees(bal(m.student_id))}`))));
  dlg.onclose = async () => {
    if (dlg.returnValue !== "pay") return;
    const method = dlg.querySelector("input[name=pay]:checked").value;
    const r = await poolAction("checkout", { student_id: p.anchor_id, method, confirm: true },
      "Checked out (simulated): no order placed");
    if (r) {
      stopPoll();
      state.poll = setInterval(refreshPool, 2000);  // tracking keeps moving
    }
  };
  dlg.returnValue = "";
  dlg.showModal();
}

function renderOrder(p) {
  const o = p.order;
  const t = p.tracking;
  const atGate = t && t.status === "AT_GATE";
  return h("div", {},
    h("article", { class: "card" },
      h("p", { class: "badge" }, "SIMULATED — no order placed"),
      h("p", { class: "hint" }, `Ref ${o.order_ref} · paid by ${({ pocket: "Swiggy Money (Pocket)", upi: "UPI (simulated)", cod: "COD (simulated)" })[o.method]}`),
      t && [h("h3", {}, "Tracking ", sim()),
        h("ul", { class: "people" }, t.steps.map((st) => h("li", { class: st.done ? "" : "todo" },
          h("span", {}, `${st.done ? "✅" : "⏳"} ${st.label}`),
          h("span", { class: "after" }, new Date(st.at).toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" }))))),
        h("p", { class: "hint" }, t.etaMinutes > 0 ? `About ${Math.ceil(t.etaMinutes)} min to the gate.` : "At the gate. Show your PIN.")],
      o.status === "KITCHEN_CANCELLED" && h("p", { class: "alert" }, "The kitchen cancelled. Every Pocket was refunded instantly."),
      p.demo_mode && p.status === "CHECKED_OUT" && h("button", { type: "button", class: "btn ghost wide",
        onclick: () => poolAction("simulate-kitchen-cancel", {}, "Kitchen cancelled: Pockets refunded") }, "Simulate kitchen cancel")),
    o.status !== "KITCHEN_CANCELLED" && o.bags.map((b) => h("article", { class: "card gate" },
      h("p", { class: "hint" }, b.name),
      h("h3", {}, `At ${p.pickup_point}`),
      h("div", { class: "pin", "aria-label": `PIN ${b.pin}` }, b.pin),
      h("p", {}, b.text),
      b.collected_at ? h("p", { class: "save" }, "✅ Collected")
        : h("button", { type: "button", class: "btn wide", disabled: !atGate,
          title: atGate ? "" : "Waits until the bag is at the gate",
          onclick: () => poolAction("collect", { student_id: b.student_id }, `${b.name}'s bag collected`) },
        atGate ? "Collected" : "Collected (when at the gate)"))));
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

const pct = (x) => (x == null ? "—" : `${Math.round(x * 1000) / 10}%`);
const num = (x) => (x == null ? "—" : String(x));

function kpi(value, label, target) {
  return h("div", { class: "card stat" }, h("div", { class: "num" }, value),
    h("div", { class: "lbl" }, label, target ? ` · target ${target}` : ""));
}

const signed = (v) => `${v >= 0 ? "+" : "−"}₹${Math.abs(v)}`;

function unitCalc(ue) {
  const fields = [["meal_price", "Meal price ₹"], ["commission_rate", "Commission (0–1)"], ["trip_cost", "Rider trip cost ₹"],
    ["extra_order_cost", "Each extra order ₹"], ["platform_fee", "Platform fee ₹"], ["gst_rate", "GST on fees (0–1)"],
    ["standard_delivery", "Delivery fee alone ₹"], ["pair_delivery", "Delivery fee, 2 orders ₹"],
    ["starter_credit", "Anchor credit ₹ (3+)"], ["other_costs", "Other cost per order ₹"]];
  const out = h("div", { "aria-live": "polite" });
  const show = (r) => out.replaceChildren(
    h("table", { class: "bill" }, h("tbody", {},
      h("tr", { class: "sub" }, h("td", {}, "Orders"), ...r.rows.map((x) => h("td", {}, x.orders === 1 ? "Alone" : String(x.orders)))),
      h("tr", {}, h("td", {}, "Delivery cost / order"), ...r.rows.map((x) => h("td", {}, `₹${x.delivery_cost}`))),
      h("tr", { class: "total" }, h("td", {}, "Contribution / order"), ...r.rows.map((x) => h("td", {}, signed(x.contribution)))),
      h("tr", { class: "sub" }, h("td", {}, "Per ₹100 food"), ...r.rows.map((x) => h("td", {}, x.per_100_food.toFixed(1)))))),
    h("p", { class: "hint" }, `A budget order can carry about ₹${r.budget_order_can_carry} of delivery cost.`));
  const form = h("form", { class: "caps", oninput: async () => {
    const q = new URLSearchParams(fields.map(([k]) => [k, form.elements[k].value]));
    try { show(await api(`/unit-economics?${q}`)); } catch (e) { out.replaceChildren(h("p", { class: "alert" }, friendly(e))); }
  } }, fields.map(([k, label]) => h("label", { for: `ue-${k}` }, label, ue.fitted.includes(k) ? " (fitted)" : "",
    h("input", { id: `ue-${k}`, name: k, type: "number", step: "any", min: "0", value: ue.inputs[k] }))));
  show(ue);
  return h("div", { class: "card" }, h("h3", {}, "Swiggy's contribution per order ", proposed("Example model")),
    h("p", { class: "hint" }, `${ue.label}. ₹140 meal, 23% commission, ₹68 trip + ₹4 per extra order (final deck). ` +
      "Contribution = commission + (platform fee + delivery fee paid) net of GST − anchor credit share − other cost − delivery cost. " +
      "Inputs marked “fitted” were back-solved so the defaults match the deck's table."),
    out, h("details", {}, h("summary", {}, "Edit assumptions"), form));
}

async function loadInsights() {
  const body = $("#insights-body");
  body.replaceChildren(h("div", { class: "loading" }, h("span", { class: "spinner", "aria-hidden": "true" }), "Loading…"));
  try {
    const m = await api("/insights");
    const k = m.kpis;
    const series = [{ name: "From real Swiggy bills", cls: "", values: perSize(m.real_bills.by_party_size) }]
      .filter((se) => Object.keys(se.values).length);
    const w = m.worked_example;
    const times = m.real_bills.headline_times;
    body.replaceChildren(
      h("h3", {}, "Pilot KPIs ", sim("App data")),
      h("div", { class: "stats" },
        kpi(num(k.avg_orders_per_pool.value), "Avg orders per pool", k.avg_orders_per_pool.target),
        kpi(pct(k.pool_fill_rate.value), "Pool fill rate (3+ and locked)"),
        kpi(pct(k.unfilled_cancel_rate.value), "Unfilled-cancel rate", k.unfilled_cancel_rate.target),
        kpi(num(k.topups_per_student_per_week.value), "Pocket top-ups / student / week"),
        kpi(pct(k.share_of_orders_le_199.value), "Orders ≤ ₹199"),
        kpi(pct(k.late_deliveries.value), `Late deliveries · ${k.late_deliveries.label} (${k.late_deliveries.orders})`,
          k.late_deliveries.target)),
      h("div", { class: "card" },
        h("p", { class: "headline" }, times ? `Eat together, pay up to ${times}× less in fees` : "Fees per person by party size"),
        h("p", { class: "hint" }, live()),
        series.length ? barChart(series) : h("p", { class: "hint" }, "No bills yet."),
        h("p", { class: "hint" }, "Fees per person = everything on the bill beyond the food (taxes, charges, delivery), " +
          "split evenly. Real bills read from Swiggy; no orders were placed."),
        w && h("p", { class: "save" }, `Same ₹${w.dish_price} dish: solo ₹${w.solo_to_pay} vs ₹${w.pool_each} each in a ${w.pool_size}-pool ` +
          `(₹${w.pool_to_pay} bill) — saves ₹${w.saving_each} each.`),
        h("p", { class: "hint" }, `Coupons: ${m.coupons.applied} applied across ${m.coupons.live_carts_checked} live carts` +
          (m.coupons.applied ? `, ₹${m.coupons.total_discount} off.` : " (Swiggy's coupon list was empty for these carts)."))),
      unitCalc(m.unit_economics),
      h("div", { class: "card" }, h("h3", {}, "A/B/C pilot"),
        h("ul", { class: "alts" },
          h("li", {}, h("strong", {}, "A · control: "), "students order solo on Swiggy as today."),
          h("li", {}, h("strong", {}, "B · Meal Pocket only: "), "weekly Pocket + meals-left nudges, no pools."),
          h("li", {}, h("strong", {}, "C · Pocket + Anchor Pools + Captain: "), "the full HostelPool loop.")),
        h("p", { class: "hint" }, "Where each KPI comes from: orders/pool and fill rate from pool lifecycle events; " +
          "unfilled-cancel rate from timer outcomes; top-ups from Pocket ledger rows; ≤₹199 share from pool items; " +
          "fees per person from Swiggy's real bills (get_food_cart). Compare C vs B vs A per hostel per week.")),
    );
  } catch (e) {
    body.replaceChildren(h("div", { class: "alert" }, friendly(e)));
  }
}

// ---------- start ----------

loadStudents().then(() => {
  const m = location.pathname.match(/^\/p\/([A-Za-z0-9]+)/);
  if (m) openPool(m[1]);
}).catch((e) => toast(friendly(e)));
