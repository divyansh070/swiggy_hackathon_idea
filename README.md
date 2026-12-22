# HostelPool

**A Food for Thought 2.0 concept for Swiggy** (IIT Roorkee): Meal Pocket + Anchor Pools + Pool Captain AI,
built on Swiggy MCP. Prototype: it builds real Swiggy carts and reads real bills, then empties the cart.
It never places an order or moves money.

Spec: [docs/HOSTELPOOL_SPEC.md](docs/HOSTELPOOL_SPEC.md) · Tools: [docs/TOOLS.md](docs/TOOLS.md) ·
Accuracy: [docs/accuracy_report.md](docs/accuracy_report.md)

## How it works

```mermaid
flowchart LR
  U[Student phone<br/>Pocket · Captain · Pool · Insights] -->|HTTP| API[FastAPI app<br/>src/api.py]
  API --> L[(SQLite ledger<br/>Pockets · pools · simulated orders)]
  API --> C[Pool Captain<br/>src/captain.py]
  API --> P[Pool room<br/>src/pools.py]
  API --> G[SimulatedGateway<br/>src/gateway.py]
  C & P -->|allowlisted read/cart tools only| S[SwiggyFood client<br/>src/swiggy_client.py]
  S -->|OAuth · MCP| SW[(Swiggy MCP<br/>food)]
  G -.->|never: SwiggyGateway is locked| SW
```

1. **Meal Pocket**: a weekly budget envelope per student ("₹500 left, about 3 meals"; presets ₹500 and ₹800 a week, default ₹500). Swiggy holds no money for us.
2. **Pool Captain**: "Veg ≤₹145" for four friends → one restaurant, a dish per friend within each cap, a real cart
   and a real bill from Swiggy, live coupons tried, shares exact to the paisa. Then the cart is emptied.
3. **Anchor Pool**: the Captain's pick opens a 15-minute room with a share link. Hostelmates join with a dish;
   the Proposed delivery fee per order falls from Swiggy's standard charge to ₹10 at 2 and free at 3. At lock the cart is rebuilt live on Swiggy.
4. **Checkout (simulated)**: Pockets debited, gate PINs per bag, a simulated tracking timeline to the hostel gate.
5. **Insights**: fees per person from real Swiggy bills, deck KPIs, editable unit economics.

## Swiggy MCP tools used, and why

| Tool | Why |
|---|---|
| `get_addresses` | First call of every live session; the gate maps to a saved address by index (no address text stored) |
| `search_menu` | Captain: find dishes near the gate that fit each cap |
| `search_restaurants` | Captain fallback when dish search is thin; open/closed status |
| `get_restaurant_menu` | Restaurant open check; stock check when a pool opens; joiners' dish list (cached per pool) |
| `get_food_cart` | Read the cart before touching it (must be empty), read the real bill, verify the flush |
| `update_food_cart` | Build the real cart for the bill |
| `flush_food_cart` | Always, in `finally`, then read back to confirm it is empty |
| `fetch_food_coupons`, `apply_food_coupon` | Try live coupons (≤3), keep the best cart-reported discount |

Everything else (order, payment, address create/delete, tracking of real orders) is outside the app's allowlist.

## What's real vs simulated

| Part | Status |
|---|---|
| Dish search, menus, restaurant open/closed | **Live from Swiggy** (`search_menu`, `get_restaurant_menu`) |
| Cart contents and the bill (item total, delivery, taxes & charges, to pay) | **Live from Swiggy**: cart built with `update_food_cart`, read with `get_food_cart`, then `flush_food_cart` and read back to verify it is empty |
| Price re-check before debiting (`409 price_changed`) | **Live from Swiggy**: the cart is rebuilt and the bill compared |
| Pool Captain: dishes per friend within caps, one restaurant | Rule-based parser + chooser over **live** `search_menu` (fallback `search_restaurants` + `get_restaurant_menu`) |
| Captain's bill, coupon line | **Live from Swiggy**: mixed cart built, `fetch_food_coupons` / `apply_food_coupon` tried, cart-reported discount used, then flushed |
| Per-person shares, savings vs solo | Our arithmetic on the real bill (exact to the paisa); "solo" cost is a fee-model estimate |
| Anchor Pools: 15-min room, joins, timer, roll/cancel, join codes | **Simulated** room in our DB (`pools`, `pool_members`); `DEMO_SPEED` shortens the timer |
| Joiners' dish list | **Live from Swiggy** (`get_restaurant_menu`, cached for the pool's lifetime) |
| Stock check when a pool opens (anchor's dish must be in stock; sold-out invitees aren't invited) | **Live from Swiggy** (`get_restaurant_menu` `inStock`) |
| Lock re-verify (real bill, coupons, sold-out removal, price diff) | **Live from Swiggy**, cart flushed after |
| Delivery per order: alone = Swiggy's standard charge, 2 = ₹10, 3+ = free (meals ≤ ₹199) | **Proposed** ladder; the "standard" step is **Live from Swiggy** (delivery charge on the real bill) |
| ₹15 anchor starter credit | **Proposed**; credited to the simulated Pocket |
| WhatsApp share | A real `wa.me` link with the pool card text; joining happens in this app |
| GST / platform / packaging split of "taxes & charges" | Our estimate (fee model C, fitted on real bills) |
| Accuracy matrix (items, totals, rounding, split, fee model, flushed) | **Live** runs, see docs/accuracy_report.md |
| Meal Pocket: weekly amount, balance, gate | **Simulated** ledger (`pockets`, `pocket_topups`, `pocket_debits`, `pocket_credits`, paise integers) |
| "₹500 left, about 3 meals" | Typical meal = **median real to_pay per person** from live Swiggy bills (`data/cart_samples.jsonl`); config fallback |
| Top-up sheet | **UPI · simulated**: no UPI app opens, no money moves |
| "Never expires — stays normal Swiggy Money" | **Proposed** |
| Gate (e.g. Rajendra Bhawan Gate) | A label mapped to a saved Swiggy address *index* in config; address text is never stored |
| Checkout: Swiggy Money (Pocket) by default, or UPI / COD; receipt | **Simulated**: `SimulatedGateway`; no Swiggy Money is touched; receipt says "SIMULATED — no order placed" |
| Gate pickup: "At Gate 2", PIN, "Bag 2 of 3, labelled", Collected button | **Simulated**; Collected is enabled once the simulated tracking reaches the gate. "Gate 2" is a config label |
| Tracking timeline | **Simulated** (shaped like `track_food_order`); each order's gate arrival is a seeded 18–40 min draw, used on the tracking screen only |
| "Open pool nearby: N in, MM min left" on the Captain screen | From our own pool room data |
| `SwiggyGateway` (real order flow) | Real code, **locked four ways**, tested only against a fake order server |
| Insights: fees per person by party size, same-dish solo vs pool | **Live from Swiggy** bills (`data/cart_samples.jsonl`) |
| Pilot KPIs (orders/pool, fill rate, unfilled-cancel, top-ups, ≤ ₹199 share) | Computed from the prototype's **simulated** pools and Pockets |
| Guardrail: late deliveries < 5% | **No number shown**: "measured in the pilot (no real deliveries in this prototype)". No KPI is computed from simulated delivery data |
| Unit economics: delivery cost per order (₹68 / ₹36 / ₹25 / ₹20) and Swiggy's contribution per order | **Example model** from the final deck (₹140 meal, 23% commission, ₹68 trip + ₹4 per extra order), editable; two inputs are fitted to the deck table (see BUILD_LOG) |
| Proposed policy numbers (`config/hostelpool.json`) | **Proposed**, not Swiggy charges |
| Placing orders, payments | **Never**: blocked in `.claude/settings.json` and by the app's tool allowlist |

