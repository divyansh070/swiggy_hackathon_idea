# HostelPool build log

Built milestone by milestone from [HOSTELPOOL_SPEC.md](HOSTELPOOL_SPEC.md). Every live call used
read/search/cart tools only; every cart was flushed and read back empty. No order was placed.

## H0 — Housekeeping
- Renamed to HostelPool (UI header + subtitle, footer, README, CLAUDE.md product line); indigo palette (not Swiggy's colours).
- `config/hostelpool.json`: every proposed-policy number, plus `gates` (gate label → saved-address index).
- `src/accuracy.py`: MCP accuracy matrix (items, item_total, to_pay rounding, split, fee model ±₹2, flushed) → `docs/accuracy_report.md`.
- Re-verify on confirm: `/confirm` rebuilds the cart, compares the bill; changed price or sold-out item → `409 price_changed`, nothing debited.
- `planner.flush_and_verify`: every flush is followed by a `get_food_cart` read-back.
- Allowlist gained `fetch_food_coupons`, `apply_food_coupon`.
- Test guard (`tests/conftest.py`): the suite fails if any test modifies `data/cart_samples.jsonl`,
  `data/tax_model.json` or `config/hostelpool.json`. Added after an early test run appended 2 fake rows to
  the real samples file (removed before commit).
- LIVE: accuracy matrix, 3 plans (thali ×1/×2/×3) → 3/3 on every check, fee-model error ₹0.00.

## H1 — Weekly Meal Pocket
- Ledger moved to `data/hostelpool.db`: `pockets` (balance, weekly_amount, gate), `pocket_topups`,
  `pocket_debits`, `pocket_credits` (starter / refund). Paise integers; every balance change is a row.
- "₹600 left ≈ 4 meals": typical meal = median real to_pay per person across `cart_samples.jsonl`.
- UPI top-up sheet (native `<dialog>`, "UPI · simulated"); "Never expires" shown as Proposed.

## H2 — Pool Captain AI
- `src/captain.py`: rule-based parser (veg flag, cap, dish words), per-friend caps, one restaurant,
  each friend's best dish within their own cap (a named dish must match; then the fullest meal the cap allows),
  "same dish for all", restaurant-search fallback, open pools ranked first.
- Live build: cart with all members' items → real bill → `fetch_food_coupons` → try up to 3 codes with
  `apply_food_coupon`, keep the one whose *cart-reported* discount is highest → bill after → flush → verify empty.
- Shares: own dish + equal part of (taxes + delivery + rounding) − coupon pro rata; exact to the paisa, remainder to the anchor.
- LIVE smoke (4 runs, 1–4 people, "veg thali" / "Veg ≤₹145"): all on Pehli Rasoi; to_pay ₹237 / ₹278 / ₹487 / ₹528;
  every accuracy check green; fee-model error ₹0.00 on all 4; carts flushed and verified empty.
  Ranking estimate ran ₹13–27 high (the model's deliberate 5% margin).
- Coupons: `fetch_food_coupons` returned 0 coupons on every live call (`filter_applied: "COD only"`), so
  the live card says "No live coupon applies". Coupon entry field names are therefore read defensively;
  the apply path is proven against the fake only.
- Refit after the smoke: identical model (all new rows ₹0.00 error), nothing to save.

## H3 — Anchor Hostel Pools
- `src/pools.py` (`PoolBook`): pools + pool_members tables; OPEN → LOCKED, timer end < 3 → EXPIRED_UNDERFILLED →
  RESOLVED (pay split fee / roll to next slot) or CANCELLED; anchor-only cancel/resolve/lock; 4-char join codes.
- Pockets are debited only at checkout; joining checks the Pocket against the joiner's estimated share. So a
  member whose dish sells out at lock is removed and "refunded" by never being charged (shown as such).
- Lock = LIVE re-verify: cart with every member's dish, real bill, live coupons, flush + verify. Sold-out dish →
  member removed and the cart re-priced; anchor's dish sold out → 409; changed prices → 409 `needs_reconfirm`
  with the diff until the anchor accepts.
- Proposed: falling delivery fee ladder (1 = ₹39 → 2 = ₹15 → 3+ = ₹0, only if every meal ≤ ₹199), shown next to
  Swiggy's real delivery charge; ₹15 anchor starter credit at lock with ≥ 2 joiners (once, `pocket_credits`).
- `/p/<code>` share page + WhatsApp `wa.me` link; joiners pick from `get_restaurant_menu` (cached per pool);
  `DEMO_SPEED` (10 → 90-second pools), `DEMO_MODE=1` "Simulate a hostelmate joining" (uses the Captain's picks first).
- UI polls every 2 s; a full pool whose timer ends is locked automatically.
- LIVE (2 plans: Captain + lock): Pehli Rasoi, 4 × Normal thali; fee ladder 39 → 15 → 0; lock re-verify read
  ₹528 (fee-model estimate ₹555, the 5% margin); shares 4 × ₹132 = ₹528; no coupon; starter credit ₹15; cart flushed and verified empty.

## H4 — Checkout, gate pickup & order gateway
- `src/gateway.py`: `SimulatedGateway` (the only one the app builds) and `SwiggyGateway` implementing
  get_payment_options → place_food_order → check_payment_status → confirm_order with explicit confirmation,
  no blind retry (a timeout raises `OrderStatusUnknown`, never re-places), status read before confirming,
  one idempotency key per pool.
- The public manifest repo has no tool schemas (README only), so parameter names come from the tools/list
  snapshot in docs/TOOLS.md; `place_food_order` is hidden by our deny list, so its argument and response
  names are marked UNVERIFIED in the code.
- Four locks: allowlist blocks order tools; `SwiggyGateway` and its own `SwiggyOrderingClient` need
  `ORDERING_ENABLED=true`; a test fails if `src/api.py` names either class; and `SwiggyOrderingClient`
  has no transport at all (raises even when enabled). Tested only against a fake order state machine
  (success, payment failure, pending, timeout).
- Checkout (anchor, explicit confirm): Pockets debited all-or-nothing (`pocket_debits.pool_id`), or UPI/COD
  simulated with Pockets untouched; idempotent per pool; unique 4-digit gate PINs and bag labels
  ("Bag 2/3 · Arpit · PIN 4821"); simulated tracking timeline (Placed → Preparing → Picked up → At gate),
  sped up by `DEMO_SPEED`; DEMO_MODE "Simulate kitchen cancel" refunds every Pocket instantly (`pocket_credits` refund).

## H5 — Insights & pilot dashboard
- `GET /insights`: deck KPIs from app data (avg orders/pool vs ≥ 2.8, pool fill rate, unfilled-cancel rate vs < 3%,
  Pocket top-ups/student/week, share of orders ≤ ₹199); fees per person by party size from real bills; a worked
  example of the same dish solo vs in the biggest pool (real bills: ₹119 thali solo ₹153 vs ₹132 each in a
  4-pool, ₹21 saved each); live coupon stats.
- An underfilled-timer cancel is recorded as `cancel`, any other anchor cancel as `anchor_cancel`, so the
  guardrail KPI counts only the former.
- Unit-economics calculator (`GET /unit-economics`, "Example model — assumptions editable"): defaults reproduce
  the deck (solo −₹15, pool trip +₹58, +₹14.50/meal for 4 × ₹140); the deck counts no delivery-fee revenue, so neither does the model. Tested.
- A/B/C pilot explainer with where each KPI comes from.

## H6 — Demo polish & final run
- `python -m src.seed_demo`: Div ₹600, Arpit ₹600, Dhruv ₹400, Jay ₹120 at Rajendra Bhawan Gate; no pools, no orders.
  Jay's ₹120 is deliberate: the demo shows the Pocket-shortfall → simulated top-up path.
- Demo script (README) covered end to end by `test_demo_script_end_to_end` (FakeMarket, DEMO_MODE=1, DEMO_SPEED=10).
- Mobile pass in headless Chrome at 360px and 430px (iframes, as desktop Chrome windows can't go below ~500px):
  no horizontal overflow; tap targets ≥ 44px (chips, toggles, tabs); loading / empty / error states present.
  Fixed a stray "null" rendered under the pool card.
- README: mermaid diagram, MCP tools used and why, real-vs-simulated table, safety design, run commands, demo script.
- Mistake caught and fixed: the screenshot server (fake Swiggy) wrote 3 fake bills into `data/cart_samples.jsonl`;
  restored the file from git before committing. Fake-data servers must use a temp samples path.
- Final LIVE accuracy run: 4 real plans finished, then Swiggy MCP started returning `-32603` on initialize
  (3 attempts) → docs/BLOCKERS.md. `run_live` now stops early and keeps finished rows.

## Totals
- Tests: **131 passed** (`.venv/bin/pytest -q`, no network).
- Live Swiggy calls: read/search/cart/coupon tools only; no order, payment or address tool was ever called
  (denied in `.claude/settings.json`, outside the app's allowlist).
- Live plans per milestone: H0 3, H2 4, H3 2, H6 5 (one interrupted) — all within the 15 cap.

## Open issues
- Confirm the Swiggy cart is empty after the interrupted H6 run, then rerun the accuracy matrix (see BLOCKERS.md).
- No live coupon has applied yet: `fetch_food_coupons` returned an empty list for every cart we tried, so the
  coupon path is proven only against the fake market.
- `place_food_order` arguments in `SwiggyGateway` are unverified (the tool is hidden from us by design).
- Pools are single-process (one `anyio.Lock`, `--workers 1`); multi-worker would need DB-level cart locking.

## Final-deck alignment (docs/deck_final.pdf)

### Delivery ladder
Per order: alone = Swiggy's standard delivery charge (read from the real bill; "standard" until a bill is
read), 2 orders = ₹15, 3+ = free, only while every meal is ≤ ₹199. UI copy "Delivery ₹15 now, free at 3". No step costs more than the standard charge: when Swiggy's real
delivery is ₹0 (Pehli Rasoi, live), every step is free; otherwise "₹15 for two" would charge a pool more than
one person ordering alone. Found in a headless-Chrome check of the pool room.

### Unit economics — formula not supplied, two inputs fitted
The request's contribution formula was a `<PASTE>` placeholder and the deck gives only its inputs
(₹140 meal, 23% commission, ₹68 trip + ₹4 per extra order). The model used:
`contribution = 0.23 × 140 + (platform fee 15 + delivery fee paid) / 1.18 − 15/n anchor credit (n ≥ 3)
− other cost − (68 + 4(n − 1))/n`, with delivery fee paid = standard alone, ₹15 at 2 orders, ₹0 from 3.
A grid search over other cost and the alone delivery fee (₹0.10 steps) finds exactly one pair that
reproduces all eight numbers in the deck table (−₹2/−1.4, +₹16/11.2, +₹9/6.2, +₹15/10.9):
**other cost ₹5.90 per order, alone delivery fee ₹31.90**. Both are back-solved, not from the deck; they
are marked "fitted" in config and in the UI. Replace them (or the formula) when the deck's own
model is available. The cost row (₹68/₹36/₹25/₹20) is exact.

### Stock check at pool open
Both ways of opening a pool now read `get_restaurant_menu` fresh (not from cache) before the pool exists:
the anchor's dish out of stock → 409 `anchor_out_of_stock`; Captain invitees whose dish is out of stock are
not invited and are listed in the pool room. Lock still re-verifies with a real cart.

### Slide 3 copy and steps
Captain screen shows "Open pool nearby: N in, MM min left" + Join pool (from `GET /pools`, and on the Captain
card when the chosen kitchen has an open pool). Pool room header "Pool locked: N"; the pay button reads
"Pay from Pocket"; each bag gets a gate card "At Gate 2 · PIN · Bag 2 of 3, labelled" with a Collected button
(`POST /pools/{code}/collect`, idempotent, enabled when simulated tracking is at the gate; `bag_collections` table).
"Gate 2" comes from `gate_pickup_points` in config.

### Payment sheet
Default option "Swiggy Money (Pocket) · simulated" (method `pocket`: a Pocket is a label on Swiggy Money, deck
slide 2), then UPI and COD, all simulated. Labelled the existing Pocket method rather than adding a fourth,
duplicate one.

### Demo seed
`seed_demo`: Div ₹600, Arpit ₹600, Dhruv ₹400 at Rajendra Bhawan Gate, plus Jay ₹120 for the shortfall demo.
Dishes can't be seeded (they come live from Swiggy), so DEMO_MODE joins now pick a different in-stock dish from
the anchor's kitchen in ₹130–150 (`demo.join_price_range`), veg if the pool is veg: a 3-dish pool like the deck's
rajma bowl / paneer roll / veg thali. Tested with a fake kitchen.

### Late-deliveries guardrail
Insights shows "Late deliveries" against the deck's "< 5%" guardrail, labelled simulated: of the checked-out
pools whose simulated tracking has reached the gate, the share that arrived after `promised_delivery_minutes`
(30). The simulator arrives at 25 min, so it reads 0% by construction; real data would come from
`track_food_order` on real orders, which this prototype never places.

Tests: **138 passed**. Screens checked at 360–600px in headless Chrome against a fake market. No live Swiggy calls were made for this alignment (waiting on the user to confirm
the cart is empty).

### Simulated deliveries (replaces the constant 25-min arrival)
Each simulated order's gate arrival is drawn from a triangular 18–40 min distribution, most often 25 min,
seeded by `simulated_delivery.seed` + the order ref, so an order keeps its arrival across reloads. Tracking
steps scale with it, and Collected unlocks at the drawn arrival. The late-deliveries KPI is labelled
"Simulated deliveries" and shows how many orders it counts.
With these settings ≈30% of orders arrive after the promised 30 min (P = 10²/(22×15) = 0.30), far above
the deck's < 5% guardrail. The parameters were not tuned toward the target; change `simulated_delivery`
or `promised_delivery_minutes` in config to model a different fleet.
The other Insights KPIs are computed from what happens in the app (pools, joins, top-ups, dish prices), so
none was constant by construction; they are unchanged.

## Final deck, revision 2
- **Delivery ladder:** alone = Swiggy's real standard charge, 2 orders = ₹10 (was ₹15), 3+ = free; "Delivery ₹10 now,
  free at 3". Still capped at the standard charge.
- **Meal Pocket:** presets ₹500 and ₹800 a week; new hostelmates default to ₹500 (`pocket_default`). With the
  real sample bills (median ₹134.33 per person) ₹500 reads "₹500 left, about 3 meals".
- **Unit economics:** the deck's 2-order row is now +₹11 / 8.2 per ₹100. The same fitted model reproduces the
  whole new table with only `pair_delivery` changed to ₹10 (32.2 + 15/1.18 + 10/1.18 − 5.90 − 36 = +₹11.49 →
  +₹11, 8.2): alone −₹2/−1.4, 2 +₹11/8.2, 3 +₹9/6.2, 4 +₹15/10.9. The two fitted inputs (other cost ₹5.90,
  alone delivery fee ₹31.90) are unchanged and still not from the deck. Tested.
- **Late deliveries:** removed from Insights KPIs. The pilot section lists "Late deliveries < 5% — measured in
  the pilot (no real deliveries in this prototype)" with no number. Rule: no KPI value is computed purely from
  simulated delivery data. The seeded 18–40 min arrival draw stays, for the tracking screen only; the `late`
  flag, promised time and `promised_delivery_minutes` are gone. The other KPIs come from pools, joins,
  top-ups and dish prices, not delivery data.
- **Demo seed:** Div ₹500, Arpit ₹500, Dhruv ₹500, Jay ₹120 (the shortfall demo).
- Tests: **138 passed**. No live Swiggy calls.
