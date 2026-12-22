# HostelPool — prototype build spec (for Claude Code, auto mode)

Source of truth for the pitch: the deck "Swiggy HostelPool – Food for Thought 2.0, IIT Roorkee v3".
This spec turns the existing Meal Credit prototype (wallet, planner, ledger, fee model, mobile web app)
into the HostelPool prototype the deck describes: **Meal Pocket + Anchor Pools + Pool Captain AI**.

Work through the milestones **in order**. Reuse existing code (src/planner.py, ledger.py, budget_engine.py,
swiggy_client.py, api.py, static/) — extend, don't rewrite.

---

## Ground rules (read every time)

1. **Never place orders or move money.** Never call place_food_order, checkout, book_table,
   get_payment_options, check_payment_status, confirm_order, create_cart (dineout), create_address,
   delete_address — not from Claude Code, not from the app. `.claude/settings.json` denies them; do not edit
   the deny list.
2. The app's Swiggy client keeps a hard allowlist. Allowed: get_addresses, search_restaurants, search_menu,
   get_restaurant_menu, update_food_cart, get_food_cart, flush_food_cart, **fetch_food_coupons,
   apply_food_coupon** (add these two now; they only change the cart). Everything else raises before any
   network call.
3. **Live Swiggy calls** (read/cart tools only) are allowed only in the live smoke steps marked LIVE below.
   Before touching the cart, read it; if it is not empty, stop and report. Always flush in `finally`, then
   verify the cart is empty. Max ~15 live plans per milestone.
4. Never commit personal data: no names/addresses/phones/lat-lng/addressIds from Swiggy responses.
   docs/samples/, .tokens/, *.db stay gitignored.
5. After each milestone: `.venv/bin/pytest -q` must pass → update README "What's real vs simulated" →
   `git add -A && git commit -m "HostelPool H<n>: <summary>" && git push`.
6. If the same failure survives 3 attempts, write it to docs/BLOCKERS.md and move to the next milestone.
7. At the end, write docs/BUILD_LOG.md: what was built per milestone, test count, live-run results, open issues.
8. Don't start a long-running server and leave it running. Use FastAPI TestClient in tests.
9. Branding: app header "HostelPool", subtitle "A Food for Thought 2.0 concept for Swiggy". Do NOT use
   Swiggy's logo, wordmark styling or brand colours as our brand. Footer: "Built on Swiggy MCP · prototype:
   no real orders or payments".
10. Anything that is a *proposed Swiggy policy* (falling delivery fee, ₹15 starter credit, ≤₹199 cap,
    gate PIN) is shown as **"Proposed"** in the UI. Anything read from Swiggy is shown as **"Live from Swiggy"**.
    Never present a proposed number as a real Swiggy charge.

---

## H0 — Housekeeping

