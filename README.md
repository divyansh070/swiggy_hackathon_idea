# HostelPool

**A Food for Thought 2.0 concept for Swiggy** (IIT Roorkee): Meal Pocket + Anchor Pools + Pool Captain AI,
built on Swiggy MCP. Prototype: it builds real Swiggy carts and reads real bills, then empties the cart.
It never places an order or moves money.

Spec: [docs/HOSTELPOOL_SPEC.md](docs/HOSTELPOOL_SPEC.md) · Tools: [docs/TOOLS.md](docs/TOOLS.md) ·
Accuracy: [docs/accuracy_report.md](docs/accuracy_report.md)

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
| Lock re-verify (real bill, coupons, sold-out removal, price diff) | **Live from Swiggy**, cart flushed after |
| Falling delivery fee 1 = ₹39 → 2 = ₹15 → 3+ = ₹0 (meals ≤ ₹199) | **Proposed**, display only; shown beside Swiggy's real delivery charge |
| ₹15 anchor starter credit | **Proposed**; credited to the simulated Pocket |
| WhatsApp share | A real `wa.me` link with the pool card text; joining happens in this app |
| GST / platform / packaging split of "taxes & charges" | Our estimate (fee model C, fitted on real bills) |
| Accuracy matrix (items, totals, rounding, split, fee model, flushed) | **Live** runs, see docs/accuracy_report.md |
| Meal Pocket: weekly amount, balance, gate | **Simulated** ledger (`pockets`, `pocket_topups`, `pocket_debits`, `pocket_credits`, paise integers) |
| "₹600 left ≈ 4 meals" | Typical meal = **median real to_pay per person** from live Swiggy bills (`data/cart_samples.jsonl`); config fallback |
| Top-up sheet | **UPI · simulated**: no UPI app opens, no money moves |
| "Never expires — stays normal Swiggy Money" | **Proposed** |
| Gate (e.g. Rajendra Bhawan Gate) | A label mapped to a saved Swiggy address *index* in config; address text is never stored |
| Checkout (Pocket / UPI / COD), receipt | **Simulated**: `SimulatedGateway`; receipt says "SIMULATED — no order placed" |
| Gate PINs, bag labels, tracking timeline | **Simulated** (timeline shaped like `track_food_order`) |
| `SwiggyGateway` (real order flow) | Real code, **locked four ways**, tested only against a fake order server |
| Insights: fees per person by party size, same-dish solo vs pool | **Live from Swiggy** bills (`data/cart_samples.jsonl`) |
| Pilot KPIs (orders/pool, fill rate, unfilled-cancel, top-ups, ≤ ₹199 share) | Computed from the prototype's **simulated** pools and Pockets |
| Unit-economics calculator | **Example model**, assumptions editable; defaults reproduce the deck |
| Proposed policy numbers (`config/hostelpool.json`) | **Proposed**, not Swiggy charges |
| Placing orders, payments | **Never**: blocked in `.claude/settings.json` and by the app's tool allowlist |

## Run

```bash
.venv/bin/pytest -q
.venv/bin/uvicorn src.api:create_app --factory --workers 1   # http://localhost:8000
.venv/bin/python -m src.accuracy --runs 5                     # LIVE accuracy matrix (≤15 plans)
```