## Safety design

- **No orders, no money.** The app's MCP client (`src/swiggy_client.py`) has a hard allowlist; any other tool raises
  before the network. Claude Code's `.claude/settings.json` denies the 17 order/payment/address tools.
- **SwiggyGateway is locked four ways**: allowlist; `ORDERING_ENABLED=true` plus a separate client class;
  a test fails if `src/api.py` names it; and its client has no transport. The app only builds `SimulatedGateway`.
- **Cart hygiene**: read the cart first and stop if it isn't empty; flush in `finally` and verify by reading back.
- **No personal data in git**: addresses are referenced by index; `docs/samples/`, `.tokens/`, `*.db` are gitignored.
- **Money in paise integers**, `BEGIN IMMEDIATE` write locks, shares that sum exactly to the bill, idempotent checkout.
- **Labels**: "Live from Swiggy" for anything read from Swiggy, "Proposed" for policy ideas, "Simulated" for the rest.

## Run

```bash
python3 -m venv .venv && .venv/bin/pip install -r requirements.txt
.venv/bin/pytest -q                                    # 138 tests, no network
.venv/bin/python -m src.seed_demo                      # Div ₹500, Arpit ₹500, Dhruv ₹500, Jay ₹120 at Rajendra Bhawan Gate
DEMO_MODE=1 DEMO_SPEED=10 .venv/bin/uvicorn src.api:create_app --factory --workers 1   # http://localhost:8000
.venv/bin/python -m src.accuracy --runs 5              # LIVE accuracy matrix (≤15 plans; cart must be empty)
```

The first live call opens a Swiggy OAuth login in the browser (OTP); tokens are kept in `.tokens/` (gitignored).

## Demo script (≈3 minutes, `DEMO_MODE=1 DEMO_SPEED=10`)

Mirrors the deck's slide 3: a ₹187 solo order becomes a ~₹155 pooled meal (live numbers vary by kitchen).

1. **Pocket**: four Pockets at Rajendra Bhawan Gate and "≈ N meals"; tap ₹800/wk for Div.
2. **Captain**: pick Div only; type `Veg ≤₹145`; Ask. A real Swiggy bill and coupon line for Div's dish
   ("Open pool nearby" appears here instead if a pool is already open).
3. **Start a pool as Div** → 90-second timer, "Delivery standard now, ₹10 at 2", WhatsApp share card.
4. **Simulate a hostelmate joining** ×2 → Arpit and Dhruv add other dishes from the same kitchen (₹130–150):
   "Delivery ₹10 now, free at 3", then "Delivery free". A third join fails: Jay's ₹120 Pocket is short
   (optional: Pocket tab → Top up Jay → join again).
5. Timer ends (or **Lock pool as Div**): stock and prices re-checked live on Swiggy, coupons tried, real bill,
   ₹15 anchor credit.
6. "Pool locked: 3" → **Pay from Pocket** → Swiggy Money (Pocket) · simulated → receipt "SIMULATED — no order placed".
7. Tracking runs to the gate; each bag card shows "At Gate 2", the PIN and "Bag 2 of 3, labelled" → tap **Collected**.
   Optionally **Simulate kitchen cancel** → instant Pocket refunds.
8. **Insights**: fees per person from real bills, same dish solo vs pool, KPIs, contribution per order (alone −₹2, 2 orders +₹11, 3 +₹9, 4 +₹15), and the late-deliveries guardrail with no number.