- Rename product to **HostelPool** in UI, README, CLAUDE.md product line ("HostelPool: Meal Pocket +
  Anchor Pools + Pool Captain AI, built on Swiggy MCP").
- If `src/accuracy.py` (MCP accuracy matrix) and "re-verify on confirm" (409 PRICE_CHANGED) don't exist yet,
  build them: per live plan check planned items/qty == cart, Σ(menu price×qty) == item_total,
  round(item_total+delivery−discount+taxes) == to_pay, split sums to to_pay, fee-model error, cart empty
  after flush. Report → docs/accuracy_report.md (no PII).
- Add `config/hostelpool.json` with all proposed-policy numbers (editable, used everywhere):
  ```json
  {
    "pool_window_minutes": 15,
    "delivery_fee_by_pool_size": {"1": 39, "2": 15, "3": 0},
    "per_meal_cap_for_free_delivery": 199,
    "anchor_starter_credit": 15,
    "starter_credit_min_joiners": 2,
    "pocket_presets": [600, 800, 1000],
    "typical_meal_price": 140,
    "slots": {"dinner": ["19:00", "23:00"], "late_night": ["23:00", "02:00"]},
    "unit_economics": {"commission_rate": 0.22, "rider_payout_solo": 46, "rider_payout_pool": 50}
  }
  ```

## H1 — Weekly Meal Pocket

- Each student has a Pocket: weekly amount (presets ₹600/800/1000 + custom), balance, home gate
  (e.g. "Rajendra Bhawan Gate"; a label we store, mapped to the user's Swiggy addressIndex in config —
  never store the address text).
- "₹600 left ≈ 4 meals" — meals = floor(balance / typical meal cost), where typical cost = median real
  to_pay per person from cart_samples.jsonl (fallback config typical_meal_price).
- Top-up via a simulated UPI sheet ("UPI · simulated"). Pocket never expires (show "Never expires —
  stays normal Swiggy Money" as Proposed).
- Ledger: pockets, pocket_topups, pocket_debits, pocket_credits (starter credits, refunds). Paise integers.

## H2 — Pool Captain AI (mixed carts + per-friend caps + live coupons)

- Input: free text like "Veg ≤₹145" or "paneer under 150 non-veg ok", parsed by a small rule-based
  parser (veg flag, cap, dish words). Optional per-friend caps: e.g. Div ≤145, Arpit ≤120, Dhruv ≤160, Jay ≤140.
- **Each friend gets their own dish from ONE restaurant**, each within their own cap. Algorithm:
  search_menu (+ search_restaurants if needed, up to 3 pages) → group by restaurant → for each open
  restaurant, pick for every member the best dish within cap (prefer query match, then value) → rank
  restaurants where everyone fits by total estimated to_pay and rating. Allow "same dish for all" toggle.
- Show **open pools first**: if an OPEN pool exists at a restaurant that fits, suggest joining it.
- LIVE build: update_food_cart with all members' items → get_food_cart (real bill) →
  fetch_food_coupons → if any coupon's discount > 0 when applied, apply_food_coupon with the best one →
  get_food_cart again → record before/after → flush → verify empty.
- Per-person share = own item price + equal share of (taxes + delivery) − coupon discount split
  proportionally to item price. Shares must sum exactly to to_pay (paise; remainder to the anchor).
- Card shows: restaurant, each person's dish & price, real bill ("Live from Swiggy"), coupon line
  (code + real discount, or "No live coupon applies"), each person's share, Pocket balance after, savings
  vs ordering solo (fee model C).
- Tests with fake Swiggy: mixed cart, caps, no restaurant fits, coupon applies / doesn't, shares sum exactly.
- LIVE smoke: 4 runs (1, 2, 3, 4 people, "veg thali"/"veg ≤145"), append to cart_samples.jsonl, refit
  (don't save unless every new row's error ≤ ₹2; otherwise note in BUILD_LOG).

## H3 — Anchor Hostel Pools (15-min live room)

- Lifecycle: OPEN → (joins) → LOCKED → CHECKED_OUT (simulated) | EXPIRED_UNDERFILLED → RESOLVED | CANCELLED.
- Anchor creates a pool from a Captain result or any restaurant + dish. Pool has: restaurant, gate, slot,
  closes_at (15 min), members with dishes, join code.
- Share: `/p/<code>` page + "Share on WhatsApp" button (wa.me/?text=… link with the pool card text).
  Joiners pick a dish from the same restaurant (get_restaurant_menu, cached for the pool's lifetime),
  within their cap, paid from their Pocket (balance check at join).
- **Falling delivery fee (Proposed)**: show live ladder "1 = ₹39 → 2 = ₹15 → 3+ = ₹0" with the current
  step highlighted; applies only if every meal ≤ per_meal_cap_for_free_delivery. Display alongside the
  real Swiggy delivery charge (which may already be ₹0) — label which is which.
- **Starter credit (Proposed)**: anchor gets ₹15 to Pocket when pool locks with ≥2 joiners.
- Timer end with <3 members → anchor chooses: pay split fee / roll to next slot / cancel at ₹0.
- At lock: LIVE re-verify (build cart with all items, read real bill, apply coupon, flush) → if price or
  stock changed, show diff and require anchor re-confirm; OOS item → that member removed & refunded.
- Demo helpers: env `DEMO_SPEED` (e.g. 10 → 15 min runs in 90 s) and a "Simulate a hostelmate joining"
  button (only when DEMO_MODE=1).
- Live room UI auto-refreshes (polling every 2 s is fine).
- Tests: join/leave, cap enforcement, Pocket shortfall, timer expiry paths, starter credit rules, ≤₹199 rule,
  re-verify diff, OOS refund.

## H4 — Checkout, gate pickup & order gateway (simulated, real code locked)

- `OrderGateway` interface: `SimulatedGateway` (used by the app) and `SwiggyGateway` implementing Swiggy's
  documented flow get_payment_options → place_food_order → check_payment_status → confirm_order
  (read parameter names from the public repo github.com/Swiggy/swiggy-mcp-server-manifest — documentation
  only, never call these tools). Rules in SwiggyGateway: explicit user confirmation, never blind-retry,
  check status before any retry, idempotency key per pool.
- Three locks: allowlist still blocks those tools; SwiggyGateway needs ORDERING_ENABLED=true AND its own
  separate client class; a test fails if api.py imports/instantiates SwiggyGateway. Test SwiggyGateway only
  against a fake server state machine (PENDING_PAYMENT → PLACED, payment failure, timeout).
- Checkout screen: payment method sheet (Pocket / UPI / COD — "simulated"), deduct each share from Pockets,
  receipt with "SIMULATED — no order placed".
- Gate pickup: each member gets a unique 4-digit PIN and a bag label ("Bag 2/4 · Arpit · PIN 4821");
  simulated tracking timeline (Placed → Preparing → Picked up → At Rajendra Bhawan Gate) using the
  track_food_order response shape from docs, marked simulated.
- Edge: "Simulate kitchen cancel" (DEMO_MODE) → instant Pocket refunds.

## H5 — Insights & pilot dashboard

- North-star & guardrail KPIs from the deck, computed from app data: avg orders/pool (target ≥2.8),
  pool fill rate, unfilled-cancel rate (<3%), Pocket top-ups per student per week, share of orders ≤₹199.
- "Solo vs pool" from REAL Swiggy bills (cart_samples): fees per person by party size, and a worked example:
  the same dish solo vs in a 4-pool (real bills), plus coupon savings seen live.
- Unit-economics calculator (deck slide 4) clearly labelled "Example model — assumptions editable": inputs
  meal price, pool size, commission rate, rider payout solo/pool, starter credit → net contribution per
  trip and per meal for solo vs pool. Defaults from config must reproduce the deck (−₹15 solo, +₹58 trip,
  +₹14.50/meal for 4×₹140). Add a test for that.
- A/B/C pilot view (static explainer + where each KPI would come from).

## H6 — Demo polish

- `python -m src.seed_demo`: 4 students (Div, Arpit, Dhruv, Jay) at "Rajendra Bhawan Gate", Pockets
  ₹600/₹600/₹400/₹120 (Jay short, to demo shortfall), no pools/orders.
- Demo script mode (DEMO_MODE=1, DEMO_SPEED=10) following deck slide 3: Set Pocket → Ask Captain
  "Veg ≤₹145" for 4 → Start pool → share card → 3 simulated joins (fee ladder falls) → auto-coupon →
  lock → checkout (simulated) → gate PINs → tracking → Insights.
- Mobile polish: 360–430 px widths, tap targets ≥44 px, loading/empty/error states, no layout jumps.
- README: architecture diagram (mermaid), MCP tools used and why, "What's real vs simulated" table,
  how to run, safety design (deny list, allowlist, gateway locks), test count.
- Final: pytest, accuracy matrix LIVE run (≤15 plans) → docs/accuracy_report.md, BUILD_LOG.md, commit, push.